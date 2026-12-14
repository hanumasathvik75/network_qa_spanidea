# GNS3 Live Lab VS Code extension

The extension opens a compact, read-only live topology canvas in a right-hand editor group. It polls the configured GNS3 controller and shows routers and links as the setup script creates them. Setup progress appears below the topology. Connection and setup errors are also written to the **GNS3 Live Lab** Output channel.

## Try it in VS Code

1. Open `network/vscode-extension` as a folder in VS Code.
2. Press **F5** and wait for the Extension Development Host window.
3. In that window, press **Ctrl+Shift+P** and run **GNS3 Lab: Open Live Canvas** to show the canvas beside the editor.
4. Use **Start setup in terminal** in the canvas. Project names, templates, and GNS3 controller credentials are entered in the terminal. After controller login, setup asks for an IPv4 CIDR address on every Ethernet interface, validates that each link's endpoints share a unique subnet, and saves the choices in `network/interface_addresses.json`. Press Enter to keep the saved address. The router config files use placeholders that are filled from those choices. OcNOS console login checks use `ocnos` / `ocnos` automatically.

From a terminal, run `gns3-live`. Enter the project name, choose a topology type, choose the configured OcNOS template or type another OcNOS template name, then choose a routing protocol. Choose **1 (Standard)** for the six-router lab or **2 (Custom)** for a switch/PC topology. Custom runs use a separate GNS3 project name ending in `-custom`, so the standard routers remain untouched. Custom mode asks for a Bus, Star, or Mesh pattern, an OcNOS switch count, a VPCS PC count, a PC subnet, and a gateway. Bus chains switches, Star connects switches to SW1, and Mesh connects every switch to every other switch. Switch and PC positions are centered and arranged in compact grids or arms instead of a long off-screen row. PCs are distributed across the switches, and VPCS addresses are allocated and saved automatically. Ring and Tree are not offered yet. For standard mode, choose OSPF, RIP, BGP, IS-IS, static routing, MPLS, or LDP from the terminal protocol menu. Press Enter to use the saved protocol. Custom switch/PC mode does not require a routing protocol selection. VPCS PCs receive sequential usable addresses; the gateway address is excluded from the allocation pool. If controller authentication is enabled, enter the GNS3 controller username and password when prompted. After controller login, enter the IPv4 CIDR addresses for the Ethernet interfaces; each pair of link endpoints must share a unique subnet. The selected protocol's files under `network/configs/` are filled with those addresses and applied to all six routers. The command starts the local GNS3 3.x controller if needed, opens the live canvas beside the editor, and starts setup. It also opens the selected project in the GNS3 desktop application after address validation. Nodes and links appear in both views as they are created. GNS3 displays a small note above each router with its chosen interface IP addresses. Router console login checks use the OcNOS credentials `ocnos` / `ocnos` automatically.

The separate `python -m network.verification` checks are currently OSPF-specific; use them only for a lab configured with OSPF. The RIP pytest suite checks the RIP v2 configs, learned remote routes, direct peer reachability, and end-to-end pings. Select RIP and complete lab setup first so `qa_config.json` identifies the active project as RIP. RIP does not form OSPF-style neighbor adjacencies, so peer checks use reachability plus learned routes.

From the `network` folder, run the RIP tests and generate their PDF report with:

```bash
pytest -s -vv -k rip --junitxml=reports/rip-results.xml
.venv/bin/python generate_report.py reports/rip-results.xml reports/rip-results.pdf --protocol rip
```

Run the PDF command even if pytest reports failures; it includes failed and skipped cases from the JUnit results.

The canvas only reads the live topology. It does not ask for or store passwords.

The canvas is an observer view; use the GNS3 GUI for editing nodes or opening router consoles.
