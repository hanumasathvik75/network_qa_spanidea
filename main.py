"""Create or reuse the Network_QA GNS3 project and validate its topology."""

from __future__ import annotations

import sys
import argparse
import configparser
import json
import os
import shlex
import shutil
import subprocess
import tempfile
import time
import ipaddress
from pathlib import Path

import requests

from .api.client import GNS3Client
from .addressing import ADDRESS_FILE, DEFAULTS, save_interface_addresses, validate_interface_addresses
from .config import load_config, save_config
from .log_archive_db import ensure_project_table
from .custom_router_lab import (
    CUSTOM_PROTOCOLS,
    allocate_custom_addressing,
    build_custom_router_configs,
    create_custom_links,
    ensure_custom_router_nodes,
    launch_custom_links_popup,
    launch_custom_protocol_popup,
    launch_custom_summary_popup,
    save_custom_lab_state,
    update_canvas_ip_labels,
)
from .managers.custom_topology_manager import CustomTopologyManager
from .managers.project_manager import ProjectManager
from .managers.router_config_manager import RouterConfigManager
from .managers.topology_manager import TopologyManager
from .show_router import (
    launch_fault_retest_popup,
    launch_inspector_popup,
    launch_log_viewer_popup,
    launch_protocol_switcher_popup,
)
from .utils.logger import get_logger
from .utils.validators import ROUTER_NAMES, map_router_nodes


SUPPORTED_PROTOCOLS = ("ospf", "rip", "bgp", "isis", "static", "mpls", "ldp")


def open_project_in_gns3(project_id: str, project_name: str) -> None:
    """Open the selected project in the GNS3 desktop application."""
    config_home = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config"))
    server_config = config_home / "GNS3" / "3.0" / "gns3_server.conf"
    projects_path = Path.home() / "GNS3" / "projects"
    if server_config.is_file():
        settings = configparser.ConfigParser()
        settings.read(server_config)
        configured_path = settings.get("Server", "projects_path", fallback="").strip()
        if configured_path:
            projects_path = Path(os.path.expandvars(os.path.expanduser(configured_path)))

    project_file = projects_path / project_id / f"{project_name}.gns3"
    if not project_file.is_file():
        raise RuntimeError(f"GNS3 project file was not found at {project_file}.")

    executable = shutil.which("gns3") or str(Path.home() / ".local" / "bin" / "gns3")
    if not os.access(executable, os.X_OK):
        raise RuntimeError("Could not find the GNS3 desktop application command.")
    subprocess.Popen([executable, str(project_file)], start_new_session=True)
    print(f"Opened project in GNS3: {project_file}")


def wait_for_controller(client, timeout: float = 60) -> dict:
    """Wait for the controller after the desktop GUI has restarted its local server."""
    deadline = time.monotonic() + timeout
    last_error = None
    ready_since = None
    while time.monotonic() < deadline:
        try:
            version = client.get_version()
            if isinstance(version, dict) and str(version.get("version", "")).startswith("3."):
                if ready_since is None:
                    ready_since = time.monotonic()
                elif time.monotonic() - ready_since >= 3:
                    return version
            else:
                ready_since = None
        except requests.exceptions.RequestException as error:
            last_error = error
            ready_since = None
        time.sleep(0.5)
    detail = f" Last controller error: {last_error}" if last_error else ""
    raise RuntimeError(
        f"GNS3 controller did not become ready within {timeout:g}s after opening the desktop GUI.{detail}"
    )


