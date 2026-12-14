from __future__ import annotations

from collections import Counter
from html import escape
import re
from pathlib import Path

from ..config import save_config
from ..models.topology import TopologySummary
from ..utils.validators import EXPECTED_EDGES, ROUTER_NAMES, map_router_nodes, node_pair
from .template_manager import find_ocnos_template, template_property


POSITIONS = {name: (-600 + 200 * index, 0) for index, name in enumerate(ROUTER_NAMES)}


class TopologyManager:
    def __init__(
        self,
        client,
        project_id: str,
        project_name: str,
        template_name: str = "",
        template_id: str = "",
        router_ram_mb: int = 1536,
        router_cpus: int = 2,
        router_maxcpus: int = 2,
        config: dict | None = None,
    ):
        self.client = client
        self.project_id = project_id
        self.project_name = project_name
        self.template_name = template_name
        self.template_id = template_id
        self.router_ram_mb = int(router_ram_mb)
        self.router_cpus = int(router_cpus)
        self.router_maxcpus = int(router_maxcpus)
        self.config = config if config is not None else {}
        self.persist_config = config is not None
        self.config_dir = Path(self.config.get("router_config_dir", "network/configs/ospf"))
        if not self.config_dir.is_absolute():
            self.config_dir = Path(__file__).resolve().parents[2] / self.config_dir
        self.config.setdefault("router_node_ids", {})

    def ensure_standard_topology(self) -> TopologySummary:
        template = find_ocnos_template(self.client, self.template_name, self.template_id)
        node_map, missing = self._map_nodes(self._list_nodes())
        self._validate_existing_nodes(node_map, template)

        # GNS3 v3 currently ignores TemplateUsage.name in create-from-template.
        # Rename tracked nodes by their stable node IDs before creating any links.
        for name, node in node_map.items():
            node_map[name] = self._ensure_node_name(name, node)

        for name in missing:
            x, y = POSITIONS[name]
            before_ids = {node["node_id"] for node in self._list_nodes()}
            created = self.client.post_json(
                f"/projects/{self.project_id}/templates/{template['template_id']}",
                json={"name": name, "x": x, "y": y},
                timeout=60,
            )
            node_id = created.get("node_id") if isinstance(created, dict) else None
            if not node_id:
                after = [node for node in self._list_nodes() if node.get("node_id") not in before_ids]
                if len(after) != 1:
                    raise RuntimeError(
                        f"GNS3 created {len(after)} identifiable nodes for role {name}; "
                        "stopping before another node is created."
                    )
                node_id = after[0]["node_id"]
            self._record_node_id(name, node_id)
            node = self.client.get_json(f"/projects/{self.project_id}/nodes/{node_id}")
            if not isinstance(node, dict):
                raise RuntimeError(f"GNS3 returned no details for newly created node {node_id}.")
            node_map[name] = self._ensure_node_name(name, node)
            print(f"Created router {name} from {template.get('name')} (node ID {node_id}).")

        node_map, missing = self._map_nodes(self._get_node_details())
        if missing:
            raise RuntimeError("GNS3 did not create expected routers: " + ", ".join(missing))
        self._validate_existing_nodes(node_map, template)
        self._ensure_resource_settings(node_map, template)
        node_map, missing = self._map_nodes(self._get_node_details())
        if missing:
            raise RuntimeError("Missing routers after resource configuration: " + ", ".join(missing))
        # Validate all six role names and IDs before touching links.
        self._validate_named_router_map(node_map)
        self._ensure_links(node_map)
        self._ensure_router_notes(node_map)

        # Re-read server state after mutations and validate the final graph.
        final_nodes = self._get_node_details()
        final_map, missing = self._map_nodes(final_nodes)
        links = self.client.get_json(f"/projects/{self.project_id}/links")
        self._validate_existing_nodes(final_map, template)
        self._validate_named_router_map(final_map)
        self._validate_final_graph(final_map, links, missing)
        return TopologySummary(
            project_name=self.project_name,
            project_id=self.project_id,
            router_count=len(final_map),
            link_count=len(links),
            edges=EXPECTED_EDGES,
        )

    def _ensure_router_notes(self, node_map: dict[str, dict]) -> None:
        """Keep a small GNS3 drawing above each router with its configured interfaces."""
        drawings = self.client.get_json(f"/projects/{self.project_id}/drawings")
        if not isinstance(drawings, list):
            raise RuntimeError("GNS3 returned an invalid drawing list.")
        existing = {}
        for drawing in drawings:
            svg = drawing.get("svg", "")
            match = re.search(r'id="gns3-live-note-(CE1|PE1|P1|P2|PE2|CE2)"', svg)
            if match:
                existing[match.group(1)] = drawing

        for name in ROUTER_NAMES:
            node = node_map[name]
            interfaces = self._configured_interfaces(name)
            lines = [f"{interface}: {address}" for interface, address in interfaces]
            if not lines:
                lines = ["No interface IPs found"]
            # Routers are placed 200 scene units apart. Keep notes narrower so
            # neighboring boxes have a visible gap in the GNS3 canvas.
            width = 170
            height = 34 + 20 * len(lines)
            body = "".join(
                f'<text x="9" y="{45 + 20 * index}" font-family="sans-serif" '
                f'font-size="11" fill="#1f2937">{escape(line)}</text>'
                for index, line in enumerate(lines)
            )
            svg = (
                f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}">'
                f'<g id="gns3-live-note-{name}">'
                f'<rect x="1" y="1" width="{width - 2}" height="{height - 2}" rx="7" '
                'fill="#fffbea" stroke="#d6a928" stroke-width="2"/>'
                f'<text x="9" y="24" font-family="sans-serif" font-size="13" '
                f'font-weight="bold" fill="#7c4a03">{name} interface addresses</text>'
                f'{body}</g></svg>'
            )
            payload = {
                "x": int(node.get("x", 0)) - width // 2,
                "y": int(node.get("y", 0)) - height - 48,
                "z": 2,
                "locked": True,
                "rotation": 0,
                "svg": svg,
            }
            old = existing.get(name)
            if old:
                self.client.put_json(
                    f"/projects/{self.project_id}/drawings/{old['drawing_id']}",
                    json=payload,
                )
            else:
                self.client.post_json(f"/projects/{self.project_id}/drawings", json=payload)
            print(f"Updated GNS3 interface note for {name}: {', '.join(lines)}")

    def _configured_interfaces(self, name: str) -> list[tuple[str, str]]:
        addresses = self.config.get("interface_addresses", {}).get(name, {})
        if addresses:
            return list(addresses.items())
        config_file = self.config_dir / f"{name}.cfg"
        if not config_file.is_file():
            return []
        interfaces = []
        current_interface = None
        for line in config_file.read_text(encoding="utf-8").splitlines():
            interface_match = re.match(r"\s*interface\s+(\S+)", line, re.IGNORECASE)
            if interface_match:
                current_interface = interface_match.group(1)
                continue
            address_match = re.match(r"\s*ip\s+address\s+(\S+)", line, re.IGNORECASE)
            if current_interface and address_match:
                interfaces.append((current_interface, address_match.group(1)))
        return interfaces

    def _map_nodes(self, nodes: list[dict]) -> tuple[dict[str, dict], list[str]]:
        return map_router_nodes(nodes, self.config.get("router_node_ids", {}))

    def _record_node_id(self, name: str, node_id: str) -> None:
        node_ids = self.config.setdefault("router_node_ids", {})
        for role, saved_id in node_ids.items():
            if role != name and saved_id == node_id:
                raise RuntimeError(f"GNS3 node ID {node_id} is already assigned to role {role}.")
        if node_ids.get(name) != node_id:
            node_ids[name] = node_id
            if self.persist_config:
                save_config(self.config)

    def _ensure_node_name(self, role: str, node: dict) -> dict:
        node_id = node.get("node_id")
        if not node_id:
            raise RuntimeError(f"Cannot rename router {role}: GNS3 returned no node ID.")
        node = self.client.get_json(f"/projects/{self.project_id}/nodes/{node_id}")
        if not isinstance(node, dict):
            raise RuntimeError(f"GNS3 returned no details for router node {node_id}.")
        if node.get("name") != role:
            status = str(node.get("status", "")).lower()
            if status and status != "stopped":
                raise RuntimeError(
                    f"Router node {node_id} is {status}; refusing to rename it while it is not stopped."
                )
            self.client.put_json(
                f"/projects/{self.project_id}/nodes/{node_id}",
                json={"name": role},
            )
            node = self.client.get_json(f"/projects/{self.project_id}/nodes/{node_id}")
            if not isinstance(node, dict) or node.get("name") != role:
                actual = node.get("name") if isinstance(node, dict) else None
                raise RuntimeError(
                    f"GNS3 did not rename node {node_id} to {role}; it is still named {actual!r}."
                )
            print(f"Renamed existing GNS3 node {node_id} to {role}.")
        self._record_node_id(role, node_id)
        return node

    def _validate_named_router_map(self, node_map: dict[str, dict]) -> None:
        missing = [name for name in ROUTER_NAMES if name not in node_map]
        if missing:
            raise RuntimeError("Missing configured router roles: " + ", ".join(missing))
        if len(node_map) != len(ROUTER_NAMES):
            raise RuntimeError(f"Expected 6 configured routers, found {len(node_map)}.")
        for role, node in node_map.items():
            if node.get("name") != role:
                raise RuntimeError(
                    f"Router ID {node.get('node_id')} mapped to {role} still has API name "
                    f"{node.get('name')!r}. Refusing to create links."
                )
            if self.config.get("router_node_ids", {}).get(role) != node.get("node_id"):
                raise RuntimeError(f"Router role {role} is not saved against its stable GNS3 node ID.")

    def _ensure_resource_settings(self, node_map: dict[str, dict], template: dict) -> None:
        """Match the resource settings already used by the six-router backup project.

        Existing non-default custom settings in Network_QA are preserved. Defaults copied
        from the selected template are adjusted to the known working 1536 MB / 2 vCPU setup.
        """
        template_ram = template_property(template, "ram")
        template_cpus = template_property(template, "cpus")
        template_maxcpus = template_property(template, "maxcpus")
        for name, node in node_map.items():
            props = node.get("properties", {})
            ram = props.get("ram")
            cpus = props.get("cpus")
            maxcpus = props.get("maxcpus")
            target = {
                "ram": self.router_ram_mb,
                "cpus": self.router_cpus,
                "maxcpus": self.router_maxcpus,
            }
            if ram == target["ram"] and cpus == target["cpus"] and maxcpus == target["maxcpus"]:
                continue
            is_template_default = (
                (ram is None or ram == template_ram)
                and (cpus is None or cpus == template_cpus)
                and (maxcpus is None or maxcpus == template_maxcpus)
            )
            if not is_template_default:
                print(
                    f"Keeping {name}'s custom resources (RAM={ram} MB, CPUs={cpus}, "
                    f"max CPUs={maxcpus}); "
                    "they differ from template defaults."
                )
                continue
            self.client.put_json(
                f"/projects/{self.project_id}/nodes/{node['node_id']}",
                json={"properties": target},
            )
            print(
                f"Set {name} resources to RAM={target['ram']} MB, CPUs={target['cpus']}, "
                f"max CPUs={target['maxcpus']}."
            )

    def _list_nodes(self) -> list[dict]:
        nodes = self.client.get_json(f"/projects/{self.project_id}/nodes")
        if not isinstance(nodes, list):
            raise RuntimeError("GNS3 returned an invalid node list.")
        return nodes

    def _get_node_details(self) -> list[dict]:
        details = []
        for node in self._list_nodes():
            node_id = node.get("node_id")
            if not node_id:
                raise RuntimeError(f"GNS3 returned a node without an ID: {node!r}")
            detail = self.client.get_json(f"/projects/{self.project_id}/nodes/{node_id}")
            if not isinstance(detail, dict):
                raise RuntimeError(f"GNS3 returned no details for node {node_id}.")
            details.append(detail)
        return details

    @staticmethod
    def _validate_existing_nodes(node_map: dict[str, dict], template: dict) -> None:
        expected_type = str(template.get("template_type", "qemu")).lower()
        template_id = template.get("template_id")
        for name, node in node_map.items():
            node_type = str(node.get("node_type", "")).lower()
            if node_type and node_type != expected_type:
                raise RuntimeError(
                    f"Node {name} is type {node_type!r}; expected {expected_type!r} "
                    f"from OcNOS template {template.get('name')!r}."
                )
            existing_template_id = node.get("template_id")
            if existing_template_id and existing_template_id != template_id:
                raise RuntimeError(
                    f"Node {name} uses template {existing_template_id}, not the selected "
                    f"OcNOS template {template_id}; leaving it unchanged."
                )

    def _ensure_links(self, node_map: dict[str, dict]) -> None:
        links = self.client.get_json(f"/projects/{self.project_id}/links")
        if not isinstance(links, list):
            raise RuntimeError("GNS3 returned an invalid link list.")
        id_to_name = {node["node_id"]: name for name, node in node_map.items()}
        expected_by_ids = {
            frozenset((node_map[left]["node_id"], node_map[right]["node_id"])): (left, right)
            for left, right in EXPECTED_EDGES
        }
        found: Counter[frozenset[str]] = Counter()
        occupied_ports: set[tuple[str, int, int]] = set()
        for link in links:
            pair = node_pair(link)
            if pair not in expected_by_ids:
                names = [id_to_name.get(node_id, node_id) for node_id in pair]
                raise RuntimeError(
                    "Network_QA has an unexpected existing link "
                    f"({', '.join(names)}); it was left untouched."
                )
            found[pair] += 1
            endpoints = link.get("nodes", [])
            for endpoint in endpoints:
                occupied_ports.add(self._port_key(endpoint))
        duplicates = [pair for pair, count in found.items() if count > 1]
        if duplicates:
            duplicate_names = [" -- ".join(expected_by_ids[pair]) for pair in duplicates]
            raise RuntimeError("Duplicate existing links: " + ", ".join(duplicate_names))

        port_lists = {name: self._ethernet_ports(node) for name, node in node_map.items()}
        for left, right in EXPECTED_EDGES:
            pair = frozenset((node_map[left]["node_id"], node_map[right]["node_id"]))
            if found[pair]:
                continue
            endpoint_a = self._first_free_port(node_map[left], port_lists[left], occupied_ports)
            endpoint_b = self._first_free_port(node_map[right], port_lists[right], occupied_ports)
            payload = {"nodes": [endpoint_a, endpoint_b], "link_type": "ethernet"}
            self.client.post_json(f"/projects/{self.project_id}/links", json=payload)
            occupied_ports.update((self._port_key(endpoint_a), self._port_key(endpoint_b)))
            print(f"Connected {left} -- {right} using GNS3-reported Ethernet interfaces.")

    @staticmethod
    def _ethernet_ports(node: dict) -> list[dict]:
        ports = node.get("ports", [])
        ethernet = [port for port in ports if str(port.get("link_type", "")).lower() == "ethernet"]
        ethernet.sort(key=lambda port: (port.get("adapter_number", 0), port.get("port_number", 0)))
        if len(ethernet) < 2:
            raise RuntimeError(
                f"Node {node.get('name')!r} exposes only {len(ethernet)} Ethernet port(s); "
                "two are required by the topology. No interface names were assumed."
            )
        return ethernet

    @staticmethod
    def _port_key(endpoint: dict) -> tuple[str, int, int]:
        try:
            return (
                endpoint["node_id"],
                int(endpoint["adapter_number"]),
                int(endpoint["port_number"]),
            )
        except (KeyError, TypeError, ValueError) as error:
            raise RuntimeError(f"Invalid GNS3 link endpoint {endpoint!r}.") from error

    def _first_free_port(
        self, node: dict, ports: list[dict], occupied: set[tuple[str, int, int]]
    ) -> dict:
        for port in ports:
            endpoint = {
                "node_id": node["node_id"],
                "adapter_number": port.get("adapter_number"),
                "port_number": port.get("port_number"),
            }
            key = self._port_key(endpoint)
            if key not in occupied:
                return endpoint
        raise RuntimeError(
            f"Node {node.get('name')!r} has no unoccupied Ethernet interface remaining."
        )

    @staticmethod
    def _validate_final_graph(node_map: dict, links: list, missing: list[str]) -> None:
        if missing:
            raise RuntimeError("Missing routers after creation: " + ", ".join(missing))
        if len(node_map) != 6:
            raise RuntimeError(f"Expected exactly 6 routers, found {len(node_map)}.")
        if not isinstance(links, list) or len(links) != 5:
            count = len(links) if isinstance(links, list) else "invalid"
            raise RuntimeError(f"Expected exactly 5 Ethernet links, found {count}.")
        ids_to_names = {node["node_id"]: name for name, node in node_map.items()}
        actual_edges = []
        for link in links:
            if str(link.get("link_type", "ethernet")).lower() != "ethernet":
                raise RuntimeError(f"Link {link.get('link_id')} is not an Ethernet link.")
            pair = node_pair(link)
            names = [ids_to_names.get(node_id) for node_id in pair]
            if len(names) != 2 or any(name is None for name in names):
                raise RuntimeError(f"Link {link.get('link_id')} references a non-topology node.")
            actual_edges.append(frozenset(names))
        expected_edges = [frozenset(edge) for edge in EXPECTED_EDGES]
        if len(set(actual_edges)) != len(actual_edges):
            raise RuntimeError("The topology contains duplicate links.")
        if set(actual_edges) != set(expected_edges):
            raise RuntimeError("The resulting links do not match the required CE1–PE1–P1–P2–PE2–CE2 chain.")
