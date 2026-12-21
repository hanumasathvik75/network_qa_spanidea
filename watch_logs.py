"""Background watcher that polls GNS3 router logs into router_logs.db.

Reuses collect_all_router_logs() from network.show_router; SHA-256 dedup in
log_archive_db.py ensures only changed router logs create new DB rows.
"""

from __future__ import annotations

import argparse
from datetime import datetime
import os
import time

from .api.client import GNS3Client
from .config import load_config
from .show_router import collect_all_router_logs


def _now() -> str:
    return datetime.now().strftime("%H:%M:%S")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Auto-pull GNS3 router logs into SQLite.")
    parser.add_argument(
        "--interval",
        type=int,
        default=30,
        help="Polling interval in seconds (default: 30).",
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="Run a single log pull and exit.",
    )
    args = parser.parse_args(argv)
    interval = max(5, args.interval)

    os.environ.setdefault("GNS3_USERNAME", "admin")
    os.environ.setdefault("GNS3_PASSWORD", "admin")

    print(f"[{_now()}] Starting log watcher (interval={interval}s). Press Ctrl+C to stop.", flush=True)
    while True:
        try:
            config = load_config()
            project_name = str(config.get("project_name") or "default")
            client = GNS3Client(
                config["controller_url"],
                config.get("api_prefix", "/v3"),
                int(config.get("request_timeout", 20)),
            )
            saved = collect_all_router_logs(client, config)
            print(f"[{_now()}] Polled project '{project_name}' ({len(saved)} router log file(s)).", flush=True)
        except KeyboardInterrupt:
            print(f"\n[{_now()}] Log watcher stopped.", flush=True)
            return 0
        except Exception as err:
            print(f"[{_now()}] Poll warning: {err}", flush=True)

        if args.once:
            return 0
        try:
            time.sleep(interval)
        except KeyboardInterrupt:
            print(f"\n[{_now()}] Log watcher stopped.", flush=True)
            return 0


if __name__ == "__main__":
    raise SystemExit(main())
