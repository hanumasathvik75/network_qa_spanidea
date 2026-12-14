from contextlib import contextmanager
import ipaddress
import os
from pathlib import Path
import re
import sys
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
from network.verification import IPV4_PREFIX, PACKET_STATS, NetworkVerifier, RouterConsole


PROJECT_ROOT = Path(__file__).resolve().parents[1]
RIP_ROOT = PROJECT_ROOT / "configs" / "rip"
ROUTERS = ("CE1", "PE1", "P1", "P2", "PE2", "CE2")


@pytest.mark.parametrize("router", ROUTERS)
def test_rip_config_file_exists(router: str) -> None:
    assert (RIP_ROOT / f"{router}.cfg").is_file()


@pytest.mark.parametrize("router", ROUTERS)
def test_rip_config_selects_ripv2_and_clears_ospf(router: str) -> None:
    text = (RIP_ROOT / f"{router}.cfg").read_text(encoding="utf-8").lower()

    assert "configure terminal" in text
    assert "no router ospf 1" in text
    assert "router rip" in text
    assert "version 2" in text
    assert "commit" in text
    assert "end" in text


@pytest.mark.parametrize("router", ROUTERS)
def test_rip_interfaces_have_addresses_and_are_enabled(router: str) -> None:
    text = (RIP_ROOT / f"{router}.cfg").read_text(encoding="utf-8")
    configured_interfaces = set(
        re.findall(r"(?im)^\s*interface\s+(\S+)\s*$", text)
    )
    expected_interfaces = set(ROUTER_INTERFACES[router])

    assert configured_interfaces == expected_interfaces
    for interface in expected_interfaces:
        assert f"{{{{{router}_{interface.upper()}_IP}}}}" in text
        interface_block = re.search(
            rf"(?ims)^\s*interface\s+{re.escape(interface)}\s*$"
            rf"(.*?)(?=^\s*exit\s*$)",
            text,
        )
        assert interface_block
        assert "no shutdown" in interface_block.group(1).lower()


@pytest.mark.parametrize("router", ROUTERS)
def test_rip_networks_match_router_links(router: str) -> None:
    text = (RIP_ROOT / f"{router}.cfg").read_text(encoding="utf-8")
    actual_network_tokens = set(
        re.findall(r"(?im)^\s*network\s+(\{\{[^}]+\}\})\s*$", text)
    )
    expected_network_tokens = {
        f"{{{{{link_name}_NETWORK}}}}"
        for left, _, right, _, link_name in LINKS
        if router in (left, right)
    }

    assert actual_network_tokens == expected_network_tokens


def test_rip_address_plan_has_five_unique_link_subnets() -> None:
    config = load_config()
    addresses, networks = validate_interface_addresses(
        config.get("interface_addresses", DEFAULTS)
    )

    assert set(addresses) == set(ROUTERS)
    assert len(networks) == len(LINKS) == 5
    assert len(set(networks.values())) == 5


def test_rip_config_set_contains_exactly_six_router_files() -> None:
    assert {path.name for path in RIP_ROOT.glob("*.cfg")} == {
        f"{router}.cfg" for router in ROUTERS
    }


def test_rip_config_placeholders_render_from_saved_address_plan() -> None:
    config = load_config()
    addresses, networks = validate_interface_addresses(
        config.get("interface_addresses", DEFAULTS)
    )
    tokens = config_tokens(addresses, networks)

    for router in ROUTERS:
        rendered = (RIP_ROOT / f"{router}.cfg").read_text(encoding="utf-8")
        for token, value in tokens.items():
            rendered = rendered.replace(token, value)
        assert "{{" not in rendered and "}}" not in rendered, router


def test_rip_link_network_is_advertised_by_both_endpoints() -> None:
    for left, _, right, _, link_name in LINKS:
        token = f"{{{{{link_name}_NETWORK}}}}"
        for router in (left, right):
            text = (RIP_ROOT / f"{router}.cfg").read_text(encoding="utf-8")
            assert token in text, f"{router} does not advertise {link_name}"


