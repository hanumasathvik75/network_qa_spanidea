# Network QA Automation & LogRCA AI

An end-to-end **Network QA Automation, Telemetry Archiving & AI Root-Cause Analysis (RCA)** platform for **GNS3 v3 + OcNOS** virtual router labs.

It automates topology provisioning, multi-protocol configuration (OSPF, RIP, IS-IS, BGP, LDP, MPLS, Static), live `pytest` + PDF reporting, continuous **60-second SQLite log archiving**, deterministic router state parsing, exact GNS3 topology visualization, and plain-English **Gemini AI** diagnostics inside a company-style NOC dashboard.

![Network QA Automation & LogRCA AI — HLD v3.0](log_rca_chatbot/static/hld.jpg)

---

## Key Features

### 1. Network QA Automation (`/home/spanidea/network`)
- **Multi-Protocol Support**: Standard 6-router labs (`CE1–PE1–P1–P2–PE2–CE2`) and custom topologies (`R1–Rn`, ring, mesh, branch) across **OSPF, RIP, IS-IS, BGP, LDP, MPLS, and Static** routing.
- **Automated Orchestration (`main.py`)**: Connects to the **GNS3 v3 REST API**, pushes configs via Telnet consoles, waits for convergence, launches automated `pytest` + PDF report terminals (`gnome-terminal`), and opens the interactive log viewer (`show_router.py`).
- **Live Log Archiving (`log_archive_db.py` & `watch_logs.py`)**: Stores per-project logs in **SQLite (WAL mode)** under `logs_<project_name>` tables with UTC batch timestamps and SHA-256 deduplication.

### 2. LogRCA AI & NOC Dashboard (`log_rca_chatbot/`)
- **Zero-Dependency Backend (`server.py`)**: Pure Python stdlib `ThreadingHTTPServer` bound safely to `127.0.0.1:8765`.
- **Built-in 60s Auto Log Recorder**: Runs automatically in a background daemon thread while the server is up, pausing automatically when `main.py` / `gns3-live` is actively configuring routers to avoid Telnet console collisions.
- **Token-Safe Log Compaction**: Strips repetitive polling noise while preserving all `IFMGR_IF_DOWN/UP`, `OSPF_OPR_SESSION`, `show ip interface brief`, `show ip route`, `show ip ospf neighbor`, and `show running-config` outputs.
- **Plain-English Gemini AI RCA**: Uses `thinkingBudget: 0` (prevents truncation), explains technical terms clearly, separates **resolved historical flaps** from **active faults**, and renders copy-pasteable CLI fix commands inline per router.
- **Exact GNS3 Topology View**: Fetches real `x,y` coordinates, node status, and links directly from GNS3 v3 — draws **broken-link arrows + `×` markers** powered deterministically by `/api/db/router-state` (zero guessing).
- **Interactive Router Inspector Drawer**: Click any router node in the topology to inspect live interfaces, OSPF neighbors, route counts, and link events straight from SQLite (**zero Gemini quota used**).
- **One-Click `Run Pytest` & `Analyze`**: Executes the matching `pytest` suite (`ospf`, `rip`, `isis`, `bgp`, `ldp`, `mpls`, `static`, or `custom`), updates the **Network Health Speedometer**, and attaches the JUnit XML report for AI correlation.
- **Company-Grade UI**: Full-width console behind **`Enable Logs`**, **Dark / Light theme** toggle, health/latency speedometers, Confidence ring, Markdown export, and downloadable **HLD v3.0** diagram.

---

## Quick Start

### Prerequisites
- Python 3.10+ with `/home/spanidea/network/.venv`
- GNS3 v3 Controller running on `http://127.0.0.1:3080`
- A Gemini API key in `log_rca_chatbot/.env`:
  ```env
  GEMINI_API_KEY=your_api_key_here
  PORT=8765
  ```

### Launch the Platform
Open a terminal (`Ctrl+Alt+T`):

