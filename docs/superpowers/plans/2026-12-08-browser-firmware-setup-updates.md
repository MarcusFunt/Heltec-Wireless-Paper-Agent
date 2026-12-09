# Browser Firmware Setup and Updates Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Add a browser wizard and separated Windows components for safe Heltec/TRMNL firmware build, USB setup, and confirmed OTA updates.

**Architecture:** Paper Studio owns the workflow and browser security; a DPAPI Vault owns secrets; a thin Broker launches isolated Builder, USB Provisioner, and OTA workers; the existing PowerShell Relay remains limited to authenticated status/frame routing. Firmware owns token-gated APIs, update authorization, dual-slot activation, and rollback.

**Tech Stack:** Python 3.10+, PowerShell, Windows DPAPI CurrentUser, PlatformIO/ESP-IDF Arduino targets, existing Paper Studio HTML/HTTP API and host test suite.

**Spec:** `docs/superpowers/specs/2026-12-07-browser-firmware-updates-design.md`

## Global Constraints

- Studio, Relay, Vault, and Broker bind to loopback; browser calls require exact same-origin checks, a per-page CSRF token for writes, and no CORS.
- DPAPI CurrentUser protects secrets at rest for the Windows user; it does not protect against same-user malware, administrators, compromised dependencies, or physical flash access.
- Board APIs require Bearer tokens; Relay forwards per-request Authorization and never stores tokens.
- Browser responses, browser storage, logs, CLI/MCP results, process arguments, and build artifacts contain no Wi-Fi credentials, API tokens, OTA keys, or service capabilities.
- Heltec Wireless Paper V1.1 uses COM7 when detected, but the wizard must positively identify and reconfirm the exact USB target before writing; TRMNL may be compiled and software-tested but never flashed before connection and explicit confirmation.
- Use a repo-owned dual-slot 8 MiB table: NVS `0x9000/0x5000`, OTA data `0xe000/0x2000`, app slots `0x10000/0x330000` and `0x340000/0x330000`, SPIFFS `0x670000/0x180000`, coredump `0x7f0000/0x10000`; do not full-chip erase.
- Firmware versions use SemVer 2.0.0; malformed/unknown versions never authorize an update, and a board newer than the host is left untouched.
- Auto OTA keys are 32 random bytes; user passphrases require at least 15 characters and use PBKDF2-HMAC-SHA-256 (600,000 iterations, 16-byte per-board salt, 32-byte output).
- OTA proof uses the canonical message, one-use 16-byte nonce with 60-second lifetime, a five-failure/5-minute lockout, and target identity, revision, layout, and image digest bindings from the spec.
- Browser confirmation grants are one-use, expire after 60 seconds, bind operation/profile/identity/artifact/target (and USB device instance for flash), and are consumed durably before launch.
- OTA keeps dual-slot rollback enabled; first-boot checks must pass before the host confirms the new application. No automatic retries or downgrades.
- The host trusts its installed Builder and dependencies to produce images; project-signed firmware verification is outside this phase.

## Review Focus

- A malformed or prerelease version, missing status field, or unsupported hardware revision must never be treated as an older compatible board; pin this in Task 1 and Task 7.
- A crash at each credential migration journal step must recover without leaving a plaintext token or backup after successful migration; pin this in Task 2.
- A browser request with a hostile Origin, wrong Host, reused CSRF token, or stale write grant must be rejected before secret access or worker launch; pin this in Task 1 and Task 6.
- A mismatched USB identity, wrong flash capacity, oversized app, or interrupted flash must not erase NVS or write an unconfirmed target; pin this in Task 4.
- A replayed/cross-device OTA proof, power loss during transfer/first boot, or failed health check must reject or roll back and provide an actionable recovery result; pin this in Task 5 and Task 7.

---

### Task 1: Define Shared Contracts and Studio Request Security

**Files:**
- Create: `host/paper_agent/firmware_contracts.py`
- Modify: `host/paper_agent/studio.py`
- Test: `host/tests/test_firmware_contracts.py`, `host/tests/test_studio_security.py`, `host/tests/test_studio_browser.py`

**Interfaces:**
- Produces `parse_semver(value)`, `compare_versions(left, right)`, `host_origin(host, port)`, `validate_browser_request(headers, expected_origin, csrf_required)`, and schema validators for job envelopes and artifact manifests.
- Version comparison follows SemVer 2.0.0; build metadata is ignored and unknown/malformed values are rejected.
- Studio validates Host on every request; `/api/studio/*` requires exact Origin, rejects `Sec-Fetch-Site: cross-site`, adds no CORS, uses per-page auth plus CSRF for state changes, and sends `Cache-Control: no-store`.

- [x] Write failing tests for SemVer ordering/invalid values and Host/Origin/CSRF rejection, including Review Focus cases.
- [x] From `host/`, run `python -m pytest tests/test_firmware_contracts.py tests/test_studio_security.py -q`; confirm the new cases fail for missing behavior.
- [x] Implement the shared validators and request checks with no secret-bearing response fields.
- [x] From `host/`, run `python -m pytest tests/test_firmware_contracts.py tests/test_studio_security.py tests/test_studio_browser.py -q` and confirm all runnable tests pass.