@pytest.fixture(scope="session")
def rip_lab():
    config = load_config()
    if str(config.get("routing_protocol", "")).casefold() != "rip":
        pytest.skip(
            "Live RIP checks require the GNS3 project to be configured with RIP first."
        )
    has_access_token = bool(os.environ.get("GNS3_ACCESS_TOKEN"))
    has_username_and_password = bool(
        os.environ.get("GNS3_USERNAME") and os.environ.get("GNS3_PASSWORD")
    )
    if not sys.stdin.isatty() and not (has_access_token or has_username_and_password):
        pytest.skip(
            "Live RIP checks require an interactive terminal or GNS3 authentication "
            "environment variables."
        )

    client = GNS3Client(
        config["controller_url"],
        config.get("api_prefix", "/v3"),
        int(config.get("request_timeout", 20)),
    )
    version = client.get_version()
    if not str(version.get("version", "")).startswith("3."):
        pytest.fail("Live RIP checks require a GNS3 v3 controller.")
    return config, NetworkVerifier(client, config)


@contextmanager
def _router_console(rip_lab, router: str) -> Generator[RouterConsole, None, None]:
    config, verifier = rip_lab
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


def _expected_remote_networks(config: dict, router: str) -> set[ipaddress.IPv4Network]:
    addresses, network_values = validate_interface_addresses(
        config.get("interface_addresses", DEFAULTS)
    )
    direct_networks = {
        ipaddress.ip_interface(address).network
        for address in addresses[router].values()
    }
    all_networks = {ipaddress.ip_network(value) for value in network_values.values()}
    return all_networks - direct_networks


@pytest.mark.parametrize("router", ROUTERS)
def test_rip_route_table_contains_all_learned_remote_links(router: str, rip_lab) -> None:
    config, _ = rip_lab
    with _router_console(rip_lab, router) as console:
        output = console.command("show ip route rip")

    lowered = output.casefold()
    assert output.strip(), f"{router}: RIP route table is empty"
    assert not any(
        marker in lowered
        for marker in ("invalid", "unknown command", "% error", "not found")
    ), f"{router}: RIP route command returned an error"
    actual_networks = {
        ipaddress.ip_network(prefix)
        for prefix in IPV4_PREFIX.findall(output)
    }
    missing = _expected_remote_networks(config, router) - actual_networks
    assert not missing, (
        f"{router}: RIP route table is missing {sorted(map(str, missing))}."
        f"\nActual RIP route output:\n{output}"
    )


PEER_PING_CASES = tuple(
    (source, destination, destination_interface)
    for left, left_interface, right, right_interface, _ in LINKS
    for source, destination, destination_interface in (
        (left, right, right_interface),
        (right, left, left_interface),
    )
)


@pytest.mark.parametrize(
    "source,destination,target_interface",
    PEER_PING_CASES,
    ids=lambda value: str(value),
)
def test_rip_direct_peer_reachability(
    source: str,
    destination: str,
    target_interface: str,
    rip_lab,
) -> None:
    config, _ = rip_lab
    addresses = config.get("interface_addresses", DEFAULTS)
    target_ip = str(
        ipaddress.ip_interface(addresses[destination][target_interface]).ip
    )

    with _router_console(rip_lab, source) as console:
        output = console.ping(target_ip)

    stats = PACKET_STATS.search(output)
    assert stats, (
        f"{source} could not read ping statistics for peer {destination} ({target_ip})."
        f"\nPing output:\n{output}"
    )
    sent, received, loss = map(int, stats.groups())
    assert sent == 5
    assert received == sent and loss == 0, (
        f"{source} to {destination} ({target_ip}): "
        f"received {received}/{sent}, {loss}% packet loss.\n{output}"
    )


LONG_RANGE_PING_CASES = (
    ("CE1", "CE2", "eth0"),
    ("CE2", "CE1", "eth0"),
    ("PE1", "PE2", "eth0"),
    ("PE2", "PE1", "eth0"),
    ("P1", "PE2", "eth0"),
    ("PE2", "P1", "eth0"),
)


@pytest.mark.parametrize(
    "source,destination,target_interface",
    LONG_RANGE_PING_CASES,
    ids=lambda value: str(value),
)
def test_rip_end_to_end_ping(
    source: str,
    destination: str,
    target_interface: str,
    rip_lab,
) -> None:
    config, _ = rip_lab
    addresses = config.get("interface_addresses", DEFAULTS)
    target_ip = str(
        ipaddress.ip_interface(addresses[destination][target_interface]).ip
    )

    with _router_console(rip_lab, source) as console:
        output = console.ping(target_ip)

    stats = PACKET_STATS.search(output)
    assert stats, (
        f"{source} ping to {destination} ({target_ip}) returned no packet statistics."
        f"\nPing output:\n{output}"
    )
    sent, received, loss = map(int, stats.groups())
    assert sent == 5
    assert received == sent and loss == 0, (
        f"{source} to {destination} ({target_ip}): "
        f"received {received}/{sent}, {loss}% packet loss.\n{output}"
    )
