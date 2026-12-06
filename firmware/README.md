# Firmware for Heltec Wireless Paper Agent

This firmware runs the local Wi-Fi display interface and authenticated HTTP API used by `paperctl`. The supported release board remains Wireless Paper V1.1 (`paper`). The V1.1.1/V1.2 (`paper12`) and Wireless Tracker V1.1 (`tracker`) profiles remain compile-only because those panels have not been tested. The experimental TRMNL 7.5 OG (`trmnl_og`) profile has passed an end-to-end smoke test on one XIAO ESP32-S3 Plus + EE04/UC8179 panel, but is not yet a supported release target. See [multi-display support](../docs/MULTI_DISPLAY_SUPPORT.md) and the OpenDisplay reference notes in `reference/opendisplay/`.

## Radio is disabled

On Heltec targets, the SX1262 LoRa transceiver is held in its active-low reset state from the start of boot. This firmware does not link RadioLib, initialize the radio, expose radio API routes, or provide radio commands in the Python client. The TRMNL target has no LoRa radio. Any radio settings left in Heltec device preferences by earlier firmware are ignored. `/api/status` reports `lora_enabled: false`; former radio endpoints return 404.

## Install

The interactive installer builds for the selected board, can back up existing flash, and uploads after confirmation. Wi-Fi setup happens on the device after flashing:

```sh
./install.sh
```

Manual installation uses Python 3.10+, PlatformIO, and a USB data cable. The default environment is `paper`:

```sh
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/pio run -e paper
.venv/bin/pio run -e paper -t upload --upload-port /dev/ttyUSB0
.venv/bin/pio device monitor --port /dev/ttyUSB0 --baud 115200
```

Read the generated 64-character API token and setup access point password from USB serial. The setup password is a separate random 20-character hexadecimal value, stored in Preferences NVS and also shown on the e-ink display while provisioning. `paper` targets the supported Wireless Paper V1.1 panel. `paper12` can be compiled for V1.1.1/V1.2 but has not been hardware-tested and should not be flashed as a supported configuration. The `tracker` environment remains untested on hardware. The experimental `trmnl_og` target has passed a physical smoke test on one XIAO ESP32-S3 Plus + EE04/UC8179 800 × 480 configuration; it is not yet a supported release profile. The TRMNL target uses the XIAO ESP32-S3 Plus, Seeed_GFX combo 502, and the UC8179 800 × 480 panel configuration.

## Connect

When no Wi-Fi network is saved, Heltec boards start the WPA2-protected `WirelessPaper-<suffix>` setup access point; the TRMNL target uses `PaperAgent-<suffix>`. The e-ink display shows its name, password, and `http://192.168.4.1/`; the password is also printed over USB serial. The small embedded page scans nearby networks and accepts a network name and password. It saves both in ESP32 Preferences NVS and restarts. On later boots the board tries the saved network first. If it cannot connect within 15 seconds, it starts the setup access point again so you can enter new settings. A later loss of station Wi-Fi also opens the setup access point after 30 seconds.

Wi-Fi passwords are stored in NVS and are not printed to serial or returned by the API. This project does not enable NVS encryption; use a trusted network and protect physical access to the board.

The bearer token is required for every `/api/*` request. Static `/` and `/api` pages are public. The API uses HTTP rather than TLS; keep requests on a trusted encrypted Wi-Fi network and do not forward port 80 to the internet.

## Display API

- `GET /api/status`: display size, connection/setup state, job status, and `lora_enabled: false`; it never returns the SSID or password.
- `POST /api/display`: render text and drawing operations from JSON.
- `POST /api/frame`: upload a full monochrome bitmap.
- `GET /api/frame`: read the last successfully completed bitmap.
- `GET /setup/networks`: scan and list nearby Wi-Fi networks. Available only to clients connected to the setup access point.
- `POST /setup/connect`: save `{"ssid":"...","password":"..."}` in NVS and try to join. Available only to clients connected to the setup access point.
- `POST /api/power`: accepts `{"mode":"online"}` only; attempts to shut down Wi-Fi are rejected.

A write returns HTTP 202 and a job number. Poll `/api/status` until `completed_job` matches and `busy` is false. Panel timeouts report `failed_job`. Paper uses 250 × 122 pixels (3,904 bytes); Tracker uses 160 × 80 (1,600 bytes); TRMNL 7.5 OG uses 800 × 480 (48,000 bytes). Pixel rows are top-to-bottom, most-significant bit first, and `1` means black.

A display JSON request can contain top-level text and up to 100 `ops`. Supported operation types are `text`, `line`, `rect`, `circle`, and `pixel`. See the embedded API reference at `/api` for accepted ranges and examples.

## Tests

The CI workflow is the canonical full regression run. To reproduce the Python checks from the package root, create and activate a Python 3.10+ virtual environment, then install the pinned dependencies and host package:

```sh
python -m pip install -r host/requirements.lock -r host/build-requirements.lock -r firmware/requirements.txt
python -m pip install --no-deps --no-build-isolation -e host
python -m unittest discover -s host/tests -v
python -m unittest discover -s firmware/tests -v
```

To compile all firmware targets, enter `firmware/`, create a virtual environment, and install the pinned PlatformIO requirement. The Heltec and TRMNL profiles use different Arduino framework releases, so build them with separate PlatformIO core directories.

```sh
cd firmware
python -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/pio run -e paper -e paper12 -e tracker
PLATFORMIO_CORE_DIR="$HOME/.platformio-trmnl" .venv/bin/pio run -e trmnl_og
```

On Windows PowerShell, use these equivalent firmware commands from `firmware/`:

```powershell
py -3 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\pio.exe run -e paper -e paper12 -e tracker
$env:PLATFORMIO_CORE_DIR = Join-Path $env:TEMP "paper-agent-trmnl-platformio"
.\.venv\Scripts\pio.exe run -e trmnl_og
```

If the temporary directory is on a low-space drive, set PLATFORMIO_CORE_DIR to a writable folder on a drive with enough free space.

The optional live-board smoke test requires a reachable board and its 64-character API token from USB serial. Set `PAPER_AGENT_TOKEN` in the environment without echoing the secret, then run this from the package root:

```sh
python firmware/tests/hardware_check.py --url http://BOARD-IP
```

This check temporarily draws several test images and then restores the exact frame that was on the display before it started. If the process is forcibly terminated before cleanup, use `paperctl sync` to restore the saved dashboard. Network scanning is checked when the board is in setup-AP mode; otherwise the test verifies that setup routes are access-controlled.
