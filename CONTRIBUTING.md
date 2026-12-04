# Contributing

## Supported scope

The supported host setup is Windows 11 x64 with Docker Desktop 4.34 or newer, Linux containers, and host networking enabled. The supported board is Heltec Wireless Paper V1.1. `paper12` and `tracker` are compile-only targets until checked on physical boards.

## Changes and local data

- Keep Wi-Fi passwords, board API tokens, `.env` files, generated MCP client configuration, and board logs out of commits.
- Preserve the separate licenses under `firmware/` and `host/paper_agent/icons/` when changing or redistributing those files.
- Keep the MCP Windows launcher routed through `paper-agent-mcp.ps1` so the loopback relay is ready before the server starts.
- Update `CHANGELOG.md` and the release notes when behavior or supported hardware changes.

## Build and checks

Use the commands in the root and firmware READMEs. The GitHub Actions workflow runs Python regression checks, firmware builds, and Windows PowerShell syntax parsing. Do not mark an untested board revision as supported just because its firmware compiles.

## Release packaging

From the project root, run `python tools/package_release.py`. The command creates a versioned ZIP under `dist/` and excludes local settings, logs, caches, compiled files, and development output. See [`RELEASING.md`](RELEASING.md) before publishing.
