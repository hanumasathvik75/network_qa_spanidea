"""Prompt for and validate the IPv4 addresses used by the fixed lab links."""

from __future__ import annotations

import ipaddress
import json
from pathlib import Path


ADDRESS_FILE = Path(__file__).with_name("interface_addresses.json")
ROUTER_INTERFACES = {
    "CE1": ("eth0",),
    "PE1": ("eth0", "eth1"),
    "P1": ("eth0", "eth1"),
    "P2": ("eth0", "eth1"),
    "PE2": ("eth0", "eth1"),
    "CE2": ("eth0",),
}
LINKS = (
    ("CE1", "eth0", "PE1", "eth0", "CE1_PE1"),
    ("PE1", "eth1", "P1", "eth0", "PE1_P1"),
    ("P1", "eth1", "P2", "eth0", "P1_P2"),
    ("P2", "eth1", "PE2", "eth0", "P2_PE2"),
    ("PE2", "eth1", "CE2", "eth0", "PE2_CE2"),
)
DEFAULTS = {
    "CE1": {"eth0": "10.0.0.21/30"},
    "PE1": {"eth0": "10.0.0.22/30", "eth1": "10.0.0.5/30"},
    "P1": {"eth0": "10.0.0.6/30", "eth1": "10.0.0.9/30"},
    "P2": {"eth0": "10.0.0.10/30", "eth1": "10.0.0.13/30"},
    "PE2": {"eth0": "10.0.0.14/30", "eth1": "10.0.0.17/30"},
    "CE2": {"eth0": "10.0.0.18/30"},
}


def validate_interface_addresses(values: dict) -> tuple[dict, dict[str, str]]:
    normalized: dict[str, dict[str, str]] = {}
    parsed: dict[tuple[str, str], ipaddress.IPv4Interface] = {}
    used_ips: dict[ipaddress.IPv4Address, str] = {}
    if not isinstance(values, dict):
        raise ValueError("Interface addresses must be a JSON object.")

    for router, interfaces in ROUTER_INTERFACES.items():
        router_values = values.get(router)
        if not isinstance(router_values, dict):
            raise ValueError(f"Missing interface addresses for {router}.")
        normalized[router] = {}
        for interface in interfaces:
            raw = router_values.get(interface)
            address = _parse_interface(router, interface, raw)
            network = address.network
            if address.ip in used_ips:
                raise ValueError(f"{router} {interface}: {address.ip} is already assigned to {used_ips[address.ip]}.")
            used_ips[address.ip] = f"{router} {interface}"
            normalized[router][interface] = str(address)
            parsed[(router, interface)] = address

    networks: dict[str, str] = {}
    used_networks: dict[ipaddress.IPv4Network, str] = {}
    for left, left_if, right, right_if, link in LINKS:
        a = parsed[(left, left_if)]
        b = parsed[(right, right_if)]
        if a.network != b.network:
            raise ValueError(
                f"{left} {left_if} ({a}) and {right} {right_if} ({b}) must use the same subnet."
            )
        if a.ip == b.ip:
            raise ValueError(f"{link.replace('_', ' -- ')} endpoints need different IP addresses.")
        for other, other_link in used_networks.items():
            if a.network.overlaps(other):
                raise ValueError(
                    f"{link.replace('_', ' -- ')} subnet {a.network} overlaps "
                    f"{other_link} subnet {other}; each link needs a separate subnet."
                )
        used_networks[a.network] = link.replace("_", " -- ")
        networks[link] = a.network.with_prefixlen
    return normalized, networks


