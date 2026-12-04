# Security and privacy

This application is designed for a trusted local network and nearby setup users. It is not an internet-facing service.

- Every `/api/*` route requires a per-device 256-bit bearer token. The token is generated on first boot, stored in device preferences, and printed to USB serial at startup. Protect serial logs and host configuration files.
- The setup access point is WPA2-protected. Its independent random 20-character password is stored in ESP32 Preferences NVS and shown on the device display while provisioning. The full API token remains separate and is still required for `/api/*` access. The minimal Wi-Fi setup routes are restricted to clients in the setup-access-point subnet.
- The setup page saves the Wi-Fi SSID and password in ESP32 Preferences NVS. This firmware does not enable NVS encryption, so credentials are not protected against physical flash extraction. Wi-Fi credentials are not printed to serial or returned by the API.
- API transport is HTTP, not TLS. The bearer token and request content are visible to anyone able to inspect network traffic. Use trusted encrypted Wi-Fi; do not use a public hotspot or forward port 80 to the internet.
- The browser UI prompts for the bearer token and stores it in that browser's local storage. The host CLI stores it in the user's configuration directory with owner-only permissions where supported.
- Wi-Fi credentials are configured on the device after flashing and are not compiled into the firmware image. Protect the board physically and do not publish flash dumps.
- LoRa is disabled in this build. The SX1262 reset line is held low, the radio driver is not linked, and no radio API or sender is included. Persistent radio settings from earlier firmware are ignored.

Provided as is, without warranty of any kind. You accept all risk from installation and use.
