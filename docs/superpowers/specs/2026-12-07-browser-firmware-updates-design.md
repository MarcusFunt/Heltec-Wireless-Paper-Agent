# Browser Firmware Setup and Updates Design

## Intent

Make initial setup and future firmware updates straightforward from Paper Studio. The browser wizard builds the right firmware for a Heltec Wireless Paper V1.1 or TRMNL 7.5 OG, collects Wi-Fi credentials and an OTA password, and uses USB for first setup or OTA for later updates. Credentials must survive host application updates and remain protected by Windows DPAPI.

## Goals

- Add a Paper Studio browser wizard for firmware setup, build, USB upload, OTA upload, and version status.
- Bootstrap the connected Heltec on COM7 over USB; retain TRMNL support but do not upload to it until it is connected.
- Collect Wi-Fi credentials and let the user choose an OTA password or generate one securely.
- Keep Wi-Fi and OTA credentials encrypted per board under the current Windows user, outside the installed application directory.
- Authenticate OTA updates with the separate OTA password, without sending or logging that password over Wi-Fi.
- Report the firmware version bundled with the host and the version reported by each board.
- Ask before every OTA update. If a board is newer than the bundled firmware, leave it unchanged and tell the user to update the host application.

## Non-goals

- No automatic firmware updates in the background.
- No downgrade of a board that reports a newer firmware version.
- No TRMNL hardware upload until that board is connected and the user asks to continue.
- No change to the existing one-bit display protocol or display rendering behavior.
- No Linux or macOS support for the Windows firmware manager.

## User decisions

- A one-time USB flash is acceptable to bootstrap OTA support.
- The wizard belongs in the browser.
- Persist both Wi-Fi credentials and the OTA password encrypted with Windows DPAPI, separately for each board.
- Prompt before OTA updates.
- If a board is newer than the firmware bundled with the host, do not replace it; report that the host needs an update.
- Extend the existing PowerShell relay rather than add a second Windows service.
- Heltec USB setup/upload is authorized on COM7. Defer TRMNL upload until it is connected.

## Approaches considered

1. **Extend the existing PowerShell relay (selected).** It already runs on Windows, binds only to loopback, and can access DPAPI and COM ports. Keep the browser wizard in Paper Studio and proxy privileged operations through authenticated Studio APIs to the relay. Run long builds and uploads as background jobs so ordinary board traffic remains responsive.
2. **Add a separate Windows firmware-manager service.** This would separate concerns cleanly but introduces another service lifecycle, port, and dependency to install and maintain.
3. **Use browser Web Serial directly.** This avoids a host service but cannot run PlatformIO builds or use DPAPI, and browser support would constrain the workflow.

The PowerShell relay approach was selected by the user. The relay's existing board proxy will remain restricted to registered profiles and the board's status/frame endpoints; firmware management will use distinct, authenticated routes.

## Architecture and behavior

### Browser and host service

- Add a firmware wizard entry in Paper Studio for **Set up by USB**, **Check firmware**, and **Update over Wi-Fi**.
- The browser talks only to same-origin Paper Studio APIs. The Studio server validates its existing local request token and forwards firmware operations to the Windows relay with a separate host-only capability key.
- The relay continues to listen on `127.0.0.1`. Firmware-manager routes do not accept arbitrary proxy paths or public network destinations.
- The relay starts compile, serial, and OTA work as asynchronous jobs. Job status includes bounded, sanitized progress and structured error codes. Secrets and API tokens must not appear in process arguments, job logs, or plaintext job files.
- Update the relay health identity and startup script so an older running relay is replaced when the upgraded host starts.

### Initial USB bootstrap

1. The wizard enumerates serial ports and preselects COM7 when it is available. The user chooses the target board model; the two supported environments are Heltec `paper` and TRMNL `trmnl_og`.
2. The wizard requests SSID, Wi-Fi password, and either a user-chosen OTA password or a cryptographically generated one. Password fields are never written to browser storage. The UI shows the generated password once with a copy control.
3. The host prepares PlatformIO if needed, compiles the chosen environment, and asks for confirmation before writing the board over USB.
4. After the flash, a bounded USB-serial provisioning command writes the Wi-Fi credentials, OTA verifier, and API token into board NVS. Credentials are not added as compiler flags or printed to serial. The board reboots and the wizard waits for its status endpoint.
5. On successful connection, the wizard registers the device with Paper Studio using the board-reported model, resolution, version, URL, and API token. The token is stored in the existing protected device profile; Wi-Fi and OTA secrets are stored by the Windows relay.

The device's existing setup access point remains available as a recovery path if serial provisioning or Wi-Fi connection fails.

### DPAPI credential storage

