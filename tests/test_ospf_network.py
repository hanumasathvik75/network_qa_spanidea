"""Live pytest checks for the Network_QA OcNOS OSPF lab.

These tests use the project ID and router node IDs saved in network/qa_config.json.
They do not create, rename, or configure routers; they only open the project,
start stopped routers when needed, and issue show/ping commands.
"""

from __future__ import annotations

import ipaddress

import pytest

from network.api.client import GNS3Client
from network.config import load_config
from network.verification import (
    ALL_LINK_NETWORKS,
    EXPECTED_IPS,
    EXPECTED_NEIGHBORS,
    IP_INTERFACE_ROW,
    IPV4_PREFIX,
    PACKET_STATS,
    ROLES,
    ROUTER_IDS,
    NetworkVerifier,
    RouterConsole,
)


@pytest.fixture(scope="session")
def qa_config():
    config = load_config()
    if not config.get("project_id"):
        pytest.fail("qa_config.json has no project_id; run network.main first.")
    if set(config.get("router_node_ids", {})) != set(ROLES):
        pytest.fail("qa_config.json must contain saved node IDs for all six router roles.")
    return config


@pytest.fixture(scope="session")
def gns3_client(qa_config):
    client = GNS3Client(
        qa_config["controller_url"],
        qa_config.get("api_prefix", "/v3"),
        int(qa_config.get("request_timeout", 20)),
    )
    version = client.get_version()
    if not str(version.get("version", "")).startswith("3."):
        pytest.fail("These live tests require a GNS3 v3 controller.")
    return client


@pytest.fixture(scope="session", autouse=True)
def opened_project(gns3_client, qa_config):
    project_path = f"/projects/{qa_config['project_id']}"
    project = gns3_client.get_json(project_path)
    if project.get("name") != qa_config["project_name"]:
        pytest.fail(
            f"Saved project ID refers to {project.get('name')!r}, "
            f"not {qa_config['project_name']!r}."
        )
    if str(project.get("status", "")).casefold() not in {"open", "opened"}:
        gns3_client.post(f"{project_path}/open")


@pytest.fixture(scope="session")
def router_consoles(gns3_client, qa_config, opened_project):
    verifier = NetworkVerifier(gns3_client, qa_config)
    consoles = {}
    try:
        for role in ROLES:
            node = verifier.get_router_node(role)
            port = node.get("console") or node.get("console_port")
            host = node.get("console_host") or qa_config.get("console_host", "127.0.0.1")
            if not isinstance(port, int):
                pytest.fail(f"GNS3 did not provide a console port for {role}.")
            console = RouterConsole(role, host, port, verifier.credentials)
            consoles[role] = console
            console.login_and_enable()
        yield consoles
    finally:
        for console in consoles.values():
            console.close()


def _neighbors(console: RouterConsole) -> dict[str, str]:
    output = console.command("show ip ospf neighbor")
    found = {}
    for line in output.splitlines():
        fields = line.split()
        if len(fields) < 3:
            continue
        try:
            router_id = str(ipaddress.IPv4Address(fields[0]))
        except ipaddress.AddressValueError:
            continue
        found[router_id] = fields[2]
    return found


@pytest.mark.parametrize("role", ROLES)
def test_ospf_expected_neighbors_present(role, router_consoles):
    expected = {ROUTER_IDS[neighbor] for neighbor in EXPECTED_NEIGHBORS[role]}
    actual = set(_neighbors(router_consoles[role]))
    assert actual == expected, (
        f"{role} OSPF neighbors differ: missing={sorted(expected - actual)}, "
        f"unexpected={sorted(actual - expected)}"
    )


@pytest.mark.parametrize("role", ROLES)
def test_ospf_neighbors_reach_full_state(role, router_consoles):
    actual = _neighbors(router_consoles[role])
    for neighbor in EXPECTED_NEIGHBORS[role]:
        router_id = ROUTER_IDS[neighbor]
        state = actual.get(router_id)
        assert state is not None and state.casefold().startswith("full"), (
            f"{role} neighbor {neighbor} ({router_id}) is {state or 'missing'}, expected Full."
        )


@pytest.mark.parametrize("role", ROLES)
def test_ospf_has_no_unexpected_neighbors(role, router_consoles):
    expected = {ROUTER_IDS[neighbor] for neighbor in EXPECTED_NEIGHBORS[role]}
    actual = set(_neighbors(router_consoles[role]))
    assert actual <= expected, f"{role} has unexpected OSPF neighbors: {sorted(actual - expected)}"


@pytest.mark.parametrize("role", ROLES)
def test_ospf_routes_include_all_remote_link_networks(role, router_consoles):
    output = router_consoles[role].command("show ip route ospf")
    actual = {ipaddress.ip_network(prefix) for prefix in IPV4_PREFIX.findall(output)}
    directly_connected = {
        ipaddress.ip_interface(address).network for address in EXPECTED_IPS[role].values()
    }
    expected_remote = ALL_LINK_NETWORKS - directly_connected
    missing = expected_remote - actual
    assert not missing, f"{role} is missing OSPF routes: {sorted(map(str, missing))}"


@pytest.mark.parametrize("role", ROLES)
def test_expected_interfaces_are_up_with_correct_addresses(role, router_consoles):
    output = router_consoles[role].command("show ip interface brief")
    rows = {}
    for line in output.splitlines():
        match = IP_INTERFACE_ROW.match(line)
        if match:
            rows[match.group(1)] = match.groups()[1:]

    for interface, expected in EXPECTED_IPS[role].items():
        assert interface in rows, f"{role} is missing expected interface {interface}."
        raw_ip, admin, link = rows[interface]
        assert (admin.casefold(), link.casefold()) == ("up", "up"), (
            f"{role} {interface} is admin={admin}, link={link}."
        )
        assert ipaddress.ip_address(raw_ip.lstrip("*")) == ipaddress.ip_interface(expected).ip, (
            f"{role} {interface} has {raw_ip}; expected {expected}."
        )


@pytest.mark.parametrize(
    ("role", "destination"),
    (("CE1", "10.0.0.18"), ("CE2", "10.0.0.1")),
    ids=("CE1-to-CE2", "CE2-to-CE1"),
)
def test_end_to_end_ping(role, destination, router_consoles):
    output = router_consoles[role].command(f"ping {destination} count 5", timeout=60)
    match = PACKET_STATS.search(output)
    assert match, f"{role} ping to {destination} returned no packet statistics:\n{output[-1200:]}"
    sent, received, loss = map(int, match.groups())
    assert sent == 5 and received == 5 and loss == 0, (
        f"{role} ping to {destination}: {received}/{sent} received, {loss}% loss."
    )
