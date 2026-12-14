from pathlib import Path
import time

import pytest

from network.addressing import DEFAULTS, LINKS, ROUTER_INTERFACES, validate_interface_addresses
from network.api.client import GNS3Client
from network.config import load_config
from network.verification import PACKET_STATS, RouterConsole


PROJECT_ROOT = Path(__file__).resolve().parents[1]
OSPF_ROOT = PROJECT_ROOT / "configs" / "ospf"
ROUTERS = ("CE1", "PE1", "P1", "P2", "PE2", "CE2")
ROUTER_IDS = {
    "CE1": "1.1.1.1",
    "PE1": "2.2.2.2",
    "P1": "3.3.3.3",
    "P2": "4.4.4.4",
    "PE2": "5.5.5.5",
    "CE2": "6.6.6.6",
}


@pytest.mark.parametrize("router", ROUTERS)
def test_ospf_config_is_not_empty(router: str) -> None:
    assert (OSPF_ROOT / f"{router}.cfg").read_text(encoding="utf-8").strip()


@pytest.mark.parametrize("router", ROUTERS)
def test_ospf_config_starts_configuration_mode(router: str) -> None:
    text = (OSPF_ROOT / f"{router}.cfg").read_text(encoding="utf-8").lower()
    assert "configure terminal" in text


@pytest.mark.parametrize("router", ROUTERS)
def test_ospf_config_commits_changes(router: str) -> None:
    text = (OSPF_ROOT / f"{router}.cfg").read_text(encoding="utf-8").lower()
    assert "commit" in text
    assert "end" in text


@pytest.mark.parametrize("router", ROUTERS)
def test_ospf_config_has_router_process(router: str) -> None:
    text = (OSPF_ROOT / f"{router}.cfg").read_text(encoding="utf-8").lower()
    assert "router ospf 1" in text


@pytest.mark.parametrize("router", ROUTERS)
def test_ospf_router_id_is_correct(router: str) -> None:
    text = (OSPF_ROOT / f"{router}.cfg").read_text(encoding="utf-8").lower()
    assert f"ospf router-id {ROUTER_IDS[router]}" in text


@pytest.mark.parametrize("router", ROUTERS)
def test_ospf_interface_addressing_is_present(router: str) -> None:
    text = (OSPF_ROOT / f"{router}.cfg").read_text(encoding="utf-8").lower()

    for interface in ROUTER_INTERFACES[router]:
        assert f"interface {interface}" in text
        assert f"{{{{{router}_{interface.upper()}_IP}}}}".lower() in text
        assert "no shutdown" in text


def test_ospf_interface_addressing_is_valid() -> None:
    addresses, networks = validate_interface_addresses(DEFAULTS)

    assert len(addresses) == len(ROUTERS)
    assert len(networks) == len(LINKS)


def test_ospf_directory_contains_all_router_configs() -> None:
    assert all((OSPF_ROOT / f"{router}.cfg").is_file() for router in ROUTERS)


def test_ospf_area_is_zero_for_all_links() -> None:
    network_lines = []
    for router in ROUTERS:
        text = (OSPF_ROOT / f"{router}.cfg").read_text(encoding="utf-8").lower()
        network_lines.extend(
            line for line in text.splitlines()
            if line.strip().startswith("network ")
        )

    assert len(network_lines) == len(LINKS) * 2
    assert all(line.strip().endswith("area 0.0.0.0") for line in network_lines)


PING_CASES = (
    ("CE1", "CE2", "10.0.0.18"),
    ("CE2", "CE1", "10.0.0.21"),
    ("PE1", "PE2", "10.0.0.14"),
    ("PE2", "PE1", "10.0.0.22"),
    ("P1", "P2", "10.0.0.10"),
    ("P2", "P1", "10.0.0.6"),
)


@pytest.mark.parametrize("source,destination,target_ip", PING_CASES)
def test_live_ospf_ping(
    source: str,
    destination: str,
    target_ip: str,
    gns3_client: GNS3Client,
) -> None:
    config = load_config()
    project_id = config["project_id"]
    node_id = config["router_node_ids"][source]
    node_path = f"/projects/{project_id}/nodes/{node_id}"
    node = gns3_client.get_json(node_path)

    status = str(node.get("status", "")).casefold()
    if status == "stopped":
        gns3_client.post_json(f"{node_path}/start", json={})

    port = node.get("console") or node.get("console_port")
    host = node.get("console_host") or config.get("console_host", "127.0.0.1")
    assert isinstance(port, int)

    console = RouterConsole(
        source,
        host,
        port,
        {"router_credentials": ("ocnos", "ocnos")},
    )
    try:
        console.login_and_enable()
        output = ""
        stats = None
        for attempt in range(4):
            output = console.ping(target_ip)
            stats = PACKET_STATS.search(output)
            if stats and int(stats.group(2)) == int(stats.group(1)):
                break
            if attempt < 3:
                time.sleep(10)
    finally:
        console.close()

    assert stats, f"{source} ping to {destination} ({target_ip}) produced no packet statistics"
    sent, received, loss = map(int, stats.groups())
    assert sent == 5
    assert received == sent
    assert loss == 0
