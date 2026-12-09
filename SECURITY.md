# Security policy

This project is intended for use on a trusted local Wi-Fi network. The board API uses HTTP, and firmware does not enable encrypted NVS storage; see [`firmware/SECURITY.md`](firmware/SECURITY.md) for the full threat and privacy notes.

The Windows host stores Wi-Fi credentials, board API tokens, and OTA key material in a DPAPI `CurrentUser` Vault under `%APPDATA%\Heltec Paper Agent`, outside the installation directory. This protects the stored bytes from other Windows accounts and casual file copying. DPAPI does not bind decryption to one process: software running as the same Windows user, an administrator, compromised dependencies, or someone with physical board access is outside this protection boundary. The local Vault and firmware Broker use authenticated loopback RPC; the browser does not receive service capabilities or stored credentials.

The Firmware Builder needs network access to download pinned PlatformIO dependencies. Its rule against contacting boards is enforced in code, not by an OS network sandbox. Firmware updates require an explicit Studio confirmation. OTA HMAC authorization binds an update to a board identity and image digest, but this phase does not verify a project signing key; the installed host package and its pinned build dependencies are trusted to choose firmware. The board uses HTTP, so an on-path observer on the Wi-Fi network can see its API bearer token. Do not expose the board API to the internet.

If the DPAPI Vault is lost, its Wi-Fi, API-token, and OTA credentials cannot be recovered. Reconnect by USB and use the Studio firmware wizard to enter new Wi-Fi/OTA credentials and rotate the API token. The firmware preserves NVS during the bounded USB flash procedure; a full-chip erase is not the default recovery path.

Do not include Wi-Fi passwords, API tokens, serial logs containing tokens, or private network details in public issues. Before publishing this repository on GitHub, enable **Private vulnerability reporting** in the repository's Security settings. Use that channel for sensitive reports; use ordinary issues for non-sensitive bugs.

The supported public-release configuration is Windows 11 x64, Docker Desktop with host networking enabled, and the Heltec Wireless Paper V1.1 board. Other firmware targets remain experimental until hardware checks are recorded.