### Task 2: Add Windows DPAPI Vault and Credential Migration

**Files:**
- Create: `host/paper_agent/vault_client.py`, `host/windows/credential-vault.ps1`
- Modify: `host/paper_agent/config.py`, `host/paper_agent/device.py`, `host/paper_agent/cli.py`, `host/paper_agent/mcp_server.py`, `host/compose.yaml`, `board-relay.ps1`
- Test: `host/tests/test_vault_client.py`, `host/tests/test_host.py`

**Interfaces:**
- `VaultClient.get_secret(profile_id, kind)`, `put_secret(profile_id, kind, value)`, `delete_profile(profile_id)`, and `health()` use authenticated loopback RPC; plaintext exists only in caller memory.
- Profile JSON retains non-secret metadata only. Migration uses an idempotent journal and DPAPI-protected temporary backup; it removes plaintext source and temporary/legacy backups only after a successful protected write.
- Studio/CLI/MCP `DeviceClient` resolve bearer tokens server-side; output remains redacted.

- [x] Write failing tests for secret-free profiles, redacted public APIs, idempotent migration, and injected interruption/recovery at every journal step.
- [x] Run targeted pytest tests and confirm expected failures before implementation.
- [x] Implement the Vault PowerShell process with DPAPI CurrentUser, atomic writes, authenticated RPC, and Python client; move all token consumers to it.
- [x] Run targeted tests, including migration recovery, token redaction, real DPAPI storage, and relay registration checks.

Task 2 verification: from `host/`, `python -m pytest tests -q`; `docker compose config --quiet`; PowerShell syntax parse; Windows DPAPI Vault round trip.

### Task 3: Implement Firmware API Identity and Secure Credential Lifecycles

**Files:**
- Modify: `firmware/src/main.cpp`, `firmware/include/web_ui.h`, `firmware/include/board*.h`, `firmware/platformio.ini`, `configure-board.ps1`, `firmware/tools/paper.py`
- Create: `firmware/partitions/paper_ota_8mb.csv`
- Test: `firmware/tests/test_client.py`, `firmware/tests/test_wifi_portal.py`, firmware C++ policy tests

**Interfaces:**
- Status reports canonical firmware SemVer, model slug, hardware revision, MAC identity, OTA protocol, layout ID, and app capacity.
- All `/api/*` routes, including status/frame/OTA, require Bearer API token; setup routes remain setup-AP-only.
- API token is generated from ESP hardware RNG and is revealed only during explicit USB enrollment; embedded UI keeps it in page memory and prompts after reload.
- Wi-Fi credentials and OTA key enrollment/rotation use the USB provisioning protocol; normal boot never prints credentials.
- Both targets explicitly enable app rollback and use the repo-owned dual-slot table.

- [x] Write failing firmware/client and host policy tests for identity/version fields, token gating, no boot token print, no localStorage token, and partition/layout support matrix.
- [x] Run relevant host and firmware tests and confirm expected failures.
- [x] Implement firmware identity, credential lifecycle, fixed partition table, and rollback configuration.
- [x] Run the relevant tests and compile both PlatformIO environments without flashing either board.

### Task 4: Add Builder and Positively Identified USB Provisioner

**Files:**
- Create: `host/paper_agent/build_worker.py`, `host/paper_agent/usb_worker.py`, `host/paper_agent/artifacts.py`, `host/paper_agent/usb_identity.py`
- Modify: `firmware/platformio.ini`, `host/tests/test_host.py`
- Test: `host/tests/test_firmware_workers.py`, `host/tests/test_artifacts.py`

**Interfaces:**
- `build_firmware(target, source_revision, artifact_root) -> ArtifactManifest` uses pinned dependencies, clean/reproducible source, content-addressed immutable artifact storage, and per-image size/hash entries.
- `probe_usb(port) -> UsbFingerprint` reports chip, VID/PID, flash vendor/size, MAC suffix, model/hardware, and device instance.
- `flash_confirmed(manifest, fingerprint, write_grant) -> JobResult` writes only listed offsets, rejects a >`0x330000` app and all identity/capacity mismatches, preserves NVS, and never full-chip erases.
- USB worker obtains the one-use grant and secrets from trusted host IPC, never arguments or logs.

- [x] Write failing tests for immutable artifact hashes, oversized image rejection, wrong USB identity/capacity, unconfirmed target, and interrupted flash policy.
- [x] Run targeted tests and confirm failures.
- [x] Implement isolated build/artifact and USB worker modules, with fake serial/esptool boundaries for host tests and actual hardware probing in the worker.
- [x] Run targeted tests and compile Heltec and TRMNL artifacts; do not flash TRMNL.

### Task 5: Implement Board OTA Challenge, Authentication, and Rollback

**Files:**
- Modify: `firmware/src/main.cpp`, firmware OTA headers and `firmware/platformio.ini`
- Create: firmware OTA protocol/policy modules as needed
- Test: firmware OTA policy/protocol tests and host canonical-HMAC tests

