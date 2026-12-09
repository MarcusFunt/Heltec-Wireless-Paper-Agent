# Browser Firmware Setup and Updates Design

**Status:** Approved for implementation after the detailed security and recovery review.

## Intent

Make first-time firmware setup and future updates straightforward from Paper Studio. The browser wizard builds firmware for a Heltec Wireless Paper V1.1 or TRMNL 7.5 OG, collects Wi-Fi credentials and an OTA password, and uses USB for first setup or OTA for later updates. Keep the Device Relay narrow and split compilation, USB provisioning, OTA transfer, and secret storage into separately testable host components.

## Goals

- Add a browser wizard for firmware setup, build, USB flash, OTA update, and version status.
- Bootstrap the connected Heltec on COM7 over USB; support the TRMNL target, but do not upload to it until it is connected and the user explicitly continues.
- Collect Wi-Fi credentials and let the user choose an OTA password or generate one securely.
- Persist Wi-Fi credentials, each board's OTA key, and each board API token encrypted with Windows DPAPI per board, outside the installed application directory.
- Keep secrets out of browser storage and browser API responses. Keep them out of process arguments, logs, build artifacts, and plaintext files.
- Report the firmware revision bundled with the host and the revision reported by each board.
- Check the selected board on Studio startup/page load and when switching boards. Ask before OTA when the board is older. If the board is newer, leave it unchanged and tell the user the host needs an update.
- On failed first boot, roll back to the prior OTA slot and explain recovery in Studio.

## Non-goals

- No background or silent firmware updates.
- No downgrade of a board that reports a newer firmware revision.
- No TRMNL hardware write until it is connected and the user explicitly continues.
- No change to the existing one-bit display protocol or display rendering behavior.
- No Linux or macOS firmware manager.
- No protection against malware or a compromised process running as the same Windows user, local administrators, or a person with physical flash access.
- No independent project-signature verification of application images in this phase; the trust assumption is defined below.

## Confirmed user constraints

- A one-time USB flash is acceptable to bootstrap OTA support.
- The wizard belongs in the browser.
- Keep Wi-Fi credentials and each board's OTA password encrypted with Windows DPAPI so host application updates preserve them.
- Ask before OTA updates. Never automatically replace firmware on a board that is newer than the host.
- Heltec USB flash is authorized on COM7. Wait for the TRMNL board before any TRMNL upload.
- Do not combine relay routing, serial access, compiling, provisioning, credential handling, and firmware management into one large service. Separate them behind small interfaces.

## Approaches considered

1. **Small Windows host components with on-demand workers (recommended).** Keep Studio as the browser-facing coordinator, retain a narrow Device Relay, and add separate Windows Credential Vault and Job Broker processes. The broker starts a Builder, USB Provisioner, or OTA Update worker for each job. This fits the existing Docker Desktop host-network setup while putting DPAPI and COM access on Windows. The extra local service contracts add some installation work but keep each responsibility separate.
2. **Move Studio out of Docker and run every component in one native Windows app.** This makes DPAPI and COM access direct, but changes the existing supported installation and still couples unrelated work in one process.
3. **Use several always-running Windows services.** This adds separate service lifecycles, accounts, ports, and upgrade paths for components that only need to run during a job.

The recommended process model is a thin Windows Broker and Credential Vault plus short-lived worker processes. This does not install every worker as a Windows Service. The full design remains pending user approval.

## Component boundaries and deployment

The current Paper Studio runs in a Docker Desktop container with host networking, while the PowerShell Device Relay runs on Windows loopback. Keep that deployment. Add two small Windows host processes: a Firmware Job Broker and a DPAPI Credential Vault. Studio, CLI, and MCP clients call the Vault through an authenticated loopback API; only Studio can call the Broker. CLI/MCP have no Broker capability and cannot start firmware jobs. The Broker starts the separate build, USB, and OTA worker processes; those workers exit when their jobs finish. The Broker does not build, open serial ports, route board API calls, or decrypt credentials.

