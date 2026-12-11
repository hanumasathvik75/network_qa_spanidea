
import requests
from config import GNS3_SERVER, API_VERSION

BASE_URL = GNS3_SERVER + API_VERSION

ROUTER_ORDER = ["CE1", "PE1", "P1", "P2", "PE2", "CE2"]


def get_headers(token):
    return {
        "Authorization": f"Bearer {token}"
    }


def get_project_nodes(token, project_id):
    response = requests.get(
        f"{BASE_URL}/projects/{project_id}/nodes",
        headers=get_headers(token),
        timeout=20
    )
    response.raise_for_status()
    return response.json()


def get_project_links(token, project_id):
    response = requests.get(
        f"{BASE_URL}/projects/{project_id}/links",
        headers=get_headers(token),
        timeout=20
    )
    response.raise_for_status()
    return response.json()


def inspect_router_ports(token, project_id):
    print("\nInspecting router interfaces...")

    nodes = get_project_nodes(token, project_id)

    for node in nodes:
        print(f"\nRouter: {node['name']}")
        print("Node ID:", node["node_id"])

        for port in node.get("ports", []):
            print(
                "Adapter:", port.get("adapter_number"),
                "| Port:", port.get("port_number"),
                "| Name:", port.get("name")
            )

    return nodes


def map_routers(nodes):
    # The six nodes were created from left to right.
    # Use their canvas X-coordinate to preserve that order.
    ordered_nodes = sorted(
        nodes,
        key=lambda node: node.get("x", 0)
    )

    if len(ordered_nodes) != 6:
        raise RuntimeError(
            f"Expected 6 routers, found {len(ordered_nodes)}. "
            "Stopping to avoid connecting the wrong nodes."
        )

    routers = dict(zip(ROUTER_ORDER, ordered_nodes))

    print("\nRouter mapping:")
    for label, node in routers.items():
        print(f"{label} -> {node['name']} ({node['node_id']})")

    return routers


def create_link(
    token,
    project_id,
    node_a,
    adapter_a,
    node_b,
    adapter_b
):
    payload = {
        "nodes": [
            {
                "node_id": node_a["node_id"],
                "adapter_number": adapter_a,
                "port_number": 0
            },
            {
                "node_id": node_b["node_id"],
                "adapter_number": adapter_b,
                "port_number": 0
            }
        ],
        "link_type": "ethernet"
    }

    response = requests.post(
        f"{BASE_URL}/projects/{project_id}/links",
        headers=get_headers(token),
        json=payload,
        timeout=30
    )

    response.raise_for_status()
    return response.json()


def endpoint_key(endpoint):
    return (
        endpoint["node_id"],
        endpoint["adapter_number"],
        endpoint["port_number"]
    )


def create_topology_links(token, project_id):
    print("\nCreating standard topology links...")

    nodes = get_project_nodes(token, project_id)
    routers = map_routers(nodes)

    existing_links = get_project_links(token, project_id)

    existing_pairs = set()
    occupied_ports = set()

    for link in existing_links:
        endpoints = link.get("nodes", [])

        if len(endpoints) == 2:
            keys = [endpoint_key(endpoint) for endpoint in endpoints]
            existing_pairs.add(frozenset(keys))
            occupied_ports.update(keys)

    # Each router uses separate interfaces for left and right links.
    topology = [
        ("CE1", 0, "PE1", 0),
        ("PE1", 1, "P1", 0),
        ("P1", 1, "P2", 0),
        ("P2", 1, "PE2", 0),
        ("PE2", 1, "CE2", 0)
    ]

    created_count = 0

    for label_a, adapter_a, label_b, adapter_b in topology:
        node_a = routers[label_a]
        node_b = routers[label_b]

        endpoint_a = {
            "node_id": node_a["node_id"],
            "adapter_number": adapter_a,
            "port_number": 0
        }

        endpoint_b = {
            "node_id": node_b["node_id"],
            "adapter_number": adapter_b,
            "port_number": 0
        }

        pair = frozenset([
            endpoint_key(endpoint_a),
            endpoint_key(endpoint_b)
        ])

        if pair in existing_pairs:
            print(f"Already connected: {label_a} <--> {label_b}")
            continue

        if (
            endpoint_key(endpoint_a) in occupied_ports
            or endpoint_key(endpoint_b) in occupied_ports
        ):
            raise RuntimeError(
                f"One of the interfaces for "
                f"{label_a} <--> {label_b} is already occupied."
            )

        print(f"\nConnecting {label_a} <--> {label_b}")

        link = create_link(
            token,
            project_id,
            node_a,
            adapter_a,
            node_b,
            adapter_b
        )

        created_count += 1

        occupied_ports.add(endpoint_key(endpoint_a))
        occupied_ports.add(endpoint_key(endpoint_b))
        existing_pairs.add(pair)

        print("Created link ID:", link.get("link_id"))

    print(f"\nCreated {created_count} new link(s).")

    final_links = get_project_links(token, project_id)
    print("Total links now in project:", len(final_links))

    return final_links
