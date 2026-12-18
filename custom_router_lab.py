"""Interactive custom router-only topology builder, addressing allocator, and config generator."""

from __future__ import annotations

from collections import deque
from html import escape as xml_escape
import ipaddress
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from .managers.template_manager import find_ocnos_template

CUSTOM_STATE_FILE = Path(__file__).resolve().parent / "custom_lab_state.json"
CUSTOM_PROTOCOLS = ("ospf", "rip", "isis", "bgp", "static")
VALID_INTERFACES = tuple(f"eth{i}" for i in range(8))

NODE_TOKEN = r"(?:R|S|VPC)\d+"
LINK_RE = re.compile(
    rf"^\s*({NODE_TOKEN})\s*[:\s]\s*(eth[0-7])\s*(?:-|-->|<->|--|,|\s)\s*({NODE_TOKEN})\s*[:\s]\s*(eth[0-7])\s*$",
    re.IGNORECASE,
)
SHORT_LINK_RE = re.compile(
    rf"^\s*({NODE_TOKEN})\s*(?:-|-->|<->|--|\s)\s*({NODE_TOKEN})\s*$",
    re.IGNORECASE,
)


def _next_free_interface(router: str, used_ports: set[tuple[str, str]]) -> str:
    """Return the first unused eth0..eth7 interface on a router."""
    for iface in VALID_INTERFACES:
        if (router, iface) not in used_ports:
            return iface
    raise ValueError(f"{router} has no free interfaces left (eth0..eth7 all used).")


def parse_custom_link(
    raw: str,
    router_names: list[str],
    used_ports: set[tuple[str, str]] | None = None,
) -> tuple[str, str, str, str]:
    """Parse 'R1-R2' (auto-picks free ethX) or 'R1 eth0 - R2 eth1' into (r1, if1, r2, if2)."""
    text = raw.strip()
    match = LINK_RE.match(text)
    if match:
        r1, if1, r2, if2 = (
            match.group(1).upper(),
            match.group(2).lower(),
            match.group(3).upper(),
            match.group(4).lower(),
        )
    else:
        short = SHORT_LINK_RE.match(text)
        if not short:
            raise ValueError(
                "Use shorthand like: R1-R2  (or explicit: R1 eth0 - R2 eth1)"
            )
        r1, r2 = short.group(1).upper(), short.group(2).upper()
        if r1 not in router_names or r2 not in router_names:
            raise ValueError(f"Unknown router. Available routers: {', '.join(router_names)}")
        if r1 == r2:
            raise ValueError(f"Cannot connect {r1} to itself.")
        ports = used_ports if used_ports is not None else set()
        if1 = _next_free_interface(r1, ports)
        if2 = _next_free_interface(r2, ports)
        return r1, if1, r2, if2

    if r1 not in router_names or r2 not in router_names:
        raise ValueError(f"Unknown router. Available routers: {', '.join(router_names)}")
    if r1 == r2:
        raise ValueError(f"Cannot connect {r1} to itself.")
    if if1 not in VALID_INTERFACES or if2 not in VALID_INTERFACES:
        raise ValueError("Interfaces must be eth0 through eth7.")
    return r1, if1, r2, if2


def _create_single_link(
    client,
    project_id: str,
    node_map: dict[str, dict],
    link: tuple[str, str, str, str],
) -> str | None:
    """Create one Ethernet link in GNS3 and return its link_id."""
    r1, if1, r2, if2 = link
    a1 = int(if1.replace("eth", ""))
    a2 = int(if2.replace("eth", ""))
    id1 = node_map[r1]["node_id"]
    id2 = node_map[r2]["node_id"]

    existing = client.get_json(f"/projects/{project_id}/links")
    endpoint_pair = frozenset({(id1, a1, 0), (id2, a2, 0)})
    if isinstance(existing, list):
        for item in existing:
            nodes = item.get("nodes") or []
            if len(nodes) == 2:
                pair = frozenset(
                    (
                        str(n.get("node_id")),
                        int(n.get("adapter_number", 0)),
                        int(n.get("port_number", 0)),
                    )
                    for n in nodes
                )
                if pair == endpoint_pair:
                    return item.get("link_id")

    created = client.post_json(
        f"/projects/{project_id}/links",
        json={
            "nodes": [
                {"node_id": id1, "adapter_number": a1, "port_number": 0},
                {"node_id": id2, "adapter_number": a2, "port_number": 0},
            ]
        },
    )
    return created.get("link_id") if isinstance(created, dict) else None


