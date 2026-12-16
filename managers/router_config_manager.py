"""Apply per-router CLI files through the GNS3-provided router consoles."""

from __future__ import annotations

import re
import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import ExitStack
import ipaddress
import json
import os
import shlex
import shutil
import signal
import socket
import subprocess
import telnetlib
import tempfile
import threading
import time
from pathlib import Path

from ..addressing import (
    ADDRESS_FILE,
    config_tokens,
    prompt_router_interfaces,
    save_interface_addresses,
    validate_interface_addresses,
)
from ..config import load_config, save_config
from ..utils.validators import ROUTER_NAMES


ERROR_MARKERS = ("% invalid", "% error", "error:", "failed", "unknown command")
_STATUS_LOCK = threading.Lock()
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
        self.config_tokens = config_tokens(
            config.get("interface_addresses", {}), config.get("interface_networks", {})
        )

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
            try:
                self._apply_one(name, host, port, configs[name])
            except EOFError as error:
                raise RuntimeError(
                    f"GNS3 closed the {name} Telnet console at {host}:{port} during configuration. "
                    "The controller may have restarted; rerun setup after the GNS3 controller is stable."
                ) from error
            self._mark_configured(name)

    def apply_parallel(self, node_map: dict[str, dict]) -> None:
        """Open 6 small router terminals (3 top, 3 bottom) and configure all routers in parallel."""
        if set(node_map) != set(ROUTER_NAMES):
            raise RuntimeError("Refusing to configure routers: node map does not contain all six expected roles.")

        geometries = {
            "CE1": "62x13+20+20",
            "PE1": "62x13+690+20",
            "P1": "62x13+1360+20",
            "P2": "62x13+20+760",
            "PE2": "62x13+690+760",
            "CE2": "62x13+1360+760",
        }
        configs = {name: self._read_config(name) for name in ROUTER_NAMES}
        targets = self._prepare_parallel_targets(ROUTER_NAMES, node_map, configs, validate_ifaces=True)
        self._run_parallel_targets(targets, geometries)

    def apply_parallel_custom(
        self,
        node_map: dict[str, dict],
        custom_configs: dict[str, list[str]],
    ) -> None:
        """Open small router terminals in a grid (batched by 6 above 9 routers) and configure in parallel."""
        router_names = list(custom_configs.keys())
        batch_size = len(router_names) if len(router_names) <= 9 else 6
        for start in range(0, len(router_names), batch_size):
            batch_names = router_names[start:start + batch_size]
            geometries: dict[str, str] = {}
            row_step = 740 if len(batch_names) <= 6 else 360
            for idx, name in enumerate(batch_names):
                col = idx % 3
                row = idx // 3
                x = 20 + col * 670
                y = 20 + row * row_step
                geometries[name] = f"62x13+{x}+{y}"

            targets = self._prepare_parallel_targets(batch_names, node_map, custom_configs, validate_ifaces=False)
            self._run_parallel_targets(targets, geometries)

    def _prepare_parallel_targets(
        self,
        router_names,
        node_map: dict[str, dict],
        configs: dict[str, list[str]],
        validate_ifaces: bool,
    ) -> list[tuple[str, str, int, list[str]]]:
        targets: list[tuple[str, str, int, list[str]]] = []
        for name in router_names:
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
            if validate_ifaces:
                self._validate_interfaces(name, detail, configs[name])
            cmds = list(configs[name])
            if not any(c.casefold().startswith("logging logfile") for c in cmds):
                commit_idx = next((i for i, c in enumerate(cmds) if c.casefold() == "commit"), len(cmds))
                cmds[commit_idx:commit_idx] = ["logging logfile ocnoslog 6", "logging cli"]
            targets.append((name, host, port, cmds))
        return targets

    def _run_parallel_targets(
        self,
        targets: list[tuple[str, str, int, list[str]]],
        geometries: dict[str, str],
    ) -> None:

        log_dir = Path(tempfile.mkdtemp(prefix="ocnos_parallel_"))
        xterm = shutil.which("xterm") if os.environ.get("DISPLAY") else None
        gnome_term = shutil.which("gnome-terminal") if os.environ.get("DISPLAY") else None
        pid_paths: dict[str, Path] = {}
        procs: dict[str, subprocess.Popen] = {}
        log_paths: dict[str, Path] = {}
        close_lock = threading.Lock()

        for name, host, port, _ in targets:
            log_path = log_dir / f"{name}.log"
            pid_path = log_dir / f"{name}.pid"
            log_path.write_text(
                f"=== {name} ({host}:{port}) ===\n"
                f"[{name}] Starting configuration...\n",
                encoding="utf-8",
            )
            log_paths[name] = log_path
            if xterm:
                cmd = f"exec tail -n +1 -f {shlex.quote(str(log_path))}"
                try:
                    proc = subprocess.Popen(
                        [
                            xterm,
                            "-bg", "#101820",
                            "-fg", "#e6edf3",
                            "-fa", "Monospace",
                            "-fs", "10",
                            "-T", f"OcNOS - {name}",
                            "-geometry", geometries[name],
                            "-e", "bash", "-c", cmd,
                        ],
                        start_new_session=True,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                    )
                    procs[name] = proc
                    continue
                except OSError:
                    pass
            if gnome_term:
                pid_paths[name] = pid_path
                cmd = (
                    f"echo $$ > {shlex.quote(str(pid_path))}; "
                    f"exec tail -n +1 -f {shlex.quote(str(log_path))}"
                )
                try:
                    subprocess.Popen(
                        [
                            gnome_term,
                            "--window",
                            f"--geometry={geometries[name]}",
                            f"--title=OcNOS - {name}",
                            "--",
                            "bash",
                            "-c",
                            cmd,
                        ],
                        start_new_session=True,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                    )
                except OSError:
                    pid_paths.pop(name, None)

        def _close_one(router_name: str) -> None:
            with close_lock:
                proc = procs.pop(router_name, None)
                pid_path = pid_paths.pop(router_name, None)
            if proc is not None:
                try:
                    proc.terminate()
                except OSError:
                    pass
            if pid_path is not None:
                self._close_pid_window(pid_path)

        def _worker(item: tuple[str, str, int, list[str]]) -> str:
            name, host, port, commands = item
            try:
                self._apply_one(
                    name,
                    host,
                    port,
                    commands,
                    log_path=log_paths[name],
                    show_verify=True,
                )
                self._mark_configured(name)
                time.sleep(1.0)
            except EOFError as error:
                raise RuntimeError(
                    f"GNS3 closed the {name} Telnet console at {host}:{port} during configuration."
                ) from error
            finally:
                _close_one(name)
            return name

        try:
            with ThreadPoolExecutor(max_workers=len(targets)) as pool:
                futures = [pool.submit(_worker, item) for item in targets]
                for future in as_completed(futures):
                    future.result()
        finally:
            for remaining in list(procs) + list(pid_paths):
                _close_one(remaining)

    @staticmethod
    def _close_pid_window(pid_path: Path) -> None:
        deadline = time.monotonic() + 1.0
        while not pid_path.is_file() and time.monotonic() < deadline:
            time.sleep(0.05)
        try:
            pid = int(pid_path.read_text(encoding="utf-8").strip())
        except (OSError, ValueError):
            return
        for sig in (signal.SIGTERM, signal.SIGKILL):
            try:
                os.kill(pid, sig)
            except OSError:
                return
            time.sleep(0.1)

    def apply_interactive(
        self,
        node_map: dict[str, dict],
        saved_addresses: dict | None = None,
        on_router_configured=None,
    ) -> tuple[dict, dict[str, str]]:
        """Open each router's own terminal window to prompt IPs, configure it, and close."""
        if set(node_map) != set(ROUTER_NAMES):
            raise RuntimeError("Refusing to configure routers: node map does not contain all six expected roles.")

        values: dict[str, dict[str, str]] = {}
        used_networks: dict = {}
        networks: dict[str, str] = {}
        job_dir = Path(tempfile.mkdtemp(prefix="ocnos_live_"))
        terminal = shutil.which("gnome-terminal") if os.environ.get("DISPLAY") else None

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

            if not terminal:
                prompt_router_interfaces(name, values, used_networks, networks, saved=saved_addresses)
                self.config_tokens = config_tokens(values, networks)
                commands = self._read_config(name)
                self._validate_interfaces(name, detail, commands)
                self._apply_one(name, host, port, commands, stream_stdout=True, show_verify=True)
            else:
                job_path = job_dir / f"{name}.json"
                done_path = job_dir / f"{name}.done"
                err_path = job_dir / f"{name}.err"
                job_data = {
                    "router": name,
                    "host": host,
                    "port": port,
                    "detail": detail,
                    "values": values,
                    "networks": networks,
                    "saved_addresses": saved_addresses,
                    "config": self.config,
                }
                job_path.write_text(json.dumps(job_data), encoding="utf-8")
                repo_parent = str(Path(__file__).resolve().parents[2])
                existing_pp = os.environ.get("PYTHONPATH", "")
                pythonpath = f"{repo_parent}:{existing_pp}" if existing_pp else repo_parent
                import sys as _sys
                cmd = (
                    f"PYTHONPATH={shlex.quote(pythonpath)} "
                    f"{shlex.quote(_sys.executable)} -m network.managers.router_config_manager "
                    f"--interactive-one {shlex.quote(str(job_path))} "
                    f"--err-file {shlex.quote(str(err_path))}; "
                    f"touch {shlex.quote(str(done_path))}"
                )
                print(f"Opened {name} window ({host}:{port}) — enter {name} IP there...")
                subprocess.Popen(
                    [
                        terminal,
                        "--window",
                        "--geometry=95x26",
                        f"--title=OcNOS - {name} ({host}:{port})",
                        "--",
                        "bash",
                        "-c",
                        cmd,
                    ],
                    start_new_session=True,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                while not done_path.exists():
                    time.sleep(0.2)
                if err_path.is_file():
                    err_text = err_path.read_text(encoding="utf-8").strip()
                    if err_text:
                        raise RuntimeError(err_text)
                updated = json.loads(job_path.read_text(encoding="utf-8"))
                values = updated["values"]
                networks = updated["networks"]
                used_networks = {
                    ipaddress.ip_network(net): link_name.replace("_", " -- ")
                    for link_name, net in networks.items()
                }

            self._mark_configured(name)

    def apply_parallel(self, node_map: dict[str, dict]) -> None:
        """Open 6 small router terminals (3 top, 3 bottom) and configure all routers in parallel."""
        if set(node_map) != set(ROUTER_NAMES):
            raise RuntimeError("Refusing to configure routers: node map does not contain all six expected roles.")

        geometries = {
            "CE1": "62x13+20+20",
            "PE1": "62x13+690+20",
            "P1": "62x13+1360+20",
            "P2": "62x13+20+760",
            "PE2": "62x13+690+760",
            "CE2": "62x13+1360+760",
        }
        configs = {name: self._read_config(name) for name in ROUTER_NAMES}
        targets = self._prepare_parallel_targets(ROUTER_NAMES, node_map, configs, validate_ifaces=True)
        self._run_parallel_targets(targets, geometries)

    def apply_parallel_custom(
        self,
        node_map: dict[str, dict],
        custom_configs: dict[str, list[str]],
    ) -> None:
        """Open small router terminals in a grid (batched by 6 above 9 routers) and configure in parallel."""
        router_names = list(custom_configs.keys())
        batch_size = len(router_names) if len(router_names) <= 9 else 6
        for start in range(0, len(router_names), batch_size):
            batch_names = router_names[start:start + batch_size]
            geometries: dict[str, str] = {}
            row_step = 740 if len(batch_names) <= 6 else 360
            for idx, name in enumerate(batch_names):
                col = idx % 3
                row = idx // 3
                x = 20 + col * 670
                y = 20 + row * row_step
                geometries[name] = f"62x13+{x}+{y}"

            targets = self._prepare_parallel_targets(batch_names, node_map, custom_configs, validate_ifaces=False)
            self._run_parallel_targets(targets, geometries)

    def _prepare_parallel_targets(
        self,
        router_names,
        node_map: dict[str, dict],
        configs: dict[str, list[str]],
        validate_ifaces: bool,
    ) -> list[tuple[str, str, int, list[str]]]:
        targets: list[tuple[str, str, int, list[str]]] = []
        for name in router_names:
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
            if validate_ifaces:
                self._validate_interfaces(name, detail, configs[name])
            cmds = list(configs[name])
            if not any(c.casefold().startswith("logging logfile") for c in cmds):
                commit_idx = next((i for i, c in enumerate(cmds) if c.casefold() == "commit"), len(cmds))
                cmds[commit_idx:commit_idx] = ["logging logfile ocnoslog 6", "logging cli"]
            targets.append((name, host, port, cmds))
        return targets

    def _run_parallel_targets(
        self,
        targets: list[tuple[str, str, int, list[str]]],
        geometries: dict[str, str],
    ) -> None:

        log_dir = Path(tempfile.mkdtemp(prefix="ocnos_parallel_"))
        xterm = shutil.which("xterm") if os.environ.get("DISPLAY") else None
        gnome_term = shutil.which("gnome-terminal") if os.environ.get("DISPLAY") else None
        pid_paths: dict[str, Path] = {}
        procs: dict[str, subprocess.Popen] = {}
        log_paths: dict[str, Path] = {}
        close_lock = threading.Lock()

        for name, host, port, _ in targets:
            log_path = log_dir / f"{name}.log"
            pid_path = log_dir / f"{name}.pid"
            log_path.write_text(
                f"=== {name} ({host}:{port}) ===\n"
                f"[{name}] Starting configuration...\n",
                encoding="utf-8",
            )
            log_paths[name] = log_path
            if xterm:
                cmd = f"exec tail -n +1 -f {shlex.quote(str(log_path))}"
                try:
                    proc = subprocess.Popen(
                        [
                            xterm,
                            "-bg", "#101820",
                            "-fg", "#e6edf3",
                            "-fa", "Monospace",
                            "-fs", "10",
                            "-T", f"OcNOS - {name}",
                            "-geometry", geometries[name],
                            "-e", "bash", "-c", cmd,
                        ],
                        start_new_session=True,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                    )
                    procs[name] = proc
                    continue
                except OSError:
                    pass
            if gnome_term:
                pid_paths[name] = pid_path
                cmd = (
                    f"echo $$ > {shlex.quote(str(pid_path))}; "
                    f"exec tail -n +1 -f {shlex.quote(str(log_path))}"
                )
                try:
                    subprocess.Popen(
                        [
                            gnome_term,
                            "--window",
                            f"--geometry={geometries[name]}",
                            f"--title=OcNOS - {name}",
                            "--",
                            "bash",
                            "-c",
                            cmd,
                        ],
                        start_new_session=True,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                    )
                except OSError:
                    pid_paths.pop(name, None)

        def _close_one(router_name: str) -> None:
            with close_lock:
                proc = procs.pop(router_name, None)
                pid_path = pid_paths.pop(router_name, None)
            if proc is not None:
                try:
                    proc.terminate()
                except OSError:
                    pass
            if pid_path is not None:
                self._close_pid_window(pid_path)

        def _worker(item: tuple[str, str, int, list[str]]) -> str:
            name, host, port, commands = item
            try:
                self._apply_one(
                    name,
                    host,
                    port,
                    commands,
                    log_path=log_paths[name],
                    show_verify=True,
                )
                self._mark_configured(name)
                time.sleep(1.0)
            except EOFError as error:
                raise RuntimeError(
                    f"GNS3 closed the {name} Telnet console at {host}:{port} during configuration."
                ) from error
            finally:
                _close_one(name)
            return name

        try:
            with ThreadPoolExecutor(max_workers=len(targets)) as pool:
                futures = [pool.submit(_worker, item) for item in targets]
                for future in as_completed(futures):
                    future.result()
        finally:
            for remaining in list(procs) + list(pid_paths):
                _close_one(remaining)

    @staticmethod
    def _close_pid_window(pid_path: Path) -> None:
        deadline = time.monotonic() + 1.0
        while not pid_path.is_file() and time.monotonic() < deadline:
            time.sleep(0.05)
        try:
            pid = int(pid_path.read_text(encoding="utf-8").strip())
        except (OSError, ValueError):
            return
        for sig in (signal.SIGTERM, signal.SIGKILL):
            try:
                os.kill(pid, sig)
            except OSError:
                return
            time.sleep(0.1)
            if on_router_configured is not None:
                on_router_configured(name, values, networks)

        return validate_interface_addresses(values)

    @staticmethod
    def _mark_configured(name: str) -> None:
        with _STATUS_LOCK:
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
            for token, value in self.config_tokens.items():
                command = command.replace(token, value)
            if "{{" in command or "}}" in command:
                raise RuntimeError(f"Unresolved address placeholder in router config {path}: {command}")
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

    def _apply_one(
        self,
        name: str,
        host: str,
        port: int,
        commands: list[str],
        log_path: Path | None = None,
        show_verify: bool = False,
        stream_stdout: bool = False,
    ) -> None:
        print(f"Applying {self.config_dir / (name + '.cfg')} to {name} at {host}:{port}.")
        try:
            console = telnetlib.Telnet(host, port, timeout=self.connect_timeout)
        except (OSError, socket.error) as error:
            raise RuntimeError(f"Could not connect to {name} console {host}:{port}: {error}") from error
        with ExitStack() as stack:
            stack.enter_context(console)
            log_fp = stack.enter_context(log_path.open("a", encoding="utf-8")) if log_path else None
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
            if log_fp:
                log_fp.write(f"[{name}] Connected & privileged mode ready.\n")
                log_fp.flush()

            # Wait for each prompt so command responses do not bleed into the next
            # command and a rejected CLI command stops the run immediately.
            for command in commands:
                if log_fp:
                    log_fp.write(f"\n[{name}] >>> {command}\n")
                    log_fp.flush()
                console.write(command.encode("utf-8") + b"\n")
                delay = self.commit_delay if command.casefold() == "commit" else self.command_delay
                time.sleep(delay)
                _, _, output = console.expect(
                    [CLI_PROMPT], timeout=60 if command.casefold() == "commit" else 15
                )
                text = output.decode("utf-8", errors="replace")
                if log_fp:
                    log_fp.write(text)
                    log_fp.flush()
                if stream_stdout:
                    print(text, end="", flush=True)
                self._check_output(name, output)
            if show_verify:
                if log_fp:
                    log_fp.write(f"\n[{name}] >>> show ip interface brief\n")
                    log_fp.flush()
                console.write(b"show ip interface brief\n")
                time.sleep(self.command_delay)
                _, _, verify_out = console.expect([CLI_PROMPT], timeout=15)
                vtext = "\n" + verify_out.decode("utf-8", errors="replace") + f"\n=== {name} configured ===\n"
                if log_fp:
                    log_fp.write(vtext)
                    log_fp.flush()
                if stream_stdout:
                    print(vtext, flush=True)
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


def _run_interactive_one(job_path: Path, err_path: Path | None) -> int:
    try:
        job = json.loads(job_path.read_text(encoding="utf-8"))
        name = job["router"]
        host = job["host"]
        port = job["port"]
        detail = job["detail"]
        values = job["values"]
        networks = job["networks"]
        saved_addresses = job.get("saved_addresses")
        config = job["config"]
        used_networks = {
            ipaddress.ip_network(net): link_name.replace("_", " -- ")
            for link_name, net in networks.items()
        }

        print(f"=== {name} Live Console ({host}:{port}) ===")
        prompt_router_interfaces(name, values, used_networks, networks, saved=saved_addresses)

        merged = dict(saved_addresses) if isinstance(saved_addresses, dict) else {}
        merged.update(values)
        save_interface_addresses(merged)
        config["interface_addresses"] = merged
        config["interface_networks"] = {
            **config.get("interface_networks", {}),
            **networks,
        }
        save_config(config)

        manager = RouterConfigManager(None, config.get("project_id", ""), config)
        manager.config_tokens = config_tokens(values, networks)
        commands = manager._read_config(name)
        manager._validate_interfaces(name, detail, commands)
        manager._apply_one(name, host, port, commands, stream_stdout=True, show_verify=True)

        job["values"] = values
        job["networks"] = networks
        job_path.write_text(json.dumps(job), encoding="utf-8")
        return 0
    except Exception as error:
        if err_path:
            err_path.write_text(str(error), encoding="utf-8")
        print(f"\nERROR: {error}", flush=True)
        time.sleep(3)
        return 1


if __name__ == "__main__":
    import sys as _sys

    parser = argparse.ArgumentParser()
    parser.add_argument("--interactive-one", required=True)
    parser.add_argument("--err-file", default="")
    parsed = parser.parse_args()
    _sys.exit(
        _run_interactive_one(
            Path(parsed.interactive_one),
            Path(parsed.err_file) if parsed.err_file else None,
        )
    )
