"""Create basic custom topologies containing OcNOS switch nodes and VPCS PCs."""

from __future__ import annotations

from collections import Counter
import ipaddress
import re
import telnetlib
import time

from ..config import save_config
from ..models.topology import TopologySummary
from .template_manager import find_ocnos_template


class CustomTopologyManager:
    def __init__(
        self,
        client,
        project_id: str,
        project_name: str,
        template_name: str,
        template_id: str,
        switch_count: int,
        pc_count: int,
        pattern: str,
        router_ram_mb: int,
        router_cpus: int,
        router_maxcpus: int,
        config: dict,
    ):
        self.client = client
        self.project_id = project_id
        self.project_name = project_name
        self.template_name = template_name
        self.template_id = template_id
        self.switch_count = switch_count
        self.pc_count = pc_count
        if pattern not in {"bus", "star", "mesh"}:
            raise RuntimeError("Unsupported custom pattern. Use bus, star, or mesh.")
        self.pattern = pattern
        self.router_ram_mb = router_ram_mb
        self.router_cpus = router_cpus
        self.router_maxcpus = router_maxcpus
        self.config = config

    def ensure_custom_topology(self) -> TopologySummary:
        if self.switch_count < 1:
            raise RuntimeError("Custom topology needs at least one switch.")
        if self.pc_count < 0:
            raise RuntimeError("PC count cannot be negative.")

        switch_template = find_ocnos_template(
            self.client, self.template_name, self.template_id
        )
        pc_template = self._find_vpcs_template()
        names = self._node_names()
        node_map = self._ensure_nodes(names, switch_template, pc_template)
        edges = self._desired_edges()
        self._ensure_links(node_map, edges)
        self._configure_pcs(node_map)

        links = self.client.get_json(f"/projects/{self.project_id}/links")
        if not isinstance(links, list):
            raise RuntimeError("GNS3 returned an invalid link list.")
        return TopologySummary(
            project_name=self.project_name,
            project_id=self.project_id,
            router_count=self.switch_count,
            link_count=len(links),
            edges=tuple(edges),
        )

    def _node_names(self) -> tuple[list[str], list[str]]:
        return (
            [f"SW{index}" for index in range(1, self.switch_count + 1)],
            [f"PC{index}" for index in range(1, self.pc_count + 1)],
        )

    def _find_vpcs_template(self) -> dict:
        templates = self.client.get_json("/templates")
        if not isinstance(templates, list):
            raise RuntimeError("GNS3 returned an invalid template list.")
        matches = [
            template for template in templates
            if "vpcs" in str(template.get("name", "")).casefold()
        ]
        if not matches:
            raise RuntimeError(
                "Custom topology needs a VPCS template, but GNS3 returned no VPCS template."
            )
        if len(matches) > 1:
            ids = ", ".join(str(template.get("template_id")) for template in matches)
            raise RuntimeError(f"Multiple VPCS templates are available; select a specific one. IDs: {ids}")
        template_id = matches[0].get("template_id")
        if not template_id:
            raise RuntimeError("The VPCS template has no template ID.")
        detail = self.client.get_json(f"/templates/{template_id}")
        if not isinstance(detail, dict):
            raise RuntimeError("GNS3 returned no details for the VPCS template.")
        return detail

    def _ensure_nodes(
        self,
        names: tuple[list[str], list[str]],
        switch_template: dict,
        pc_template: dict,
    ) -> dict[str, dict]:
        switch_names, pc_names = names
        saved_ids = self.config.setdefault("custom_node_ids", {})
        nodes = self.client.get_json(f"/projects/{self.project_id}/nodes")
        if not isinstance(nodes, list):
            raise RuntimeError("GNS3 returned an invalid node list.")

        by_id = {node.get("node_id"): node for node in nodes if node.get("node_id")}
        node_map: dict[str, dict] = {}

        all_names = switch_names + pc_names
        for name in all_names:
            node_id = saved_ids.get(name)
            node = by_id.get(node_id) if node_id else None
            if node:
                detail = self.client.get_json(f"/projects/{self.project_id}/nodes/{node_id}")
                if isinstance(detail, dict):
                    node = detail
            else:
                exact = [node for node in nodes if node.get("name") == name]
                if len(exact) > 1:
                    raise RuntimeError(f"More than one custom node is named {name}.")
                node = exact[0] if exact else None

            if node:
                actual_id = node.get("node_id")
                if node.get("name") != name:
                    raise RuntimeError(f"Custom node ID {actual_id} is not named {name}.")
                is_switch = name in switch_names
                x, y = self._node_position(name, is_switch, switch_names, pc_names)
                if node.get("x") != x or node.get("y") != y:
                    self.client.put_json(
                        f"/projects/{self.project_id}/nodes/{actual_id}",
                        json={"x": x, "y": y},
                    )
                    node = self.client.get_json(f"/projects/{self.project_id}/nodes/{actual_id}")
                node_map[name] = node
                saved_ids[name] = actual_id
                continue

            is_switch = name in switch_names
            template = switch_template if is_switch else pc_template
            template_id = template.get("template_id")
            if not template_id:
                raise RuntimeError(f"Template for {name} has no template ID.")
            x, y = self._node_position(name, is_switch, switch_names, pc_names)
            before = {node["node_id"] for node in nodes if node.get("node_id")}
            created = self.client.post_json(
                f"/projects/{self.project_id}/templates/{template_id}",
                json={"name": name, "x": x, "y": y},
                timeout=60,
            )
            node_id = created.get("node_id") if isinstance(created, dict) else None
            if not node_id:
                after_nodes = self.client.get_json(f"/projects/{self.project_id}/nodes")
                if not isinstance(after_nodes, list):
                    raise RuntimeError("GNS3 returned an invalid node list after node creation.")
                added = [
                    node for node in after_nodes
                    if node.get("node_id") not in before
                ]
                if len(added) != 1:
                    raise RuntimeError(f"GNS3 created an unexpected number of nodes for {name}.")
                node_id = added[0]["node_id"]

            detail = self.client.get_json(f"/projects/{self.project_id}/nodes/{node_id}")
            if not isinstance(detail, dict):
                raise RuntimeError(f"GNS3 returned no details for custom node {name}.")
            node_map[name] = detail
            saved_ids[name] = node_id
            print(f"Created custom node {name}.")
            nodes = self.client.get_json(f"/projects/{self.project_id}/nodes")
            if not isinstance(nodes, list):
                raise RuntimeError("GNS3 returned an invalid node list.")

        stale_names = [name for name in list(saved_ids) if name not in all_names]
        for name in stale_names:
            saved_ids.pop(name, None)
        save_config(self.config)
        return node_map

    def _node_position(
        self,
        name: str,
        is_switch: bool,
        switch_names: list[str],
        pc_names: list[str],
    ) -> tuple[int, int]:
        if is_switch:
            index = switch_names.index(name)
            if self.pattern == "mesh":
                columns = max(1, int(len(switch_names) ** 0.5 + 0.999))
                row, column = divmod(index, columns)
                row_count = (len(switch_names) + columns - 1) // columns
                x = -((columns - 1) * 180) // 2 + column * 180
                y = -((row_count - 1) * 180) // 2 + row * 180
                return x, y
            if self.pattern == "star":
                if index == 0:
                    return 0, 0
                arms = len(switch_names) - 1
                angle_step = 360.0 / arms
                import math
                angle = math.radians(index * angle_step)
                radius = 260
                return int(radius * math.cos(angle)), int(radius * math.sin(angle))
            count = len(switch_names)
            return -((count - 1) * 180) // 2 + index * 180, 0

        index = pc_names.index(name)
        switch_index = index % len(switch_names)
        switch_position = self._node_position(
            switch_names[switch_index], True, switch_names, pc_names
        )
        pc_row_offset = (index // len(switch_names)) * 160
        return switch_position[0], switch_position[1] + 300 + pc_row_offset

    def _desired_edges(self) -> list[tuple[str, str]]:
        switch_names, pc_names = self._node_names()
        if self.pattern == "bus":
            switch_edges = [
                (switch_names[index], switch_names[index + 1])
                for index in range(len(switch_names) - 1)
            ]
        elif self.pattern == "star":
            if len(switch_names) == 1:
                switch_edges = []
            else:
                switch_edges = [
                    (switch_names[0], switch_name)
                    for switch_name in switch_names[1:]
                ]
        else:
            switch_edges = [
                (switch_names[left], switch_names[right])
                for left in range(len(switch_names))
                for right in range(left + 1, len(switch_names))
            ]

        pc_edges = []
        for index, pc_name in enumerate(pc_names):
            switch_name = switch_names[index % len(switch_names)]
            pc_edges.append((pc_name, switch_name))
        return switch_edges + pc_edges

    def _ensure_links(
        self,
        node_map: dict[str, dict],
        edges: list[tuple[str, str]],
    ) -> None:
        existing = self.client.get_json(f"/projects/{self.project_id}/links")
        if not isinstance(existing, list):
            raise RuntimeError("GNS3 returned an invalid link list.")

        occupied: set[tuple[str, int, int]] = set()
        found: Counter[frozenset[str]] = Counter()
        for link in existing:
            endpoints = link.get("nodes", [])
            if len(endpoints) != 2:
                raise RuntimeError("A custom link has an invalid endpoint count.")
            pair = frozenset(
                endpoint.get("node_id")
                for endpoint in endpoints
                if endpoint.get("node_id")
            )
            found[pair] += 1
            for endpoint in endpoints:
                try:
                    occupied.add((
                        endpoint["node_id"],
                        int(endpoint["adapter_number"]),
                        int(endpoint["port_number"]),
                    ))
                except (KeyError, TypeError, ValueError):
                    raise RuntimeError("GNS3 returned an invalid custom link endpoint.")

        for left_name, right_name in edges:
            left = node_map[left_name]
            right = node_map[right_name]
            pair = frozenset((left["node_id"], right["node_id"]))
            if found[pair]:
                continue

            left_port = self._first_free_port(left, occupied)
            right_port = self._first_free_port(right, occupied)
            payload = {
                "nodes": [left_port, right_port],
                "link_type": "ethernet",
            }
            self.client.post_json(f"/projects/{self.project_id}/links", json=payload)
            occupied.update((
                (left_port["node_id"], left_port["adapter_number"], left_port["port_number"]),
                (right_port["node_id"], right_port["adapter_number"], right_port["port_number"]),
            ))
            found[pair] += 1
            print(f"Connected {left_name} -- {right_name}.")

    def _configure_pcs(self, node_map: dict[str, dict]) -> None:
        addressing = self.config.get("custom_addressing", {})
        pc_addresses = addressing.get("pc_addresses", {})
        gateway = addressing.get("gateway", "")
        subnet = addressing.get("subnet", "")
        if not pc_addresses:
            return
        if not gateway or not subnet:
            raise RuntimeError("Custom PC addressing is missing the gateway or subnet.")
        try:
            network = ipaddress.ip_network(subnet, strict=False)
        except ValueError as error:
            raise RuntimeError(f"Invalid saved custom PC subnet: {error}") from error

        switch_names = [f"SW{index}" for index in range(1, self.switch_count + 1)]
        for switch_name in switch_names:
            node = node_map.get(switch_name)
            if isinstance(node, dict):
                self._ensure_started(switch_name, node)

        for pc_name, host_address in pc_addresses.items():
            node = node_map.get(pc_name)
            if not isinstance(node, dict):
                raise RuntimeError(f"Missing custom node details for {pc_name}.")
            detail = self._ensure_started(pc_name, node)
            port = detail.get("console") or detail.get("console_port")
            host = detail.get("console_host") or self.config.get("console_host", "127.0.0.1")
            if not isinstance(port, int):
                raise RuntimeError(f"GNS3 returned no console port for {pc_name}.")
            self._configure_vpcs(pc_name, host, port, host_address, gateway, network.prefixlen)

    def _ensure_started(self, name: str, node: dict) -> dict:
        node_id = node.get("node_id")
        if not node_id:
            raise RuntimeError(f"Custom node {name} has no node ID.")
        path = f"/projects/{self.project_id}/nodes/{node_id}"
        detail = self.client.get_json(path)
        if not isinstance(detail, dict):
            raise RuntimeError(f"GNS3 returned no details for custom node {name}.")
        status = str(detail.get("status", "")).casefold()
        if status not in {"started", "running"}:
            print(f"Starting custom node {name} through the GNS3 API.")
            self.client.post_json(f"{path}/start", json={})

        deadline = time.monotonic() + float(self.config.get("router_start_timeout", 180))
        while True:
            detail = self.client.get_json(path)
            if not isinstance(detail, dict):
                raise RuntimeError(f"GNS3 returned no details while starting {name}.")
            status = str(detail.get("status", "")).casefold()
            if status in {"started", "running"}:
                return detail
            if status in {"stopped", "error"}:
                raise RuntimeError(f"GNS3 could not start {name}; node status is {status!r}.")
            if time.monotonic() >= deadline:
                raise RuntimeError(f"Timed out waiting for custom node {name} to start.")
            time.sleep(2)

    def _configure_vpcs(
        self,
        name: str,
        host: str,
        port: int,
        address: str,
        gateway: str,
        prefixlen: int,
    ) -> None:
        escaped_name = re.escape(name).encode("ascii")
        prompt = re.compile(
            rb"(?m)(?:^|[\r\n])" + escaped_name + rb">[ \t]*(?:\r|\n|$)"
        )
        try:
            console = telnetlib.Telnet(host, port, timeout=10)
        except OSError as error:
            raise RuntimeError(f"Could not connect to {name} console {host}:{port}: {error}") from error

        with console:
            console.write(b"\n")
            index, _, output = console.expect([prompt], timeout=30)
            if index < 0:
                excerpt = output.decode("utf-8", errors="replace")[-800:]
                raise RuntimeError(f"Timed out waiting for the VPCS prompt on {name}. Output: {excerpt!r}")

            console.write(f"ip {address}/{prefixlen} {gateway}".encode("ascii") + b"\n")
            index, _, output = console.expect([prompt], timeout=20)
            if index < 0:
                excerpt = output.decode("utf-8", errors="replace")[-800:]
                raise RuntimeError(f"VPCS rejected the address command on {name}. Output: {excerpt!r}")

            console.write(b"save\n")
            index, _, output = console.expect([prompt], timeout=20)
            if index < 0:
                excerpt = output.decode("utf-8", errors="replace")[-800:]
                raise RuntimeError(f"VPCS did not save addressing on {name}. Output: {excerpt!r}")

            console.write(b"show ip\n")
            index, _, verification_output = console.expect([prompt], timeout=20)
            if index < 0:
                excerpt = verification_output.decode("utf-8", errors="replace")[-800:]
                raise RuntimeError(f"Could not verify addressing on {name}. Output: {excerpt!r}")
            text = verification_output.decode("utf-8", errors="replace")
            if address not in text:
                raise RuntimeError(f"Could not verify {address} on {name}. VPCS output: {text[-800:]!r}")

        print(f"Configured {name}: {address}/{prefixlen}, gateway {gateway}")

    @staticmethod
    def _first_free_port(node: dict, occupied: set[tuple[str, int, int]]) -> dict:
        ports = node.get("ports", [])
        ethernet = [
            port for port in ports
            if str(port.get("link_type", "")).casefold() == "ethernet"
        ]
        ethernet.sort(key=lambda port: (
            port.get("adapter_number", 0),
            port.get("port_number", 0),
        ))
        for port in ethernet:
            key = (
                node["node_id"],
                int(port["adapter_number"]),
                int(port["port_number"]),
            )
            if key not in occupied:
                return {
                    "node_id": node["node_id"],
                    "adapter_number": int(port["adapter_number"]),
                    "port_number": int(port["port_number"]),
                }
        raise RuntimeError(f"No free Ethernet port remains on custom node {node.get('name')}.")
