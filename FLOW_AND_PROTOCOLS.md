# Network QA Automation — End-to-End Flow, Pytest & Logging Reference

## 1. End-to-End Execution Flow (`main.py` / `gns3-live`)
1. **Launch GNS3 & Build Topology**
   - Connects to the GNS3 v3 controller, opens the project in the GNS3 desktop GUI, and creates/validates the 6 routers (`CE1`, `PE1`, `P1`, `P2`, `PE2`, `CE2`) and 5 links.
   - Validates and saves the address plan in `interface_addresses.json` and `qa_config.json`.
2. **Parallel Router Configuration + Auto-Logging (`RouterConfigManager.apply_parallel`)**
   - Opens 6 positioned `xterm` windows (3 top: `CE1`, `PE1`, `P1`; 3 bottom: `P2`, `PE2`, `CE2`) leaving the middle GNS3 diagram visible.
   - Automatically enables OcNOS file logging (`logging logfile ocnoslog 6` and `logging cli`) before `commit` on every router, regardless of protocol.
   - Streams all CLI commands and `show ip interface brief` live, then closes each `xterm` window as it finishes.
3. **Pre-Pytest Router Inspector (`show_router.py --menu`)**
   - Pops open the `GNS3 Router Inspector` window:
     - `1`–`6`: Inspect `CE1`, `PE1`, `P1`, `P2`, `PE2`, `CE2` (`show ip interface brief`, `show ip route`, protocol neighbors/tables, `show running-config`).
     - `8`: Show all 6 router configurations.
     - `7`: Continue to `pytest`.
4. **Convergence Wait, Pytest & PDF Report**
   - Waits up to 60s for `ospf`/`rip` route convergence.
   - Opens the `Pytest & Report` window, runs `pytest` with `--junitxml=reports/<protocol>-results.xml`, generates `reports/<protocol>-results.pdf` via `network.generate_report`, and opens the PDF.
5. **Post-Pytest Log Collection & Viewer (`show_router.py --logs`)**
   - Collects `show logging logfile` and `show logging cli` from all 6 routers into `reports/logs/<ROUTER>.log`.
   - Pops open `GNS3 Router Log Viewer` (`1`–`6` per router, `8` all logs, `Enter` to close).

---

## 2. Protocol Support Status (Pytest & Logging)

| Protocol | Config Dir | Auto-Logging (`ocnoslog 6` + `cli`) | Pytest Suite | Status |
| :--- | :--- | :--- | :--- | :--- |
| `ospf` | `configs/ospf/` | Enabled in `apply_parallel()` | `tests/test_routing_protocols.py` | Ready (45/45 passing) |
| `rip` | `configs/rip/` | Enabled in `apply_parallel()` | `tests/test_rip.py` | Ready (50/50 passing) |
| `bgp` | `configs/bgp/` | Enabled in `apply_parallel()` | Pending (`tests/test_bgp.py`) | Configs ready; tests next |
| `isis` | `configs/isis/` | Enabled in `apply_parallel()` | Pending (`tests/test_isis.py`) | Configs ready; tests next |
| `static` | `configs/static/` | Enabled in `apply_parallel()` | Pending (`tests/test_static.py`) | Configs ready; tests next |
| `mpls` | `configs/mpls/` | Enabled in `apply_parallel()` | Pending (`tests/test_mpls.py`) | Configs ready; tests next |
| `ldp` | `configs/ldp/` | Enabled in `apply_parallel()` | Pending (`tests/test_ldp.py`) | Configs ready; tests next |

---

## 3. Quick Commands for Tomorrow's Verification
- **Run full OSPF or RIP automation:**
  ```bash
  cd /home/spanidea/network && PYTHONPATH=/home/spanidea GNS3_USERNAME=admin GNS3_PASSWORD=admin /home/spanidea/network/.venv/bin/python -m network.main --protocol ospf
  ```
  *(Use `--protocol rip` for RIP.)*
- **Re-run pytest + PDF report + log collection standalone:**
  ```bash
  cd /home/spanidea/network && PYTHONPATH=/home/spanidea GNS3_USERNAME=admin GNS3_PASSWORD=admin pytest tests/test_routing_protocols.py -v --junitxml=reports/ospf-results.xml; python3 -m network.generate_report reports/ospf-results.xml reports/ospf-results.pdf --protocol ospf; PYTHONPATH=/home/spanidea GNS3_USERNAME=admin GNS3_PASSWORD=admin python3 -m network.show_router --logs
  ```
