"""Dynamic pytest verification suite for Custom Router Lab topologies."""

from __future__ import annotations

import json
import time
import pytest

from network.custom_router_lab import CUSTOM_STATE_FILE
from network.verification import PACKET_STATS, RouterConsole


def _load_state() -> dict:
    if not CUSTOM_STATE_FILE.is_file():
        return {}
    return json.loads(CUSTOM_STATE_FILE.read_text(encoding="utf-8"))


def _open_custom_console(gns3_client, state: dict, router: str) -> RouterConsole:
    project_id = state["project_id"]
    node_id = state["router_node_ids"][router]
    node = gns3_client.get_json(f"/projects/{project_id}/nodes/{node_id}")
    if str(node.get("status", "")).casefold() == "stopped":
        gns3_client.post_json(f"/projects/{project_id}/nodes/{node_id}/start", json={})
        node = gns3_client.get_json(f"/projects/{project_id}/nodes/{node_id}")
    port = node.get("console") or node.get("console_port")
    host = node.get("console_host") or "127.0.0.1"
    assert isinstance(port, int), f"No console port for {router}"
    console = RouterConsole(router, host, port, {"router_credentials": ("ocnos", "ocnos")})
    console.login_and_enable()
    return console


def _custom_routers() -> list[str]:
    state = _load_state()
    return list(state.get("routers", {}).keys())


def _custom_link_pings() -> list[tuple[str, str, str]]:
    state = _load_state()
    cases: list[tuple[str, str, str]] = []
    for link in state.get("links", []):
        cases.append((link["r1"], link["r2"], link["ip2"]))
        cases.append((link["r2"], link["r1"], link["ip1"]))
    return cases


def _custom_e2e_pings() -> list[tuple[str, str, str]]:
    state = _load_state()
    routers = list(state.get("routers", {}).keys())
    if len(routers) < 2:
        return []
    first = routers[0]
    cases: list[tuple[str, str, str]] = []
    for target in routers[1:]:
        ifaces = state["routers"][target].get("interfaces", {})
        if not ifaces:
            continue
        target_ip = next(iter(ifaces.values())).split("/")[0]
        cases.append((first, target, target_ip))
    return cases


def _custom_loopback_pings() -> list[tuple[str, str, str]]:
    state = _load_state()
    routers = list(state.get("routers", {}).keys())
    if len(routers) < 2:
        return []
    first = routers[0]
    cases: list[tuple[str, str, str]] = []
    for target in routers[1:]:
        meta = state["routers"][target]
        lo_cidr = meta.get("loopback", "")
        if lo_cidr and meta.get("interfaces"):
            cases.append((first, target, lo_cidr.split("/")[0]))
    return cases


def test_custom_lab_state_exists() -> None:
    state = _load_state()
    if not state:
        pytest.skip("No custom_lab_state.json present; run Custom Router Lab first.")
    assert len(state.get("routers", {})) >= 2
    assert len(state.get("links", [])) >= 1


@pytest.mark.parametrize("router", _custom_routers())
def test_custom_router_interfaces_up(router: str, gns3_client) -> None:
    state = _load_state()
    expected = state["routers"][router].get("interfaces", {})
    if not expected:
        pytest.skip(f"{router} has no configured interfaces.")
    console = _open_custom_console(gns3_client, state, router)
    try:
        brief = console.command("show ip interface brief")
    finally:
        console.close()

    for if_name, cidr in expected.items():
        ip_only = cidr.split("/")[0]
        assert ip_only in brief, f"{router} {if_name} missing IP {ip_only} in interface brief"
        line = next((ln for ln in brief.splitlines() if ln.strip().startswith(if_name)), "")
        assert "up" in line.casefold(), f"{router} {if_name} is not up: {line}"


@pytest.mark.parametrize("router", _custom_routers())
def test_custom_protocol_state(router: str, gns3_client) -> None:
    state = _load_state()
    protocol = str(state.get("protocol", "ospf")).casefold()
    meta = state["routers"][router]
    if not meta.get("interfaces"):
        pytest.skip(f"{router} has no configured interfaces.")
    if meta.get("role") == "vpc" or router.startswith("VPC"):
        pytest.skip(f"{router} is a VPC host (no routing protocol neighbors).")
    console = _open_custom_console(gns3_client, state, router)
    try:
        if protocol == "ospf":
            out = console.command("show ip ospf neighbor")
            assert "Full" in out, f"{router} has no Full OSPF neighbor:\n{out}"
        elif protocol == "bgp":
            out = console.command("show ip bgp summary")
            assert "Neighbor" in out, f"{router} BGP summary missing:\n{out}"
        elif protocol == "rip":
            out = console.command("show ip rip")
            assert "rip" in out.casefold(), f"{router} RIP not active:\n{out}"
        else:
            out = console.command("show ip route")
            assert "directly connected" in out.casefold(), f"{router} route table missing:\n{out}"
    finally:
        console.close()


def _assert_ping_zero_loss(console: RouterConsole, source: str, destination: str, target_ip: str) -> None:
    stats = None
    output = ""
    for attempt in range(3):
        output = console.ping(target_ip)
        stats = PACKET_STATS.search(output)
        if stats and int(stats.group(2)) == int(stats.group(1)) and int(stats.group(3)) == 0:
            return
        if attempt < 2:
            time.sleep(3)
    assert stats, f"{source} ping to {destination} ({target_ip}) produced no packet statistics:\n{output}"
    assert int(stats.group(3)) == 0, (
        f"{source} -> {destination} ({target_ip}) had {stats.group(3)}% packet loss "
        f"({stats.group(2)}/{stats.group(1)} received)"
    )


@pytest.mark.parametrize("source,destination,target_ip", _custom_link_pings())
def test_custom_direct_link_ping(source: str, destination: str, target_ip: str, gns3_client) -> None:
    state = _load_state()
    console = _open_custom_console(gns3_client, state, source)
    try:
        _assert_ping_zero_loss(console, source, destination, target_ip)
    finally:
        console.close()


@pytest.mark.parametrize("source,destination,target_ip", _custom_e2e_pings())
def test_custom_end_to_end_ping(source: str, destination: str, target_ip: str, gns3_client) -> None:
    state = _load_state()
    console = _open_custom_console(gns3_client, state, source)
    try:
        _assert_ping_zero_loss(console, source, destination, target_ip)
    finally:
        console.close()


@pytest.mark.parametrize("source,destination,target_ip", _custom_loopback_pings())
def test_custom_loopback_ping(source: str, destination: str, target_ip: str, gns3_client) -> None:
    state = _load_state()
    console = _open_custom_console(gns3_client, state, source)
    try:
        _assert_ping_zero_loss(console, source, destination, target_ip)
    finally:
        console.close()
