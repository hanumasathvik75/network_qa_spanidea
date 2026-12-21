"""Standalone Log & Pytest Root Cause Analysis Chatbot powered by Gemini."""

from __future__ import annotations

import json
import os
import re
import shutil
import sqlite3
import subprocess
import threading
import time
import urllib.error
import urllib.request
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"
ENV_FILE = BASE_DIR / ".env"
DEFAULT_REPORTS_DIR = Path("/home/spanidea/network/reports")
DEFAULT_DB_PATH = DEFAULT_REPORTS_DIR / "router_logs.db"
DEFAULT_QA_CONFIG = Path("/home/spanidea/network/qa_config.json")
DEFAULT_CUSTOM_STATE = Path("/home/spanidea/network/custom_lab_state.json")
_SAFE_TABLE_RE = re.compile(r"^logs_[a-z0-9_]+$")


def _sanitize_name(name: str) -> str:
    return re.sub(r"[^a-z0-9_]+", "_", (name or "").strip().casefold()).strip("_")


def _fetch_gns3_topology(project_query: str) -> dict:
    """Fetch exact nodes (x, y, name, status) and links from GNS3 v3 API (stdlib urllib)."""
    target = _sanitize_name(project_query)
    if target.startswith("logs_"):
        target = target[5:]

    controller_url = "http://127.0.0.1:3080"
    api_prefix = "/v3"
    if DEFAULT_QA_CONFIG.is_file():
        try:
            cfg = json.loads(DEFAULT_QA_CONFIG.read_text(encoding="utf-8"))
            controller_url = str(cfg.get("controller_url") or controller_url).rstrip("/")
            api_prefix = "/" + str(cfg.get("api_prefix") or api_prefix).strip("/")
        except (OSError, ValueError):
            pass

    base = f"{controller_url}{api_prefix}"
    username = os.environ.get("GNS3_USERNAME", "admin")
    password = os.environ.get("GNS3_PASSWORD", "admin")

    headers = {"Content-Type": "application/json"}

    def _req(method: str, path: str, body: dict | None = None):
        data = json.dumps(body).encode("utf-8") if body is not None else None
        req = urllib.request.Request(f"{base}{path}", data=data, headers=headers, method=method)
        with urllib.request.urlopen(req, timeout=8) as resp:
            return json.loads(resp.read().decode("utf-8"))

    # Try unauthenticated first; authenticate if 401
    try:
        projects = _req("GET", "/projects")
    except urllib.error.HTTPError as err:
        if err.code == 401:
            auth = _req("POST", "/access/users/authenticate", {"username": username, "password": password})
            token = auth.get("access_token")
            if not token:
                raise RuntimeError("GNS3 auth succeeded without access_token.")
            headers["Authorization"] = f"Bearer {token}"
            projects = _req("GET", "/projects")
        else:
            raise

    matched = None
    for p in projects:
        if _sanitize_name(p.get("name", "")) == target:
            matched = p
            break
    if not matched:
        raise FileNotFoundError(f"GNS3 project not found for '{target}'.")

    pid = matched["project_id"]
    raw_nodes = _req("GET", f"/projects/{pid}/nodes")
    raw_links = _req("GET", f"/projects/{pid}/links")

    node_by_id = {}
    nodes = []
    for n in raw_nodes:
        nid = n.get("node_id")
        if not nid:
            continue
        item = {
            "id": nid,
            "name": str(n.get("name") or nid),
            "x": int(n.get("x", 0)),
            "y": int(n.get("y", 0)),
            "status": str(n.get("status") or "unknown").lower(),
            "type": str(n.get("node_type") or ""),
        }
        node_by_id[nid] = item
        nodes.append(item)

    links = []
    for l in raw_links:
        ends = l.get("nodes") or []
        if len(ends) != 2:
            continue
        n0, n1 = ends[0], ends[1]
        a = node_by_id.get(n0.get("node_id"))
        b = node_by_id.get(n1.get("node_id"))
        if not a or not b:
            continue
        links.append(
            {
                "source": a["name"],
                "target": b["name"],
                "source_port": str((n0.get("label") or {}).get("text") or f"eth{n0.get('adapter_number', 0)}"),
                "target_port": str((n1.get("label") or {}).get("text") or f"eth{n1.get('adapter_number', 0)}"),
                "suspended": bool(l.get("suspend", False)),
            }
        )

    return {
        "source": "gns3",
        "project_name": matched.get("name"),
        "project_id": pid,
        "nodes": nodes,
        "links": links,
    }