def _run_pytest_and_logs(
    client: GNS3Client,
    config: dict,
    protocol: str,
    test_target: str,
    report_prefix: str,
    configured_at: float,
) -> int:
    """Wait for convergence, run pytest + PDF report, and launch the log viewer."""
    if protocol in {"ospf", "rip", "bgp", "isis"}:
        remaining_wait = 60.0 - (time.monotonic() - configured_at)
        if remaining_wait > 0:
            wait_secs = int(remaining_wait) + 1
            print(f"\nWaiting {wait_secs}s for {protocol.upper()} route convergence before pytest...")
            time.sleep(remaining_wait)

    network_dir = Path(__file__).resolve().parent
    repo_parent = str(network_dir.parent)
    xml_path = network_dir / "reports" / f"{report_prefix}-results.xml"
    pdf_path = network_dir / "reports" / f"{report_prefix}-results.pdf"
    xml_path.parent.mkdir(parents=True, exist_ok=True)

    pytest_bin = shutil.which("pytest")
    pytest_part = (
        f"{shlex.quote(pytest_bin)} {shlex.quote(test_target)} -v --junitxml={shlex.quote(str(xml_path))}"
        if pytest_bin
        else f"{shlex.quote(sys.executable)} -m pytest {shlex.quote(test_target)} -v --junitxml={shlex.quote(str(xml_path))}"
    )
    report_part = (
        f"{shlex.quote(sys.executable)} -m network.generate_report "
        f"{shlex.quote(str(xml_path))} {shlex.quote(str(pdf_path))} --protocol {shlex.quote(protocol)}"
    )
    existing_pp = os.environ.get("PYTHONPATH", "")
    pythonpath = f"{repo_parent}:{existing_pp}" if existing_pp else repo_parent

    terminal = shutil.which("gnome-terminal") if os.environ.get("DISPLAY") else None
    last_rc = 0
    while True:
        if terminal:
            done_dir = Path(tempfile.mkdtemp(prefix="ocnos_pytest_"))
            done_file = done_dir / "done"
            rc_file = done_dir / "rc"
            shell_cmd = (
                f"cd {shlex.quote(str(network_dir))} && "
                f"export PYTHONPATH={shlex.quote(pythonpath)} && "
                f"{pytest_part}; "
                f"PY_RC=$?; "
                f"echo $PY_RC > {shlex.quote(str(rc_file))}; "
                f"if [ -f {shlex.quote(str(xml_path))} ]; then "
                f"  echo ''; echo '=== Generating QA PDF Report ==='; "
                f"  {report_part}; "
                f"  if command -v xdg-open >/dev/null 2>&1 && [ -f {shlex.quote(str(pdf_path))} ]; then "
                f"    xdg-open {shlex.quote(str(pdf_path))} >/dev/null 2>&1 & "
                f"  fi; "
                f"fi; "
                f"echo ''; read -p 'Press Enter to close pytest & report window...' _; "
                f"touch {shlex.quote(str(done_file))}"
            )
            print(f"\nOpened Pytest & Report window for {test_target}...")
            subprocess.Popen(
                [
                    terminal,
                    "--window",
                    "--geometry=110x30",
                    f"--title=Pytest & Report ({protocol.upper()})",
                    "--",
                    "bash",
                    "-c",
                    shell_cmd,
                ],
                start_new_session=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            while not done_file.exists():
                time.sleep(0.25)
            if sys.stdin.isatty() or os.environ.get("DISPLAY"):
                launch_log_viewer_popup(client, config)
            try:
                last_rc = int(rc_file.read_text(encoding="utf-8").strip())
            except (OSError, ValueError):
                last_rc = 0
        else:
            env = os.environ.copy()
            env["PYTHONPATH"] = pythonpath
            cmd = (
                [pytest_bin, test_target, "-v", f"--junitxml={xml_path}"]
                if pytest_bin
                else [sys.executable, "-m", "pytest", test_target, "-v", f"--junitxml={xml_path}"]
            )
            result = subprocess.run(cmd, cwd=str(network_dir), env=env)
            if xml_path.is_file():
                subprocess.run(
                    [
                        sys.executable,
                        "-m",
                        "network.generate_report",
                        str(xml_path),
                        str(pdf_path),
                        "--protocol",
                        protocol,
                    ],
                    cwd=str(network_dir),
                    env=env,
                )
            if sys.stdin.isatty() or os.environ.get("DISPLAY"):
                launch_log_viewer_popup(client, config)
            last_rc = result.returncode

        if not (sys.stdin.isatty() or os.environ.get("DISPLAY")):
            break

        retest_wait = launch_fault_retest_popup()
        if retest_wait is None:
            break
        if retest_wait > 0:
            print(f"\nWaiting {retest_wait}s for convergence/timers before re-running pytest & logs...")
            time.sleep(retest_wait)

    return last_rc


def main(argv: list[str] | None = None) -> int:
    logger = get_logger()
    try:
        parser = argparse.ArgumentParser(description="Create and configure a GNS3 routing lab.")
        parser.add_argument("--project-name", help="Project name (prompted for when omitted).")
        parser.add_argument("--template-name", help="OcNOS router template to use.")
        parser.add_argument(
            "--protocol", choices=SUPPORTED_PROTOCOLS,
            help="Protocol config set to apply (defaults to the saved choice or OSPF).",
        )
        parser.add_argument(
            "--topology",
            choices=("standard", "custom", "custom-routers"),
            default=None,
            help="Topology mode (prompts interactively when omitted).",
        )
        parser.add_argument("--router-count", type=int, default=-1, help="Custom router count (0-50).")
        parser.add_argument("--prefix-len", type=int, default=0, help="Custom subnet prefix length (30/29/24).")
        parser.add_argument("--pattern", choices=("bus", "star", "mesh"), default="bus")
        parser.add_argument("--switch-count", type=int, default=0)
        parser.add_argument("--pc-count", type=int, default=0)
        parser.add_argument("--pc-subnet", default="192.168.100.0/24")
        parser.add_argument("--gateway", default="")
        parser.add_argument("--no-pytest", action="store_true", help="Skip running pytest after configuration.")
        args = parser.parse_args(argv)
        config = load_config()
        protocol = args.protocol or config.get("routing_protocol", "ospf")
        if protocol not in SUPPORTED_PROTOCOLS:
            raise RuntimeError(
                f"Unsupported protocol {protocol!r}; choose one of: {', '.join(SUPPORTED_PROTOCOLS)}."
            )
        topology_mode = args.topology
        if topology_mode is None:
            if sys.stdin.isatty() and not args.project_name and not args.protocol:
                print("\n=== Select Lab Topology ===")
                print("  [1] Standard 6-Router Lab (CE1-PE1-P1-P2-PE2-CE2)")
                print("  [2] Custom Lab (Routers / Switches / VPCs, up to 50 nodes)")
                topo_choice = input("Choose topology [1]: ").strip()
                topology_mode = "custom-routers" if topo_choice == "2" else "standard"
            else:
                topology_mode = "standard"

        custom_router_count = args.router_count
        custom_switch_count = args.switch_count
        custom_vpc_count = args.pc_count
        custom_prefix_len = args.prefix_len or 30
        if topology_mode == "custom-routers":
            if custom_router_count < 0:
                while True:
                    raw_r = input("Number of routers (R1..Rn) [4]: ").strip() or "4"
                    raw_s = input("Number of switches (S1..Sn) [0]: ").strip() or "0"
                    raw_v = input("Number of VPCs (VPC1..VPCn) [0]: ").strip() or "0"
                    if raw_r.isdigit() and raw_s.isdigit() and raw_v.isdigit():
                        r_val, s_val, v_val = int(raw_r), int(raw_s), int(raw_v)
                        if 2 <= (r_val + s_val + v_val) <= 50:
                            custom_router_count, custom_switch_count, custom_vpc_count = r_val, s_val, v_val
                            break
                    print("Total nodes (routers + switches + VPCs) must be between 2 and 50.")
            total_custom = custom_router_count + custom_switch_count + custom_vpc_count
            if not 2 <= total_custom <= 50:
                raise RuntimeError("Total custom nodes (routers + switches + VPCs) must be between 2 and 50.")
            if total_custom > 16:
                print(f"Auto-scaling OcNOS RAM to 768 MB (1 vCPU) per node for {total_custom} nodes.")
            elif total_custom > 8:
                print(f"Auto-scaling OcNOS RAM to 1024 MB (1 vCPU) per node for {total_custom} nodes.")
            if not args.prefix_len:
                raw_mask = input("Subnet mask prefix length (30/29/24) [30]: ").strip().lstrip("/") or "30"
                if raw_mask not in {"30", "29", "24"}:
                    raise RuntimeError("Supported subnet masks: /30, /29, or /24.")
                custom_prefix_len = int(raw_mask)
            elif custom_prefix_len not in {30, 29, 24}:
                raise RuntimeError("Supported subnet masks: /30, /29, or /24.")

        config["routing_protocol"] = protocol
        config["router_config_dir"] = f"network/configs/{protocol}"
        if topology_mode != "custom-routers":
            config.pop("custom_router_names", None)
        project_name = (args.project_name or input(
            f"GNS3 project name [{config['project_name']}]: "
        ).strip() or config["project_name"]).strip()
        if not project_name:
            raise RuntimeError("Project name cannot be empty.")
        if topology_mode == "custom":
            for suffix in ("-bus-custom", "-star-custom", "-mesh-custom", "-custom"):
                if project_name.casefold().endswith(suffix):
                    project_name = project_name[:-len(suffix)]
                    break
            project_name = f"{project_name}-{args.pattern}-custom"
        if project_name != config["project_name"]:
            config["project_name"] = project_name
            # Saved IDs point into the previously selected project.
            config.pop("project_id", None)
            config["router_node_ids"] = {}
            config["custom_node_ids"] = {}
        template_name = (args.template_name or config.get("router_template_name", "")).strip()
        if args.template_name and template_name != config.get("router_template_name", ""):
            config["router_template_name"] = template_name
            config["router_template_id"] = ""
        logger.info(f"Preparing project {project_name!r}.")
        client = GNS3Client(
            config["controller_url"], config["api_prefix"], int(config["request_timeout"])
        )
        version = client.get_version()
        version_name = str(version.get("version", "unknown"))
        if not version_name.startswith("3."):
            raise RuntimeError(
                f"Expected a GNS3 v3 controller, but {config['controller_url']} reports {version_name}."
            )
        logger.info(f"Connected to GNS3 {version_name} at {config['controller_url']}.")

        saved_addresses = None
        if topology_mode == "standard":
            try:
                saved_addresses = json.loads(ADDRESS_FILE.read_text(encoding="utf-8"))
            except FileNotFoundError:
                saved_addresses = DEFAULTS
            except json.JSONDecodeError as error:
                raise RuntimeError(f"Invalid JSON in {ADDRESS_FILE}: {error}") from error
            addresses, networks = validate_interface_addresses(saved_addresses)
            save_interface_addresses(addresses)
            config["interface_addresses"] = addresses
            config["interface_networks"] = networks

        projects = ProjectManager(client, config)
        logger.info("Finding or creating the GNS3 project...")
        project = projects.get_or_create()
        project_id = project["project_id"]
        project = projects.open(project_id)
        try:
            ensure_project_table(project_name)
        except Exception as db_err:
            logger.warning(f"Could not initialize SQLite log table: {db_err}")
        logger.info(f"Project {project.get('name')} status: {project.get('status', 'open')}.")
        open_project_in_gns3(project_id, project_name)
        # The desktop GUI owns a local controller of its own and may stop the
        # daemon started by gns3-live. Wait for the GUI's controller, then reopen
        # the project through that controller before creating nodes or consoles.
        wait_for_controller(client)
        project = projects.open(project_id)
        logger.info("Building topology nodes and Ethernet links; progress will appear below.")
        if args.topology == "custom":
            try:
                pc_network = ipaddress.ip_network(args.pc_subnet, strict=False)
            except ValueError as error:
                raise RuntimeError(f"Invalid custom PC subnet: {error}") from error
            if pc_network.version != 4:
                raise RuntimeError("Custom PC addressing supports IPv4 only.")
            gateway = args.gateway or str(pc_network.network_address + 1)
            try:
                gateway_ip = ipaddress.ip_address(gateway)
            except ValueError as error:
                raise RuntimeError(f"Invalid custom PC gateway: {error}") from error
            if gateway_ip not in pc_network:
                raise RuntimeError(f"Gateway {gateway_ip} is outside subnet {pc_network}.")
            if gateway_ip in (pc_network.network_address, pc_network.broadcast_address):
                raise RuntimeError(f"Gateway {gateway_ip} cannot be the network or broadcast address.")

            usable_hosts = list(pc_network.hosts())
            available_hosts = [
                address for address in usable_hosts
                if address != gateway_ip
            ]
            if len(available_hosts) < args.pc_count:
                raise RuntimeError(
                    f"Subnet {pc_network} has only {len(available_hosts)} usable host addresses, "
                    f"but {args.pc_count} PCs were requested."
                )
            pc_addresses = {
                f"PC{index}": str(available_hosts[index - 1])
                for index in range(1, args.pc_count + 1)
            }
            config["custom_addressing"] = {
                "subnet": str(pc_network),
                "gateway": str(gateway_ip),
                "pc_addresses": pc_addresses,
            }

            topology = CustomTopologyManager(
                client,
                project_id,
                config["project_name"],
                template_name,
                config.get("router_template_id", ""),
                args.switch_count,
                args.pc_count,
                args.pattern,
                int(config.get("router_ram_mb", 1536)),
                int(config.get("router_cpus", 2)),
                int(config.get("router_maxcpus", config.get("router_cpus", 2))),
                config,
            ).ensure_custom_topology()
            print(f"\nProject: {topology.project_name}")
            print(f"Pattern: {args.pattern.upper()}")
            print(f"Switches: {args.switch_count}")
            print(f"PCs: {args.pc_count}")
            print(f"PC subnet: {pc_network}")
            print(f"Gateway: {gateway_ip}")
            for pc_name, pc_address in pc_addresses.items():
                print(f"{pc_name}: {pc_address}/{pc_network.prefixlen}")
            print(f"Links: {topology.link_count}\n")
            for left, right in topology.edges:
                print(f"{left} -- {right}")
            print("\nStatus: Custom switch/PC topology validated.")
            print(f"Project ID: {project_id}")
            return 0

        if topology_mode == "custom-routers":
            node_map = ensure_custom_router_nodes(
                client,
                project_id,
                template_name,
                config.get("router_template_id", ""),
                custom_router_count,
                int(config.get("router_ram_mb", 1536)),
                int(config.get("router_cpus", 2)),
                int(config.get("router_maxcpus", config.get("router_cpus", 2))),
                switch_count=custom_switch_count,
                vpc_count=custom_vpc_count,
            )
            router_names = list(node_map.keys())
            config["custom_router_names"] = router_names
            config["router_node_ids"] = {name: node_map[name]["node_id"] for name in router_names}
            save_config(config)

            links = launch_custom_links_popup(router_names, project_id=project_id, node_map=node_map)
            create_custom_links(client, project_id, node_map, links)
            protocol = launch_custom_protocol_popup()
            config["routing_protocol"] = protocol
            save_config(config)
            addressing = allocate_custom_addressing(router_names, links, custom_prefix_len)
            update_canvas_ip_labels(client, project_id, node_map, addressing)
            last_rc = 0

            while True:
                save_custom_lab_state(
                    {
                        "project_id": project_id,
                        "project_name": project_name,
                        "protocol": protocol,
                        "router_node_ids": config["router_node_ids"],
                        **addressing,
                    }
                )
                custom_configs = build_custom_router_configs(router_names, addressing, protocol)
                logger.info(f"Starting {len(router_names)} custom routers and applying {protocol.upper()} in parallel...")
                RouterConfigManager(client, project_id, config).apply_parallel_custom(node_map, custom_configs)
                configured_at = time.monotonic()

                print(f"\nProject: {project_name} (Custom {len(router_names)}-Router Lab)")
                for link in addressing["links"]:
                    print(
                        f"  {link['r1']} {link['if1']} ({link['ip1']}/{custom_prefix_len}) <--> "
                        f"{link['r2']} {link['if2']} ({link['ip2']}/{custom_prefix_len})"
                    )
                print(f"\nStatus: Custom {protocol.upper()} configurations applied.")

                if sys.stdin.isatty() or os.environ.get("DISPLAY"):
                    launch_custom_summary_popup(project_name, protocol, addressing)
                    launch_inspector_popup(client, config, protocol)

                if not args.no_pytest:
                    last_rc = _run_pytest_and_logs(
                        client,
                        config,
                        protocol,
                        "tests/test_custom_routing.py",
                        f"custom-{protocol}",
                        configured_at,
                    )

                if not (sys.stdin.isatty() or os.environ.get("DISPLAY")):
                    break

                next_protocol = launch_protocol_switcher_popup(protocol)
                if not next_protocol:
                    break
                if next_protocol not in CUSTOM_PROTOCOLS:
                    print(f"Note: {next_protocol.upper()} is only for Standard Topology; keeping {protocol.upper()}.")
                    continue
                protocol = next_protocol
                config["routing_protocol"] = protocol
                save_config(config)

            return last_rc

        topology = TopologyManager(
            client,
            project_id,
            config["project_name"],
            template_name,
            config.get("router_template_id", ""),
            int(config.get("router_ram_mb", 1536)),
            int(config.get("router_cpus", 2)),
            int(config.get("router_maxcpus", config.get("router_cpus", 2))),
            config,
        ).ensure_standard_topology()

        # TopologyManager validates the server state. Fetch full node details again
        # so console host/port and running status come from current GNS3 API data.
        listed_nodes = client.get_json(f"/projects/{project_id}/nodes")
        if not isinstance(listed_nodes, list):
            raise RuntimeError("GNS3 returned an invalid node list before router configuration.")
        node_details = []
        for listed in listed_nodes:
            node_id = listed.get("node_id")
            if not node_id:
                raise RuntimeError(f"GNS3 returned a node without an ID: {listed!r}")
            detail = client.get_json(f"/projects/{project_id}/nodes/{node_id}")
            if not isinstance(detail, dict):
                raise RuntimeError(f"GNS3 returned no details for node {node_id}.")
            node_details.append(detail)
        node_map, missing = map_router_nodes(node_details, config.get("router_node_ids", {}))
        if missing or set(node_map) != set(ROUTER_NAMES):
            raise RuntimeError("Cannot configure routers; expected role mapping is incomplete: " + ", ".join(missing))
        last_rc = 0
        while True:
            logger.info(f"Starting routers and applying {protocol.upper()} configurations in parallel...")
            RouterConfigManager(client, project_id, config).apply_parallel(node_map)
            configured_at = time.monotonic()
            save_config(config)

            print(f"\nProject: {topology.project_name}")
            print(f"Routers: {topology.router_count}")
            print(f"Links: {topology.link_count}\n")
            for left, right in topology.edges:
                print(f"{left} -- {right}")
            print(f"\nStatus: Standard topology validated and {protocol.upper()} router configurations sent.")
            print(f"Project ID: {project_id}")

            if sys.stdin.isatty() or os.environ.get("DISPLAY"):
                launch_inspector_popup(client, config, protocol)

            if not args.no_pytest:
                test_target = {
                    "ospf": "tests/test_routing_protocols.py",
                    "rip": "tests/test_rip.py",
                    "bgp": "tests/test_bgp.py",
                    "isis": "tests/test_isis.py",
                    "static": "tests/test_static.py",
                    "mpls": "tests/test_mpls.py",
                    "ldp": "tests/test_ldp.py",
                }.get(protocol, "tests")
                last_rc = _run_pytest_and_logs(
                    client,
                    config,
                    protocol,
                    test_target,
                    protocol,
                    configured_at,
                )

            if not (sys.stdin.isatty() or os.environ.get("DISPLAY")):
                break

            next_protocol = launch_protocol_switcher_popup(protocol)
            if not next_protocol:
                break
            protocol = next_protocol
            config["routing_protocol"] = protocol
            config["router_config_dir"] = f"network/configs/{protocol}"

        return last_rc
    except requests.exceptions.RequestException as error:
        response = getattr(error, "response", None)
        code = f"HTTP {response.status_code}" if response is not None else "connection unavailable"
        logger.error(f"GNS3 API request failed ({code}): {error}")
        return 1
    except (RuntimeError, KeyError, TypeError, ValueError, OSError) as error:
        logger.error(str(error))
        return 1


if __name__ == "__main__":
    sys.exit(main())