def prompt_custom_links_loop(
    router_names: list[str],
    client=None,
    project_id: str = "",
    node_map: dict[str, dict] | None = None,
) -> list[tuple[str, str, str, str]]:
    """Interactive terminal loop asking the user to define exact ethernet links (drawn live in GNS3)."""
    links: list[tuple[str, str, str, str]] = []
    created_link_ids: list[str | None] = []
    used_ports: set[tuple[str, str]] = set()

    print("\n=== Custom Topology Link Builder ===")
    print(f"Nodes placed in GNS3: {', '.join(router_names)}")
    print("Type node pairs like:  R1-R2, S1-R1, VPC1-S1  (comma-separated or one per line)")
    print("Free eth0..eth7 ports are picked automatically (or specify e.g. S1 eth0 - R1 eth1).")
    print("Each link appears in GNS3 immediately. Commands: 'list', 'undo', 'done'\n")

    while True:
        raw = input(f"Link #{len(links) + 1} (or 'done'): ").strip()
        cmd = raw.casefold()
        if cmd in {"done", "finish", "ok"}:
            if not links:
                print("Add at least 1 link before finishing.")
                continue
            connected = {r for r1, _, r2, _ in links for r in (r1, r2)}
            isolated = [r for r in router_names if r not in connected]
            if isolated:
                confirm = input(
                    f"Warning: {', '.join(isolated)} have no links. Continue anyway? [y/N]: "
                ).strip().casefold()
                if confirm not in {"y", "yes"}:
                    continue
            return links

        if cmd == "list":
            if not links:
                print("  (no links added yet)")
            for idx, (r1, if1, r2, if2) in enumerate(links, start=1):
                print(f"  {idx}. {r1} {if1} <--> {r2} {if2}")
            continue

        if cmd == "undo":
            if not links:
                print("  Nothing to undo.")
                continue
            r1, if1, r2, if2 = links.pop()
            link_id = created_link_ids.pop()
            used_ports.discard((r1, if1))
            used_ports.discard((r2, if2))
            if client and project_id and link_id:
                try:
                    client.request("DELETE", f"/projects/{project_id}/links/{link_id}")
                except Exception:
                    pass
            print(f"  Removed: {r1} {if1} <--> {r2} {if2}")
            continue

        entries = [part.strip() for part in raw.split(",") if part.strip()]
        for entry in entries:
            try:
                r1, if1, r2, if2 = parse_custom_link(entry, router_names, used_ports=used_ports)
            except ValueError as err:
                print(f"  Invalid input ({entry}): {err}")
                continue

            if (r1, if1) in used_ports:
                print(f"  {r1} {if1} is already connected. Pick a free interface.")
                continue
            if (r2, if2) in used_ports:
                print(f"  {r2} {if2} is already connected. Pick a free interface.")
                continue

            link_id = None
            if client and project_id and node_map:
                try:
                    link_id = _create_single_link(client, project_id, node_map, (r1, if1, r2, if2))
                except Exception as err:
                    print(f"  Failed to draw link in GNS3 ({r1}-{r2}): {err}")
                    continue

            links.append((r1, if1, r2, if2))
            created_link_ids.append(link_id)
            used_ports.add((r1, if1))
            used_ports.add((r2, if2))
            print(f"  Connected in GNS3: {r1} {if1} <--> {r2} {if2}")


