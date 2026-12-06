
# Multi-display support

## Goal

The host companion sends one-bit dashboards over Wi-Fi to more than one supported e-paper board. The computer keeps task and notification state; firmware receives a finished bitmap, refreshes the panel, and reports job status. The common API already exposes the display's width, height, and frame byte count through GET /api/status, so a host can render for the actual panel rather than infer a board from a fixed image size.

This branch adds an experimental TRMNL 7.5 OG target while retaining the existing Heltec Wireless Paper and Wireless Tracker targets. It does not install TRMNL's factory firmware or use its cloud dashboard.

## Board profiles

| Target | Controller and driver | Resolution | Packed one-bit frame | Support state |
| --- | --- | ---: | ---: | --- |
| Heltec Wireless Paper V1.1 | Existing heltec-eink-modules V1.1 panel driver | 250 × 122 | 3,904 bytes | Existing supported release profile |
| Heltec Wireless Paper V1.1.1/V1.2 | Existing V1.2 panel driver | 250 × 122 | 3,904 bytes | Compile-only |
| Heltec Wireless Tracker V1.1 | Existing ST7735 TFT driver | 160 × 80 | 1,600 bytes | Compile-only |
| TRMNL 7.5 OG / Seeed XIAO ESP32-S3 Plus + EE04 | Seeed_GFX combo 502 / UC8179 | 800 × 480 | 48,000 bytes | Experimental; physical smoke test passed on one XIAO ESP32-S3 Plus + EE04 unit (2026-12-06); other configurations unverified |

TRMNL's custom target uses the XIAO ESP32-S3 Plus, BOARD_SCREEN_COMBO 502, USE_XIAO_EPAPER_DISPLAY_BOARD_EE04, and Seeed_GFX's Setup 502 driver. Its local PlatformIO board profile is adapted from Seeed's published XIAO S3 Plus manifest, and the ESP32 platform release and Seeed_GFX source commit are pinned. The local driver config defines the XIAO D8/D10 aliases as GPIO 7/9 for combo 502. PSRAM is enabled; all full-frame working buffers for the 800 × 480 panel are allocated there.

The pinned Seeed_GFX UC8179 driver has an unbounded BUSY wait. PlatformIO applies a small checked patch from `firmware/patch_seeed_gfx_uc8179.py` so a stuck BUSY signal times out after 15 seconds instead of blocking startup forever. TRMNL status adds `panel_initialized` and `panel_ready`; a timeout marks the display job failed and appears as `display_error` and `last_command_error` in `/api/status`.

## Shared bitmap and HTTP contract

The host packs rows from top to bottom. Each row has ceil(width / 8) bytes, most-significant bit first, and a set bit means black. The final row byte may contain padding bits when the panel width is not divisible by eight.

- GET /api/status gives the native width, height, and exact frame_bytes.
- POST /api/frame takes exactly that many raw bytes and returns a display job number.
- GET /api/frame returns the last successfully completed bitmap.
- POST /api/display still accepts compact JSON text and drawing commands; its body limit stays at 8,192 bytes.
- The host validates frame length against device status before uploading. It supports displays up to 800 × 480.

At 800 × 480, firmware uses four 48,000-byte external frame buffers: the drawing canvas, last successful frame, stable pending frame, and HTTP buffer. The FreeRTOS queue carries only a job ID; it does not place a 48 KB frame on a task stack or in a queue item. The frame GET endpoint uses the HTTP buffer as temporary storage instead of allocating a 48 KB stack array. This keeps the larger path within PSRAM and leaves small panels on their existing memory path.

The dashboard renderer scales type size and spacing for the native panel dimensions. Paper Studio shows the connected model and resolution; the “Match display size” action scales a saved composition proportionally to fit the panel and saves it as a new revision. The MCP server exposes the same action as paper_match_display_size. The resize command only changes the local composition. A user or agent must separately request the physical upload with paper_upload_design or the Studio upload button.

## OpenDisplay source review

This branch imports two small OpenDisplay configuration references under firmware/reference/opendisplay/:

- heltec-wireless-paper.yaml records OpenDisplay's Heltec board preset. Its own comments mark it untested and only relevant to the V1.0 panel, while stating that Heltec V1.1 and V1.2 panel drive data are not present.
- ep75-800x480.yaml records OpenDisplay's monochrome 7.5-inch display geometry and panel profile.

OpenDisplay's current hardware matrix also says its Heltec-class s3-n8 target has no Wi-Fi/LAN transport. That is a poor base for this project's coding-agent push workflow. The branch therefore keeps the existing Heltec Wi-Fi/API firmware and uses Seeed_GFX for the TRMNL panel. The OpenDisplay files are reference-only and are not compiled into this application. Their GPL-3.0 license is included alongside them; see the third-party notices at ../THIRD_PARTY_NOTICES.md.

## Physical panel prerequisites

The TRMNL kit's 7.5-inch display uses the board's 24-pin FPC connection. Check that the FPC is fully seated with its metal contacts facing upward and the connector latch closed. The display board jumper must link 24Pin to GND. Seeed notes that a reversed FPC can leave the display blank.

## Build and install

From firmware/, install the pinned PlatformIO requirement and run:

    python -m pip install -r requirements.txt
    python -m platformio run -e trmnl_og
    python -m platformio run -e trmnl_og -t upload --upload-port PORT

The interactive installer also lists TRMNL 7.5 OG (experimental). Confirm that the hardware is the TRMNL OG 800 × 480 kit with the XIAO ESP32-S3 Plus and EE04 panel board before uploading. Do not select this target for a bare XIAO or a different Seeed panel combination.

## Verification and remaining hardware check

The automated workflow builds all existing targets plus trmnl_og, checks native frame geometry for all three resolutions, and runs the existing host regression suite with added 800 × 480 rendering, resizing, status, and upload cases. This establishes that the target and host paths compile and agree on frame sizes.

On 2026-12-06, one physical TRMNL 7.5 OG unit with the XIAO ESP32-S3 Plus and EE04/UC8179 800 × 480 panel passed an end-to-end smoke test. The board joined Wi-Fi, reported the panel ready, accepted an authenticated 48,000-byte frame upload, completed the refresh, and returned the expected frame. The hardware check also exercised authorization, malformed-request rejection, binary frames containing null bytes, text and shape rendering, and API status; it restored the exact original frame afterward. Final status was idle with accepted_job=9, completed_job=9, failed_job=0, and display_error=false.

This validates one physical hardware combination and the host-to-board upload path. The TRMNL target remains experimental rather than a supported release profile until more panel batches/revisions and long-term behavior are checked. The Wireless Tracker and Heltec paper12 targets remain compile-only and unverified on their corresponding hardware.
