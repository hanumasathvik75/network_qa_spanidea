import ipaddress
import pytest

from network.verification import IPV4_PREFIX
from network.tests.protocol_test_helpers import (
    LONG_RANGE_PING_CASES,
    PEER_PING_CASES,
    ROUTERS,
    assert_all_placeholders_render,
    assert_standard_config_structure,
    connect_protocol_lab,
    expected_remote_networks,
    router_console,
    run_ping_test,
)


@pytest.mark.parametrize("router", ROUTERS)
def test_isis_config_structure_and_interfaces(router: str) -> None:
    assert_standard_config_structure(
        "isis",
        router,
        ("router isis lab", "ip router isis lab", "net ", "is-type level-1"),
    )


def test_isis_config_placeholders_render() -> None:
    assert_all_placeholders_render("isis")


@pytest.fixture(scope="session")
def isis_lab():
    return connect_protocol_lab("isis")


@pytest.mark.parametrize("router", ROUTERS)
def test_isis_route_table_contains_all_remote_links(router: str, isis_lab) -> None:
    config, _ = isis_lab
    with router_console(isis_lab, router) as console:
        output = console.command("show ip route")
    actual = {ipaddress.ip_network(prefix) for prefix in IPV4_PREFIX.findall(output)}
    missing = expected_remote_networks(config, router) - actual
    assert not missing, f"{router}: route table missing {sorted(map(str, missing))}\n{output}"


@pytest.mark.parametrize("source,destination,target_interface", PEER_PING_CASES, ids=str)
def test_isis_direct_peer_reachability(source: str, destination: str, target_interface: str, isis_lab) -> None:
    run_ping_test(isis_lab, source, destination, target_interface, retries=2)


@pytest.mark.parametrize("source,destination,target_interface", LONG_RANGE_PING_CASES, ids=str)
def test_isis_end_to_end_ping(source: str, destination: str, target_interface: str, isis_lab) -> None:
    run_ping_test(isis_lab, source, destination, target_interface, retries=4)
