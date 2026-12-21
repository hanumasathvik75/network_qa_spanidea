"""Per-project SQLite log archive (write-only sink, separate from AI chatbot)."""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
from pathlib import Path
import re
import sqlite3

DEFAULT_DB_PATH = Path(__file__).resolve().parent / "reports" / "router_logs.db"
_SAFE_IDENT_RE = re.compile(r"^[a-z0-9_]+$")


def sanitize_project_table(project_name: str) -> str:
    """Convert any GNS3 project name into a safe SQLite table name: logs_<name>."""
    cleaned = re.sub(r"[^a-z0-9_]+", "_", project_name.strip().casefold()).strip("_")
    if not cleaned:
        cleaned = "default_project"
    table_name = f"logs_{cleaned}"
    if not _SAFE_IDENT_RE.match(table_name):
        raise ValueError(f"Unsafe table name generated: {table_name!r}")
    return table_name


def _connect(db_path: Path = DEFAULT_DB_PATH) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), timeout=15.0)
    conn.execute("PRAGMA journal_mode = WAL")
    return conn


def ensure_project_table(project_name: str, db_path: Path = DEFAULT_DB_PATH) -> str:
    """Create the per-project logs table if it does not exist and return its name."""
    table_name = sanitize_project_table(project_name)
    conn = _connect(db_path)
    try:
        conn.execute(
            f"""
            CREATE TABLE IF NOT EXISTS "{table_name}" (
                id           INTEGER PRIMARY KEY AUTOINCREMENT,
                pull_batch   TEXT    NOT NULL,
                router_name  TEXT    NOT NULL,
                protocol     TEXT    NOT NULL,
                console_host TEXT    NOT NULL,
                console_port INTEGER NOT NULL,
                content_hash TEXT    NOT NULL,
                log_content  TEXT    NOT NULL
            )
            """
        )
        conn.execute(
            f'CREATE INDEX IF NOT EXISTS "idx_{table_name}_batch" '
            f'ON "{table_name}" (pull_batch, router_name)'
        )
        conn.commit()
        return table_name
    finally:
        conn.close()


def archive_project_logs(
    project_name: str,
    protocol: str,
    entries: list[tuple[str, str, int, str]],
    db_path: Path = DEFAULT_DB_PATH,
    dedup: bool = True,
) -> dict:
    """Archive a batch of (router_name, host, port, log_content) into logs_<project_name>."""
    table_name = ensure_project_table(project_name, db_path=db_path)
    pull_batch = datetime.now(timezone.utc).isoformat(timespec="seconds")
    inserted = 0
    skipped = 0

    conn = _connect(db_path)
    try:
        cur = conn.cursor()
        for router_name, host, port, content in entries:
            content_hash = hashlib.sha256(content.encode("utf-8", errors="replace")).hexdigest()
            if dedup:
                row = cur.execute(
                    f'SELECT content_hash FROM "{table_name}" '
                    f"WHERE router_name = ? ORDER BY id DESC LIMIT 1",
                    (router_name,),
                ).fetchone()
                if row and row[0] == content_hash:
                    skipped += 1
                    continue

            cur.execute(
                f"""
                INSERT INTO "{table_name}" (
                    pull_batch, router_name, protocol, console_host, console_port, content_hash, log_content
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (pull_batch, router_name, protocol.lower(), host, int(port), content_hash, content),
            )
            inserted += 1
        conn.commit()
    finally:
        conn.close()

    return {
        "table": table_name,
        "pull_batch": pull_batch,
        "inserted": inserted,
        "skipped": skipped,
    }


def list_project_tables(db_path: Path = DEFAULT_DB_PATH) -> list[str]:
    """List all per-project log tables in router_logs.db."""
    if not db_path.is_file():
        return []
    conn = _connect(db_path)
    try:
        rows = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'logs_%' ORDER BY name"
        ).fetchall()
        return [r[0] for r in rows]
    finally:
        conn.close()


def list_project_batches(
    project_name: str,
    limit: int = 10,
    db_path: Path = DEFAULT_DB_PATH,
) -> list[dict]:
    """Summarize recent log pull batches for a project."""
    if not db_path.is_file():
        return []
    table_name = sanitize_project_table(project_name)
    if table_name not in list_project_tables(db_path=db_path):
        return []
    conn = _connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(
            f"""
            SELECT pull_batch, protocol, COUNT(*) AS routers_saved
            FROM "{table_name}"
            GROUP BY pull_batch, protocol
            ORDER BY pull_batch DESC
            LIMIT ?
            """,
            (limit,),
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Inspect per-project SQLite router log tables.")
    parser.add_argument("--project", default="", help="Project name to inspect.")
    args = parser.parse_args(argv)

    if args.project:
        batches = list_project_batches(args.project)
        if not batches:
            print(f"No archived logs found for project {args.project!r}.")
            return 0
        print(f"Table: {sanitize_project_table(args.project)}")
        for b in batches:
            print(f"  {b['pull_batch']}  {b['protocol'].upper():<7}  {b['routers_saved']} router(s)")
        return 0

    tables = list_project_tables()
    if not tables:
        print(f"No project tables found in {DEFAULT_DB_PATH}.")
        return 0
    print(f"SQLite Log Archive ({DEFAULT_DB_PATH}):")
    for tbl in tables:
        print(f"  - {tbl}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