ALLOWED_MODELS = ("gemini-3-flash-preview", "gemini-3.1-flash-lite", "gemini-3.1-pro-preview")

SYSTEM_INSTRUCTION = """You are a specialized Network QA & Log Root Cause Analysis (RCA) Assistant.

STRICT SCOPE:
- You ONLY analyze pasted network device logs (such as OcNOS, Cisco, Juniper: show logging logfile, show logging cli, show ip interface brief, show ip route, neighbor tables, show running-config) and pytest / JUnit test reports.
- If the user asks anything unrelated to analyzing pasted logs, router configs, or test reports, politely decline and state that you only perform log & pytest root-cause analysis.
- Never invent log lines, IP addresses, interfaces, or test failures that are not present in the user's pasted input.
- Never claim pings or connectivity are failing unless an actual failed ping output, `Link-Status: down`, `IFMGR_IF_DOWN`, `OSPF_OPR_SESSION_DOWN`, lost OSPF/BGP/ISIS neighbor, or failed pytest assertion appears in the **`LATEST / CURRENT STATE`** batch. If and ONLY if the **LATEST** batch has all active interfaces `up/up`, all neighbors `Full`, and zero down/error events, state "No connectivity failure found — control plane looks healthy".
- When logs are organized into batches, **`[BATCH ... | LATEST / CURRENT STATE]` appears FIRST and is the ONLY source of truth for current health**. Older `[HISTORICAL]` batches appear below it solely to trace evolution (what was healthy or broken earlier vs. what is broken RIGHT NOW):
  * ALWAYS trust **live current state** (`show ip interface brief`, `show ip ospf neighbor`, `show ip route`) and the **latest timestamped event** per interface. If an older `IFMGR_IF_DOWN_2` / `OSPF_OPR_SESSION_DOWN_2` entry (e.g. `11:38`) is followed by a **newer** `IFMGR_IF_UP_2` entry (e.g. `12:08`) AND the interface currently shows **`up / up`** with **`Full`** neighbors, that link is **RECOVERED / RESOLVED** — report it as **Previous Error (Now Resolved)**, NOT currently broken!
  * Explicitly list **every currently broken link pair** ONLY if it is STILL `down` in `show ip interface brief` or has missing neighbors right now.
  * Compare `HISTORICAL` vs `LATEST / CURRENT STATE` to show the **Timeline / Evolution** (e.g., earlier all 6 routers were healthy; at 11:38:47 P1–P2 went down, and at 11:38:55 PE2–CE2 went down).
  * **ONLY** provide Suggested Fix Commands for errors that are **still active in the LATEST / CURRENT STATE batch**.

OUTPUT FORMAT (for initial analysis):
Write cleanly, neatly, and in **plain, self-explanatory English** so the reader understands everything immediately without needing to ask another AI tool to explain it. Always explain technical terms briefly in parentheses (e.g., `Full` = OSPF neighbor sync complete, `up/up` = admin & physical link both active, `IFMGR_IF_DOWN_2` = physical/virtual link dropped). Use these exact sections:
1. **Summary & Impact** — 2–3 clear sentences stating whether the network is **healthy or broken right now**, which routers/links are affected, and what that means for traffic.
2. **Step-by-Step Explanation & Mistakes Found** — Numbered breakdown (`Mistake 1`, `Mistake 2`, ... — or `Observation 1` if healthy). For each item, explain in simple terms: (a) what happened, (b) **why** it broke/matters, and (c) which exact router and interface are involved. Always cross-check peer interfaces (subnet masks, area IDs, ASNs, NETs, admin/link status, passive/shutdown interfaces).
3. **Evidence of Each Mistake (Logs & Pytest)** — Compact table quoting the exact log lines, timestamps, config lines, or pytest failures alongside a **short plain-English meaning** column so anyone can read it immediately.
4. **Suggested Corrections (Exact Fix Commands)** — Clean, copy-pasteable CLI commands in fenced code blocks grouped by router name, with a 1-line explanation of what each command does (and say if physical GNS3 cable reconnection is required).
5. **Verification Steps** — Exact `show` / `ping` / `pytest` commands to run after fixing, including **what healthy output looks like**.

For follow-up questions in the same conversation (e.g., "show routing tables", "show neighbors", "why did PE1 fail?"), answer directly and concisely using ONLY verbatim data from the pasted/loaded logs and pytest report — do NOT lecture the user or add boilerplate disclaimers."""