**Interfaces:**
- Board emits a one-use 16-byte random nonce expiring in 60 seconds; every proof attempt consumes it.
- Host proof uses the exact canonical byte string from the spec, HMAC-SHA-256, image digest, MAC, model, hardware revision, SemVer, layout, and protocol version.
- Five consecutive failures cause a five-minute lockout (reboot restarts the delay); success or USB recovery clears it.
- OTA streams only to the inactive app slot. First boot checks NVS, identity, layout/protocol, API server, display initialization, and Wi-Fi/recovery AP; app remains pending until Studio confirms a healthy status, with a 300-second deadline and worker wait bounded by the spec.

- [x] Write failing tests for canonical encoding, replay, invalid proof consumption, rate limiting, cross-target substitution, image digest mismatch, and pending-verify/rollback states.
- [x] Run targeted host and firmware tests and confirm failures.
- [x] Implement OTA protocol and pending verification/rollback behavior.
- [x] Run targeted tests and compile both board environments; hardware OTA remains deferred until the board is connected and a confirmed wizard job is available.

### Task 6: Add Windows Broker, Authenticated Worker IPC, and Browser Wizard

**Files:**
- Create: `host/paper_agent/job_broker_client.py`, `host/windows/firmware-job-broker.ps1`, `host/windows/firmware_worker.ps1`
- Modify: `host/paper_agent/studio.py`, `host/paper_agent/static/studio.html`, `host/compose.yaml`, `Install.cmd`, `install.ps1`, relay scripts
- Test: `host/tests/test_firmware_jobs.py`, `host/tests/test_studio_browser.py`, browser E2E tests

**Interfaces:**
- Broker validates authenticated RPC job envelopes, starts only named workers, relays bounded structured progress/results, and supports cancellation; Studio is its only authorized caller.
- A write grant is one-use, signed, expires in 60 seconds, binds the selected operation/profile/identity/artifact/revision, and is consumed durably before worker launch.
- Studio exposes build, serial enumeration, setup, status/version, and explicitly confirmed USB/OTA jobs. Startup/page load and device switching perform read-only version checks; a newer board produces “host needs update” and no write request.
- Browser shows exact target, model, resolution, version, progress, and recovery action. Wi-Fi/OTA key fields clear after storage; secrets and capabilities never enter browser storage or responses.
- Compose and install/update scripts start the split services on loopback with capabilities mounted read-only and preserve `%APPDATA%` DPAPI data across app updates.

- [x] Write failing tests for unauthorized broker calls, replay/expired grants, wrong target/artifact binding, browser origin/CSRF rejection, version prompt policy, and secret-free wizard responses.
- [x] Run targeted tests and confirm the failures.
- [x] Implement broker/client and Studio wizard/service lifecycle; keep jobs and UI progress structured and bounded.
- [x] Add browser E2E coverage for Heltec wizard/status and offline TRMNL selection, then run all host tests and E2E tests.

### Task 7: Complete Integrations, Recovery Paths, and Verification

**Files:**
- Modify: `host/paper_agent/cli.py`, `host/paper_agent/mcp_server.py`, `board-relay.ps1`, `ensure-board-relay.ps1`, `README.md`, `SECURITY.md`, installer/update scripts
- Test: host CLI/MCP/relay tests, firmware tests, browser E2E tests

**Interfaces:**
- CLI/MCP status and normal screen operations identify the target and use Vault-backed credentials; they cannot invoke firmware workers.
- Relay stores only profile ID and URL, routes only registered status/frame paths, forwards Authorization per request, and cannot resolve/proxy arbitrary public hosts or redirects.
- Structured results distinguish offline, invalid credentials, dimension mismatch, relay failure, USB identity mismatch, build failure, OTA rejection, boot timeout/rollback, and host-newer-required; every failure offers an actionable recovery path.
- Documentation states the trust boundary, migration and Vault-loss recovery, flash/NVS policy, firmware matrix, experimental TRMNL state, and physical-device verification limits.

- [x] Write failing tests for Relay allowlisting/token pass-through, CLI/MCP redaction/target identity, and structured failure/recovery behavior.
- [x] Run the targeted tests and confirm failures.
- [x] Implement remaining integration and user documentation.
- [x] Run the host suite, firmware unit/policy tests, PlatformIO builds for both targets, browser E2E, and CLI/MCP checks.
- [ ] Complete the authorized Heltec USB verification on COM7 after confirming the printed model/hardware revision and entering Wi-Fi/OTA setup in the browser wizard. Do not write to TRMNL until it is connected and explicitly confirmed.

## Completion Contract

The host wizard can build both targets, enroll the connected Heltec over a positively identified and explicitly confirmed COM7 USB session, persist secrets in the Windows user's DPAPI Vault, detect version differences on page load/switch, and offer confirmed OTA with board-side rollback. The Studio, CLI, MCP, Relay, Vault, Broker, Builder, USB Provisioner, and OTA worker boundaries are tested. TRMNL firmware compiles and passes software tests, but no TRMNL hardware write is performed before connection and user confirmation.
