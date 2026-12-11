# GNS3 Live Lab VS Code extension

The extension opens a compact, read-only live topology canvas in a right-hand editor group. It polls the configured GNS3 controller and shows routers and links as the setup script creates them. Setup progress appears below the topology. Connection and setup errors are also written to the **GNS3 Live Lab** Output channel.

## Try it in VS Code

1. Open `network/vscode-extension` as a folder in VS Code.
2. Press **F5** and wait for the Extension Development Host window.
3. In that window, press **Ctrl+Shift+P** and run **GNS3 Lab: Open Live Canvas** to show the canvas beside the editor.
4. Use **Start setup in terminal** in the canvas. Project names, templates, and GNS3 controller credentials are entered in the terminal. OcNOS console login checks use `ocnos` / `ocnos` automatically.

From a terminal, run `gns3-live`. Enter the project name, choose a topology type, choose the configured OcNOS template or type another OcNOS template name, then choose a routing protocol. Choose **1 (Standard)** for the standard lab. **2 (Custom)** currently continues with the standard lab because custom topology building is not implemented yet. Choose **1 (OSPF)** or **2 (RIP)** for the routing protocol; the selected protocol's files under `network/configs/` are applied to all six routers. These prompts appear before the controller or GNS3 desktop is launched. If controller authentication is enabled, enter the GNS3 controller username and password when prompted. The command starts the local GNS3 3.x controller if needed, opens the live canvas beside the editor, and starts setup. It also opens the selected project in the GNS3 desktop application. Nodes and links appear in both views as they are created. GNS3 displays a small note above each router with the interface IP addresses from its router config. Router console login checks use the OcNOS credentials `ocnos` / `ocnos` automatically.

The separate `python -m network.verification` checks are currently OSPF-specific; use them only for a lab configured with OSPF.

The canvas only reads the live topology. It does not ask for or store passwords.

The canvas is an observer view; use the GNS3 GUI for editing nodes or opening router consoles.