def prompt_interface_addresses(saved: dict | None = None) -> tuple[dict, dict[str, str]]:
    defaults = saved if isinstance(saved, dict) else DEFAULTS
    print("\nEnter an IPv4 CIDR address for each Ethernet interface.")
    print("The two ends of each link must share a subnet; each link needs its own subnet.")
    values = {router: {} for router in ROUTER_INTERFACES}
    used_networks: dict[ipaddress.IPv4Network, str] = {}
    for left, left_if, right, right_if, link in LINKS:
        print(f"\n{link.replace('_', ' -- ')} link")
        last_entries: dict[tuple[str, str], str] = {}
        while True:
            pair = []
            for router, interface in ((left, left_if), (right, right_if)):
                key = (router, interface)
                default = last_entries.get(key) or defaults.get(router, {}).get(
                    interface, DEFAULTS[router][interface]
                )
                while True:
                    entered = input(f"{router} {interface} [{default}]: ").strip()
                    raw = entered or default
                    try:
                        address = _parse_interface(router, interface, raw)
                    except ValueError as error:
                        print(f"Invalid Ethernet configuration: {error}")
                        default = raw
                        continue
                    last_entries[key] = str(address)
                    pair.append(address)
                    break

            left_address, right_address = pair
            problem = None
            if left_address.network != right_address.network:
                problem = (
                    f"{left} {left_if} ({left_address}) and {right} {right_if} ({right_address}) "
                    "must use the same subnet."
                )
            elif left_address.ip == right_address.ip:
                problem = f"{link.replace('_', ' -- ')} endpoints need different IP addresses."
            else:
                overlap = next(
                    ((network, other_link) for network, other_link in used_networks.items()
                     if left_address.network.overlaps(network)),
                    None,
                )
                if overlap:
                    network, other_link = overlap
                    problem = (
                        f"{link.replace('_', ' -- ')} subnet {left_address.network} overlaps "
                        f"{other_link} subnet {network}; each link needs a separate subnet."
                    )
            if problem:
                print(f"Invalid Ethernet configuration: {problem}")
                continue

            values[left][left_if] = str(left_address)
            values[right][right_if] = str(right_address)
            used_networks[left_address.network] = link.replace("_", " -- ")
            break

    return validate_interface_addresses(values)


def _find_link_for_interface(router: str, interface: str) -> tuple[str, str, str, str, str]:
    for link in LINKS:
        left, left_if, right, right_if, _ = link
        if (router, interface) in ((left, left_if), (right, right_if)):
            return link
    raise ValueError(f"Unknown router interface: {router} {interface}")


def prompt_router_interfaces(
    router: str,
    values: dict[str, dict[str, str]],
    used_networks: dict[ipaddress.IPv4Network, str],
    networks: dict[str, str],
    saved: dict | None = None,
) -> None:
    """Prompt for and validate one router's Ethernet interface addresses."""
    defaults = saved if isinstance(saved, dict) else DEFAULTS
    values.setdefault(router, {})
    print(f"\n--- {router} Ethernet configuration ---")
    for interface in ROUTER_INTERFACES[router]:
        left, left_if, right, right_if, link_name = _find_link_for_interface(router, interface)
        peer_router, peer_if = (
            (right, right_if) if (router, interface) == (left, left_if) else (left, left_if)
        )
        peer_raw = values.get(peer_router, {}).get(peer_if)
        peer_addr = ipaddress.ip_interface(peer_raw) if peer_raw else None
        default = defaults.get(router, {}).get(interface, DEFAULTS[router][interface])
        if peer_addr is not None:
            default_addr = ipaddress.ip_interface(default)
            if default_addr.network != peer_addr.network or default_addr.ip == peer_addr.ip:
                # Suggest the next usable host in the peer's subnet when saved default mismatches.
                for host in peer_addr.network.hosts():
                    if host != peer_addr.ip:
                        default = f"{host}/{peer_addr.network.prefixlen}"
                        break

        while True:
            entered = input(f"{router} {interface} [{default}]: ").strip()
            raw = entered or default
            try:
                address = _parse_interface(router, interface, raw)
            except ValueError as error:
                print(f"Invalid Ethernet configuration: {error}")
                default = raw
                continue

            if peer_addr is not None:
                if address.network != peer_addr.network:
                    print(
                        f"Invalid Ethernet configuration: {router} {interface} ({address}) and "
                        f"{peer_router} {peer_if} ({peer_addr}) must use the same subnet."
                    )
                    default = raw
                    continue
                if address.ip == peer_addr.ip:
                    print(
                        f"Invalid Ethernet configuration: {link_name.replace('_', ' -- ')} "
                        "endpoints need different IP addresses."
                    )
                    default = raw
                    continue
            else:
                overlap = next(
                    (
                        (network, other_link)
                        for network, other_link in used_networks.items()
                        if address.network.overlaps(network)
                    ),
                    None,
                )
                if overlap:
                    network, other_link = overlap
                    print(
                        f"Invalid Ethernet configuration: {link_name.replace('_', ' -- ')} "
                        f"subnet {address.network} overlaps {other_link} subnet {network}; "
                        "each link needs a separate subnet."
                    )
                    default = raw
                    continue
                used_networks[address.network] = link_name.replace("_", " -- ")

            values[router][interface] = str(address)
            networks[link_name] = address.network.with_prefixlen
            break


