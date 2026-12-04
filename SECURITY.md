# Security policy

This project is intended for use on a trusted local Wi-Fi network. The board API uses HTTP, and firmware does not enable encrypted NVS storage; see [`firmware/SECURITY.md`](firmware/SECURITY.md) for the full threat and privacy notes.

Do not include Wi-Fi passwords, API tokens, serial logs containing tokens, or private network details in public issues. Before publishing this repository on GitHub, enable **Private vulnerability reporting** in the repository's Security settings. Use that channel for sensitive reports; use ordinary issues for non-sensitive bugs.

The supported public-release configuration is Windows 11 x64, Docker Desktop with host networking enabled, and the Heltec Wireless Paper V1.1 board. Other firmware targets remain experimental until hardware checks are recorded.
