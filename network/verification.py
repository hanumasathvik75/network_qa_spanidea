from __future__ import annotations

import ipaddress
import re
import sys
import telnetlib
import time
from getpass import getpass

from .api.client import GNS3Client
from .config import load_config


ROLES = ("CE1", "PE1", "P1", "P2", "PE2", "CE2")
ROUTER_IDS = {
    "CE1": "1.1.1.1",
    "PE1": "2.2.2.2",
    "P1": "3.3.3.3",
    "P2": "4.4.4.4",
    "PE2": "5.5.5.5",
    "CE2": "6.6.6.6",
}

# Interface names and addresses must match your current .cfg files.
EXPECTED_IPS = {
    "CE1": {"eth0": "10.0.0.1/30"},
    "PE1": {"eth0": "10.0.0.2/30", "eth1": "10.0.0.5/30"},
    "P1":  {"eth0": "10.0.0.6/30", "eth1": "10.0.0.9/30"},
    "P2":  {"eth0": "10.0.0.10/30", "eth1": "10.0.0.13/30"},
    "PE2": {"eth0": "10.0.0.14/30", "eth1": "10.0.0.17/30"},
    "CE2": {"eth0": "10.0.0.18/30"},
}

EXPECTED_NEIGHBORS = {
    "CE1": {"PE1"},
    "PE1": {"CE1", "P1"},
    "P1": {"PE1", "P2"},
    "P2": {"P1", "PE2"},
    "PE2": {"P2", "CE2"},
    "CE2": {"PE2"},
}

ALL_LINK_NETWORKS = {
    ipaddress.ip_network("10.0.0.0/30"),
    ipaddress.ip_network("10.0.0.4/30"),
    ipaddress.ip_network("10.0.0.8/30"),
    ipaddress.ip_network("10.0.0.12/30"),
    ipaddress.ip_network("10.0.0.16/30"),
}

ANSI = rb"(?:\x1b\[[0-?]*[ -/]*[@-~])*"
LOGIN_PROMPT = re.compile(
    rb"(?im)^[ \t]*" + ANSI + rb"(?:OcNOS\s+)?(?:login|username)\s*:[ \t\r]*" + ANSI + rb"[ \t\r]*$"
)
PASSWORD_PROMPT = re.compile(
    rb"(?im)^[ \t]*" + ANSI + rb"Password\s*:[ \t\r]*" + ANSI + rb"[ \t\r]*$"
)
CLI_PROMPT = re.compile(
    rb"(?im)^[ \t]*" + ANSI + rb"OcNOS(?:\([^\r\n)]*\))?([>#])" + ANSI + rb"[ \t\r]*$"
)

IP_INTERFACE_ROW = re.compile(
    r"^\s*(\S+)\s+(\*?(?:\d{1,3}\.){3}\d{1,3}(?:/\d{1,2})?|unassigned)"
    r"\s+(up|down)\s+(up|down)\s*$",
    re.IGNORECASE,
)
IPV4_PREFIX = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}/\d{1,2}\b")
PACKET_STATS = re.compile(
    r"(\d+)\s+packets transmitted,\s*(\d+)\s+received,\s*(\d+)% packet loss",
    re.IGNORECASE,
)


