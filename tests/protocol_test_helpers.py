"""Shared helpers for protocol config and live GNS3 pytest suites."""

from __future__ import annotations

from contextlib import contextmanager
import ipaddress
import os
from pathlib import Path
import re
import sys
import time
from typing import Generator

import pytest

from network.addressing import (
    DEFAULTS,
    LINKS,
    ROUTER_INTERFACES,
    config_tokens,
    validate_interface_addresses,
)
from network.api.client import GNS3Client
from network.config import load_config
from network.verification import PACKET_STATS, NetworkVerifier, RouterConsole


PROJECT_ROOT = Path(__file__).resolve().parents[1]
ROUTERS = ("CE1", "PE1", "P1", "P2", "PE2", "CE2")

PEER_PING_CASES = tuple(
    (source, destination, destination_interface)
    for left, left_interface, right, right_interface, _ in LINKS
    for source, destination, destination_interface in (
        (left, right, right_interface),
        (right, left, left_interface),
    )
)

LONG_RANGE_PING_CASES = (
    ("CE1", "CE2", "eth0"),
    ("CE2", "CE1", "eth0"),
    ("PE1", "PE2", "eth0"),
    ("PE2", "PE1", "eth0"),
    ("P1", "PE2", "eth0"),
    ("PE2", "P1", "eth0"),
)


def assert_standard_config_structure(protocol: str, router: str, required_markers: tuple[str, ...]) -> str:
    cfg_path = PROJECT_ROOT / "configs" / protocol / f"{router}.cfg"
    assert cfg_path.is_file(), f"Missing config file: {cfg_path}"
    raw = cfg_path.read_text(encoding="utf-8")
    lowered = raw.lower()

    for marker in ("configure terminal", "commit", "end", *required_markers):
        assert marker in lowered, f"{cfg_path.name} missing {marker!r}"

    configured_interfaces = set(re.findall(r"(?im)^\s*interface\s+(\S+)\s*$", raw))
    expected_interfaces = set(ROUTER_INTERFACES[router])
    assert configured_interfaces == expected_interfaces

    for interface in expected_interfaces:
        assert f"{{{{{router}_{interface.upper()}_IP}}}}" in raw
        block = re.search(
            rf"(?ims)^\s*interface\s+{re.escape(interface)}\s*$(.*?)(?=^\s*exit\s*$)",
            raw,
        )
        assert block, f"{cfg_path.name}: missing exit for {interface}"
        assert "no shutdown" in block.group(1).lower()
    return raw


def assert_all_placeholders_render(protocol: str) -> None:
    config = load_config()
    addresses, networks = validate_interface_addresses(
        config.get("interface_addresses", DEFAULTS)
    )
    tokens = config_tokens(addresses, networks)
    cfg_root = PROJECT_ROOT / "configs" / protocol
    assert {p.name for p in cfg_root.glob("*.cfg")} == {f"{r}.cfg" for r in ROUTERS}
    for router in ROUTERS:
        rendered = (cfg_root / f"{router}.cfg").read_text(encoding="utf-8")
        for token, value in tokens.items():
            rendered = rendered.replace(token, value)
        assert "{{" not in rendered and "}}" not in rendered, f"{protocol}/{router}.cfg has unresolved tokens"


def connect_protocol_lab(expected_protocol: str):
    config = load_config()
    if str(config.get("routing_protocol", "")).casefold() != expected_protocol.casefold():
        pytest.skip(
            f"Live {expected_protocol.upper()} checks require the GNS3 project to be configured with "
            f"{expected_protocol.upper()} first."
        )
    has_token = bool(os.environ.get("GNS3_ACCESS_TOKEN"))
    has_creds = bool(os.environ.get("GNS3_USERNAME") and os.environ.get("GNS3_PASSWORD"))
    if not sys.stdin.isatty() and not (has_token or has_creds):
        pytest.skip(
            f"Live {expected_protocol.upper()} checks require an interactive terminal or GNS3 "
            "authentication environment variables."
        )
    client = GNS3Client(
        config["controller_url"],
        config.get("api_prefix", "/v3"),
        int(config.get("request_timeout", 20)),
    )
    version = client.get_version()
    if not str(version.get("version", "")).startswith("3."):
        pytest.fail(f"Live {expected_protocol.upper()} checks require a GNS3 v3 controller.")
    return config, NetworkVerifier(client, config)


@contextmanager
def router_console(lab, router: str) -> Generator[RouterConsole, None, None]:
    config, verifier = lab
    node = verifier.get_router_node(router)
    port = node.get("console") or node.get("console_port")
    host = node.get("console_host") or config.get("console_host", "127.0.0.1")
    if not isinstance(port, int):
        raise RuntimeError(f"GNS3 returned no console port for {router}.")
    console = RouterConsole(
        router,
        host,
        port,
        {"router_credentials": ("ocnos", "ocnos")},
    )
    try:
        console.login_and_enable()
        yield console
    finally:
        console.close()


def expected_remote_networks(config: dict, router: str) -> set[ipaddress.IPv4Network]:
    addresses, network_values = validate_interface_addresses(
        config.get("interface_addresses", DEFAULTS)
    )
    direct = {
        ipaddress.ip_interface(addr).network
        for addr in addresses[router].values()
    }
    all_nets = {ipaddress.ip_network(val) for val in network_values.values()}
    return all_nets - direct


def run_ping_test(lab, source: str, destination: str, target_interface: str, retries: int = 1) -> None:
    config, _ = lab
    addresses = config.get("interface_addresses", DEFAULTS)
    target_ip = str(ipaddress.ip_interface(addresses[destination][target_interface]).ip)

    output = ""
    stats = None
    with router_console(lab, source) as console:
        for attempt in range(retries):
            output = console.ping(target_ip)
            stats = PACKET_STATS.search(output)
            if stats and int(stats.group(2)) == int(stats.group(1)):
                break
            if attempt + 1 < retries:
                time.sleep(10)

    assert stats, (
        f"{source} ping to {destination} ({target_ip}) returned no packet statistics.\n"
        f"Ping output:\n{output}"
    )
    sent, received, loss = map(int, stats.groups())
    assert sent == 5
    assert received == sent and loss == 0, (
        f"{source} to {destination} ({target_ip}): received {received}/{sent}, {loss}% packet loss.\n"
        f"{output}"
    )
