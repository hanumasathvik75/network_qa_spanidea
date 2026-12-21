"""Interactive live router configuration and neighbor/route viewer."""

from __future__ import annotations

import argparse
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from .api.client import GNS3Client
from .config import load_config
from .log_archive_db import archive_project_logs
from .utils.validators import ROUTER_NAMES
from .verification import NetworkVerifier, RouterConsole


ROUTER_ALIASES = {
    str(index): name for index, name in enumerate(ROUTER_NAMES, start=1)
}
ROUTER_ALIASES.update({f"r{index}": name for index, name in enumerate(ROUTER_NAMES, start=1)})
ROUTER_ALIASES.update({name.casefold(): name for name in ROUTER_NAMES})


def _active_router_names(config: dict | None = None) -> tuple[str, ...]:
    if config and config.get("custom_router_names"):
        return tuple(str(name) for name in config["custom_router_names"])
    return ROUTER_NAMES


def resolve_router_name(raw: str, router_names: tuple[str, ...] = ROUTER_NAMES) -> str | None:
    """Resolve user input like '1', 'r1', 'router 1', or 'CE1' to a router name."""
    cleaned = re.sub(r"^\s*router\s+", "", raw.strip(), flags=re.IGNORECASE).casefold()
    aliases = {str(i): name for i, name in enumerate(router_names, start=1)}
    aliases.update({f"r{i}": name for i, name in enumerate(router_names, start=1)})
    aliases.update({name.casefold(): name for name in router_names})
    return aliases.get(cleaned)


def _protocol_commands(protocol: str) -> tuple[str, ...]:
    proto = protocol.casefold()
    if proto == "ospf":
        return ("show ip ospf neighbor",)
    if proto == "rip":
        return ("show ip rip", "show ip protocols", "show ip route rip")
    if proto == "bgp":
        return ("show ip bgp summary",)
    if proto == "ldp":
        return ("show mpls ldp neighbor",)
    return ()


def fetch_router_snapshot(verifier: NetworkVerifier, router: str, protocol: str) -> str:
    """Fetch running config, interfaces, routes, and protocol neighbors from one router."""
    node = verifier.get_router_node(router)
    port = node.get("console") or node.get("console_port")
    host = node.get("console_host") or verifier.config.get("console_host", "127.0.0.1")
    if not isinstance(port, int):
        raise RuntimeError(f"GNS3 returned no console port for {router}.")

    commands = (
        "show ip interface brief",
        "show ip route",
        *_protocol_commands(protocol),
        "show running-config",
    )
    sections = [f"=== {router} ({host}:{port}) [{protocol.upper()}] ==="]
    console = RouterConsole(router, host, port, {"router_credentials": ("ocnos", "ocnos")})
    try:
        console.login_and_enable()
        for cmd in commands:
            output = console.command(cmd)
            sections.append(f"\n--- {cmd} ---\n{output.strip()}")
    finally:
        console.close()
    return "\n".join(sections) + "\n"


def fetch_all_routers_snapshot(
    verifier: NetworkVerifier,
    protocol: str,
    router_names: tuple[str, ...] = ROUTER_NAMES,
) -> str:
    """Fetch full configuration, routes, and neighbors for all active routers."""
    return "\n\n".join(
        fetch_router_snapshot(verifier, name, protocol).rstrip()
        for name in router_names
    ) + "\n"


def fetch_router_logs(verifier: NetworkVerifier, router: str, protocol: str = "") -> str:
    """Fetch OcNOS logfile, CLI history, interfaces, routes, and running-config from one router."""
    node = verifier.get_router_node(router)
    port = node.get("console") or node.get("console_port")
    host = node.get("console_host") or verifier.config.get("console_host", "127.0.0.1")
    if not isinstance(port, int):
        raise RuntimeError(f"GNS3 returned no console port for {router}.")

    commands = (
        "show logging logfile",
        "show logging cli",
        "show ip interface brief",
        "show ip route",
        *_protocol_commands(protocol),
        "show running-config",
    )
    sections = [f"=== {router} Logs ({host}:{port}) ==="]
    console = RouterConsole(router, host, port, {"router_credentials": ("ocnos", "ocnos")})
    try:
        console.login_and_enable()
        for cmd in commands:
            output = console.command(cmd)
            sections.append(f"\n--- {cmd} ---\n{output.strip()}")
    finally:
        console.close()
    return "\n".join(sections) + "\n"


