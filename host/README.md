# Local `paperctl` companion and Paper Studio

`paperctl` is a local command-line interface for a coding agent or a person. Paper Studio adds a visual layout editor with a bundled bitmap icon library, bitmap import, a live one-bit preview, and explicit upload to the board. The companion keeps tasks and notifications in SQLite on the computer. It does not need a cloud account.

**Supported release profile:** Windows 11 x64, Docker Desktop 4.34 or newer with Linux containers and host networking enabled, and Heltec Wireless Paper V1.1. The host currently uses a Windows loopback relay; Linux and macOS hosts are not supported. The V1.1.1/V1.2 and Wireless Tracker firmware targets are compile-only until verified on those physical boards. The experimental TRMNL 7.5 OG profile has passed an end-to-end smoke test on one XIAO ESP32-S3 Plus + EE04/UC8179 unit, but is not yet a supported release target.

## Install on Windows

Docker Desktop and Docker Compose are the runtime. Extract the full archive and double-click Install.cmd from its root folder. It installs Docker Desktop through winget if needed, copies the files into %LOCALAPPDATA%\Programs\Heltec Paper Agent, builds the image, starts the Studio container, chooses unused loopback ports, and adds Start Menu shortcuts. Windows may request permission while installing Docker Desktop.

Docker Desktop 4.34 or newer must have host networking enabled in Settings > Resources > Network. Paper Studio and its companion relay bind only to 127.0.0.1. The relay accepts registered display profiles and forwards only `/api/status` and `/api/frame`; it keeps addresses in memory and drops tokens after registration. Profiles and designs are kept in the Docker volume heltec-wireless-paper-agent-data. Start it again with start-paper-studio.cmd; stop it with stop-paper-agent.cmd. The MCP client config is generated in mcp-server-config.json; its launcher starts the relay before launching the Docker MCP server.

## Design and preview on the computer

Run the visual editor after installation:

~~~powershell
.\start-paper-studio.cmd
~~~

Paper Studio opens in the browser on this computer only. Add text, shapes, or icons; drag layers into place; edit their position, size, and color; import PNG/JPEG/WebP bitmaps; undo; and download or reopen a design project. The preview redraws while you edit and each display's design saves automatically. It does not refresh the e-paper for every keystroke. Choose **Upload to [display name] · [width × height]** when the composition is ready. **Export 1-bit PBM** saves a standard packed bitmap suitable for other tools.

Use **Manage displays** to add and test a board, rename it, set the default, or remove it. Enter its LAN address and the API token from USB serial; Paper Studio keeps the token in protected local configuration and never returns it to the browser. Offline profiles remain selectable for design work. Each profile keeps its own design and revision. For a profile without a saved design, choose to copy the previous layout, fit it to the new screen, or start blank; the preview updates before upload.

The icon picker includes 94 Lucide icons as 32 × 32 monochrome PBM bitmaps. They are bundled in paper_agent/icons/, so the editor works offline. See that folder's README and license files for attribution.

## MCP editing with automatic image previews

The Windows installer creates a machine-specific `mcp-server-config.json` in the installation directory. Copy its `heltec-paper` entry into the coding agent's MCP configuration. The generated launcher starts the loopback board relay before running MCP. Avoid substituting a direct `docker compose run` command, which would skip that relay setup.

Every MCP design-changing tool returns the rendered PNG image in the same response. Design edits stay local until the agent calls paper_upload_design or a person chooses Upload to display in Paper Studio.

## Configure once

Find the board's IP address in the router's client list, or use its mDNS URL if the network supports it. Add a profile in Paper Studio or run `paperctl.cmd device add --name "TRMNL desk" --url http://192.168.1.50`; the CLI prompts for the 64-character API token from USB serial without echoing it. Run `paperctl.cmd device list` to get its ID and `paperctl.cmd device status ID` to check the reported model and resolution. `configure-board.ps1 -Url http://192.168.1.50` remains available to configure or update the default profile.

~~~powershell
.\configure-board.ps1 -Url http://192.168.1.50
.\paperctl.cmd status
~~~

## Commands for an agent

The global JSON option makes successful results and errors machine-readable. Commands which change local state immediately try to redraw the board.

~~~powershell
.\paperctl.cmd --json notify --title "Review needed" --body "Please choose option A or B." --priority high
.\paperctl.cmd --json todo add "Review the updated schematic"
.\paperctl.cmd --json todo list
.\paperctl.cmd --json todo done 1
.\paperctl.cmd --json dismiss
.\paperctl.cmd --json sync
.\paperctl.cmd --json sync --device-id DISPLAY-ID --dry-run
~~~

Use `paperctl.cmd --json device list`, `paperctl.cmd device use DISPLAY-ID`, and `paperctl.cmd --json device status DISPLAY-ID` to manage targets. `notify`, `clear`, and `sync` accept `--device-id DISPLAY-ID`; `sync`, `notify`, and `clear` support `--dry-run` to preview without uploading or changing local state.

Notifications stay visible until dismissed by default. Use --ttl SECONDS if desired; expiration removes a note from the active queue, and the next sync or state change displays the next item. Use --dedupe-key task-id to update a notification instead of adding another. Notifications take display priority over the task list; lower-priority notifications remain queued locally.

When a command changes state but the board is offline, paperctl.cmd returns a nonzero exit code and says the update was saved locally. Reconnect the board and run paperctl.cmd sync. This avoids losing agent output while the board is unavailable.

paperctl.cmd clear uploads a blank page but leaves tasks and notifications saved. The next sync redraws the current local state.

For a local coding-agent instruction file, see AGENT_INSTRUCTIONS.md.

## Local data

The URL is stored in the user's configuration directory. Tasks and notifications are stored in a local SQLite database. `paperctl paths` prints the exact paths. There is no remote database or account.

## Dependency maintenance

`requirements.lock` pins the host runtime and its transitive dependencies. `build-requirements.lock` pins the packaging backend. The Docker image also pins the Python base image digest. Refresh these deliberately and rebuild before updating the locks; `requirements.txt` includes the runtime lock.

## API and network notes

The client uses `GET /api/status`, `POST /api/frame`, and polls the accepted display job until completion. It renders to the dimensions reported by the board and supports monochrome frames up to 800 × 480. The TRMNL 7.5 OG path is physically verified on one XIAO ESP32-S3 Plus + EE04/UC8179 unit; other revisions remain unverified.

Every board API request uses a bearer token. The board firmware's own browser UI prompts once and stores its token in browser local storage. Paper Studio does not use browser storage for its profiles: host tokens are kept in protected local configuration and are never returned by its API. The board prints the token to USB serial at startup; protect serial logs and the host config file. The setup access point uses WPA2, with its password printed beside the token.

The firmware uses HTTP rather than TLS. A bearer token prevents unauthenticated clients from controlling the board, but it does not hide request contents or protect the token from someone who can inspect traffic on the network. Keep the board and host on a trusted, encrypted Wi-Fi network; do not use a public hotspot or forward port 80 to the internet. The local companion has no inbound listener; the computer initiates each Wi-Fi request to the board.

The board's LoRa radio is disabled by the firmware and is not used by this companion.

## Verification

Run the host unit and integration suite with `python -m unittest discover -s tests -v`. The browser end-to-end test is optional and uses Playwright with Microsoft Edge, Chrome, or its bundled Chromium; it launches temporary local mock boards and Paper Studio:

~~~powershell
python -m pip install -r requirements.lock -r tests/requirements-e2e.lock
python -m playwright install chromium
python -m unittest tests.test_studio_browser -v
~~~
