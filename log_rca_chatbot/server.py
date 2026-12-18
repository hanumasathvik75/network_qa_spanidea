"""Standalone Log & Pytest Root Cause Analysis Chatbot powered by Gemini."""

from __future__ import annotations

import json
import os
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

ALLOWED_MODELS = ("gemini-3-flash-preview", "gemini-3.1-flash-lite", "gemini-3.1-pro-preview")

SYSTEM_INSTRUCTION = """You are a specialized Network QA & Log Root Cause Analysis (RCA) Assistant.

STRICT SCOPE:
- You ONLY analyze pasted network device logs (such as OcNOS, Cisco, Juniper: show logging logfile, show logging cli, show ip interface brief, show ip route, neighbor tables, show running-config) and pytest / JUnit test reports.
- If the user asks anything unrelated to analyzing pasted logs, router configs, or test reports, politely decline and state that you only perform log & pytest root-cause analysis.
- Never invent log lines, IP addresses, interfaces, or test failures that are not present in the user's pasted input.

OUTPUT FORMAT (for initial analysis):
1. **Summary & Impact** — 1–2 sentences stating what failed, which routers/links are affected, and whether it is a configuration issue, protocol issue, or link/hardware issue.
2. **Root Cause Analysis** — Exact technical reason why it failed. Always cross-check peer interfaces (e.g., subnet masks like /29 vs /30, area IDs, ASNs, NETs, admin/link status, passive/shutdown interfaces) and cite exact timestamps, CLI history entries, or config lines.
3. **Evidence (Logs & Pytest)** — Bullet list or compact table mapping symptoms across routers and correlating them with pytest failures.
4. **Exact Fix Commands** — Clean, copy-pasteable CLI commands grouped by router name.
5. **Verification Steps** — Commands / tests to run after applying the fix to confirm full recovery.

For follow-up questions in the same conversation, answer concisely and directly based on the pasted logs and pytest report."""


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

    payload = {
        "system_instruction": {"parts": [{"text": SYSTEM_INSTRUCTION}]},
        "contents": contents,
        "generationConfig": {
            "temperature": 0.2,
            "maxOutputTokens": 4096,
        },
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
        if parsed.path == "/api/health":
            self._send_json(HTTPStatus.OK, {"status": "ok", "models": list(ALLOWED_MODELS)})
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


def main() -> None:
    load_env(ENV_FILE)
    port = int(os.environ.get("PORT", "8765"))
    server = ThreadingHTTPServer(("127.0.0.1", port), LogChatHandler)
    print(f"Log RCA Chatbot running at http://127.0.0.1:{port}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down...")
        server.server_close()


if __name__ == "__main__":
    main()
