import pytest

from network.tests.protocol_test_helpers import (
    PEER_PING_CASES,
    ROUTERS,
    assert_all_placeholders_render,
    assert_standard_config_structure,
    connect_protocol_lab,
    run_ping_test,
)


STATIC_E2E_CASES = (
    ("CE1", "CE2", "eth0"),
    ("CE2", "CE1", "eth0"),
)


@pytest.mark.parametrize("router", ROUTERS)
def test_static_config_structure_and_interfaces(router: str) -> None:
    assert_standard_config_structure("static", router, ("ip route ",))


def test_static_config_placeholders_render() -> None:
    assert_all_placeholders_render("static")


@pytest.fixture(scope="session")
def static_lab():
    return connect_protocol_lab("static")


@pytest.mark.parametrize("source,destination,target_interface", PEER_PING_CASES, ids=str)
def test_static_direct_peer_reachability(source: str, destination: str, target_interface: str, static_lab) -> None:
    run_ping_test(static_lab, source, destination, target_interface, retries=2)


@pytest.mark.parametrize("source,destination,target_interface", STATIC_E2E_CASES, ids=str)
def test_static_end_to_end_ping(source: str, destination: str, target_interface: str, static_lab) -> None:
    run_ping_test(static_lab, source, destination, target_interface, retries=2)
