from __future__ import annotations

import json


PROPERTY_FIELDS = (
    "platform", "ram", "cpus", "maxcpus", "adapters", "adapter_type",
    "custom_adapters", "first_port_name", "port_name_format", "port_segment_size",
    "console_type", "console_auto_start", "hda_disk_image", "hda_disk_interface",
    "hdb_disk_image", "hdb_disk_interface", "hdc_disk_image", "hdc_disk_interface",
    "hdd_disk_image", "hdd_disk_interface", "cdrom_image", "initrd", "kernel_image",
    "kernel_command_line", "bios_image", "boot_priority", "options", "linked_clone",
    "compute_id", "qemu_path", "mac_address", "aux_type", "create_config_disk",
    "replicate_network_connection_state", "tpm", "uefi", "on_close", "cpu_throttling",
    "process_priority", "acpi_shutdown",
)
META_FIELDS = ("template_type", "category", "builtin", "symbol", "default_name_format", "version")


def _normalized_id(value: str) -> str:
    return str(value).replace("-", "").casefold()


def _parts(template: dict) -> tuple[dict, dict]:
    """Support flat GNS3 template objects and versions nesting QEMU properties."""
    nested = template.get("properties")
    properties = dict(nested) if isinstance(nested, dict) else {}
    for key, value in template.items():
        if key not in {"properties", "usage", "created_at", "updated_at"}:
            properties.setdefault(key, value)
    meta = {key: template.get(key) for key in META_FIELDS}
    return meta, properties


def template_property(template: dict, name: str, default=None):
    nested = template.get("properties")
    if isinstance(nested, dict) and name in nested:
        return nested[name]
    return template.get(name, default)


def inspect_ocnos_templates(client) -> list[dict]:
    """Fetch and print full details for every OcNOS template through the API."""
    listed = client.get_json("/templates")
    if not isinstance(listed, list):
        raise RuntimeError("GNS3 returned an invalid template list.")
    candidates = [
        item for item in listed if "ocnos" in str(item.get("name", "")).casefold()
    ]
    if not candidates:
        raise RuntimeError("No OcNOS router template is available in GNS3.")

    detailed = []
    for item in candidates:
        template_id = item.get("template_id")
        if not template_id:
            raise RuntimeError(f"OcNOS template {item.get('name')!r} has no template ID.")
        detail = client.get_json(f"/templates/{template_id}")
        if not isinstance(detail, dict):
            raise RuntimeError(f"GNS3 returned no details for template {template_id}.")
        detailed.append(detail)

    # This deliberately omits the free-text appliance usage field, which can contain
    # vendor default login credentials, while retaining every hardware/config property.
    print(f"\nOcNOS template comparison ({len(detailed)} definitions, retrieved via GNS3 API):")
    for item in detailed:
        meta, props = _parts(item)
        selected = {key: props.get(key) for key in PROPERTY_FIELDS if key in props}
        print(
            f"- {item.get('name')} | ID {item.get('template_id')} | "
            f"metadata={json.dumps(meta, sort_keys=True, default=str)} "
            f"compute={props.get('compute_id', item.get('compute_id'))} | "
            f"properties={json.dumps(selected, sort_keys=True, default=str)}"
        )
        
    signatures = set()
    for item in detailed:
        meta, props = _parts(item)
        relevant = {key: props[key] for key in PROPERTY_FIELDS if key in props}
        signature = json.dumps({"meta": meta, "properties": relevant}, sort_keys=True, default=str)
        signatures.add(signature)
    if len(signatures) == 1:
        print("All OcNOS template definitions have identical relevant configuration.")
    else:
        print(f"Found {len(signatures)} distinct OcNOS configuration groups.")
    return detailed


def find_ocnos_template(client, preferred_name: str = "", preferred_id: str = "") -> dict:
    templates = inspect_ocnos_templates(client)
    if preferred_id:
        selected = [
            template for template in templates
            if _normalized_id(template.get("template_id", "")) == _normalized_id(preferred_id)
        ]
        if not selected:
            ids = ", ".join(str(t.get("template_id")) for t in templates)
            raise RuntimeError(
                f"Configured OcNOS template ID {preferred_id!r} was not found. Available IDs: {ids}"
            )
        template = selected[0]
    else:
        matches = templates
        if preferred_name:
            exact = [
                t for t in matches
                if str(t.get("name", "")).casefold() == preferred_name.casefold()
            ]
            matches = exact or [
                t for t in matches
                if preferred_name.casefold() in str(t.get("name", "")).casefold()
            ]
        if not matches:
            raise RuntimeError(f"No OcNOS template matches {preferred_name!r}.")
        if len(matches) > 1:
            ids = ", ".join(str(t.get("template_id")) for t in matches)
            raise RuntimeError(
                "Multiple OcNOS templates remain. Set router_template_id in "
                f"network/qa_config.json. Matching IDs: {ids}"
            )
        template = matches[0]

    if preferred_name and str(template.get("name", "")).casefold() != preferred_name.casefold():
        raise RuntimeError(
            f"Configured template ID {preferred_id} is named {template.get('name')!r}, "
            f"not the configured router_template_name {preferred_name!r}."
        )
    meta, properties = _parts(template)
    template_type = str(meta.get("template_type") or properties.get("template_type", "")).lower()
    if template_type != "qemu":
        raise RuntimeError(
            f"Selected OcNOS template {template.get('name')!r} is type {template_type!r}, not QEMU."
        )
    if _normalized_id(preferred_id) == _normalized_id("75174f1e-6d04-4da5-a609-f78f13e8e446"):
        platform = properties.get("platform")
        adapter_type = properties.get("adapter_type")
        adapters = properties.get("adapters")
        options = str(properties.get("options", ""))
        image = str(properties.get("hda_disk_image", ""))
        compute_id = properties.get("compute_id", template.get("compute_id"))
        if platform != "x86_64" or adapter_type != "virtio-net-pci" or adapters != 8:
            raise RuntimeError(
                "Selected proven OcNOS template no longer matches its reviewed hardware "
                f"configuration (platform={platform!r}, adapter={adapter_type!r}, adapters={adapters!r}); "
                "no routers were created."
            )
        if "OcNOS-SP-PLUS-x86-7.0.0-262-GA.qcow2" not in image:
            raise RuntimeError(
                f"Selected OcNOS template points to unexpected disk image {image!r}; no routers were created."
            )
        if "-smp" in options:
            raise RuntimeError(
                "Selected template includes an explicit -smp option that conflicts with GNS3's "
                "generated CPU topology; no routers were created."
            )
        if compute_id != "local":
            raise RuntimeError(
                f"Selected OcNOS template uses compute {compute_id!r}, not the reviewed local compute; "
                "no routers were created."
            )
    return template