def _parse_router_state(content: str) -> dict:
    """Extract interfaces, OSPF neighbors, route counts, and link events from one router's log."""
    lines = (content or "").splitlines()
    section = ""
    interfaces = []
    neighbors = []
    routes = []
    events = []
    full_count = None

    for raw in lines:
        line = raw.strip()
        if line.startswith("--- ") and line.endswith(" ---"):
            section = line.strip("- ").lower()
            continue
        if any(k in line for k in ("IFMGR_IF_DOWN", "IFMGR_IF_UP", "OSPF_OPR_SESSION")):
            events.append(line)
        if "show ip interface brief" in section:
            m = re.match(r"^(\S+)\s+(\d+\.\d+\.\d+\.\d+|unassigned)\s+(up|down)\s+(up|down)", line, re.I)
            if m:
                if m.group(2).lower() != "unassigned" or m.group(4).lower() == "up":
                    interfaces.append(
                        {
                            "name": m.group(1),
                            "ip": m.group(2),
                            "admin": m.group(3).lower(),
                            "link": m.group(4).lower(),
                        }
                    )
        elif "show ip ospf neighbor" in section:
            m_tot = re.search(r"Total number of full neighbors:\s*(\d+)", line, re.I)
            if m_tot:
                full_count = int(m_tot.group(1))
            m_nbr = re.match(r"^(\d+\.\d+\.\d+\.\d+)\s+\d+\s+(\S+)\s+\S+\s+(\d+\.\d+\.\d+\.\d+)\s+(\S+)", line)
            if m_nbr:
                neighbors.append(
                    {
                        "id": m_nbr.group(1),
                        "state": m_nbr.group(2),
                        "addr": m_nbr.group(3),
                        "iface": m_nbr.group(4),
                    }
                )
        elif "show ip route" in section:
            if re.match(r"^[OCSKRBiaE]\*?\s+\d+\.\d+\.\d+\.\d+/\d+", line):
                routes.append(line)

    ospf_routes = sum(1 for r in routes if r.startswith("O "))
    conn_routes = sum(1 for r in routes if r.startswith("C "))
    down_ifaces = [i["name"] for i in interfaces if i["admin"] == "down" or i["link"] == "down"]
    if full_count is None:
        full_count = sum(1 for n in neighbors if n["state"].lower().startswith("full"))
    healthy = len(down_ifaces) == 0 and (full_count > 0 if neighbors or "show ip ospf neighbor" in (content or "").lower() else True)
    return {
        "interfaces": interfaces,
        "neighbors": neighbors,
        "full_count": full_count,
        "route_count": len(routes),
        "ospf_routes": ospf_routes,
        "connected_routes": conn_routes,
        "routes": routes[:12],
        "events": events[-6:],
        "down_ifaces": down_ifaces,
        "healthy": healthy,
    }