| Component | Owns | Must not own |
| --- | --- | --- |
| Paper Studio workflow API | Wizard UI/API, device selection, version comparison, explicit confirmation, browser job progress, profile metadata | Serial ports, compilation, DPAPI decryption, firmware transfer |
| Firmware Job Broker (Windows) | Validate job envelopes, launch/cancel the selected worker, relay bounded progress and results | Board credentials, build logic, COM operations, board routing |
| Device Relay (PowerShell) | Loopback routing to registered board URLs for `/api/status` and `/api/frame`; forward the caller's `Authorization` header for that request | Credential lookup or retention, compilation, serial access, provisioning, OTA management |
| DPAPI Credential Vault (Windows) | Encrypt/store per-board secrets and serve authorized host clients and workers over its local authenticated API | Browser access, UI prompts, builds, board routing |
| Firmware Builder worker (Windows) | Compile one pinned PlatformIO target and publish an immutable artifact manifest plus images | Board API calls, serial ports, Wi-Fi or OTA secrets |
| USB Provisioner worker (Windows) | Enumerate and positively check a COM target, flash a supplied artifact, enroll/rotate credentials over USB serial | Compilation, OTA, Device Relay routing |
| OTA Update worker (Windows) | Revalidate a selected board, verify artifact bytes, authenticate, stream the app image, confirm first boot | Compilation, serial ports, generic relay proxying, user-interface prompts |

The Studio container and Windows services communicate only over loopback. Vault requests use an install-scoped capability, stored in an owner-only file under `%APPDATA%\Heltec Paper Agent` and mounted read-only into the trusted Studio/CLI/MCP containers. Broker requests use a separate capability mounted only into the Studio container. Each RPC authenticates an HMAC-SHA-256 over method, path, timestamp, single-use nonce, and body digest; reject stale timestamps and reused nonces. No capability is delivered to browser JavaScript. Default service ports are Relay `19001`, Vault `19002`, and Job Broker `19003`; they remain configurable and loopback-only. The Vault process runs as the interactive Windows user, not `LocalSystem`, so `DataProtectionScope.CurrentUser` resolves to Marcus' Windows user profile. The API token may be present briefly in trusted Studio/CLI/MCP process memory and in the `Authorization` header forwarded by the relay; the relay does not persist it.

The Builder needs outbound internet access to download the exact pinned PlatformIO packages when they are not cached. Its prohibition on contacting boards is a code-level policy, not an OS-enforced network boundary. This design does not claim that a process running as the normal user is unable to reach a private address. Enforced network isolation would require a separate Windows sandbox/firewall design.

The Relay and OTA worker accept only the selected registered profile, resolve it to private/LAN or known setup-AP addresses, reject mixed public/private DNS answers, and disable redirects to other hosts.

## Browser and local API security

- Studio listens only on `127.0.0.1` at the configured port; the Docker port is not exposed to the LAN.
- Validate `Host` against `localhost` and `127.0.0.1` at the configured port. Reject other host values to prevent DNS-rebinding access.
- For every `/api/studio/*` browser request, require the random Studio authentication header, an exact same-origin `Origin` matching the active Studio origin, and reject `Sec-Fetch-Site: cross-site`. No CORS permissions are returned.
- Every state-changing browser request also requires a separate per-page CSRF token header. The authentication and CSRF values are served only by the same-origin Studio page and never stored in browser storage.
- The Vault and Job Broker accept only authenticated service-to-service requests; the browser is not given their ports, capability, or responses.
- Keep API responses `Cache-Control: no-store`; never include board API tokens, Wi-Fi passwords, OTA keys, or the service capability.

## Board API token consumers and lifecycle

The current firmware requires `Authorization: Bearer <token>` for every `/api/*` route, including `/api/status` and `/api/frame`. The setup routes `/setup/networks` and `/setup/connect` are the exception: firmware limits them to clients on the board setup access point. The current relay forwards bearer headers on status/frame requests and discards the token after its registration probe. Keep that pass-through behavior, but remove the token from relay profile registration.

