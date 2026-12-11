import contextlib
import io
import unittest
from copy import deepcopy
from unittest.mock import patch

from network.managers.topology_manager import TopologyManager


ROLES = ("CE1", "PE1", "P1", "P2", "PE2", "CE2")
TEMPLATE_IDS = (
    "75174f1e-6d04-4da5-a609-f78f13e8e446",
    "b69027f4-9b5d-4e47-976d-e3c3a7d929ae",
    "488c7393-9aa8-4d0c-8dc3-704a4106417b",
    "c2db6459-4bff-461f-9827-be60d8f31fed",
    "6be33970-aa11-472b-b829-0fce3393f8a8",
    "28984298-0d49-463f-a8d4-ad1828e9cdbb",
)
NODE_IDS = {
    "CE1": "86b531df-995b-4046-856e-caade5ec1923",
    "PE1": "a6c5c09f-eb4c-492d-8067-f5ac0ec18d22",
    "P1": "69584199-9b12-4e48-b741-cca47cb1798a",
    "P2": "da5dc409-42b8-4535-b30b-0387b9c00c71",
    "PE2": "65895fdc-bbf0-48be-91c1-ab1aadd1cdbb",
    "CE2": "8ab3e32c-4415-4052-80e5-f2bff1c2ecc6",
}
TEMPLATE_BASE = {
    "name": "OcNOS-7.0.0s",
    "template_type": "qemu",
    "category": "switch",
    "builtin": False,
    "default_name_format": "{name}-{0}",
    "symbol": ":/symbols/multilayer_switch.svg",
    "compute_id": "local",
    "platform": "x86_64",
    "ram": 4096,
    "cpus": 1,
    "maxcpus": 1,
    "adapters": 8,
    "adapter_type": "virtio-net-pci",
    "custom_adapters": [],
    "first_port_name": "",
    "port_name_format": "eth{0}",
    "port_segment_size": 0,
    "console_type": "telnet",
    "hda_disk_image": "OcNOS-SP-PLUS-x86-7.0.0-262-GA.qcow2",
    "hda_disk_interface": "virtio",
    "options": "-machine type=pc,accel=kvm -vga std -serial mon:stdio -usbdevice tablet -boot order=cd",
}


def templates():
    result = []
    for index, template_id in enumerate(TEMPLATE_IDS):
        item = {**TEMPLATE_BASE, "template_id": template_id}
        if index:
            item["options"] = "-smp cpus=2 " + item["options"]
        result.append(item)
    return result


class FakeGNS3:
    """Models v3 create-from-template ignoring TemplateUsage.name."""

    def __init__(self, existing=False):
        self.template_data = templates()
        self.nodes = {}
        self.links = {}
        self.node_creates = 0
        self.link_creates = 0
        self.renames = 0
        self.resource_updates = 0
        if existing:
            for index, (role, node_id) in enumerate(NODE_IDS.items(), start=1):
                self.nodes[node_id] = self._node(
                    node_id, f"OcNOS-7.0.0s-{index}", -800 + index * 100
                )

    @staticmethod
    def _node(node_id, name, x):
        return {
            "node_id": node_id,
            "name": name,
            "node_type": "qemu",
            "template_id": TEMPLATE_IDS[0],
            "status": "stopped",
            "x": x,
            "y": 0,
            "properties": {"ram": 4096, "cpus": 1, "maxcpus": 1},
            "ports": [
                {
                    "adapter_number": number,
                    "port_number": 0,
                    "name": f"eth{number}",
                    "short_name": f"eth{number}",
                    "link_type": "ethernet",
                }
                for number in range(8)
            ],
        }

    def get_json(self, path, **kwargs):
        if path == "/templates":
            return [{"name": item["name"], "template_id": item["template_id"]} for item in self.template_data]
        if path.startswith("/templates/"):
            template_id = path.rsplit("/", 1)[1]
            return deepcopy(next(item for item in self.template_data if item["template_id"] == template_id))
        if path.endswith("/nodes"):
            return [deepcopy(node) for node in self.nodes.values()]
        if path.endswith("/links"):
            return [deepcopy(link) for link in self.links.values()]
        node_id = path.rsplit("/", 1)[1]
        return deepcopy(self.nodes[node_id])

    def post_json(self, path, **kwargs):
        if "/templates/" in path:
            self.node_creates += 1
            node_id = f"new-node-{self.node_creates}"
            payload = kwargs["json"]
            # The server's create-from-template route generates the default label
            # instead of forwarding payload['name'] to add_node_from_template().
            node = self._node(node_id, f"OcNOS-7.0.0s-{self.node_creates}", payload["x"])
            node["template_id"] = path.rsplit("/", 1)[1]
            node["y"] = payload["y"]
            self.nodes[node_id] = node
            return deepcopy(node)
        self.link_creates += 1
        link_id = f"link-{self.link_creates}"
        self.links[link_id] = {
            "link_id": link_id,
            "link_type": "ethernet",
            "nodes": deepcopy(kwargs["json"]["nodes"]),
        }
        return deepcopy(self.links[link_id])

    def put_json(self, path, **kwargs):
        node_id = path.rsplit("/", 1)[1]
        node = self.nodes[node_id]
        payload = kwargs["json"]
        if "name" in payload:
            self.renames += 1
            node["name"] = payload["name"]
        if "properties" in payload:
            self.resource_updates += 1
            node["properties"].update(payload["properties"])
        return deepcopy(node)


class TopologyManagerTests(unittest.TestCase):
    def make_manager(self, api, node_ids):
        config = {"router_node_ids": dict(node_ids)}
        manager = TopologyManager(
            api,
            "qa-project-id",
            "Network_QA",
            "OcNOS-7.0.0s",
            TEMPLATE_IDS[0],
            1536,
            2,
            2,
            config,
        )
        return manager, config

    def run_quietly(self, manager):
        with patch("network.managers.topology_manager.save_config"):
            with contextlib.redirect_stdout(io.StringIO()):
                return manager.ensure_standard_topology()

    def test_repairs_existing_autonamed_nodes_by_id_without_recreating(self):
        api = FakeGNS3(existing=True)
        manager, config = self.make_manager(api, NODE_IDS)

        first = self.run_quietly(manager)
        second = self.run_quietly(manager)

        self.assertEqual((first.router_count, first.link_count), (6, 5))
        self.assertEqual((second.router_count, second.link_count), (6, 5))
        self.assertEqual(api.node_creates, 0)
        self.assertEqual(api.link_creates, 5)
        self.assertEqual(api.renames, 6)
        self.assertEqual(set(api.nodes), set(NODE_IDS.values()))
        self.assertEqual(
            {role: api.nodes[node_id]["name"] for role, node_id in NODE_IDS.items()},
            {role: role for role in ROLES},
        )
        self.assertEqual(config["router_node_ids"], NODE_IDS)

    def test_fresh_creation_renames_api_defaults_and_is_idempotent(self):
        api = FakeGNS3()
        manager, config = self.make_manager(api, {})

        first = self.run_quietly(manager)
        second = self.run_quietly(manager)

        self.assertEqual((first.router_count, first.link_count), (6, 5))
        self.assertEqual((second.router_count, second.link_count), (6, 5))
        self.assertEqual(api.node_creates, 6)
        self.assertEqual(api.link_creates, 5)
        self.assertEqual(api.renames, 6)
        self.assertEqual({node["name"] for node in api.nodes.values()}, set(ROLES))
        self.assertEqual(set(config["router_node_ids"]), set(ROLES))


if __name__ == "__main__":
    unittest.main()