def launch_custom_links_popup(
    router_names: list[str],
    project_id: str = "",
    node_map: dict[str, dict] | None = None,
) -> list[tuple[str, str, str, str]]:
    """Open a small terminal popup to ask which router ethernets to connect (drawn live in GNS3)."""
    terminal = shutil.which("gnome-terminal") if os.environ.get("DISPLAY") else None
    if not terminal:
        return prompt_custom_links_loop(router_names)

    work_dir = Path(tempfile.mkdtemp(prefix="ocnos_links_"))
    done_file = work_dir / "done"
    out_file = work_dir / "links.json"
    node_map_file = work_dir / "nodes.json"
    if node_map:
        node_map_file.write_text(json.dumps(node_map), encoding="utf-8")

    repo_parent = str(Path(__file__).resolve().parent.parent)
    existing_pp = os.environ.get("PYTHONPATH", "")
    pythonpath = f"{repo_parent}:{existing_pp}" if existing_pp else repo_parent

    live_args = (
        f" --project-id {shlex.quote(project_id)} --node-map {shlex.quote(str(node_map_file))}"
        if project_id and node_map
        else ""
    )
    cmd = (
        f"PYTHONPATH={shlex.quote(pythonpath)} "
        f"{shlex.quote(sys.executable)} -m network.custom_router_lab "
        f"--routers {shlex.quote(','.join(router_names))} "
        f"--out {shlex.quote(str(out_file))}{live_args}; "
        f"touch {shlex.quote(str(done_file))}"
    )
    try:
        subprocess.Popen(
            [
                terminal,
                "--window",
                "--geometry=88x24",
                "--title=Custom Topology - Connect Router Ethernets",
                "--",
                "bash",
                "-c",
                cmd,
            ],
            start_new_session=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except OSError:
        return prompt_custom_links_loop(router_names)

    print("\nOpened Custom Topology Link Builder window. Enter ethernet links there...")
    while not done_file.exists():
        time.sleep(0.25)

    if not out_file.is_file():
        raise RuntimeError("Custom link selection was cancelled.")
    raw_links = json.loads(out_file.read_text(encoding="utf-8"))
    return [tuple(item) for item in raw_links]


def prompt_custom_protocol_loop() -> str:
    """Ask the user which routing protocol to configure on the connected custom routers."""
    while True:
        print("\n=== Select Routing Protocol ===")
        for idx, proto in enumerate(CUSTOM_PROTOCOLS, start=1):
            print(f"  [{idx}] {proto.upper()}")
        choice = input(f"\nChoose protocol 1-{len(CUSTOM_PROTOCOLS)} [1=OSPF]: ").strip() or "1"
        if choice.isdigit() and 1 <= int(choice) <= len(CUSTOM_PROTOCOLS):
            return CUSTOM_PROTOCOLS[int(choice) - 1]
        if choice.casefold() in CUSTOM_PROTOCOLS:
            return choice.casefold()
        print(f"Invalid choice {choice!r}. Enter 1-{len(CUSTOM_PROTOCOLS)} or protocol name.")


def launch_custom_protocol_popup() -> str:
    """Pop open a terminal window after links are added to pick the routing protocol."""
    terminal = shutil.which("gnome-terminal") if os.environ.get("DISPLAY") else None
    if not terminal:
        return prompt_custom_protocol_loop()

    work_dir = Path(tempfile.mkdtemp(prefix="ocnos_proto_"))
    done_file = work_dir / "done"
    out_file = work_dir / "protocol"
    repo_parent = str(Path(__file__).resolve().parent.parent)
    existing_pp = os.environ.get("PYTHONPATH", "")
    pythonpath = f"{repo_parent}:{existing_pp}" if existing_pp else repo_parent

    cmd = (
        f"PYTHONPATH={shlex.quote(pythonpath)} "
        f"{shlex.quote(sys.executable)} -m network.custom_router_lab "
        f"--pick-protocol --out {shlex.quote(str(out_file))}; "
        f"touch {shlex.quote(str(done_file))}"
    )
    try:
        subprocess.Popen(
            [
                terminal,
                "--window",
                "--geometry=65x16",
                "--title=Select Routing Protocol",
                "--",
                "bash",
                "-c",
                cmd,
            ],
            start_new_session=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except OSError:
        return prompt_custom_protocol_loop()

    print("\nOpened Select Routing Protocol window...")
    while not done_file.exists():
        time.sleep(0.25)

    if not out_file.is_file():
        raise RuntimeError("Protocol selection was cancelled.")
    selected = out_file.read_text(encoding="utf-8").strip().casefold()
    return selected if selected in CUSTOM_PROTOCOLS else "ospf"


def build_custom_node_names(
    router_count: int,
    switch_count: int = 0,
    vpc_count: int = 0,
) -> list[str]:
    """Build ordered node names: R1..Rr, S1..Ss, VPC1..VPCp."""
    return (
        [f"R{i}" for i in range(1, router_count + 1)]
        + [f"S{i}" for i in range(1, switch_count + 1)]
        + [f"VPC{i}" for i in range(1, vpc_count + 1)]
    )


def ensure_custom_router_nodes(
    client,
    project_id: str,
    template_name: str,
    template_id: str,
    router_count: int,
    ram_mb: int,
    cpus: int,
    maxcpus: int,
    switch_count: int = 0,
    vpc_count: int = 0,
) -> dict[str, dict]:
    """Create or reuse R1..Rr, S1..Ss, VPC1..VPCp OcNOS nodes cleanly positioned on the GNS3 canvas."""
    node_names = build_custom_node_names(router_count, switch_count, vpc_count)
    total_count = len(node_names)
    if not 2 <= total_count <= 50:
        raise RuntimeError("Total custom nodes (routers + switches + VPCs) must be between 2 and 50.")

    if total_count > 16:
        ram_mb = min(ram_mb, 768)
        cpus = 1
        maxcpus = 1
    elif total_count > 8:
        ram_mb = min(ram_mb, 1024)
        cpus = 1
        maxcpus = 1

    template = find_ocnos_template(client, template_name, template_id)
    resolved_template_id = template["template_id"]
    existing_nodes = client.get_json(f"/projects/{project_id}/nodes")
    if not isinstance(existing_nodes, list):
        raise RuntimeError("GNS3 returned an invalid node list.")

    by_name = {
        str(node.get("name", "")).upper(): node
        for node in existing_nodes
        if node.get("name")
    }

    node_map: dict[str, dict] = {}
    cols = 5 if total_count > 9 else 3
    for idx, name in enumerate(node_names):
        col = idx % cols
        row = idx // cols
        x = -460 + col * 400
        y = -260 + row * 280
        if name in by_name:
            node = by_name[name]
            node_id = node["node_id"]
            detail = client.get_json(f"/projects/{project_id}/nodes/{node_id}")
            node_map[name] = detail if isinstance(detail, dict) else node
            continue

        payload = {
            "name": name,
            "x": x,
            "y": y,
        }
        created = client.post_json(
            f"/projects/{project_id}/templates/{resolved_template_id}",
            json=payload,
        )
        node_id = created["node_id"]
        detail = client.get_json(f"/projects/{project_id}/nodes/{node_id}")
        current_label = (detail.get("label") or {}).get("text") if isinstance(detail, dict) else ""
        if isinstance(detail, dict) and (detail.get("name") != name or current_label != name):
            label_obj = dict(detail.get("label") or {})
            label_obj["text"] = name
            client.put_json(
                f"/projects/{project_id}/nodes/{node_id}",
                json={
                    "name": name,
                    "label": label_obj,
                    "properties": {
                        "ram": ram_mb,
                        "cpus": cpus,
                        "maxcpus": maxcpus,
                    },
                },
            )
            detail = client.get_json(f"/projects/{project_id}/nodes/{node_id}")
        node_map[name] = detail if isinstance(detail, dict) else created

    try:
        client.put_json(
            f"/projects/{project_id}",
            json={"show_interface_labels": True},
        )
    except Exception:
        pass

    return node_map


def create_custom_links(
    client,
    project_id: str,
    node_map: dict[str, dict],
    links: list[tuple[str, str, str, str]],
) -> None:
    """Create Ethernet links in GNS3 for each (r1, if1, r2, if2) tuple."""
    existing = client.get_json(f"/projects/{project_id}/links")
    existing_endpoints: set[frozenset[tuple[str, int, int]]] = set()
    if isinstance(existing, list):
        for link in existing:
            nodes = link.get("nodes") or []
            if len(nodes) == 2:
                pair = frozenset(
                    (
                        str(n.get("node_id")),
                        int(n.get("adapter_number", 0)),
                        int(n.get("port_number", 0)),
                    )
                    for n in nodes
                )
                existing_endpoints.add(pair)

    for r1, if1, r2, if2 in links:
        a1 = int(if1.replace("eth", ""))
        a2 = int(if2.replace("eth", ""))
        id1 = node_map[r1]["node_id"]
        id2 = node_map[r2]["node_id"]
        endpoint_pair = frozenset({(id1, a1, 0), (id2, a2, 0)})
        if endpoint_pair in existing_endpoints:
            continue
        client.post_json(
            f"/projects/{project_id}/links",
            json={
                "nodes": [
                    {"node_id": id1, "adapter_number": a1, "port_number": 0},
                    {"node_id": id2, "adapter_number": a2, "port_number": 0},
                ]
            },
        )


def allocate_custom_addressing(
    router_names: list[str],
    links: list[tuple[str, str, str, str]],
    prefix_len: int = 30,
) -> dict:
    """Allocate non-overlapping IPv4 subnets, router IDs, NETs, and ASNs."""
    if prefix_len not in (30, 29, 24):
        raise ValueError("Supported subnet masks: /30, /29, or /24.")

    base = ipaddress.IPv4Network("10.10.0.0/16")
    subnets = list(base.subnets(new_prefix=prefix_len))
    if len(links) > len(subnets):
        raise RuntimeError("Too many links for 10.10.0.0/16 subnet pool.")

    interfaces: dict[str, dict[str, str]] = {r: {} for r in router_names}
    link_records: list[dict] = []

    for idx, (r1, if1, r2, if2) in enumerate(links):
        net = subnets[idx]
        hosts = list(net.hosts())
        ip1 = f"{hosts[0]}/{prefix_len}"
        ip2 = f"{hosts[1]}/{prefix_len}"
        interfaces[r1][if1] = ip1
        interfaces[r2][if2] = ip2
        link_records.append(
            {
                "r1": r1,
                "if1": if1,
                "ip1": str(hosts[0]),
                "r2": r2,
                "if2": if2,
                "ip2": str(hosts[1]),
                "network": str(net),
            }
        )

    routers_meta: dict[str, dict] = {}
    for idx, r in enumerate(router_names, start=1):
        role = "vpc" if r.startswith("VPC") else ("switch" if r.startswith("S") else "router")
        routers_meta[r] = {
            "role": role,
            "router_id": f"{idx}.{idx}.{idx}.{idx}",
            "loopback": "" if role == "vpc" else f"10.255.0.{idx}/32",
            "isis_net": f"49.0001.0000.0000.{idx:04d}.00",
            "bgp_asn": 65000 + idx,
            "interfaces": interfaces[r],
        }

    return {"prefix_len": prefix_len, "links": link_records, "routers": routers_meta}


def _shortest_path_next_hops(
    router_names: list[str],
    link_records: list[dict],
    routers_meta: dict[str, dict] | None = None,
) -> dict[str, list[tuple[str, str]]]:
    """Compute (destination_network, next_hop_ip) static routes for each router via BFS."""
    adj: dict[str, list[tuple[str, str]]] = {r: [] for r in router_names}
    for link in link_records:
        adj[link["r1"]].append((link["r2"], link["ip2"]))
        adj[link["r2"]].append((link["r1"], link["ip1"]))

    routes_by_router: dict[str, list[tuple[str, str]]] = {r: [] for r in router_names}
    for src in router_names:
        direct_nets = {
            link["network"] for link in link_records if link["r1"] == src or link["r2"] == src
        }
        first_hop: dict[str, str] = {}
        queue: deque[str] = deque()
        for nbr, nbr_ip in adj[src]:
            if nbr not in first_hop:
                first_hop[nbr] = nbr_ip
                queue.append(nbr)
        while queue:
            cur = queue.popleft()
            for nxt, _ in adj[cur]:
                if nxt != src and nxt not in first_hop:
                    first_hop[nxt] = first_hop[cur]
                    queue.append(nxt)

        seen_nets: set[str] = set()
        for link in link_records:
            net = link["network"]
            if net in direct_nets or net in seen_nets:
                continue
            for endpoint in (link["r1"], link["r2"]):
                if endpoint in first_hop:
                    routes_by_router[src].append((net, first_hop[endpoint]))
                    seen_nets.add(net)
                    break

        if routers_meta:
            for dst, dst_meta in routers_meta.items():
                lo_cidr = dst_meta.get("loopback", "")
                if dst != src and lo_cidr and dst in first_hop and lo_cidr not in seen_nets:
                    routes_by_router[src].append((lo_cidr, first_hop[dst]))
                    seen_nets.add(lo_cidr)

    return routes_by_router


def build_custom_router_configs(
    router_names: list[str],
    addressing: dict,
    protocol: str,
) -> dict[str, list[str]]:
    """Generate OcNOS CLI command lists for every custom router."""
    proto = protocol.casefold()
    if proto not in CUSTOM_PROTOCOLS:
        raise ValueError(f"Unsupported custom protocol {protocol!r}.")

    link_records = addressing["links"]
    routers_meta = addressing["routers"]
    static_routes = (
        _shortest_path_next_hops(router_names, link_records, routers_meta) if proto == "static" else {}
    )

    configs: dict[str, list[str]] = {}
    for router in router_names:
        meta = routers_meta[router]
        role = meta.get("role", "vpc" if router.startswith("VPC") else "router")
        loopback_cidr = meta.get("loopback", "")
        if_map: dict[str, str] = meta["interfaces"]
        local_nets = [
            link["network"] for link in link_records if link["r1"] == router or link["r2"] == router
        ]

        cmds: list[str] = [
            "configure terminal",
            "no router ospf 1",
            "no router rip",
            "no router isis LAB",
        ]
        if proto != "bgp" or role == "vpc":
            cmds.append(f"no router bgp {meta['bgp_asn']}")

        for if_name, ip_cidr in sorted(if_map.items()):
            cmds.extend(
                [
                    f"interface {if_name}",
                    f"ip address {ip_cidr}",
                ]
            )
            if proto == "isis" and role != "vpc":
                cmds.append("ip router isis LAB")
            cmds.extend(["no shutdown", "exit"])

        if loopback_cidr and role != "vpc":
            cmds.extend(
                [
                    "interface lo",
                    f"ip address {loopback_cidr} secondary",
                ]
            )
            if proto == "isis":
                cmds.append("ip router isis LAB")
            cmds.append("exit")

        if role == "vpc":
            # VPC host uses a default gateway toward its connected router/switch peer.
            for link in link_records:
                if link["r1"] == router:
                    cmds.append(f"ip route 0.0.0.0/0 {link['ip2']}")
                    break
                if link["r2"] == router:
                    cmds.append(f"ip route 0.0.0.0/0 {link['ip1']}")
                    break
        elif proto == "ospf":
            cmds.extend(
                [
                    "router ospf 1",
                    f"ospf router-id {meta['router_id']}",
                ]
            )
            for net in local_nets:
                cmds.append(f"network {net} area 0.0.0.0")
            if loopback_cidr:
                cmds.append(f"network {loopback_cidr} area 0.0.0.0")
            cmds.append("exit")
        elif proto == "rip":
            cmds.extend(["router rip", "version 2", "redistribute connected"])
            for net in local_nets:
                cmds.append(f"network {net}")
            if loopback_cidr:
                cmds.append(f"network {loopback_cidr}")
            cmds.append("exit")
        elif proto == "isis":
            cmds.extend(
                [
                    "router isis LAB",
                    f"net {meta['isis_net']}",
                    "is-type level-1",
                    "exit",
                ]
            )
        elif proto == "bgp":
            asn = meta["bgp_asn"]
            cmds.extend(
                [
                    f"router bgp {asn}",
                    f"bgp router-id {meta['router_id']}",
                    "redistribute connected",
                ]
            )
            for link in link_records:
                if link["r1"] == router:
                    peer = link["r2"]
                    if not peer.startswith("VPC"):
                        peer_asn = routers_meta[peer]["bgp_asn"]
                        cmds.append(f"neighbor {link['ip2']} remote-as {peer_asn}")
                elif link["r2"] == router:
                    peer = link["r1"]
                    if not peer.startswith("VPC"):
                        peer_asn = routers_meta[peer]["bgp_asn"]
                        cmds.append(f"neighbor {link['ip1']} remote-as {peer_asn}")
            cmds.append("exit")
        elif proto == "static":
            for net, next_hop in static_routes.get(router, []):
                cmds.append(f"ip route {net} {next_hop}")

        cmds.extend(
            [
                "logging logfile ocnoslog 6",
                "logging cli",
                "commit",
                "end",
                "show ip interface brief",
            ]
        )
        configs[router] = cmds

    return configs


def format_custom_summary(project_name: str, protocol: str, addressing: dict) -> str:
    """Format a readable summary of all custom router connections and IP/protocol config."""
    prefix_len = addressing["prefix_len"]
    routers_meta = addressing["routers"]
    lines = [
        f"=== {project_name} - Custom Topology Summary ===",
        f"Protocol: {protocol.upper()}   |   Routers: {len(routers_meta)}   |   Links: {len(addressing['links'])}",
        "",
        "--- Links & IP Addressing ---",
    ]
    for idx, link in enumerate(addressing["links"], start=1):
        lines.append(
            f"  {idx}. {link['r1']} {link['if1']} ({link['ip1']}/{prefix_len}) <--> "
            f"{link['r2']} {link['if2']} ({link['ip2']}/{prefix_len})   [{link['network']}]"
        )
    lines.extend(["", "--- Per-Router Configuration ---"])
    for router, meta in routers_meta.items():
        if_str = ", ".join(f"{ifn}={ip}" for ifn, ip in sorted(meta["interfaces"].items())) or "no links"
        lo_str = f", lo={meta['loopback']}" if meta.get("loopback") else ""
        extra = ""
        if protocol == "ospf":
            extra = f" | router-id={meta['router_id']}"
        elif protocol == "isis":
            extra = f" | net={meta['isis_net']}"
        elif protocol == "bgp":
            extra = f" | ASN={meta['bgp_asn']}, router-id={meta['router_id']}"
        lines.append(f"  {router}: {if_str}{lo_str}{extra}")
    return "\n".join(lines) + "\n"


def launch_custom_summary_popup(project_name: str, protocol: str, addressing: dict) -> None:
    """Pop open a small terminal window showing router connections and config summary."""
    summary = format_custom_summary(project_name, protocol, addressing)
    terminal = shutil.which("gnome-terminal") if os.environ.get("DISPLAY") else None
    if not terminal:
        print("\n" + summary)
        return

    work_dir = Path(tempfile.mkdtemp(prefix="ocnos_summary_"))
    done_file = work_dir / "done"
    summary_file = work_dir / "summary.txt"
    summary_file.write_text(summary, encoding="utf-8")
    cmd = (
        f"cat {shlex.quote(str(summary_file))}; "
        f"echo ''; read -p 'Press Enter to continue to Router Inspector...' _; "
        f"touch {shlex.quote(str(done_file))}"
    )
    try:
        subprocess.Popen(
            [
                terminal,
                "--window",
                "--geometry=95x24",
                "--title=Custom Topology - Connection & Config Summary",
                "--",
                "bash",
                "-c",
                cmd,
            ],
            start_new_session=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except OSError:
        print("\n" + summary)
        return

    print("\nOpened Custom Topology Summary window. Press Enter there to continue...")
    while not done_file.exists():
        time.sleep(0.25)


def _point_to_segment_distance(
    px: float, py: float, x1: float, y1: float, x2: float, y2: float
) -> float:
    """Return shortest distance from point (px, py) to line segment (x1, y1)-(x2, y2)."""
    dx, dy = x2 - x1, y2 - y1
    seg_len_sq = dx * dx + dy * dy
    if seg_len_sq == 0:
        return ((px - x1) ** 2 + (py - y1) ** 2) ** 0.5
    t = max(0.0, min(1.0, ((px - x1) * dx + (py - y1) * dy) / seg_len_sq))
    proj_x = x1 + t * dx
    proj_y = y1 + t * dy
    return ((px - proj_x) ** 2 + (py - proj_y) ** 2) ** 0.5


def _pick_label_position(
    router: str,
    node_x: int,
    node_y: int,
    width: int,
    height: int,
    node_map: dict[str, dict],
    links: list[dict],
) -> tuple[int, int]:
    """Pick the side around a router that is farthest from all connected link lines."""
    segments: list[tuple[float, float, float, float]] = []
    for link in links:
        n1 = node_map.get(link["r1"])
        n2 = node_map.get(link["r2"])
        if n1 and n2:
            segments.append(
                (
                    float(n1.get("x", 0)) + 33,
                    float(n1.get("y", 0)) + 33,
                    float(n2.get("x", 0)) + 33,
                    float(n2.get("y", 0)) + 33,
                )
            )

    candidates = [
        (node_x + 74, node_y + 4),                # Right
        (node_x - width - 16, node_y + 4),        # Left
        (node_x + 74, node_y + 62),               # Bottom-right
        (node_x - width - 16, node_y + 62),       # Bottom-left
        (node_x + 74, node_y - height + 10),      # Top-right
        (node_x - width - 16, node_y - height + 10),  # Top-left
    ]
    if not segments:
        return candidates[0]

    best_pos = candidates[0]
    best_score = -1.0
    for cx, cy in candidates:
        center_x = cx + width / 2.0
        center_y = cy + height / 2.0
        min_dist = min(
            _point_to_segment_distance(center_x, center_y, x1, y1, x2, y2)
            for x1, y1, x2, y2 in segments
        )
        if min_dist > best_score:
            best_score = min_dist
            best_pos = (cx, cy)
    return best_pos


def update_canvas_ip_labels(
    client,
    project_id: str,
    node_map: dict[str, dict],
    addressing: dict,
) -> None:
    """Draw yellow/gold interface IP note cards on the clearest side of each node on the GNS3 canvas."""
    existing: dict[str, dict] = {}
    try:
        drawings = client.get_json(f"/projects/{project_id}/drawings")
        if isinstance(drawings, list):
            for drawing in drawings:
                svg = str(drawing.get("svg", ""))
                match = re.search(r'id="gns3-live-note-((?:R|S|VPC)\d+)"', svg)
                if match:
                    existing[match.group(1)] = drawing
    except Exception:
        pass

    routers_meta = addressing.get("routers", {})
    links = addressing.get("links", [])
    for router, meta in routers_meta.items():
        if_map: dict[str, str] = meta.get("interfaces", {})
        node = node_map.get(router)
        if not if_map or not node:
            continue

        lines = [f"{if_name}: {ip_cidr}" for if_name, ip_cidr in sorted(if_map.items())]
        if meta.get("loopback"):
            lines.append(f"lo: {meta['loopback']}")
        width = max(132, max(len(line) for line in lines) * 6 + 16)
        height = 24 + 15 * len(lines)
        body = "".join(
            f'<text x="7" y="{33 + 15 * idx}" font-family="sans-serif" '
            f'font-size="9.5" fill="#1f2937">{xml_escape(line)}</text>'
            for idx, line in enumerate(lines)
        )
        svg = (
            f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}">'
            f'<g id="gns3-live-note-{router}">'
            f'<rect x="1" y="1" width="{width - 2}" height="{height - 2}" rx="6" '
            f'fill="#fffbea" stroke="#d6a928" stroke-width="2"/>'
            f'<text x="7" y="18" font-family="sans-serif" font-size="10.5" '
            f'font-weight="bold" fill="#7c4a03">{router} IPs</text>'
            f'{body}</g></svg>'
        )
        label_x, label_y = _pick_label_position(
            router,
            int(node.get("x", 0)),
            int(node.get("y", 0)),
            width,
            height,
            node_map,
            links,
        )
        payload = {
            "x": label_x,
            "y": label_y,
            "z": 2,
            "locked": True,
            "rotation": 0,
            "svg": svg,
        }
        try:
            old = existing.get(router)
            if old and old.get("drawing_id"):
                client.put_json(
                    f"/projects/{project_id}/drawings/{old['drawing_id']}",
                    json=payload,
                )
            else:
                client.post_json(f"/projects/{project_id}/drawings", json=payload)
        except Exception as err:
            print(f"Warning: could not draw IP label for {router} in GNS3: {err}")


def save_custom_lab_state(state: dict, path: Path = CUSTOM_STATE_FILE) -> None:
    path.write_text(json.dumps(state, indent=2), encoding="utf-8")


def load_custom_lab_state(path: Path = CUSTOM_STATE_FILE) -> dict:
    if not path.is_file():
        raise RuntimeError(f"Custom lab state file not found: {path}")
    return json.loads(path.read_text(encoding="utf-8"))


def _cli() -> int:
    import argparse
    from .api.client import GNS3Client
    from .config import load_config

    parser = argparse.ArgumentParser(description="Interactive custom topology link & protocol builder.")
    parser.add_argument("--routers", default="", help="Comma-separated router names, e.g. R1,R2,R3")
    parser.add_argument("--out", required=True, help="Output file path")
    parser.add_argument("--project-id", default="", help="Optional GNS3 project ID for live link creation")
    parser.add_argument("--node-map", default="", help="Optional JSON file with router node_map")
    parser.add_argument("--pick-protocol", action="store_true", help="Prompt to select routing protocol")
    args = parser.parse_args()

    if args.pick_protocol:
        proto = prompt_custom_protocol_loop()
        Path(args.out).write_text(proto, encoding="utf-8")
        return 0

    router_names = [item.strip().upper() for item in args.routers.split(",") if item.strip()]
    client = None
    node_map = None
    if args.project_id and args.node_map and Path(args.node_map).is_file():
        config = load_config()
        client = GNS3Client(
            config["controller_url"],
            config.get("api_prefix", "/v3"),
            int(config.get("request_timeout", 20)),
        )
        node_map = json.loads(Path(args.node_map).read_text(encoding="utf-8"))

    links = prompt_custom_links_loop(router_names, client=client, project_id=args.project_id, node_map=node_map)
    Path(args.out).write_text(json.dumps(links), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(_cli())