| Consumer | Token flow |
| --- | --- |
| Paper Studio and its `DeviceClient` | Request the selected profile token from the Vault in server memory, then send it in the bearer header through the Relay. The Studio browser never receives it. |
| `paperctl` CLI | Use the same host credential provider; prompt through a hidden input only when adding or repairing a profile. Never accept a token in a command-line argument or return it in command output. |
| MCP server | Use the same host credential provider for status/frame calls. MCP results identify the device and outcome but never return the token. |
| Device Relay | Store only profile ID and validated board URL. Forward the caller's bearer header unchanged for each allowed status/frame request; do not log or persist the header. Profile registration accepts only ID and URL and performs no authenticated probe. |
| USB Provisioner | Capture a newly generated token during enrollment, store it in the Vault, then acknowledge enrollment over serial. |
| OTA Update worker | Retrieve the selected profile's token for the authenticated OTA challenge/upload/confirmation routes; keep it only in worker memory for that job. |
| Embedded board web UI | The current page stores the token in `localStorage`. Change it to keep the token only in page memory, prompt again after reload, and offer USB recovery if unavailable. |
| `configure-board.ps1`, `firmware/tools/paper.py`, and hardware checks | Use a hidden prompt or the host Vault provider; do not use token arguments, saved shell history, or plaintext `.env` values. |

On first firmware boot, the board generates a 256-bit API token using the ESP hardware RNG and stores it in NVS. A USB enrollment session explicitly reads the token once and sends it to the Vault. Change the current normal-boot serial print so it does not repeatedly disclose the token. A manual profile-add flow accepts the existing serial token and stores it in the Vault.

Rotate API tokens only through an explicit USB workflow. Use a staged two-phase exchange: the board generates and stages a new token, the Vault stores it encrypted, the Provisioner sends commit, and the board activates it. If the process is interrupted, the old token stays active until commit; a saved staged token remains available to finish. If the Vault is lost, the user can connect USB and rotate without knowing the old token.

## DPAPI Vault, migration, and recovery

- Store one versioned DPAPI-protected secret document under `%APPDATA%\Heltec Paper Agent`, outside the installation directory. Protect it using `DataProtectionScope.CurrentUser` and write atomically.
- Store SSID, Wi-Fi password, OTA password/key material, board API token, derivation parameters, and profile linkage by stable board identity (ESP eFuse MAC). Browser profile responses expose only metadata and whether credentials exist.
- Current device profile JSON stores API tokens in clear text. Migrate each token using an idempotent journal: lock configuration; create and verify a DPAPI-protected backup; write and verify encrypted Vault entries keyed by profile/device; atomically replace profile JSON with metadata and Vault references; then remove any plaintext temporary or legacy backup files. Do not remove the original configuration before the protected backup and Vault entries are verified.
- If migration stops at any step, startup resumes from the journal without overwriting a different token. After successful migration, tests must confirm the old JSON and all migration backups contain no plaintext token. The protected backup preserves the original state without keeping an unencrypted copy.
- Host upgrades leave the per-user Vault, configuration, and per-device designs untouched.
- DPAPI scope does not bind decryption to one process. It protects stored bytes from other Windows accounts and casual file copying, while any process running as the same user can call `Unprotect` if it can access the ciphertext. The Vault/API boundaries reduce accidental exposure and clarify access; they are not a defense against same-user malware or a compromised Studio/worker process.
- If the Windows user profile or Vault is lost, old Wi-Fi/API/OTA secrets cannot be decrypted. Re-enter Wi-Fi through USB or the board's setup AP, rotate the API token over USB, and set a new OTA password/key over USB. Do not pretend that DPAPI secrets can be recovered after loss.

## Firmware targets, USB identity, and flash policy

| Target | Current board identity | Flash | Host support |
| --- | --- | ---: | --- |
| `paper` | Heltec Wireless Paper V1.1, ESP32-S3 | 8 MiB | USB bootstrap and OTA validation on COM7 |
| `trmnl_og` | TRMNL 7.5 OG with XIAO ESP32-S3 Plus + EE04/UC8179 | 16 MiB | Compile/software validation now; physical write only after connection and user confirmation |