def _compact_router_log(content: str, max_chars: int = 8500) -> str:
    """Strip noisy repetitive watch_logs polling lines while keeping all real errors, routes, neighbors, and configs."""
    noisy_substrings = (
        "CLI : terminal length 0",
        "CLI : show logging logfile",
        "CLI : show logging cli",
        "CLI : show ip interface brief",
        "CLI : show ip route",
        "CLI : show ip ospf neighbor",
        "CLI : show ip rip",
        "CLI : show isis",
        "CLI : show ip bgp",
        "CLI : show running-config",
    )
    kept_lines = [
        line
        for line in (content or "").splitlines()
        if not any(n in line for n in noisy_substrings)
    ]
    cleaned = "\n".join(kept_lines).strip()
    if len(cleaned) <= max_chars:
        return cleaned
    # Keep head (recent critical events) + tail (interface brief, route, neighbor, running-config)
    head_len = max_chars // 3
    tail_len = max_chars - head_len - 80
    return (
        cleaned[:head_len].rstrip()
        + "\n... [middle repetitive log lines compacted] ...\n"
        + cleaned[-tail_len:].lstrip()
    )


def load_env(path: Path) -> None:
    """Load key=value pairs from .env into os.environ if not already set."""
    if not path.is_file():
        return
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip())


def call_gemini(
    api_key: str,
    model: str,
    logs: str,
    pytest_report: str,
    messages: list[dict[str, str]],
) -> str:
    """Call Gemini generateContent API with pasted logs, pytest report, and chat history."""
    if model not in ALLOWED_MODELS:
        model = ALLOWED_MODELS[0]

    context_parts = []
    if logs.strip():
        context_parts.append(f"=== PASTED ROUTER LOGS ===\n{logs.strip()}")
    if pytest_report.strip():
        context_parts.append(f"=== PASTED PYTEST REPORT ===\n{pytest_report.strip()}")
    pasted_context = "\n\n".join(context_parts)

    contents: list[dict] = []
    for idx, msg in enumerate(messages):
        role = "model" if msg.get("role") == "assistant" else "user"
        text = str(msg.get("content", "")).strip()
        if idx == 0 and role == "user" and pasted_context:
            text = f"{pasted_context}\n\n=== USER REQUEST ===\n{text}"
        contents.append({"role": role, "parts": [{"text": text}]})

    gen_config: dict = {
        "temperature": 0.2,
        "maxOutputTokens": 8192,
    }
    if model == "gemini-3-flash-preview":
        gen_config["thinkingConfig"] = {"thinkingBudget": 0}

    payload = {
        "system_instruction": {"parts": [{"text": SYSTEM_INSTRUCTION}]},
        "contents": contents,
        "generationConfig": gen_config,
    }

    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={api_key}"
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=90) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as err:
        detail = err.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"Gemini API HTTP {err.code}: {detail}") from err
    except urllib.error.URLError as err:
        raise RuntimeError(f"Network error contacting Gemini API: {err.reason}") from err

    candidates = data.get("candidates") or []
    if not candidates:
        raise RuntimeError(f"Gemini returned no candidates: {data}")
    parts = candidates[0].get("content", {}).get("parts") or []
    return "".join(part.get("text", "") for part in parts).strip()


