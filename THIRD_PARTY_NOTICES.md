# Third-party notices

The root `LICENSE` applies to original project files except where a more specific license or notice applies.

## Firmware

The firmware is derived from the [Wireless Paper API](https://github.com/ra-yavuz/wireless-paper-api) by Ramazan Yavuz. It retains the MIT license and copyright notice in [`firmware/LICENSE`](firmware/LICENSE). Firmware-specific security notes and documentation are in `firmware/`.

## Bitmap icons

`host/paper_agent/icons/lucide_bitmaps.json` contains 94 rasterized Lucide icons. Lucide is distributed under ISC; Feather-derived icons retain the Feather MIT notice. Both license texts and source details are included in [`host/paper_agent/icons/`](host/paper_agent/icons/).

## Other dependencies

Python packages and PlatformIO libraries are installed from their upstream package registries or repositories; their own license terms continue to apply. See `host/requirements.lock`, `firmware/requirements.txt`, and `firmware/platformio.ini` for the pinned or declared dependency list.

## OpenDisplay reference material

The files under firmware/reference/opendisplay/ are copied configuration data from OpenDisplay/Firmware_Unified at commit 8cf27e2d2aaea9638e26ca20ad0e630340472353. They are GPL-3.0-licensed reference material, not compiled or linked into this firmware. The corresponding upstream license is included beside the excerpts. The root MIT license does not apply to those files.

## Seeed e-paper driver reference

The TRMNL target uses the upstream Seeed_GFX library pinned in firmware/platformio.ini. Its Setup 502 panel configuration is included under firmware/reference/seeed/ as reference, and its upstream license text is included there. The small local firmware/src/driver.h selects that documented configuration for the build. The local XIAO ESP32-S3 Plus board profile in `firmware/boards/` is adapted from Seeed-Studio/platform-seeedboards (Apache-2.0, commit `b791542c0c85ba67ba434df11d0612fe92fe0a2d`); its license is included as `firmware/reference/seeed/platform-seeedboards-LICENSE.txt`. The pinned PioArduino ESP32 platform is a build dependency.
