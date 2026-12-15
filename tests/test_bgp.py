import pytest

from network.tests.protocol_test_helpers import (
    LONG_RANGE_PING_CASES,
    PEER_PING_CASES,
    ROUTERS,
    assert_all_placeholders_render,
    assert_standard_config_structure,
    connect_protocol_lab,
    router_console,
    run_ping_test,
)


@pytest.mark.parametrize("router", ROUTERS)
def test_bgp_config_structure_and_interfaces(router: str) -> None:
    assert_standard_config_structure(
        "bgp",
        router,
        ("router bgp ", "bgp router-id ", "neighbor ", "remote-as "),
    )


def test_bgp_config_placeholders_render() -> None:
    assert_all_placeholders_render("bgp")


@pytest.fixture(scope="session")
def bgp_lab():
    return connect_protocol_lab("bgp")


@pytest.mark.parametrize("router", ROUTERS)
def test_bgp_process_responds_on_live_router(router: str, bgp_lab) -> None:
    with router_console(bgp_lab, router) as console:
        output = console.command("show ip bgp summary")
    lowered = output.casefold()
    assert not any(m in lowered for m in ("invalid", "unknown command", "% error")), (
        f"{router}: BGP summary command failed:\n{output}"
    )


@pytest.mark.parametrize("source,destination,target_interface", PEER_PING_CASES, ids=str)
def test_bgp_direct_peer_reachability(source: str, destination: str, target_interface: str, bgp_lab) -> None:
    run_ping_test(bgp_lab, source, destination, target_interface, retries=2)


@pytest.mark.parametrize("source,destination,target_interface", LONG_RANGE_PING_CASES, ids=str)
def test_bgp_end_to_end_ping(source: str, destination: str, target_interface: str, bgp_lab) -> None:
    run_ping_test(bgp_lab, source, destination, target_interface, retries=4)
