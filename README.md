# Network QA

Network QA creates and configures a six-router OcNOS lab in GNS3, then checks that the topology matches the expected layout. It supports OSPF and RIP configuration sets. A VS Code extension provides a live view of the topology while setup runs.

## What it builds

The standard lab is a linear path:

```text
CE1 -- PE1 -- P1 -- P2 -- PE2 -- CE2
```

The setup finds or creates a GNS3 project, creates or reuses the router nodes and links, starts the routers, and applies the selected routing configuration from `network/configs/`.

## Requirements

- Python 3.10 or later
- `requests` for the GNS3 API client
- GNS3 3.x controller and desktop application
- An OcNOS router template available in GNS3
- VS Code, if you want to use the live topology canvas

Install the Python dependency with:

```bash
python3 -m pip install requests
```

## Configure and run

Review `network/qa_config.json` and set the controller URL, project name, and router template for your GNS3 installation. The file also stores project and node IDs after setup; those IDs are specific to a GNS3 installation. Do not put passwords or access tokens in this file.

From the repository root, run:

```bash
python3 -m network.main
```

The program prompts for a project name if one was not provided, and defaults to OSPF unless a routing protocol is already saved in the config. Select OSPF or RIP explicitly with:

```bash
python3 -m network.main --project-name Network_QA --protocol ospf
python3 -m network.main --project-name Network_QA --protocol rip
```

You can also pass a different OcNOS template name with `--template-name`. If GNS3 controller authentication is enabled, provide credentials when prompted by the setup launcher. Router console credentials are prompted for as needed.

## VS Code live canvas

Open `network/vscode-extension` in VS Code, press **F5** to launch an Extension Development Host, then run **GNS3 Lab: Open Live Canvas** from the Command Palette. The canvas observes the live GNS3 topology; use the GNS3 desktop to edit nodes or open router consoles.

See [`network/vscode-extension/README.md`](network/vscode-extension/README.md) for the extension workflow and launcher details.

## Verification and tests

The standalone network verification checks are OSPF-specific:

```bash
python3 -m network.verification
```

Run the repository tests with:

```bash
python3 -m pytest
```
