"""Apply per-router CLI files through the GNS3-provided router consoles."""

from __future__ import annotations

import re
import json
import os
import socket
import telnetlib
import time
from pathlib import Path

from ..utils.validators import ROUTER_NAMES


ERROR_MARKERS = ("% invalid", "% error", "error:", "failed", "unknown command")
ANSI = rb"(?:\x1b\[[0-?]*[ -/]*[@-~])*"
LOGIN_PROMPT = re.compile(
    rb"(?im)^[ \t]*" + ANSI + rb"(?:OcNOS\s+)?(?:login|username)\s*:[ \t]*" + ANSI + rb"[ \t\r]*$"
)
PASSWORD_PROMPT = re.compile(
    rb"(?im)^[ \t]*" + ANSI + rb"Password\s*:[ \t]*" + ANSI + rb"[ \t\r]*$"
)
CLI_PROMPT = re.compile(
    rb"(?im)^[ \t]*" + ANSI + rb"OcNOS(?:\([^\r\n)]*\))?[>#]" + ANSI + rb"[ \t\r]*$"
)


class RouterConfigManager:
    def __init__(self, client, project_id: str, config: dict):
        self.client = client
        self.project_id = project_id
        self.config = config
        self.config_dir = Path(config.get("router_config_dir", "network/configs/ospf"))
        if not self.config_dir.is_absolute():
            project_root = Path(__file__).resolve().parents[2]
            self.config_dir = project_root / self.config_dir
        self.connect_timeout = float(config.get("console_connect_timeout", 10))
        self.prompt_timeout = float(config.get("console_prompt_timeout", 120))
        self.start_timeout = float(config.get("router_start_timeout", 180))
        self.command_delay = float(config.get("console_command_delay", 0.25))
        self.commit_delay = float(config.get("console_commit_delay", 2.0))
        self._credentials: tuple[str, str] | None = None

    def apply_all(self, node_map: dict[str, dict]) -> None:
        if set(node_map) != set(ROUTER_NAMES):
            raise RuntimeError("Refusing to configure routers: node map does not contain all six expected roles.")
        configs = {name: self._read_config(name) for name in ROUTER_NAMES}
        for name in ROUTER_NAMES:
            node_id = node_map[name].get("node_id")
            if not node_id:
                raise RuntimeError(f"Refusing to configure {name}: GNS3 did not provide its node ID.")
            detail = self._ensure_started(name, node_id)
            if not isinstance(detail, dict) or detail.get("name") != name:
                raise RuntimeError(f"GNS3 node ID for {name} no longer identifies that named router.")
            port = detail.get("console") or detail.get("console_port")
            host = detail.get("console_host") or self.config.get("console_host", "127.0.0.1")
            if not isinstance(port, int):
                raise RuntimeError(f"GNS3 did not report a usable console port for {name}: {port!r}.")
            self._validate_interfaces(name, detail, configs[name])
            self._apply_one(name, host, port, configs[name])
            self._mark_configured(name)

    @staticmethod
    def _mark_configured(name: str) -> None:
        status_file = os.environ.get("GNS3_LIVE_STATUS_FILE")
        if not status_file:
            return
        path = Path(status_file)
        try:
            try:
                status = json.loads(path.read_text(encoding="utf-8"))
            except FileNotFoundError:
                status = {}
            configured = set(status.get("configured", []))
            configured.add(name)
            temporary = path.with_name(path.name + ".tmp")
            temporary.write_text(
                json.dumps({"configured": sorted(configured)}), encoding="utf-8"
            )
            os.chmod(temporary, 0o600)
            os.replace(temporary, path)
        except (OSError, ValueError, TypeError) as error:
            print(f"Could not update live configuration status for {name}: {error}")

    def _ensure_started(self, name: str, node_id: str) -> dict:
        path = f"/projects/{self.project_id}/nodes/{node_id}"
        detail = self.client.get_json(path)
        if not isinstance(detail, dict):
            raise RuntimeError(f"GNS3 returned no details for router {name}.")
        status = str(detail.get("status", "")).casefold()
        if status not in {"started", "running"}:
            if status not in {"stopped", "suspended", "starting", "initializing"}:
                raise RuntimeError(f"Cannot start {name}: GNS3 reports node status {status or '<missing>'!r}.")
            if status in {"stopped", "suspended"}:
                print(f"Starting {name} through the GNS3 API.")
                # GNS3 3.x validates a JSON request body on node start.
                self.client.post_json(f"{path}/start", json={})

        deadline = time.monotonic() + self.start_timeout
        while True:
            detail = self.client.get_json(path)
            if not isinstance(detail, dict):
                raise RuntimeError(f"GNS3 returned no details while waiting for {name} to start.")
            status = str(detail.get("status", "")).casefold()
            if status in {"started", "running"}:
                return detail
            if status in {"stopped", "error"}:
                raise RuntimeError(f"GNS3 could not start {name}; node status is {status!r}.")
            if time.monotonic() >= deadline:
                raise RuntimeError(
                    f"Timed out after {self.start_timeout:g}s waiting for {name} to start; "
                    f"GNS3 reports status {status or '<missing>'!r}."
                )
            time.sleep(2)

    def _read_config(self, name: str) -> list[str]:
        path = self.config_dir / f"{name}.cfg"
        try:
            raw = path.read_text(encoding="utf-8")
        except OSError as error:
            raise RuntimeError(f"Could not read router configuration {path}: {error}") from error
        commands = []
        for line in raw.splitlines():
            command = line.strip()
            if not command or command.startswith(("#", "!")):
                continue
            commands.append(command)
        if not commands:
            raise RuntimeError(f"Router configuration {path} contains no commands.")
        return commands

    @staticmethod
    def _validate_interfaces(name: str, node: dict, commands: list[str]) -> None:
        requested = {
            match.group(1)
            for command in commands
            if (match := re.fullmatch(r"interface\s+(\S+)", command, re.I))
        }
        ports = node.get("ports")
        if not isinstance(ports, list) or not ports:
            raise RuntimeError(
                f"GNS3 returned no port details for {name}; refusing to apply config with unverified interface names."
            )
        available = {
            str(port.get(field)).casefold()
            for port in ports
            for field in ("name", "short_name")
            if port.get(field)
        }
        missing = sorted(interface for interface in requested if interface.casefold() not in available)
        if missing:
            raise RuntimeError(
                f"{name} config references interface(s) {', '.join(missing)} that GNS3 does not report. "
                f"Reported interfaces: {', '.join(sorted(available)) or '<none>'}."
            )

    def _apply_one(self, name: str, host: str, port: int, commands: list[str]) -> None:
        print(f"Applying {self.config_dir / (name + '.cfg')} to {name} at {host}:{port}.")
        try:
            console = telnetlib.Telnet(host, port, timeout=self.connect_timeout)
        except (OSError, socket.error) as error:
            raise RuntimeError(f"Could not connect to {name} console {host}:{port}: {error}") from error
        with console:
            # GNS3's Telnet console can be idle without repainting its current
            # prompt. A blank Enter wakes the prompt; prompt matching below is
            # specific enough that a login prompt cannot be mistaken for CLI mode.
            console.write(b"\n")
            prompt_index, _, output = console.expect(
                [LOGIN_PROMPT, PASSWORD_PROMPT, CLI_PROMPT], timeout=self.prompt_timeout
            )
            if prompt_index == 0:
                authenticated = False
                for attempt in range(3):
                    username, password = self._get_credentials()
                    console.write(username.encode("utf-8") + b"\n")
                    login_step, _, more = console.expect(
                        [PASSWORD_PROMPT, CLI_PROMPT, LOGIN_PROMPT], timeout=15
                    )
                    output += more
                    if login_step == 1:
                        prompt_index = 2
                        authenticated = True
                        break
                    if login_step == 2:
                        continue
                    if login_step == -1:
                        break

                    console.write(password.encode("utf-8") + b"\n")
                    auth_step, _, more = console.expect([CLI_PROMPT, LOGIN_PROMPT], timeout=30)
                    output += more
                    if auth_step == 0:
                        prompt_index = 2
                        authenticated = True
                        break
                    if auth_step == -1:
                        break
                if not authenticated:
                    excerpt = output.decode("utf-8", errors="replace")[-1200:]
                    raise RuntimeError(
                        f"OcNOS did not accept the console login for {name} after 3 attempts. "
                        f"Console output: {excerpt!r}"
                    )
            elif prompt_index == 1:
                authenticated = False
                for attempt in range(3):
                    _, password = self._get_credentials()
                    console.write(password.encode("utf-8") + b"\n")
                    auth_step, _, more = console.expect([CLI_PROMPT, LOGIN_PROMPT], timeout=30)
                    output += more
                    if auth_step == 0:
                        prompt_index = 2
                        authenticated = True
                        break
                    if auth_step == -1:
                        break
                if not authenticated:
                    excerpt = output.decode("utf-8", errors="replace")[-1200:]
                    raise RuntimeError(
                        f"OcNOS did not accept the console password for {name} after 3 attempts. "
                        f"Console output: {excerpt!r}"
                    )
            if prompt_index == -1:
                excerpt = output.decode("utf-8", errors="replace")[-1200:]
                if not output:
                    raise RuntimeError(
                        f"GNS3 accepted the {name} console connection at {host}:{port}, but sent no data "
                        f"within {self.prompt_timeout:g}s. Wait for the router to finish booting and close "
                        "any already-open console window, then retry."
                    )
                raise RuntimeError(
                    f"Timed out waiting for the OcNOS login/CLI prompt on {name}. "
                    f"Received console output: {excerpt!r}"
                )
            self._check_output(name, output)
            # Confirm the current prompt after authentication. Telnet may deliver
            # boot/login text in the same stream; never send `enable` based on an
            # earlier prompt fragment if the router is currently asking to log in.
            console.write(b"\n")
            current_mode, _, current_output = console.expect(
                [LOGIN_PROMPT, PASSWORD_PROMPT, CLI_PROMPT], timeout=15
            )
            if current_mode != 2:
                excerpt = current_output.decode("utf-8", errors="replace")[-1000:]
                mode = {0: "login", 1: "password", -1: "no prompt"}.get(current_mode, "unknown")
                raise RuntimeError(
                    f"{name} is at the {mode} prompt after authentication; refusing to send `enable` "
                    f"or its config. Console output: {excerpt!r}"
                )
            output = current_output
            output = self._enter_privileged_mode(name, console, output)

            # Wait for each prompt so command responses do not bleed into the next
            # command and a rejected CLI command stops the run immediately.
            for command in commands:
                console.write(command.encode("utf-8") + b"\n")
                delay = self.commit_delay if command.casefold() == "commit" else self.command_delay
                time.sleep(delay)
                _, _, output = console.expect(
                    [CLI_PROMPT], timeout=60 if command.casefold() == "commit" else 15
                )
                self._check_output(name, output)
        print(f"Sent {len(commands)} commands to {name}; no CLI error text was detected.")

    def _enter_privileged_mode(self, name: str, console: telnetlib.Telnet, output: bytes) -> bytes:
        prompt = self._last_prompt(output)
        if prompt.endswith(b"#"):
            return output
        if not prompt.endswith(b">"):
            raise RuntimeError(
                f"Could not determine the OcNOS CLI mode on {name}; last console output was "
                f"{output.decode('utf-8', errors='replace')[-500:]!r}."
            )

        console.write(b"enable\n")
        mode, _, response = console.expect([PASSWORD_PROMPT, CLI_PROMPT], timeout=15)
        if mode == 0:
            for attempt in range(2):
                enable_password = "ocnos"
                console.write(enable_password.encode("utf-8") + b"\n")
                mode, _, more = console.expect([PASSWORD_PROMPT, CLI_PROMPT], timeout=15)
                response += more
                if mode == 1:
                    break
                if mode == -1:
                    excerpt = response.decode("utf-8", errors="replace")[-800:]
                    raise RuntimeError(
                        f"Timed out after the enable password prompt on {name}. "
                        f"Console output: {excerpt!r}"
                    )
            else:
                excerpt = response.decode("utf-8", errors="replace")[-800:]
                raise RuntimeError(
                    f"OcNOS rejected the enable password twice on {name}. Console output: {excerpt!r}"
                )
        elif mode == -1:
            excerpt = response.decode("utf-8", errors="replace")[-800:]
            raise RuntimeError(
                f"Timed out waiting for privileged mode on {name}. Console output: {excerpt!r}"
            )

        self._check_output(name, response)
        prompt = self._last_prompt(response)
        if not prompt.endswith(b"#"):
            raise RuntimeError(
                f"Could not enter privileged OcNOS mode on {name}; last prompt was "
                f"{prompt.decode('utf-8', errors='replace')!r}."
            )
        return response

    @staticmethod
    def _last_prompt(output: bytes) -> bytes:
        prompts = re.findall(
            rb"(?im)^[ \t]*" + ANSI + rb"(OcNOS(?:\([^\r\n)]*\))?[>#])" + ANSI + rb"[ \t\r]*$",
            output,
        )
        return prompts[-1].strip() if prompts else b""

    @staticmethod
    def _check_output(name: str, output: bytes) -> None:
        decoded = output.decode("utf-8", errors="replace")
        lowered = decoded.casefold()
        if any(marker in lowered for marker in ERROR_MARKERS):
            raise RuntimeError(f"OcNOS reported an error while configuring {name}:\n{decoded[-1200:]}")

    def _get_credentials(self) -> tuple[str, str]:
        if self._credentials is None:
            self._credentials = ("ocnos", "ocnos")
        return self._credentials