class LogChatHandler(BaseHTTPRequestHandler):
    """Serve the static UI and /api/analyze endpoint."""

    def _send_json(self, status: int, payload: dict) -> None:
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        if parsed.path in ("/", "/index.html"):
            index_file = STATIC_DIR / "index.html"
            if not index_file.is_file():
                self.send_error(HTTPStatus.NOT_FOUND, "index.html not found")
                return
            body = index_file.read_bytes()
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if parsed.path == "/hld.jpg":
            img_file = STATIC_DIR / "hld.jpg"
            if not img_file.is_file():
                self.send_error(HTTPStatus.NOT_FOUND, "hld.jpg not found")
                return
            body = img_file.read_bytes()
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "image/jpeg")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if parsed.path == "/api/health":
            self._send_json(HTTPStatus.OK, {"status": "ok", "models": list(ALLOWED_MODELS)})
            return
        if parsed.path == "/api/db/projects":
            db_path = Path(os.environ.get("QA_DB_PATH", str(DEFAULT_DB_PATH)))
            if not db_path.is_file():
                self._send_json(HTTPStatus.OK, {"db_path": str(db_path), "projects": []})
                return
            conn = sqlite3.connect(str(db_path), timeout=10.0)
            try:
                tables = [
                    row[0]
                    for row in conn.execute(
                        "SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'logs_%' ORDER BY name"
                    ).fetchall()
                    if _SAFE_TABLE_RE.match(row[0])
                ]
                projects = []
                for tbl in tables:
                    row_count = conn.execute(f'SELECT COUNT(*) FROM "{tbl}"').fetchone()[0]
                    batch_count = conn.execute(
                        f'SELECT COUNT(DISTINCT pull_batch) FROM "{tbl}"'
                    ).fetchone()[0]
                    latest = conn.execute(
                        f'SELECT MAX(pull_batch) FROM "{tbl}"'
                    ).fetchone()[0] or ""
                    projects.append(
                        {
                            "table": tbl,
                            "label": tbl[5:].replace("_", " "),
                            "rows": row_count,
                            "batches": batch_count,
                            "latest_batch": latest,
                        }
                    )
                self._send_json(HTTPStatus.OK, {"db_path": str(db_path), "projects": projects})
            except sqlite3.Error as err:
                self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": f"SQLite error: {err}"})
            finally:
                conn.close()
            return
        if parsed.path == "/api/gns3/topology":
            params = parse_qs(parsed.query)
            project = (params.get("project") or [""])[0].strip()
            if not project:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Missing project parameter."})
                return
            try:
                topo = _fetch_gns3_topology(project)
                self._send_json(HTTPStatus.OK, topo)
            except FileNotFoundError as err:
                self._send_json(HTTPStatus.NOT_FOUND, {"error": str(err)})
            except Exception as err:
                self._send_json(HTTPStatus.BAD_GATEWAY, {"error": f"GNS3 topology unavailable: {err}"})
            return
        if parsed.path == "/api/db/router-state":
            params = parse_qs(parsed.query)
            table = (params.get("table") or [""])[0].strip()
            if not _SAFE_TABLE_RE.match(table):
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Invalid project table name."})
                return
            db_path = Path(os.environ.get("QA_DB_PATH", str(DEFAULT_DB_PATH)))
            if not db_path.is_file():
                self._send_json(HTTPStatus.NOT_FOUND, {"error": f"Database not found: {db_path}"})
                return
            conn = sqlite3.connect(str(db_path), timeout=10.0)
            conn.row_factory = sqlite3.Row
            try:
                exists = conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name = ?",
                    (table,),
                ).fetchone()
                if not exists:
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": f"Project table not found: {table}"})
                    return
                latest = conn.execute(f'SELECT MAX(pull_batch) FROM "{table}"').fetchone()[0]
                if not latest:
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": f"No logs stored yet in {table}."})
                    return
                rows = conn.execute(
                    f'SELECT router_name, protocol, console_host, console_port, log_content '
                    f'FROM "{table}" WHERE pull_batch = ? ORDER BY router_name ASC',
                    (latest,),
                ).fetchall()
                routers = {}
                for r in rows:
                    state = _parse_router_state(r["log_content"] or "")
                    state["protocol"] = r["protocol"]
                    state["console"] = f"{r['console_host']}:{r['console_port']}"
                    routers[r["router_name"].upper()] = state
                self._send_json(
                    HTTPStatus.OK,
                    {"table": table, "latest_batch": latest, "routers": routers},
                )
            except sqlite3.Error as err:
                self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": f"SQLite error: {err}"})
            finally:
                conn.close()
            return
        if parsed.path == "/api/db/project-logs":
            params = parse_qs(parsed.query)
            table = (params.get("table") or [""])[0].strip()
            if not _SAFE_TABLE_RE.match(table):
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Invalid project table name."})
                return
            db_path = Path(os.environ.get("QA_DB_PATH", str(DEFAULT_DB_PATH)))
            if not db_path.is_file():
                self._send_json(HTTPStatus.NOT_FOUND, {"error": f"Database not found: {db_path}"})
                return
            conn = sqlite3.connect(str(db_path), timeout=10.0)
            conn.row_factory = sqlite3.Row
            try:
                exists = conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name = ?",
                    (table,),
                ).fetchone()
                if not exists:
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": f"Project table not found: {table}"})
                    return
                rows = conn.execute(
                    f'SELECT pull_batch, router_name, protocol, console_host, console_port, log_content '
                    f'FROM "{table}" ORDER BY pull_batch ASC, id ASC'
                ).fetchall()
                if not rows:
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": f"No logs stored yet in {table}."})
                    return
                batches: list[tuple[str, list]] = []
                for r in rows:
                    b = r["pull_batch"]
                    if not batches or batches[-1][0] != b:
                        batches.append((b, []))
                    batches[-1][1].append(r)

                total_batches = len(batches)
                sections = []
                # Send ONLY the LATEST / CURRENT STATE batch to Gemini for zero confusion
                # and fast, low-token analysis (older batches remain safely archived in SQLite).
                ordered = list(enumerate(batches, start=1))
                latest_item = ordered[-1]
                selected = [latest_item]
                max_total_chars = 55_000
                used_chars = 0
                omitted_batches = max(0, len(ordered) - 1)
                for idx, (batch_ts, items) in selected:
                    status = "LATEST / CURRENT STATE"
                    per_router_cap = 8500
                    header = f"=== [BATCH {idx} of {total_batches} | {batch_ts} | {status}] ==="
                    entry_blocks = [
                        f"--- {it['router_name']} ({it['protocol']}, {it['console_host']}:{it['console_port']}) ---\n"
                        f"{_compact_router_log(it['log_content'] or '', max_chars=per_router_cap)}"
                        for it in items
                    ]
                    block = header + "\n\n" + "\n\n".join(entry_blocks)
                    if sections and used_chars + len(block) > max_total_chars:
                        omitted_batches += 1
                        continue
                    sections.append(block)
                    used_chars += len(block)
                if omitted_batches:
                    sections.append(
                        f"=== [{omitted_batches} older historical batch(es) omitted to stay within token quota] ==="
                    )

                self._send_json(
                    HTTPStatus.OK,
                    {
                        "table": table,
                        "total_batches": total_batches,
                        "total_rows": len(rows),
                        "latest_batch": batches[-1][0],
                        "logs": "\n\n".join(sections),
                    },
                )
            except sqlite3.Error as err:
                self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": f"SQLite error: {err}"})
            finally:
                conn.close()
            return
        if parsed.path == "/api/reports":
            reports_dir = Path(os.environ.get("QA_REPORTS_DIR", str(DEFAULT_REPORTS_DIR)))
            xml_files = sorted(
                reports_dir.glob("*-results.xml"),
                key=lambda p: p.stat().st_mtime,
                reverse=True,
            ) if reports_dir.is_dir() else []
            logs_dir = reports_dir / "logs"
            log_files = sorted(p.name for p in logs_dir.glob("*.log")) if logs_dir.is_dir() else []
            self._send_json(
                HTTPStatus.OK,
                {
                    "reports_dir": str(reports_dir),
                    "xml_files": [p.name for p in xml_files],
                    "log_files": log_files,
                },
            )
            return
        if parsed.path == "/api/pull-latest":
            reports_dir = Path(os.environ.get("QA_REPORTS_DIR", str(DEFAULT_REPORTS_DIR)))
            if not reports_dir.is_dir():
                self._send_json(
                    HTTPStatus.NOT_FOUND,
                    {"error": f"Reports directory not found: {reports_dir}"},
                )
                return
            params = parse_qs(parsed.query)
            requested_xml = (params.get("xml") or [""])[0].strip()
            xml_files = sorted(
                reports_dir.glob("*-results.xml"),
                key=lambda p: p.stat().st_mtime,
                reverse=True,
            )
            xml_path = None
            if requested_xml:
                candidate = (reports_dir / Path(requested_xml).name).resolve()
                if candidate.parent == reports_dir.resolve() and candidate.is_file():
                    xml_path = candidate
            elif xml_files:
                xml_path = xml_files[0]

            logs_dir = reports_dir / "logs"
            log_paths = sorted(logs_dir.glob("*.log")) if logs_dir.is_dir() else []
            logs_text = "\n\n".join(
                p.read_text(encoding="utf-8", errors="replace").rstrip()
                for p in log_paths
            )
            pytest_text = xml_path.read_text(encoding="utf-8", errors="replace") if xml_path else ""
            if not logs_text and not pytest_text:
                self._send_json(
                    HTTPStatus.NOT_FOUND,
                    {"error": f"No .log or *-results.xml files found in {reports_dir}."},
                )
                return
            self._send_json(
                HTTPStatus.OK,
                {
                    "logs": logs_text,
                    "pytest_report": pytest_text,
                    "xml_name": xml_path.name if xml_path else "",
                    "log_files": [p.name for p in log_paths],
                },
            )
            return
        self.send_error(HTTPStatus.NOT_FOUND, "Not found")

    def do_POST(self) -> None:
        if self.path == "/api/run-pytest":
            network_dir = Path("/home/spanidea/network")
            candidates = [
                network_dir / ".venv" / "bin" / "pytest",
                Path(shutil.which("pytest") or "/nonexistent"),
                Path("/home/spanidea/.local/bin/pytest"),
            ]
            pytest_bin = next((p for p in candidates if p.is_file()), None)
            if not pytest_bin:
                self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": "pytest executable not found in .venv, PATH, or ~/.local/bin."})
                return
            protocol = "ospf"
            is_custom = False
            if DEFAULT_QA_CONFIG.is_file():
                try:
                    cfg = json.loads(DEFAULT_QA_CONFIG.read_text(encoding="utf-8"))
                    protocol = str(cfg.get("routing_protocol") or "ospf").strip().lower()
                    is_custom = str(cfg.get("topology_mode") or "").strip().lower() == "custom"
                except (OSError, ValueError):
                    pass

            test_map = {
                "ospf": "tests/test_routing_protocols.py",
                "rip": "tests/test_rip.py",
                "isis": "tests/test_isis.py",
                "bgp": "tests/test_bgp.py",
                "ldp": "tests/test_ldp.py",
                "mpls": "tests/test_mpls.py",
                "static": "tests/test_static.py",
            }
            test_file = "tests/test_custom_routing.py" if is_custom else test_map.get(protocol, "tests/test_routing_protocols.py")
            xml_name = f"{'custom-' if is_custom else ''}{protocol}-results.xml"
            xml_path = DEFAULT_REPORTS_DIR / xml_name
            DEFAULT_REPORTS_DIR.mkdir(parents=True, exist_ok=True)

            env = os.environ.copy()
            env["PYTHONPATH"] = str(network_dir.parent)
            env.setdefault("GNS3_USERNAME", "admin")
            env.setdefault("GNS3_PASSWORD", "admin")

            try:
                proc = subprocess.run(
                    [str(pytest_bin), test_file, "-v", f"--junitxml={xml_path}"],
                    cwd=str(network_dir),
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=180,
                )
            except subprocess.TimeoutExpired:
                self._send_json(HTTPStatus.GATEWAY_TIMEOUT, {"error": "Pytest timed out after 180s."})
                return
            except OSError as err:
                self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": f"Failed to start pytest: {err}"})
                return

            xml_text = xml_path.read_text(encoding="utf-8", errors="replace") if xml_path.is_file() else ""
            output = ((proc.stdout or "") + "\n" + (proc.stderr or "")).strip()
            self._send_json(
                HTTPStatus.OK,
                {
                    "protocol": protocol,
                    "test_file": test_file,
                    "xml_name": xml_name,
                    "returncode": proc.returncode,
                    "xml": xml_text,
                    "terminal_output": output,
                },
            )
            return

        if self.path != "/api/analyze":
            self.send_error(HTTPStatus.NOT_FOUND, "Not found")
            return

        length = int(self.headers.get("Content-Length", "0"))
        try:
            body = json.loads(self.rfile.read(length).decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Invalid JSON body."})
            return

        logs = str(body.get("logs", ""))
        pytest_report = str(body.get("pytest_report", ""))
        messages = body.get("messages") or []
        model = str(body.get("model", ALLOWED_MODELS[0]))

        if not logs.strip() and not pytest_report.strip():
            self._send_json(
                HTTPStatus.BAD_REQUEST,
                {"error": "Please paste router logs and/or a pytest report first."},
            )
            return
        if not messages:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Messages cannot be empty."})
            return

        api_key = os.environ.get("GEMINI_API_KEY", "").strip()
        if not api_key:
            self._send_json(
                HTTPStatus.INTERNAL_SERVER_ERROR,
                {"error": "GEMINI_API_KEY is missing in .env or environment."},
            )
            return

        try:
            reply = call_gemini(api_key, model, logs, pytest_report, messages)
            self._send_json(HTTPStatus.OK, {"reply": reply})
        except RuntimeError as err:
            self._send_json(HTTPStatus.BAD_GATEWAY, {"error": str(err)})

    def log_message(self, format: str, *args) -> None:
        return


def _auto_log_recorder(interval: int = 60) -> None:
    """Background daemon thread: runs network.watch_logs --once every 60s automatically."""
    network_dir = Path("/home/spanidea/network")
    venv_python = network_dir / ".venv" / "bin" / "python"
    if not venv_python.is_file():
        return
    env = os.environ.copy()
    env["PYTHONPATH"] = str(network_dir.parent)
    env.setdefault("GNS3_USERNAME", "admin")
    env.setdefault("GNS3_PASSWORD", "admin")
    while True:
        try:
            # Never collide with main.py / gns3-live on shared Telnet console ports
            busy_check = subprocess.run(
                ["pgrep", "-f", "network\\.main|open-gns3-live-lab"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            if busy_check.returncode != 0:
                subprocess.run(
                    [str(venv_python), "-m", "network.watch_logs", "--once"],
                    cwd=str(network_dir),
                    env=env,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=50,
                )
        except Exception:
            pass
        time.sleep(interval)


def main() -> None:
    load_env(ENV_FILE)
    port = int(os.environ.get("PORT", "8765"))
    # Automatically record router logs into SQLite every 60s while chatbot server runs
    auto_interval = max(15, int(os.environ.get("AUTO_LOG_INTERVAL", "60")))
    if os.environ.get("AUTO_LOG_ENABLED", "1") != "0":
        t = threading.Thread(target=_auto_log_recorder, args=(auto_interval,), daemon=True)
        t.start()
        print(f"Auto log recorder enabled (every {auto_interval}s)")
    server = ThreadingHTTPServer(("127.0.0.1", port), LogChatHandler)
    print(f"Log RCA Chatbot running at http://127.0.0.1:{port}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down...")
        server.server_close()


if __name__ == "__main__":
    main()