class RouterConsole:
    """Telnet console session for one GNS3 OcNOS node."""

    def __init__(self, name: str, host: str, port: int, credentials: dict):
        self.name = name
        self.host = host
        self.port = port
        self.credentials = credentials
        self.telnet = telnetlib.Telnet(host, port, timeout=10)

    def close(self):
        self.telnet.close()

    def _expect(self, patterns, timeout=20):
        index, _, output = self.telnet.expect(patterns, timeout=timeout)
        if index < 0:
            excerpt = output.decode("utf-8", errors="replace")[-1000:]
            raise RuntimeError(
                f"{self.name}: timed out waiting for console response. Output: {excerpt!r}"
            )
        return index, output

    def _get_credentials(self, force=False):
        if force or "router_credentials" not in self.credentials:
            username = input(f"{self.name} OcNOS username: ").strip()
            password = getpass(f"{self.name} OcNOS password (input hidden): ")
            if not username:
                raise RuntimeError(f"{self.name}: username cannot be empty.")
            self.credentials["router_credentials"] = (username, password)
        return self.credentials["router_credentials"]

    def login_and_enable(self):
        self.telnet.write(b"\n")
        mode, output = self._expect(
            [LOGIN_PROMPT, PASSWORD_PROMPT, CLI_PROMPT], timeout=120
        )

        if mode == 0:  # login prompt
            authenticated = False
            for attempt in range(3):
                username, password = self._get_credentials(force=attempt > 0)
                self.telnet.write(username.encode() + b"\n")

                step, more = self._expect(
                    [PASSWORD_PROMPT, CLI_PROMPT, LOGIN_PROMPT], timeout=20
                )
                output += more

                if step == 2:  # username rejected; retry
                    continue
                if step == 1:  # already at CLI
                    authenticated = True
                    break

                self.telnet.write(password.encode() + b"\n")
                step, more = self._expect([CLI_PROMPT, LOGIN_PROMPT], timeout=30)
                output += more
                if step == 0:
                    authenticated = True
                    break

            if not authenticated:
                raise RuntimeError(f"{self.name}: console login failed after 3 attempts.")

        elif mode == 1:  # password prompt appeared without a username prompt
            _, password = self._get_credentials()
            self.telnet.write(password.encode() + b"\n")
            mode, output = self._expect([CLI_PROMPT], timeout=30)

        prompt = CLI_PROMPT.search(output)
        if not prompt:
            raise RuntimeError(f"{self.name}: did not reach the OcNOS CLI prompt.")

        # The prompt ends in ">" for regular exec mode and "#" for privileged mode.
        if prompt.group(1) == b">":
            self.telnet.write(b"enable\n")
            mode, output = self._expect([PASSWORD_PROMPT, CLI_PROMPT], timeout=15)
            if mode == 0:
                enable_password = getpass(
                    f"{self.name} OcNOS enable password (input hidden): "
                )
                self.telnet.write(enable_password.encode() + b"\n")
                _, output = self._expect([CLI_PROMPT], timeout=20)

        self.telnet.write(b"terminal length 0\n")
        self._expect([CLI_PROMPT], timeout=10)

    def command(self, command: str, timeout=20) -> str:
        self.telnet.write(command.encode("utf-8") + b"\n")
        _, output = self._expect([CLI_PROMPT], timeout=timeout)
        return output.decode("utf-8", errors="replace")

    def ping(self, destination: str) -> str:
        """Run a bounded ping using OcNOS's non-interactive CLI form."""
        return self.command(f"ping {destination} count 5", timeout=60)


