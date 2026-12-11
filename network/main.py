"""Create or reuse the Network_QA GNS3 project and validate its topology."""

from __future__ import annotations

import sys
import argparse
import configparser
import os
import shutil
import subprocess
from pathlib import Path

import requests

from .api.client import GNS3Client
from .config import load_config
from .managers.project_manager import ProjectManager
from .managers.router_config_manager import RouterConfigManager
from .managers.topology_manager import TopologyManager
from .utils.logger import get_logger
from .utils.validators import ROUTER_NAMES, map_router_nodes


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


def main(argv: list[str] | None = None) -> int:
    logger = get_logger()
    try:
        parser = argparse.ArgumentParser(description="Create and configure a GNS3 routing lab.")
        parser.add_argument("--project-name", help="Project name (prompted for when omitted).")
        parser.add_argument("--template-name", help="OcNOS router template to use.")
        parser.add_argument(
            "--protocol", choices=("ospf", "rip"),
            help="Routing protocol config set to apply (defaults to the saved choice or OSPF).",
        )
        args = parser.parse_args(argv)
        config = load_config()
        protocol = args.protocol or config.get("routing_protocol", "ospf")
        if protocol not in {"ospf", "rip"}:
            raise RuntimeError(f"Unsupported routing protocol {protocol!r}; choose ospf or rip.")
        config["routing_protocol"] = protocol
        config["router_config_dir"] = f"network/configs/{protocol}"
        project_name = (args.project_name or input(
            f"GNS3 project name [{config['project_name']}]: "
        ).strip() or config["project_name"]).strip()
        if not project_name:
            raise RuntimeError("Project name cannot be empty.")
        if project_name != config["project_name"]:
            config["project_name"] = project_name
            # Saved IDs point into the previously selected project.
            config.pop("project_id", None)
            config["router_node_ids"] = {}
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

        projects = ProjectManager(client, config)
        logger.info("Finding or creating the GNS3 project...")
        project = projects.get_or_create()
        project_id = project["project_id"]
        project = projects.open(project_id)
        logger.info(f"Project {project.get('name')} status: {project.get('status', 'open')}.")
        open_project_in_gns3(project_id, project_name)
        logger.info("Building router nodes and Ethernet links; progress will appear below.")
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
        logger.info(f"Starting routers and applying {protocol.upper()} configuration files...")
        RouterConfigManager(client, project_id, config).apply_all(node_map)

        print(f"\nProject: {topology.project_name}")
        print(f"Routers: {topology.router_count}")
        print(f"Links: {topology.link_count}\n")
        for left, right in topology.edges:
            print(f"{left} -- {right}")
        print(f"\nStatus: Standard topology validated and {protocol.upper()} router configurations sent.")
        print(f"Project ID: {project_id}")
        return 0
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