```bash
# Tab 1: Launch GNS3 live lab & QA automation
gns3-live

# Tab 2: Start LogRCA AI Chatbot + 60s auto-recorder and open browser
start-chat
```

Or run the servers manually:

```bash
# Start LogRCA AI Chatbot (http://127.0.0.1:8765)
/home/spanidea/network/.venv/bin/python /home/spanidea/network/log_rca_chatbot/server.py

# Optional standalone 60s log watcher
PYTHONPATH=/home/spanidea /home/spanidea/network/.venv/bin/python -m network.watch_logs --interval 60
```

> **Note:** Open `http://127.0.0.1:8765` (HTTP, not HTTPS).

---

## LogRCA API Endpoints

| Method | Endpoint | Description |
| :--- | :--- | :--- |
| `GET` | `/api/health` | Server health & allowed Gemini models |
| `GET` | `/api/db/projects` | List all `logs_<project>` tables in `router_logs.db` |
| `GET` | `/api/db/project-logs?table=...` | Return compacted latest batch for a project |
| `GET` | `/api/db/router-state?table=...` | Deterministic live parsed state per router (interfaces, neighbors, routes, events) |
| `GET` | `/api/gns3/topology?project=...` | Live GNS3 v3 nodes (`x,y`, status) & links |
| `POST` | `/api/run-pytest` | Execute active protocol's `pytest` suite & return JUnit XML |
| `POST` | `/api/analyze` | Run Gemini AI root-cause analysis on logs & pytest report |
| `GET` | `/hld.jpg` | Serve the downloadable HLD v3.0 architecture diagram |

---

## SQLite Log Archive Schema

Database path: `reports/router_logs.db` (ignored by Git, WAL mode enabled).

Each GNS3 project gets its own table: `logs_<project_name>`.

| Column | Type | Purpose |
| :--- | :--- | :--- |
| `id` | `INTEGER PRIMARY KEY AUTOINCREMENT` | Row ID |
| `pull_batch` | `TEXT NOT NULL` | UTC ISO timestamp of log pull |
| `router_name` | `TEXT NOT NULL` | Router hostname (`CE1`, `PE1`, `R1`, etc.) |
| `protocol` | `TEXT NOT NULL` | Active routing protocol (`ospf`, `bgp`, etc.) |
| `console_host` | `TEXT NOT NULL` | Telnet console host |
| `console_port` | `INTEGER NOT NULL` | Telnet console port |
| `content_hash` | `TEXT NOT NULL` | SHA-256 hash for deduplication |
| `log_content` | `TEXT NOT NULL` | Captured CLI logs & `show` outputs |

---

## Repository Structure

```text
network/
├── api/                     # GNS3 v3 HTTP client
├── configs/                 # Router configs (ospf, rip, isis, bgp, ldp, mpls, static)
├── managers/                # Topology, template, and router config managers
├── models/                  # Data models
├── tests/                   # Pytest suites for standard & custom topologies
├── utils/                   # Shared helpers & validators
├── log_rca_chatbot/
│   ├── server.py            # Zero-dependency LogRCA backend & 60s auto recorder
│   └── static/
│       ├── index.html       # Enterprise NOC Dashboard UI
│       └── hld.jpg          # HLD v3.0 system architecture diagram
├── main.py                  # Interactive QA orchestration launcher
├── show_router.py           # Live router inspector, log viewer & fault/retest popups
├── log_archive_db.py        # Per-project SQLite (WAL) log archive
├── watch_logs.py            # Background log polling daemon
├── generate_report.py       # JUnit XML → PDF report generator
└── qa_config.json           # Active project & lab configuration
```

---

## Security Notes
- `.env`, `log_rca_chatbot/.env`, `reports/*.db*`, `reports/logs/`, `reports/*.xml`, and `reports/*.pdf` are excluded via `.gitignore`.
- The chatbot binds strictly to `127.0.0.1` for local development.
- For production/shared use, move GNS3 credentials into `.env`, rotate API keys periodically, and place the server behind HTTPS & authentication.