def collect_all_router_logs(client: GNS3Client, config: dict) -> dict[str, Path]:
    """Collect logs from all active routers, save under reports/logs/, and archive to SQLite."""
    verifier = NetworkVerifier(client, config)
    protocol = str(config.get("routing_protocol", ""))
    project_name = str(config.get("project_name", "default_project"))
    router_names = _active_router_names(config)
    logs_dir = Path(__file__).resolve().parent / "reports" / "logs"
    logs_dir.mkdir(parents=True, exist_ok=True)
    saved: dict[str, Path] = {}
    db_entries: list[tuple[str, str, int, str]] = []
    for name in router_names:
        out_path = logs_dir / f"{name}.log"
        host = str(config.get("console_host", "127.0.0.1"))
        port = 0
        try:
            node = verifier.get_router_node(name)
            port = int(node.get("console") or node.get("console_port") or 0)
            host = str(node.get("console_host") or host)
            content = fetch_router_logs(verifier, name, protocol)
        except Exception as error:
            content = f"=== {name} Logs ===\nFailed to collect logs: {error}\n"
        out_path.write_text(content, encoding="utf-8")
        saved[name] = out_path
        db_entries.append((name, host, port, content))

    try:
        result = archive_project_logs(project_name, protocol, db_entries)
        print(
            f"Archived {result['inserted']} log(s) to SQLite table '{result['table']}' "
            f"({result['skipped']} unchanged skipped)."
        )
    except Exception as error:
        print(f"Warning: could not archive logs to SQLite: {error}")

    return saved