COM7 is only a preselection. Before any USB write, the wizard displays COM port/device-instance ID, VID/PID where Windows exposes them, ESP chip family, flash manufacturer/capacity, eFuse MAC suffix, selected model/hardware revision, target firmware, and images to be written. The Provisioner probes the device again immediately before flashing and blocks a chip, capacity, or reported-identity mismatch. If USB IDs do not identify a board model uniquely, the wizard requires the user to confirm the model printed on the board; it must not claim COM7 itself proves board identity. The final confirmation names the exact detected target.

The project currently uses PlatformIO's `default_8MB.csv` for both targets. Pin a repository-owned copy of this exact layout for both environments; TRMNL's additional physical flash remains unused for now:

| Partition | Offset | Size | Purpose |
| --- | ---: | ---: | --- |
| `nvs` | `0x9000` | `0x5000` | Wi-Fi, API token, OTA verifier, and preferences |
| `otadata` | `0xE000` | `0x2000` | Active OTA slot state |
| `app0` / `ota_0` | `0x10000` | `0x330000` | Application slot 0 |
| `app1` / `ota_1` | `0x340000` | `0x330000` | Application slot 1 |
| `spiffs` | `0x670000` | `0x180000` | Existing filesystem allocation |
| `coredump` | `0x7F0000` | `0x10000` | Crash dump |

The Builder rejects any app image larger than `0x330000` bytes. USB flashing uses the artifact manifest's offsets and writes only the bootloader, partition table, selected app slot, and `otadata` initialization required for the migration. It never runs a full-chip erase by default. Keep NVS at offset `0x9000` with size `0x5000`, preserving Wi-Fi and current API settings. If a future layout must move or resize NVS, first create a DPAPI-protected raw NVS backup and show the user which settings will be restored; only a separate explicit confirmation may erase it. USB ROM download mode remains the recovery path if normal firmware does not boot; the setup AP remains available when the firmware starts but Wi-Fi is not configured.

## Version and hardware compatibility

- Use Semantic Versioning 2.0.0 for firmware revisions, parsed as numeric major/minor/patch plus prerelease identifiers. Never compare versions lexicographically. Build metadata does not affect precedence.
- A bundled support manifest maps each exact board model and hardware revision to allowed firmware revisions, OTA protocol, partition-layout ID, flash capacity, and current host-supported revision.
- Equal versions show **Current**. A lower board version shows both versions and asks once before OTA; **Later** leaves it unchanged. A higher board version is left untouched and Studio says the host needs an update. Unknown/malformed versions, unsupported hardware revisions, or incompatible partition/protocol values disable OTA and offer USB/manual recovery. If older firmware has no OTA protocol, the wizard directs the user to the authorized one-time USB bootstrap.
- On page load and device switching, status checks are read-only. Immediately before a write, the OTA worker fetches fresh authenticated status and revalidates eFuse identity, model, hardware revision, firmware version, OTA protocol, partition layout/capacity, URL, and artifact compatibility.
- SemVer prereleases follow SemVer ordering (`2.0.0-rc.1` is older than `2.0.0`). Invalid or missing values are **Unknown**, never coerced to `0.0.0`.

## Reproducible artifacts

- Pin PlatformIO Core, each platform release/commit, framework, compiler/toolchain packages, and libraries. Replace movable tags with immutable commit IDs where a dependency is git-based; record the resolved package versions and hashes in the build lock/manifest.
- Build only from a named source commit and source-tree digest. Mark local dirty-tree builds as development artifacts and do not present them as release firmware.
- Each canonical manifest payload records target model/hardware revision, firmware SemVer, source commit/tree digest, PlatformIO/platform/framework/compiler versions, dependency versions/hashes, partition-layout ID, and filename/size/SHA-256 for every image.
- Define the artifact ID as the SHA-256 of the canonical manifest payload, excluding the artifact ID field itself. Store artifacts under that content-addressed ID. Create atomically and never replace an existing ID. The OTA worker validates manifest-to-file hashes before opening and hashes the bytes again while streaming. Any mismatch aborts before activation.
- Configure deterministic build settings where the toolchain supports them and verify two clean builds from the same locked inputs produce the same image hashes. If a dependency prevents byte-for-byte reproducibility, record the reason and actual hashes and do not claim the output is reproducible. Content hashes detect accidental artifact changes; same-user malware is outside the threat model.