- Store one encrypted credential document per current Windows user under `%APPDATA%\Heltec Paper Agent`, outside the installation directory so source upgrades preserve it.
- Use `ProtectedData.Protect` with `DataProtectionScope.CurrentUser`; write atomically and keep a non-secret schema version.
- Key records by stable board identity (MAC) and link them to the Paper Studio profile ID. Each record contains the SSID, Wi-Fi password, and OTA password.
- The browser API may submit credentials to the local host but never returns them. The relay decrypts only when provisioning or authorizing an update. Do not copy secrets into `.env`, firmware build flags, command-line arguments, logs, or browser storage.
- Use a cryptographically random generated OTA password (at least 32 random bytes encoded for typing). User-chosen passwords must meet a documented minimum length.

### OTA security and firmware upload

- Add a streaming OTA upload route to the firmware. It requires the existing API bearer token and a proof made with the separate OTA password.
- Use a short-lived, single-use board nonce and an HMAC-SHA-256 proof over the nonce, firmware SHA-256 digest, and target firmware version. The password itself is never sent over Wi-Fi. Reject expired/replayed nonces, wrong hashes, unsupported target versions, and uploads that exceed the inactive application partition size.
- Write through the ESP32 update API to the inactive OTA partition and activate it only after the complete image passes verification. Keep the standard setup AP and display/API behavior available after reboot.
- The relay reads the OTA password from DPAPI, creates the proof, and streams the built binary directly to the selected board. It does not retain the password in the in-memory registered-device URL table.
- Preserve the current API bearer token handling and redaction rules.

### Version checks and prompts

- Use one firmware version source shared by PlatformIO builds, the board status API, and the host wizard. Keep it separate from the host application's package version.
- Return the exact firmware version in `/api/status`; retain the existing `firmware` field for compatibility or migrate callers in the same change.
- The wizard compares the selected board's semantic version with the firmware bundled by the current host:
  - Equal: report that firmware is current.
  - Board older: show both versions and ask before compiling and uploading the host-bundled firmware. Do not update until the user confirms.
  - Board newer: do not upload or downgrade; show that the host application needs an update.
  - Unknown or invalid version: report that it cannot safely compare and require USB/manual recovery.
- Run the version check on Paper Studio startup/page load and whenever the active display changes. An older board triggers a confirmation prompt with an explicit **Later** option; no background poll can initiate a write. The firmware wizard also shows the same version state when opened.

### Supported board scope

- Heltec Wireless Paper V1.1: USB bootstrap on COM7, compile, and physical OTA verification after the implementation is reviewed and tested.
- TRMNL 7.5 OG: compile the `trmnl_og` target and exercise mock/software flows. Do not write firmware to a TRMNL until it is connected and the user explicitly continues.
- Other compile-only firmware environments remain outside this wizard's supported board choices.

## Security and failure behavior

- The relay is loopback-only and management routes require a capability shared only by the local Studio service and relay, plus the Studio's normal local authentication.
- All management requests are bounded in size and validate target model, profile ID, URL, job ID, firmware version, and serial port.
- OTA requests go only to a registered private board address. The relay continues to allow only `/api/status` and `/api/frame` for ordinary proxy traffic; the OTA update route is invoked only by the explicit manager path.
- Return structured errors for missing PlatformIO/Python, invalid port, compile failure, USB timeout, Wi-Fi provisioning failure, offline board, invalid OTA password, replayed/expired challenge, relay failure, and host-too-old.
- A failed build never touches a board. A failed transfer must leave the active firmware partition selected. The wizard offers retry by USB or a recovery setup-AP path where appropriate.

## Tests and verification

- Host tests cover DPAPI round-trip/redaction, secret preservation across repeated host starts, generated and user-set passwords, board/version comparison including newer-board refusal, authenticated relay management routes, job bounds/status, and relay route restrictions.
- Firmware helper tests cover OTA HMAC verification, nonce expiry/replay rejection, version parsing, and board/model environment selection.
- Browser end-to-end tests cover selecting a target and COM port, entering secrets without localStorage, build/upload confirmation, version prompts, secret redaction, and failed jobs.
- Compile Heltec and TRMNL firmware targets. Exercise Heltec USB bootstrap and OTA on the connected COM7 board. Leave the TRMNL hardware upload pending until it is connected.
- Parse all modified PowerShell scripts and run the complete host/firmware test suite.

## Implementation choices left to the builder

- Use the smallest well-tested PowerShell mechanisms for DPAPI, serial handling, job persistence, and hash/HMAC computation available in the supported Windows environment.
- Keep the manager API small and asynchronous; do not widen the relay's ordinary board proxy allowlist.
- Add tests before implementation changes and keep all physical writes behind explicit wizard confirmation.