def _close_viewer_window(pid_path: Path | None) -> None:
    if pid_path is None:
        return
    deadline = time.monotonic() + 1.0
    while not pid_path.is_file() and time.monotonic() < deadline:
        time.sleep(0.05)
    try:
        pid = int(pid_path.read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.kill(pid, sig)
        except OSError:
            return
        time.sleep(0.15)


def _open_viewer_window(title: str, snapshot_path: Path, pid_path: Path) -> bool:
    if not os.environ.get("DISPLAY"):
        return False
    terminal = shutil.which("gnome-terminal")
    if not terminal:
        return False
    cmd = (
        f"echo $$ > {shlex.quote(str(pid_path))}; "
        f"cat {shlex.quote(str(snapshot_path))}; "
        f"exec tail -f /dev/null"
    )
    try:
        subprocess.Popen(
            [terminal, "--window", f"--title={title}", "--", "bash", "-c", cmd],
            start_new_session=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        return True
    except OSError:
        return False


def interactive_inspect_loop(client: GNS3Client, config: dict, protocol: str) -> None:
    """Prompt the user to inspect router(s) (1-N, A=all) or run pytest (P)."""
    verifier = NetworkVerifier(client, config)
    router_names = _active_router_names(config)
    n_count = len(router_names)
    view_dir = Path(tempfile.mkdtemp(prefix="ocnos_view_"))
    prev_pid_path: Path | None = None

    try:
        while True:
            print("\n=== GNS3 Router Inspector ===")
            menu_items = "   ".join(f"[{i}] {name}" for i, name in enumerate(router_names, start=1))
            print(f"  {menu_items}")
            if n_count == 6 and router_names == ROUTER_NAMES:
                print("  [7] Run pytest")
                print("  [8] Show every router configuration")
                prompt_text = "\nDo you want to inspect routers? Choose 1-6, 7 (pytest), or 8 (all): "
                pytest_keys = {"7"}
                all_keys = {"8", "all"}
            else:
                print("  [P] Run pytest")
                print("  [A] Show every router configuration")
                prompt_text = f"\nDo you want to inspect routers? Choose 1-{n_count}, P (pytest), or A (all): "
                pytest_keys = {"p"}
                all_keys = {"a", "all"}

            choice = input(prompt_text).strip()

            if not choice or choice.casefold() in pytest_keys | {"done", "exit", "q", "quit", "pytest"}:
                break

            if choice.casefold() in all_keys:
                print(f"Fetching configurations, routes, and neighbors for all {n_count} routers...")
                snapshot = fetch_all_routers_snapshot(verifier, protocol, router_names)
                _close_viewer_window(prev_pid_path)
                prev_pid_path = None
                snapshot_path = view_dir / "ALL_ROUTERS.txt"
                pid_path = view_dir / "ALL_ROUTERS.pid"
                snapshot_path.write_text(snapshot, encoding="utf-8")
                if _open_viewer_window("OcNOS - All Router Configurations", snapshot_path, pid_path):
                    prev_pid_path = pid_path
                    print(f"Opened window with all {n_count} router configurations.")
                else:
                    print(snapshot)
                continue

            router = resolve_router_name(choice, router_names)
            if not router:
                print(f"Invalid choice {choice!r}.")
                continue

            print(f"Fetching live configuration, routes, and neighbors from {router}...")
            snapshot = fetch_router_snapshot(verifier, router, protocol)
            _close_viewer_window(prev_pid_path)
            prev_pid_path = None

            snapshot_path = view_dir / f"{router}.txt"
            pid_path = view_dir / f"{router}.pid"
            snapshot_path.write_text(snapshot, encoding="utf-8")
            if _open_viewer_window(f"OcNOS - {router} Config & Neighbors", snapshot_path, pid_path):
                prev_pid_path = pid_path
                print(f"Opened {router} configuration window.")
            else:
                print(snapshot)
    finally:
        _close_viewer_window(prev_pid_path)


def launch_inspector_popup(client: GNS3Client, config: dict, protocol: str) -> None:
    """Pop open a small terminal window on top of GNS3 for router inspection."""
    terminal = shutil.which("gnome-terminal") if os.environ.get("DISPLAY") else None
    if not terminal:
        interactive_inspect_loop(client, config, protocol)
        return

    done_dir = Path(tempfile.mkdtemp(prefix="ocnos_menu_"))
    done_file = done_dir / "done"
    repo_parent = str(Path(__file__).resolve().parents[1])
    existing_pp = os.environ.get("PYTHONPATH", "")
    pythonpath = f"{repo_parent}:{existing_pp}" if existing_pp else repo_parent
    cmd = (
        f"PYTHONPATH={shlex.quote(pythonpath)} "
        f"{shlex.quote(sys.executable)} -m network.show_router "
        f"--menu --protocol {shlex.quote(protocol)}; "
        f"touch {shlex.quote(str(done_file))}"
    )
    try:
        subprocess.Popen(
            [
                terminal,
                "--window",
                "--geometry=85x22",
                "--title=GNS3 Router Inspector",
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
        interactive_inspect_loop(client, config, protocol)
        return

    print("\nOpened GNS3 Router Inspector window. Select 1-6, 7 (pytest), or 8 (all) there...")
    while not done_file.exists():
        time.sleep(0.25)


def interactive_log_viewer_loop(client: GNS3Client, config: dict) -> None:
    """Collect all router logs into reports/logs/ and let the user view any router's logs."""
    router_names = _active_router_names(config)
    n_count = len(router_names)
    print(f"Collecting logs from all {n_count} routers into reports/logs/...")
    saved_logs = collect_all_router_logs(client, config)
    view_dir = Path(tempfile.mkdtemp(prefix="ocnos_logview_"))
    prev_pid_path: Path | None = None

    try:
        while True:
            print("\n=== GNS3 Router Log Viewer (saved in reports/logs/) ===")
            menu_items = "   ".join(f"[{i}] {name}" for i, name in enumerate(router_names, start=1))
            print(f"  {menu_items}")
            all_key = "8" if (n_count == 6 and router_names == ROUTER_NAMES) else "a"
            print(f"  [{all_key.upper()}] Show all router logs")
            print("  [Enter/done] Finish and close")
            choice = input(f"\nSelect router to view logs (1-{n_count}, {all_key.upper()}=all, Enter=done): ").strip()

            if not choice or choice.casefold() in {"done", "exit", "q", "quit"}:
                break

            if choice.casefold() in {all_key, "all"}:
                combined = "\n\n".join(
                    saved_logs[name].read_text(encoding="utf-8").rstrip()
                    for name in router_names
                ) + "\n"
                _close_viewer_window(prev_pid_path)
                prev_pid_path = None
                all_path = view_dir / "ALL_LOGS.txt"
                pid_path = view_dir / "ALL_LOGS.pid"
                all_path.write_text(combined, encoding="utf-8")
                if _open_viewer_window("OcNOS - All Router Logs", all_path, pid_path):
                    prev_pid_path = pid_path
                    print(f"Opened window with all {n_count} router logs.")
                else:
                    print(combined)
                continue

            router = resolve_router_name(choice, router_names)
            if not router:
                print(f"Invalid choice {choice!r}. Enter 1-{n_count}, {all_key.upper()} (all), or press Enter.")
                continue

            _close_viewer_window(prev_pid_path)
            prev_pid_path = None
            pid_path = view_dir / f"{router}.pid"
            if _open_viewer_window(f"OcNOS - {router} Logs", saved_logs[router], pid_path):
                prev_pid_path = pid_path
                print(f"Opened {router} log window ({saved_logs[router]}).")
            else:
                print(saved_logs[router].read_text(encoding="utf-8"))
    finally:
        _close_viewer_window(prev_pid_path)


def launch_log_viewer_popup(client: GNS3Client, config: dict) -> None:
    """Pop open a small terminal window after pytest to view collected router logs."""
    terminal = shutil.which("gnome-terminal") if os.environ.get("DISPLAY") else None
    if not terminal:
        interactive_log_viewer_loop(client, config)
        return

    done_dir = Path(tempfile.mkdtemp(prefix="ocnos_logmenu_"))
    done_file = done_dir / "done"
    repo_parent = str(Path(__file__).resolve().parents[1])
    existing_pp = os.environ.get("PYTHONPATH", "")
    pythonpath = f"{repo_parent}:{existing_pp}" if existing_pp else repo_parent
    cmd = (
        f"PYTHONPATH={shlex.quote(pythonpath)} "
        f"{shlex.quote(sys.executable)} -m network.show_router --logs; "
        f"touch {shlex.quote(str(done_file))}"
    )
    try:
        subprocess.Popen(
            [
                terminal,
                "--window",
                "--geometry=85x22",
                "--title=GNS3 Router Log Viewer",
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
        interactive_log_viewer_loop(client, config)
        return

    print("\nOpened GNS3 Router Log Viewer window. Inspect logs (1-6, 8) or press Enter to close...")
    while not done_file.exists():
        time.sleep(0.25)


SWITCH_PROTOCOLS = ("ospf", "rip", "bgp", "isis", "static", "mpls", "ldp")


def prompt_fault_retest_loop() -> int | None:
    """Pause for manual fault injection (break links/change IPs) and ask wait time for re-test."""
    while True:
        print("\n=== Fault Injection & Re-Test ===")
        print("You can now break links, shut down interfaces, or change router configs.")
        print("  [1] All done — wait and re-run pytest + collect logs")
        print("  [Enter / 0] Continue without re-testing")

        choice = input("\nChoose 1 to re-test after changes (or Enter to continue): ").strip()
        if not choice or choice in {"0"} or choice.casefold() in {"q", "quit", "exit", "done", "n", "no", "skip"}:
            return None
        if choice in {"1", "y", "yes"}:
            while True:
                raw_wait = input("Wait seconds before re-running pytest [45]: ").strip() or "45"
                if raw_wait.isdigit() and 0 <= int(raw_wait) <= 300:
                    return int(raw_wait)
                print("Enter a number of seconds between 0 and 300.")
        print(f"Invalid choice {choice!r}. Enter 1 to re-test or press Enter to continue.")


def launch_fault_retest_popup() -> int | None:
    """Pop open a small terminal window waiting for the user to break/change links before re-testing."""
    terminal = shutil.which("gnome-terminal") if os.environ.get("DISPLAY") else None
    if not terminal:
        if sys.stdin.isatty():
            return prompt_fault_retest_loop()
        return None

    done_dir = Path(tempfile.mkdtemp(prefix="ocnos_retest_"))
    done_file = done_dir / "done"
    wait_file = done_dir / "wait"
    repo_parent = str(Path(__file__).resolve().parents[1])
    existing_pp = os.environ.get("PYTHONPATH", "")
    pythonpath = f"{repo_parent}:{existing_pp}" if existing_pp else repo_parent
    cmd = (
        f"PYTHONPATH={shlex.quote(pythonpath)} "
        f"{shlex.quote(sys.executable)} -m network.show_router "
        f"--fault-retest --choice-file {shlex.quote(str(wait_file))}; "
        f"touch {shlex.quote(str(done_file))}"
    )
    try:
        subprocess.Popen(
            [
                terminal,
                "--window",
                "--geometry=78x16",
                "--title=Fault Injection & Re-Test",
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
        if sys.stdin.isatty():
            return prompt_fault_retest_loop()
        return None

    print("\nOpened Fault Injection & Re-Test window. Break/modify links, then click 1 there (or Enter to skip)...")
    while not done_file.exists():
        time.sleep(0.25)

    try:
        raw = wait_file.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    return int(raw) if raw.isdigit() else None


def prompt_next_protocol_loop(current_protocol: str) -> str | None:
    """Ask the user whether to switch to another routing protocol or exit."""
    while True:
        print("\n=== Try Another Routing Protocol? ===")
        print(f"Current protocol: {current_protocol.upper()}\n")
        for idx, proto in enumerate(SWITCH_PROTOCOLS, start=1):
            print(f"  [{idx}] {proto.upper()}")
        print("  [Enter / 0] Exit")

        choice = input("\nWant to try another protocol? Choose 1-7 (or Enter to exit): ").strip()
        if not choice or choice in {"0"} or choice.casefold() in {"q", "quit", "exit", "done", "no", "n"}:
            return None

        if choice.isdigit():
            index = int(choice) - 1
            if 0 <= index < len(SWITCH_PROTOCOLS):
                return SWITCH_PROTOCOLS[index]
        elif choice.casefold() in SWITCH_PROTOCOLS:
            return choice.casefold()

        print(f"Invalid choice {choice!r}. Enter 1-{len(SWITCH_PROTOCOLS)}, a protocol name, or press Enter to exit.")


def launch_protocol_switcher_popup(current_protocol: str) -> str | None:
    """Pop open a small terminal window asking if the user wants to switch protocols."""
    terminal = shutil.which("gnome-terminal") if os.environ.get("DISPLAY") else None
    if not terminal:
        if sys.stdin.isatty():
            return prompt_next_protocol_loop(current_protocol)
        return None

    done_dir = Path(tempfile.mkdtemp(prefix="ocnos_switch_"))
    done_file = done_dir / "done"
    choice_file = done_dir / "choice"
    repo_parent = str(Path(__file__).resolve().parents[1])
    existing_pp = os.environ.get("PYTHONPATH", "")
    pythonpath = f"{repo_parent}:{existing_pp}" if existing_pp else repo_parent
    cmd = (
        f"PYTHONPATH={shlex.quote(pythonpath)} "
        f"{shlex.quote(sys.executable)} -m network.show_router "
        f"--switch-protocol --protocol {shlex.quote(current_protocol)} "
        f"--choice-file {shlex.quote(str(choice_file))}; "
        f"touch {shlex.quote(str(done_file))}"
    )
    try:
        subprocess.Popen(
            [
                terminal,
                "--window",
                "--geometry=75x18",
                "--title=Switch Routing Protocol",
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
        if sys.stdin.isatty():
            return prompt_next_protocol_loop(current_protocol)
        return None

    print("\nOpened Switch Routing Protocol window. Choose 1-7 or press Enter to exit...")
    while not done_file.exists():
        time.sleep(0.25)

    try:
        selected = choice_file.read_text(encoding="utf-8").strip().casefold()
    except OSError:
        return None
    return selected if selected in SWITCH_PROTOCOLS else None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Inspect a configured GNS3 OcNOS router.")
    parser.add_argument("router", nargs="?", help="Router name or number (1-6, CE1, PE1, P1, P2, PE2, CE2).")
    parser.add_argument("--menu", action="store_true", help="Launch the interactive 1-8 inspector menu.")
    parser.add_argument("--logs", action="store_true", help="Collect and view logs from all 6 routers.")
    parser.add_argument("--fault-retest", action="store_true", help="Wait for fault injection and re-run pytest.")
    parser.add_argument("--switch-protocol", action="store_true", help="Prompt to switch to another routing protocol.")
    parser.add_argument("--choice-file", default="", help="Optional file path to write selected protocol.")
    parser.add_argument("--protocol", default="", help="Routing protocol override (ospf/rip).")
    args = parser.parse_args(argv)

    config = load_config()
    protocol = str(args.protocol or config.get("routing_protocol", "ospf"))
    if args.fault_retest:
        wait_secs = prompt_fault_retest_loop()
        if args.choice_file:
            Path(args.choice_file).write_text("" if wait_secs is None else str(wait_secs), encoding="utf-8")
        return 0
    if args.switch_protocol:
        selected = prompt_next_protocol_loop(protocol)
        if args.choice_file:
            Path(args.choice_file).write_text(selected or "", encoding="utf-8")
        return 0
    client = GNS3Client(
        config["controller_url"],
        config.get("api_prefix", "/v3"),
        int(config.get("request_timeout", 20)),
    )

    if args.logs:
        interactive_log_viewer_loop(client, config)
        return 0

    if args.menu:
        interactive_inspect_loop(client, config, protocol)
        return 0

    if not args.router:
        parser.error("Provide a router (1-6 or CE1..CE2) or pass --menu.")

    router = resolve_router_name(args.router)
    if not router:
        print(f"Unknown router {args.router!r}. Choose 1-6 or {', '.join(ROUTER_NAMES)}.", file=sys.stderr)
        return 1

    verifier = NetworkVerifier(client, config)
    print(fetch_router_snapshot(verifier, router, protocol))
    return 0


if __name__ == "__main__":
    sys.exit(main())