def _parse_interface(router: str, interface: str, raw: object) -> ipaddress.IPv4Interface:
    try:
        address = ipaddress.ip_interface(str(raw).strip())
    except ValueError as error:
        raise ValueError(
            f"{router} {interface}: enter an IPv4 CIDR address such as 192.0.2.1/30."
        ) from error
    if not isinstance(address, ipaddress.IPv4Interface):
        raise ValueError(f"{router} {interface}: only IPv4 addresses are supported.")
    network = address.network
    if network.prefixlen == 32:
        raise ValueError(f"{router} {interface}: /32 cannot be used on an Ethernet link.")
    if network.prefixlen <= 30 and address.ip in (network.network_address, network.broadcast_address):
        raise ValueError(f"{router} {interface}: {address.ip} is not a usable host address.")
    return address


def save_interface_addresses(addresses: dict, path: Path = ADDRESS_FILE) -> None:
    path.write_text(json.dumps(addresses, indent=2) + "\n", encoding="utf-8")


def config_tokens(addresses: dict, networks: dict[str, str]) -> dict[str, str]:
    tokens = {
        f"{{{{{router}_{interface.upper()}_IP}}}}": address
        for router, interfaces in addresses.items()
        for interface, address in interfaces.items()
    }
    tokens.update({f"{{{{{link}_NETWORK}}}}": network for link, network in networks.items()})
    peer_pairs = {
        "CE1_NEIGHBOR_PE1_IP": ("PE1", "eth0"),
        "PE1_NEIGHBOR_CE1_IP": ("CE1", "eth0"),
        "PE1_NEIGHBOR_P1_IP": ("P1", "eth0"),
        "P1_NEIGHBOR_PE1_IP": ("PE1", "eth1"),
        "P1_NEIGHBOR_P2_IP": ("P2", "eth0"),
        "P2_NEIGHBOR_P1_IP": ("P1", "eth1"),
        "P2_NEIGHBOR_PE2_IP": ("PE2", "eth0"),
        "PE2_NEIGHBOR_P2_IP": ("P2", "eth1"),
        "PE2_NEIGHBOR_CE2_IP": ("CE2", "eth0"),
        "CE2_NEIGHBOR_PE2_IP": ("PE2", "eth1"),
    }
    for token_name, (peer_router, peer_if) in peer_pairs.items():
        peer_val = addresses.get(peer_router, {}).get(peer_if)
        if peer_val:
            tokens[f"{{{{{token_name}}}}}"] = str(ipaddress.ip_interface(peer_val).ip)
    for router in ("CE1", "PE1", "P1", "P2", "PE2", "CE2"):
        interface = "eth0"
        val = addresses.get(router, {}).get(interface)
        if val:
            tokens[f"{{{{{router}_ROUTER_ID_IP}}}}"] = str(ipaddress.ip_interface(val).ip)
    return tokens
