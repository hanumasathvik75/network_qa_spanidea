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
def test_ldp_config_structure_and_interfaces(router: str) -> None:
    assert_standard_config_structure("ldp", router, ("mpls ldp", "ldp router-id "))


def test_ldp_config_placeholders_render() -> None:
    assert_all_placeholders_render("ldp")


@pytest.fixture(scope="session")
def ldp_lab():
    return connect_protocol_lab("ldp")


@pytest.mark.parametrize("router", ROUTERS)
def test_ldp_interfaces_and_process_respond(router: str, ldp_lab) -> None:
    with router_console(ldp_lab, router) as console:
        brief = console.command("show ip interface brief")
        ldp_out = console.command("show mpls ldp neighbor")
    for iface in ROUTER_INTERFACES[router]:
        assert iface in brief, f"{router}: {iface} missing from interface brief:\n{brief}"
    lowered = ldp_out.casefold()
    assert not any(m in lowered for m in ("invalid", "unknown command", "% error")), (
        f"{router}: LDP command failed:\n{ldp_out}"
    )


@pytest.mark.parametrize("source,destination,target_interface", PEER_PING_CASES, ids=str)
def test_ldp_direct_peer_reachability(source: str, destination: str, target_interface: str, ldp_lab) -> None:
    run_ping_test(ldp_lab, source, destination, target_interface, retries=2)