## OTA authorization and firmware trust

### OTA key format

- The host generates a cryptographically random 32-byte OTA key when the user chooses the generated option. Store the key only in the DPAPI Vault and provision the corresponding 32-byte HMAC key to board NVS; never return it to browser JavaScript or include it in a response.
- For a user-chosen passphrase, require at least 15 characters. Derive a 32-byte HMAC key on the host using PBKDF2-HMAC-SHA-256, 600,000 iterations, and a fresh 16-byte per-board salt. Store the passphrase, salt, and KDF version in the DPAPI Vault; provision the derived key to the board over USB. The board does not receive or store the original passphrase.
- Limit each board to one live OTA challenge, valid for 60 seconds, generated with `esp_fill_random`. Consume it on the first proof attempt, valid or invalid. Persist consecutive failed-proof count in NVS so reboot does not reset rate limiting; after five consecutive failures, reject new attempts for five minutes. A reboot during lockout restarts the full five-minute delay. A valid proof or USB recovery clears the count. These values are protocol constants and are tested.

### Challenge and proof

The authenticated challenge response contains a fresh 16-byte random nonce from the board RNG, its eFuse MAC, model slug, hardware revision, current firmware revision, OTA protocol version, and partition-layout ID. The HMAC proof is `HMAC-SHA-256(ota_key, message)` where `message` is the following exact byte sequence:

```text
ASCII("PAPER-OTA") || 0x00 || 0x01 ||
nonce[16] || image_sha256[32] || efuse_mac[6, network byte order] ||
uint16_be(model_slug_length) || ASCII(model_slug) ||
uint16_be(hardware_revision_length) || ASCII(hardware_revision) ||
uint16_be(target_semver_length) || ASCII(canonical_target_semver) ||
uint16_be(partition_layout_id_length) || ASCII(partition_layout_id)
```

The model slug is one of the fixed lowercase ASCII identifiers in the support manifest. The target SemVer is ASCII `MAJOR.MINOR.PATCH[-PRERELEASE]` without a leading `v` or build metadata. Length fields are unsigned 16-bit big-endian byte counts. The board builds the expected message from its own identity and supported target. It rejects expired/replayed nonces, cross-device or cross-model proofs, wrong digests, unsupported versions/layouts, and oversized images. The board API bearer token authorizes the route; the independent OTA key authorizes the update. The password/passphrase itself is never sent over Wi-Fi.

## Explicit write authorization

Firmware writes are available only in the Studio browser wizard in this phase; CLI and MCP may query boards and perform ordinary frame operations but cannot build/flash/update firmware. A Builder compile job needs no write authorization because it does not touch hardware. Before USB flash or OTA, Studio presents the exact detected target, artifact digest, target revision, and operation, then mints a one-use signed `WriteGrant` after the user confirms. The grant binds operation, profile ID, board MAC/model/hardware revision, artifact digest, target revision, and (for USB) Windows COM device-instance ID; it has a random nonce and expires after 60 seconds. The Broker durably records the nonce as consumed before launching a writer. Retries require new user confirmation and a new grant; a repeated request returns the existing job result and never reflashes. The Broker and worker re-probe the target and reject missing, expired, reused, or mismatched grants before any write. The grant-signing capability is available only to Studio and the Broker, never CLI/MCP or browser JavaScript.

### Image authenticity assumption

The selected phase-one trust model treats the installed host package, Builder, OTA worker, their pinned dependencies, and the per-board credentials as trusted to install an image. The HMAC proves possession of the per-board OTA key and binds authorization to one exact image digest/target; it does not prove that the image was produced by a trusted source. A compromised trusted host process, or an attacker with both the board API token and OTA key, can authorize arbitrary bytes. This phase does not enable ESP Secure Boot or board-side project-signature verification. Secure Boot V2 for ESP32-S3 is a separate opt-in because it requires private signing-key management and permanently programs eFuses on each device. If the user requires the board to reject images not signed by a project key, that is a separate trust-model decision before implementation.

