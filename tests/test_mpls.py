import pytest

from network.addressing import ROUTER_INTERFACES
from network.tests.protocol_test_helpers import (
    PEER_PING_CASES,
    ROUTERS,
    assert_all_placeholders_render,
    assert_standard_config_structure,
    connect_protocol_lab,
    router_console,
    run_ping_test,
)


@pytest.mark.parametrize("router", ROUTERS)
def test_mpls_config_structure_and_interfaces(router: str) -> None:
    assert_standard_config_structure("mpls", router, ("mpls ip",))


def test_mpls_config_placeholders_render() -> None:
    assert_all_placeholders_render("mpls")


@pytest.fixture(scope="session")
def mpls_lab():
    return connect_protocol_lab("mpls")


@pytest.mark.parametrize("router", ROUTERS)
def test_mpls_interfaces_are_up(router: str, mpls_lab) -> None:
    with router_console(mpls_lab, router) as console:
        output = console.command("show ip interface brief")
    for iface in ROUTER_INTERFACES[router]:
        assert iface in output, f"{router}: {iface} missing from interface brief:\n{output}"


@pytest.mark.parametrize("source,destination,target_interface", PEER_PING_CASES, ids=str)
def test_mpls_direct_peer_reachability(source: str, destination: str, target_interface: str, mpls_lab) -> None:
    run_ping_test(mpls_lab, source, destination, target_interface, retries=2)