class NetworkVerifier:
    def __init__(self, client, config: dict):
        self.client = client
        self.config = config
        self.project_id = config["project_id"]
        self.credentials = {}
        self.failures = 0

    def check(self, ok: bool, message: str):
        print(f"{'PASS' if ok else 'FAIL'}: {message}")
        if not ok:
            self.failures += 1

    def get_router_node(self, role: str) -> dict:
        node_id = self.config.get("router_node_ids", {}).get(role)
        if not node_id:
            raise RuntimeError(f"No saved GNS3 node ID for {role} in qa_config.json.")

        path = f"/projects/{self.project_id}/nodes/{node_id}"
        node = self.client.get_json(path)
        if not isinstance(node, dict) or node.get("name") != role:
            raise RuntimeError(f"GNS3 node ID {node_id} does not identify {role}.")

        status = str(node.get("status", "")).casefold()
        if status == "stopped":
            print(f"Starting {role} through the GNS3 API.")
            # GNS3 3.x validates a JSON request body on node start.
            self.client.post_json(f"{path}/start", json={})
            deadline = time.monotonic() + 180
            while time.monotonic() < deadline:
                node = self.client.get_json(path)
                if str(node.get("status", "")).casefold() in {"started", "running"}:
                    break
                time.sleep(2)
            else:
                raise RuntimeError(f"Timed out waiting for {role} to start.")

        return node

    def verify_interfaces(self, role: str, output: str):
        rows = {}
        for line in output.splitlines():
            match = IP_INTERFACE_ROW.match(line)
            if match:
                rows[match.group(1)] = {
                    "ip": match.group(2).lstrip("*"),
                    "admin": match.group(3).casefold(),
                    "link": match.group(4).casefold(),
                }

        for interface, expected_ip in EXPECTED_IPS[role].items():
            actual = rows.get(interface)
            if not actual:
                self.check(False, f"{role} {interface} is missing from 'show ip interface brief'.")
                continue

            self.check(
                actual["admin"] == "up" and actual["link"] == "up",
                f"{role} {interface} operational state: admin={actual['admin']}, link={actual['link']}.",
            )

            try:
                actual_ip = ipaddress.ip_interface(actual["ip"]).ip
                expected_address = ipaddress.ip_interface(expected_ip).ip
                address_ok = actual_ip == expected_address
            except ValueError:
                address_ok = False

            self.check(
                address_ok,
                f"{role} {interface} IP: expected {expected_ip}, got {actual['ip']}.",
            )

    def verify_neighbors(self, role: str, output: str):
        expected_ids = {ROUTER_IDS[name] for name in EXPECTED_NEIGHBORS[role]}
        found = {}

        for line in output.splitlines():
            fields = line.split()
            if len(fields) >= 3:
                try:
                    ipaddress.IPv4Address(fields[0])
                except ValueError:
                    continue
                found[fields[0]] = fields[2]

        for neighbor_role in EXPECTED_NEIGHBORS[role]:
            router_id = ROUTER_IDS[neighbor_role]
            state = found.get(router_id)
            self.check(
                state is not None and state.casefold().startswith("full"),
                f"{role} neighbor {neighbor_role} ({router_id}) state={state or 'missing'}.",
            )

        unexpected = set(found) - expected_ids
        for router_id in sorted(unexpected):
            self.check(False, f"{role} has unexpected OSPF neighbor {router_id}.")

    def verify_routes(self, role: str, output: str):
        actual = {
            ipaddress.ip_network(prefix)
            for prefix in IPV4_PREFIX.findall(output)
        }
        direct = {
            ipaddress.ip_interface(address).network
            for address in EXPECTED_IPS[role].values()
        }
        expected_remote = ALL_LINK_NETWORKS - direct
        missing = expected_remote - actual

        for network in sorted(expected_remote, key=lambda n: int(n.network_address)):
            self.check(
                network in actual,
                f"{role} OSPF route to {network}: {'present' if network in actual else 'missing'}.",
            )

    def verify_ping(self, role: str, destination: str, console: RouterConsole):
        output = console.ping(destination)
        stats = PACKET_STATS.search(output)
        if not stats:
            self.check(False, f"{role} ping {destination}: no packet statistics found.")
            print(output[-1000:])
            return

        sent, received, loss = map(int, stats.groups())
        self.check(
            received > 0 and loss == 0,
            f"{role} ping {destination}: {received}/{sent} received, {loss}% loss.",
        )

    def run(self) -> int:
        project = self.client.get_json(f"/projects/{self.project_id}")
        if str(project.get("status", "")).casefold() not in {"open", "opened"}:
            self.client.post(f"/projects/{self.project_id}/open")

        for role in ROLES:
            try:
                node = self.get_router_node(role)
                port = node.get("console") or node.get("console_port")
                host = node.get("console_host") or self.config.get("console_host", "127.0.0.1")
                if not isinstance(port, int):
                    raise RuntimeError(f"GNS3 returned no console port for {role}.")

                with_console = RouterConsole(role, host, port, self.credentials)
                try:
                    with_console.login_and_enable()

                    interfaces = with_console.command("show ip interface brief")
                    self.verify_interfaces(role, interfaces)

                    neighbors = with_console.command("show ip ospf neighbor")
                    self.verify_neighbors(role, neighbors)

                    routes = with_console.command("show ip route ospf")
                    self.verify_routes(role, routes)

                    if role == "CE1":
                        self.verify_ping(role, "10.0.0.18", with_console)
                    elif role == "CE2":
                        self.verify_ping(role, "10.0.0.1", with_console)
                finally:
                    with_console.close()

            except Exception as error:
                self.check(False, f"{role} verification could not complete: {error}")

        print()
        if self.failures:
            print(f"Verification FAILED: {self.failures} check(s) failed.")
            return 1
        print("Verification PASSED: interfaces, IPs, OSPF, routes, and ping checks succeeded.")
        return 0


def main() -> int:
    config = load_config()
    client = GNS3Client(
        config["controller_url"],
        config.get("api_prefix", "/v3"),
        int(config.get("request_timeout", 20)),
    )
    version = client.get_version()
    if not str(version.get("version", "")).startswith("3."):
        raise RuntimeError("This verifier requires a GNS3 v3 controller.")

    return NetworkVerifier(client, config).run()


if __name__ == "__main__":
    sys.exit(main())
