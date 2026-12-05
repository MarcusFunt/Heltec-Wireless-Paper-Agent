
# OpenDisplay reference files

These two YAML files are copied verbatim from OpenDisplay/Firmware_Unified at commit 8cf27e2d2aaea9638e26ca20ad0e630340472353.

- heltec-wireless-paper.yaml is the upstream Heltec preset. The comments identify it as untested and state it only approaches the V1.0 panel profile; it does not contain panel drive data for Heltec Wireless Paper V1.1/V1.2.
- ep75-800x480.yaml is OpenDisplay's 7.5-inch monochrome 800 × 480 display profile.
- The same upstream commit's docs/HARDWARE_MATRIX.md marks the s3-n8 Heltec-class target as lacking Wi-Fi/LAN transport. The local agent's required Wi-Fi upload API is why this branch does not transplant OpenDisplay's full firmware.

These files are reference-only. They are not consumed by PlatformIO or linked into the application. The OpenDisplay upstream license is included in this folder; these GPL-3.0 files remain separately licensed from the project's MIT files.