The firmware uses HTTP, not TLS. The bearer API token is therefore visible to an on-path observer on the board network. Use only a trusted Wi-Fi network; never expose board port 80 to the internet. This workflow protects the OTA passphrase from transmission but does not hide the API bearer token from network observers.

## Activation, first-boot checks, and rollback

- Both targets use the pinned dual-slot partition layout above and must build the ESP-IDF bootloader with `CONFIG_BOOTLOADER_APP_ROLLBACK_ENABLE=y`; do not rely on an SDK default.
- On upload, stream only to the inactive `ota_0`/`ota_1` slot, verify the final size and SHA-256, call `esp_ota_end`, then set the new boot partition. Until that boot selection, interruption or bad proof leaves the active partition untouched.
- The new app starts in `ESP_OTA_IMG_PENDING_VERIFY`. Before accepting host confirmation it checks NVS, board/model identity, partition layout, OTA protocol, API route startup, and display-driver initialization. It starts Wi-Fi and the recovery setup AP path as appropriate.
- The board's confirmation deadline is 300 seconds from first execution in `ESP_OTA_IMG_PENDING_VERIFY`. The OTA worker waits up to 240 seconds from reboot for authenticated `/api/status`, leaving a 60-second margin to validate identity/model/revision/layout and call authenticated `/api/ota/confirm`. The board reports remaining time; the worker refuses to confirm with fewer than 30 seconds remaining. Only after confirmation does firmware call `esp_ota_mark_app_valid_cancel_rollback()` and report completion.
- If self-check fails, the app calls `esp_ota_mark_app_invalid_rollback_and_reboot()`. If it crashes, loses power, or resets while pending verification, the bootloader rolls back on the next boot. If the 300-second host confirmation deadline expires, the app rejects itself and reboots so the previous slot is selected. A watchdog reset also leaves rollback available.
- Studio reports **Completed** only after confirmation and a fresh status read. If the target does not return within the worker's 240-second confirmation window, show **Waiting for rollback** and continue read-only polling until 360 seconds from reboot for the previous revision. If it remains unreachable, show setup-AP and COM recovery steps; never retry the write automatically.
- The prior OTA slot remains available until the new app is marked valid. The app marks itself valid only after the external host confirms its identity and status, not merely because the program reached `setup()`.

## Firmware setup and recovery flow

1. The wizard enumerates Windows serial devices and preselects COM7 if present. It displays the detected fingerprint and requires explicit model/physical-label confirmation.
2. The user enters Wi-Fi credentials and chooses/generates an OTA key. Studio sends them to the Vault; fields are cleared after save and are never placed in browser storage.
3. The Builder compiles the chosen environment and returns the locked artifact. Before USB flash, Studio shows the exact COM device, chip/flash identity, board model, target revision, images, and partition/NVS preservation policy, then asks for confirmation.
4. The USB Provisioner flashes only manifest-listed images, enrolls the API token and OTA key into NVS, provisions Wi-Fi, stores secrets in the Vault, and waits for the board's authenticated status.
5. After verification, Studio registers profile metadata and creates/opens that board's independent native-resolution design. TRMNL may be compiled and software-tested while absent; do not flash it until it is physically connected and the user confirms its identity and target.

If the Vault is lost, USB can re-enroll or rotate secrets. If OTA does not return after reboot, automatic slot rollback is attempted before Studio offers recovery. If normal firmware cannot start, retain the ESP ROM USB recovery route. Setup AP credential changes remain restricted to clients connected to the board AP.

## Structured failures

Return stable error codes for dependency download failure, missing PlatformIO, unsupported board/hardware revision, OTA-not-supported/USB-bootstrap-required, USB device mismatch, invalid flash capacity, invalid API token, DPAPI/Vault failure, migration recovery, missing credential, build failure, artifact integrity failure, wrong target, offline board, expired/replayed OTA nonce, rate limit, failed first boot, rollback detected, relay failure, setup-AP recovery, and host-too-old. Each failure names the target and the next recovery action without exposing secret values.

## Tests and verification

