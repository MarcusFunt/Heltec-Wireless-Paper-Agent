# Heltec Wireless Paper Agent Display

A small, local-first notification and to-do display for the **Heltec Wireless Paper V1.1**, with an experimental firmware target for the **TRMNL 7.5 OG / Seeed XIAO ESP32-S3 Plus**. A local coding agent runs `paperctl` on the computer; commands save updates locally, render a monochrome frame at the connected display's native dimensions, and send it over Wi-Fi. The Heltec SX1262 LoRa transceiver is disabled and unused.

This package contains two parts:

- `firmware/`: custom Wi-Fi display/API firmware, based on the MIT-licensed [Wireless Paper API](https://github.com/ra-yavuz/wireless-paper-api). It includes a browser interface, HTTP bitmap/text API, display job handling, and separate panel targets. The SX1262 is held in reset on Heltec boards; RadioLib, radio routes, and sender commands are removed. It replaces the existing board firmware when flashed; it is not Heltec factory firmware or TRMNL firmware.
- `host/`: the local `paperctl` companion and Paper Studio. It stores tasks and notifications in SQLite, includes a layered visual editor with 94 bitmap icons and image import, creates a live monochrome preview, uploads frames, and exposes design tools through a local MCP server that returns the image preview with each edit.

**Supported release profile:** Windows 11 x64, Docker Desktop 4.34 or newer using Linux containers, and a Heltec Wireless Paper V1.1 board. Docker host networking is not required. The `paper12` and `tracker` environments are experimental compile targets without physical hardware verification. The `trmnl_og` target has passed a physical smoke test on one board configuration but remains experimental and is not a supported release target. The experimental TRMNL target, shared frame format, and OpenDisplay reference material are described in [Multi-display support](docs/MULTI_DISPLAY_SUPPORT.md). The host app currently depends on a Windows loopback relay and is not supported on Linux or macOS.

## How it works

The coding agent calls a local CLI command. The command updates the computer's SQLite state, chooses the highest-priority active notification or the to-do list, renders a bitmap, and posts that bitmap to the board's HTTP API. The e-paper image remains visible without power. There is no cloud service, inbound listener on the computer, Home Assistant dependency, or always-running host daemon.

The V1.1 environment is selected by default (`PAPER_REVISION=11`). On first boot the firmware creates a random 256-bit API token and a separate random 80-bit setup access point password, stores both on the board, and does not print either credential to USB serial. The setup password is shown on the e-ink display when provisioning mode is active.

## Guided firmware setup and updates

After installing the host application, open Paper Studio and choose **Firmware setup & updates**. The browser wizard builds the selected Heltec or TRMNL firmware, checks a connected USB board, collects Wi-Fi details, and asks whether to create a strong per-board OTA key or use a password you choose. The firmware write begins only after the wizard shows the detected board and asks for confirmation.

The wizard stores Wi-Fi credentials, OTA keys/passwords, and board API tokens in a Windows DPAPI CurrentUser Vault under `%APPDATA%\Heltec Paper Agent`. These credentials survive host application updates and are never saved in browser storage or returned by the Studio API. A user-chosen OTA password must be at least 15 characters; the host derives its board key with PBKDF2-HMAC-SHA-256 and a random 16-byte per-board salt.

The Heltec is selected on COM7 when detected. The wizard validates the ESP32-S3 identity, flash capacity, firmware/model report, and USB device instance before writing. It writes the listed bootloader, partition table, application, and 8 KiB OTA selection initialization image; it does not erase the full flash or write NVS. A power loss during the first USB setup can require reconnecting USB and running a fresh probe.

Once Wi-Fi is configured, Studio checks firmware read-only when it opens and when you switch displays. A board behind the host version shows an update prompt; OTA starts only after you confirm. If a board reports a newer firmware revision, the host leaves it unchanged and says the host application needs an update. TRMNL builds are available, but its USB flash and OTA remain pending until the board is connected and you confirm the exact target.

The Windows Firmware Job Broker, DPAPI Vault, and Device Relay are separate loopback processes. Builder, USB, and OTA workers run only when a wizard job requests them. CLI and MCP can select/check a display and perform normal screen operations, but cannot start firmware writes.

## Manual USB recovery setup

Use the Studio wizard for normal setup. The manual PlatformIO path below is for recovery or development; after flashing, return to **Firmware setup & updates** to enroll the board and store credentials. Current firmware does not print the API token at boot.

The board needs one USB flash to install the custom Wi-Fi firmware. The package does not include Wi-Fi credentials or a prebuilt binary.

1. Install Python 3.10+ and use a USB data cable. From PowerShell, enter the `firmware` folder and install PlatformIO:

   ```powershell
   cd firmware
   py -3 -m venv .venv
   .\.venv\Scripts\python.exe -m pip install -r requirements.txt
   ```

2. Confirm the screen revision before flashing. This release supports the Wireless Paper V1.1 panel and uses the `paper` environment. `paper12` is compile-only for V1.1.1/V1.2 and is not a supported flash target in this release. The board maker documents the panel change for these revisions ([revision notes](https://docs.heltec.org/en/node/esp32/wireless_paper/hardware_update_log.html)).

3. Connect a V1.1 board by USB-C, find its serial port in Device Manager, and build/upload the supported environment. Replace `COM3` with the actual port:

   ```powershell
   .\.venv\Scripts\pio.exe run -e paper
   .\.venv\Scripts\pio.exe run -e paper -t upload --upload-port COM3
   ```

4. After upload, connect the board to COM7 and run the wizard's read-only identity probe. The confirmed USB setup exchange stages and rotates the API token without printing it during normal startup. If Wi-Fi has not been configured, use the displayed setup access point to connect to the board.

   The e-ink display shows the setup network name, password, and URL. The ESP32 stores Wi-Fi and OTA settings in Preferences NVS, then restarts and tries to join that network. If it cannot connect at startup, the setup access point opens again. Wi-Fi credentials are not logged or returned by the API.

5. On a successful connection, enter the board's IP in the wizard or find it in the router's connected-device list. The firmware also provides `http://wireless-paper-<suffix>.local/` on networks that support mDNS. Reserve a DHCP address if you want the saved profile URL to stay stable.

The API requires a bearer token. The setup access point also requires its WPA2 password. API traffic still uses HTTP, so use a trusted Wi-Fi network and do not forward the board's port to the internet. Additional hardware and firmware setup details are in [`firmware/README.md`](firmware/README.md).

## Install the computer side

On Windows, extract the archive and double-click `Install.cmd`. It installs Docker Desktop through winget if needed, copies the host app under `%LOCALAPPDATA%\Programs\Heltec Paper Agent`, builds and starts Paper Studio in Docker, chooses available loopback ports, creates Start Menu shortcuts, and writes an MCP client configuration example. Windows may ask for permission while installing Docker Desktop.

Docker host networking is not needed. Paper Studio is published on a Windows loopback port and the container reaches host services through `host.docker.internal`. The Windows relay itself still binds only to `127.0.0.1`; it accepts registered display profiles and forwards only the board's `/api/status` and `/api/frame` endpoints, keeps profile addresses in memory, and drops tokens after checking them.

Each Studio instance records its version, build ID, and port in a per-user registry. Starting the same build shows a Close notice with the existing port. Starting older code while newer code is running shows an error with the newer port. Newer code safely closes a registered older instance before starting.

Paper Studio opens at `http://127.0.0.1:PORT/`. App configuration, design files, and SQLite data persist in the named Docker volume `heltec-wireless-paper-agent-data`. The tray-free relay starts when Paper Studio, `paperctl.cmd`, or the MCP server starts; `stop-paper-agent.cmd` stops the Studio container and relay.

To register an already enrolled display, open **Manage displays** in Paper Studio or use `paperctl.cmd device add --name "TRMNL desk" --url http://BOARD-IP`; the CLI prompts for its API token through hidden input. Use `paperctl.cmd device list` to see profile IDs, `paperctl.cmd device status ID` to check one, and `paperctl.cmd device use ID` to choose the default. `configure-board.ps1 -Url http://BOARD-IP` remains available to configure or update a default profile. This release does not support a Linux or macOS host because the companion services use the Windows DPAPI credential Vault and loopback relay.

## Visual screen design

Run the computer-side editor after installation:

~~~powershell
.\start-paper-studio.cmd
~~~

The preview updates as text, shapes, icons, and bitmaps are edited. The display is only refreshed when **Upload to display** is selected. Paper Studio can open/export design JSON and PNG previews, export a one-bit PBM, and load the board's current frame as a bitmap layer.

Each display has its own saved layout and revision. When a display has no layout, choose **Copy**, **Fit to screen**, or **Start blank**; review the preview before uploading. Offline displays stay available for editing. The upload button names the destination and native resolution.

## Everyday use by a coding agent

Connect the local MCP server to the coding agent for visual edits. Each text, shape, icon, bitmap, update, and removal tool returns the new image preview in the same response. The MCP client starts a one-shot Docker container over stdio, sharing the same persistent design volume as Paper Studio. Design edits stay local until the agent calls `paper_upload_design`.

Use the machine-specific `mcp-server-config.json` generated by `Install.cmd` and copy its `heltec-paper` entry into the coding agent's MCP settings. The generated launcher starts the Windows loopback relay before starting MCP; do not replace it with a direct `docker compose run` command.

For notifications and to-dos, or when MCP is unavailable, use the included paperctl.cmd wrapper:

~~~powershell
.\paperctl.cmd --json notify --title "Review needed" --body "Please choose option A or B." --priority high
.\paperctl.cmd --json todo add "Review the updated schematic"
.\paperctl.cmd --json todo list
.\paperctl.cmd --json todo done 1
.\paperctl.cmd --json dismiss
.\paperctl.cmd --json sync
.\paperctl.cmd --json sync --device-id DISPLAY-ID --dry-run
~~~

Use `paperctl.cmd --json device list`, `paperctl.cmd device use DISPLAY-ID`, and `paperctl.cmd --json device status DISPLAY-ID` to select and check a target. Add another profile with `paperctl.cmd device add --name "Heltec desk" --url http://BOARD-IP`; the token is entered through a hidden prompt. Targeted `notify`, `clear`, and `sync` commands accept `--device-id DISPLAY-ID`.

Notifications stay visible until dismissed by default. A network/display error does not discard the local update: the command returns a nonzero exit code with saved_locally: true, then paperctl.cmd sync retries the current state.

For short setup guidance to place in a coding agent's local instructions, see host/AGENT_INSTRUCTIONS.md. The full command list is available with .\paperctl.cmd --help.

## Current scope and limits

- The computer is the source of truth for tasks and notification history; the board only receives rendered frames.
- The board shows one view at a time: the highest-priority active notification, otherwise the open to-do list. Lower-priority notifications remain queued on the computer.
- There is no timer process. If you set `--ttl`, the notification expires from the local queue at that time, but the display changes on the next `sync` or state-changing command.
- Firmware startup draws a setup or connection banner. After a board restart, run `paperctl sync` to restore the current local dashboard.
- LoRa is disabled: the SX1262 reset line is held low, the radio driver and endpoints are absent, and previous saved radio settings are ignored.
- Paper Studio's host port is bound to loopback. The MCP server runs as a one-shot container launched by an MCP-capable coding agent. Neither exposes an inbound service to the network. There are no automatic Home Assistant feeds or background task collection.
- Wi-Fi needs to remain available for an agent push. This custom firmware does not put the entire board into deep sleep.
- The HTTP API is authenticated, but traffic is not end-to-end encrypted. Do not send sensitive content over an untrusted or shared network.

## Source and licenses

Original project files are covered by the root MIT license. The firmware, bundled bitmap icons, and imported reference files retain their upstream licenses; see [`THIRD_PARTY_NOTICES.md`](THIRD_PARTY_NOTICES.md). The OpenDisplay configuration excerpts are separately GPL-3.0-licensed reference files and are not linked into the firmware build. The firmware is derived from the MIT-licensed [Wireless Paper API project by Ramazan Yavuz](https://github.com/ra-yavuz/wireless-paper-api), and the host companion also carries its MIT license in [`host/LICENSE`](host/LICENSE).

The release history is in [`CHANGELOG.md`](CHANGELOG.md). To build a clean, versioned source archive, use `python tools/package_release.py`; see [`RELEASING.md`](RELEASING.md) for the public-release checklist and [`SECURITY.md`](SECURITY.md) for sensitive reports.