- Vault: DPAPI round-trip/current-user scope; migration interruption at each journal step; protected backup restore; no plaintext tokens in config, temp, or legacy backup files after success; host update persistence.
- API token paths: authenticated status/frame through Relay; Relay registration carries no token; valid bearer is forwarded but never logged/persisted; Studio, CLI, MCP, profile add, `configure-board.ps1`, and recovery results never return tokens; embedded board UI does not use localStorage.
- Browser security: reject untrusted Origin, invalid Host, cross-site `Sec-Fetch-Site`, missing CSRF/auth headers, and verify no CORS access to Studio, Vault, or Broker.
- Component contracts: USB Provisioner consumes an artifact without compiling; OTA worker has no COM code; Builder has no board API client and only resolves locked PlatformIO dependencies by code policy; Relay cannot proxy management routes or arbitrary hosts.
- Build/artifact: locked dependency resolution; two clean builds hash-match where supported; manifest/file mismatch or artifact replacement is rejected before upload and detected during streaming.
- USB: wrong chip family, unexpected flash capacity, changed COM device instance, incompatible USB IDs/fingerprint, and board/model mismatch all block flash; verify no full erase and preserve NVS.
- OTA: KDF known vectors; malformed/prerelease SemVer; nonce expiry/replay; cross-device substitution; wrong MAC/model/revision/layout; wrong digest; image overflow; API-token failure; rate limiting.
- Write authorization: no OTA/USB job without a valid one-use Studio `WriteGrant`; reject altered targets, artifacts, ports, expired grants, and replayed grants; verify CLI/MCP cannot invoke the Broker.
- Rollback: power loss during upload, after slot selection, during first boot; failed local check; no host confirmation by 300 seconds; worker's 240-second confirmation window and 360-second observation deadline; watchdog reset; previous-slot boot and Studio rollback report.
- Physical: compile Heltec and TRMNL targets; exercise Heltec enrollment/USB recovery/OTA on COM7; keep TRMNL physical write pending until connected and explicitly confirmed.

## Implementation order

1. Define the support matrix, SemVer parser, local API origin/CSRF contract, worker envelopes, and artifact manifest.
2. Add the Windows DPAPI Vault and token-migration journal; update Studio, CLI, MCP, scripts, and firmware UI token flows.
3. Add the thin Windows Firmware Job Broker and authenticated Docker-to-host loopback contract.
4. Pin PlatformIO inputs, add the repository-owned dual-slot partition table, and implement the immutable Builder artifact store.
5. Add USB fingerprinting, exact-target confirmation, non-destructive flash policy, first enrollment, and staged credential rotation.
6. Add board-side firmware identity/version fields, OTA challenge/HMAC verification, replay/rate limits, pending-verify checks, and rollback.
7. Add the isolated OTA worker and Studio version prompts, update confirmation, job state, and recovery flow.
8. Run host, worker-boundary, browser, firmware, CLI/MCP, and physical Heltec verification. Do not perform the TRMNL hardware upload until the board is connected and confirmed.

## References

- [Microsoft `DataProtectionScope`](https://learn.microsoft.com/en-us/dotnet/api/system.security.cryptography.dataprotectionscope): `CurrentUser` associates protected data with the current user context; it is not per-process access control.
- [ESP-IDF v5.3 OTA guide for ESP32-S3](https://docs.espressif.com/projects/esp-idf/en/release-v5.3/esp32s3/api-reference/system/ota.html): dual OTA slots, `otadata`, pending verification, and rollback behavior.
- [ESP-IDF Secure Boot V2 for ESP32-S3](https://docs.espressif.com/projects/esp-idf/en/v5.5.3/esp32s3/security/secure-boot-v2.html): Secure Boot V2 and eFuse configuration; any enablement must be a separate reviewed first-flash decision.
- [OWASP Password Storage Cheat Sheet](https://cheatsheetseries.owasp.org/cheatsheets/Password_Storage_Cheat_Sheet.html): PBKDF2-HMAC-SHA-256 iteration guidance.

**Approval gate:** This revised draft replaces the earlier proposal to put firmware management routes and work into the PowerShell relay. Do not begin implementation until the user approves the detailed service split, the host-trust assumption, and the credential/API flows described here.
