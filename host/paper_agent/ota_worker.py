"""Confirmed OTA update worker with identity revalidation and boot confirmation."""

from __future__ import annotations

import hashlib
import json
import re
import time
from typing import Any, Callable, Mapping
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

from .artifacts import ArtifactStore
from .config import validate_url
from .firmware_jobs import compare_firmware_versions
from .ota_protocol import make_ota_proof
from .vault_client import VaultSecretNotFound, get_client


class OtaUpdateError(RuntimeError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _request(base_url: str, path: str, token: str, *, method: str = "GET", body: bytes | None = None, headers: Mapping[str, str] | None = None, timeout: float = 15) -> tuple[int, bytes]:
    clean_url = validate_url(base_url)
    request_headers = {"Accept": "application/json", "Authorization": f"Bearer {token}"}
    request_headers.update(dict(headers or {}))
    if body is not None:
        request_headers["Content-Type"] = "application/octet-stream"
    request = Request(clean_url + path, data=body, headers=request_headers, method=method)
    opener = build_opener(ProxyHandler({}), _NoRedirect())
    try:
        with opener.open(request, timeout=timeout) as response:
            return response.status, response.read(1024 * 1024)
    except HTTPError as exc:
        try:
            return exc.code, exc.read(2048)
        finally:
            exc.close()
    except (URLError, TimeoutError, OSError):
        raise OtaUpdateError("board_offline", "The selected board could not be reached during the OTA update.") from None


def _json_response(code: int, raw: bytes, *, expected: set[int], operation: str) -> dict[str, Any]:
    if code not in expected:
        if code in (401, 403):
            raise OtaUpdateError("invalid_credentials", "The selected board rejected its stored API credential.")
        if code in (301, 302, 307, 308):
            raise OtaUpdateError("board_redirect_rejected", "The board redirected a firmware request; the update was stopped.")
        raise OtaUpdateError(f"{operation}_failed", f"The board rejected the {operation} request (HTTP {code}).")
    try:
        value = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise OtaUpdateError("board_response_invalid", f"The board returned an invalid {operation} response.") from None
    if not isinstance(value, dict):
        raise OtaUpdateError("board_response_invalid", f"The board returned an invalid {operation} response.")
    return value


def perform_ota_update(
    *,
    profile_id: str,
    board_url: str,
    artifact_id: str,
    expected: Mapping[str, Any],
    artifact_root: str,
    progress: Callable[[dict[str, Any]], None] = lambda _event: None,
    sleep: Callable[[float], None] = time.sleep,
    monotonic: Callable[[], float] = time.monotonic,
) -> dict[str, Any]:
    """Upload one immutable image, verify pending boot, then confirm rollback safety."""
    store = ArtifactStore(artifact_root)
    try:
        manifest = store.verify(artifact_id)
    except Exception:
        raise OtaUpdateError("artifact_integrity_failed", "The selected firmware artifact did not pass its integrity check.") from None
    image = next((entry for entry in manifest["images"] if entry["name"] == "firmware.bin" and entry["offset"] == 0x10000), None)
    if image is None:
        raise OtaUpdateError("artifact_image_missing", "The verified firmware artifact has no OTA application image.")
    for field in ("model_slug", "hardware_revision", "layout_id", "target_revision", "board_identity"):
        if expected.get(field) != ({
            "model_slug": "paper" if manifest["target"] == "paper" else "trmnl_og",
            "hardware_revision": manifest["hardware_revision"],
            "layout_id": manifest["layout_id"],
            "target_revision": manifest["firmware_version"],
            "board_identity": expected.get("board_identity"),
        }[field]):
            raise OtaUpdateError("write_grant_target_mismatch", "The confirmed board or firmware artifact changed before OTA started.")
    if expected.get("artifact_id") != artifact_id:
        raise OtaUpdateError("write_grant_target_mismatch", "The confirmed artifact does not match the OTA worker request.")
    try:
        vault = get_client()
        api_token = vault.get_secret(profile_id, "api_token")
        try:
            ota_key_text = vault.get_secret(profile_id, "ota_key")
        except VaultSecretNotFound:
            ota_key_text = ""
        if not ota_key_text:
            password = vault.get_secret(profile_id, "ota_password")
            if not isinstance(password, str) or not 15 <= len(password) <= 128:
                raise OtaUpdateError("credential_invalid", "The encrypted OTA password is invalid. Reconnect USB and save credentials again.")
            salt_text = vault.get_secret(profile_id, "ota_salt")
            if not re.fullmatch(r"[0-9a-fA-F]{32}", salt_text):
                raise OtaUpdateError("credential_invalid", "The encrypted OTA password salt is invalid. Reconnect USB and save credentials again.")
            salt = bytes.fromhex(salt_text)
            from .ota_protocol import derive_ota_key
            ota_key_text = derive_ota_key(password, str(expected["board_identity"]), salt).hex()
            vault.put_secret(profile_id, "ota_key", ota_key_text)
    except VaultSecretNotFound:
        raise OtaUpdateError("credential_missing", "The selected board is missing its encrypted API token or OTA password. Reconnect USB to repair credentials.") from None
    if not re.fullmatch(r"[0-9a-fA-F]{64}", api_token) or not re.fullmatch(r"[0-9a-fA-F]{64}", ota_key_text):
        raise OtaUpdateError("credential_invalid", "The selected board’s encrypted credentials are invalid.")
    token = api_token.lower()
    base_url = validate_url(board_url)

    def get_status() -> dict[str, Any]:
        code, raw = _request(base_url, "/api/status", token)
        return _json_response(code, raw, expected={200}, operation="status")

    state = get_status()
    if state.get("device_id", "").lower() != str(expected["board_identity"]).lower():
        raise OtaUpdateError("board_identity_mismatch", "The board identity changed immediately before OTA; no image was sent.")
    board_revision = state.get("firmware_revision") or state.get("firmware")
    if board_revision != expected.get("source_firmware_revision"):
        raise OtaUpdateError("board_firmware_changed", "The board firmware revision changed after confirmation. Check status and confirm the update again.")
    for field in ("model_slug", "hardware_revision", "layout_id", "ota_protocol", "app_capacity"):
        wanted = expected.get(field)
        if wanted is not None and state.get(field) != wanted:
            raise OtaUpdateError("board_capability_changed", f"The board’s {field.replace('_', ' ')} changed before OTA; no image was sent.")
    if state.get("ota_pending"):
        raise OtaUpdateError("ota_confirmation_pending", "The board already has an update awaiting first-boot confirmation.")
    decision = compare_firmware_versions(manifest["firmware_version"], board_revision)
    if decision["action"] == "host_newer_required":
        raise OtaUpdateError("host_newer_required", "This board is newer than the selected host artifact. Leave the board unchanged and update the host application first.")
    if decision["action"] != "update_available":
        raise OtaUpdateError("version_not_updateable", "The selected firmware is not a verified newer version for this board.")
    if state.get("ota_protocol") != 1 or int(state.get("app_capacity", 0)) < image["size"]:
        raise OtaUpdateError("ota_unsupported", "The board’s OTA protocol or inactive slot does not support this image.")

    progress({"type": "progress", "stage": "revalidating", "percent": 10, "message": "Board identity and slot capacity verified."})
    code, raw = _request(base_url, "/api/ota/challenge", token)
    challenge = _json_response(code, raw, expected={200}, operation="challenge")
    for field in ("device_id", "model_slug", "hardware_revision", "layout_id", "ota_protocol"):
        if challenge.get(field) != state.get(field):
            raise OtaUpdateError("board_identity_mismatch", "The OTA challenge does not match the board status response.")
    nonce_text = challenge.get("nonce")
    if not isinstance(nonce_text, str) or not re.fullmatch(r"[0-9a-fA-F]{32}", nonce_text):
        raise OtaUpdateError("ota_challenge_invalid", "The board returned an invalid one-use OTA challenge.")
    image_path = store.root / artifact_id / image["name"]
    image_bytes = image_path.read_bytes()
    digest = hashlib.sha256(image_bytes).digest()
    if digest.hex() != image["sha256"] or len(image_bytes) != image["size"]:
        raise OtaUpdateError("artifact_integrity_failed", "The OTA image changed after the artifact was selected.")
    mac = bytes.fromhex(str(expected["board_identity"]))
    proof = make_ota_proof(
        bytes.fromhex(ota_key_text),
        nonce=bytes.fromhex(nonce_text),
        image_sha256=digest,
        efuse_mac=mac,
        model_slug=str(expected["model_slug"]),
        hardware_revision=str(expected["hardware_revision"]),
        target_semver=manifest["firmware_version"],
        layout_id=manifest["layout_id"],
    )
    headers = {
        "X-Paper-OTA-Nonce": nonce_text.lower(),
        "X-Paper-OTA-Device": str(expected["board_identity"]).lower(),
        "X-Paper-OTA-Digest": digest.hex(),
        "X-Paper-OTA-Target": manifest["firmware_version"],
        "X-Paper-OTA-Model": str(expected["model_slug"]),
        "X-Paper-OTA-Hardware": str(expected["hardware_revision"]),
        "X-Paper-OTA-Protocol": str(expected["ota_protocol"]),
        "X-Paper-OTA-Layout": str(expected["layout_id"]),
        "X-Paper-OTA-Proof": proof,
        "X-Paper-OTA-Size": str(len(image_bytes)),
    }
    progress({"type": "progress", "stage": "uploading", "percent": 30, "message": "Streaming the verified image to the inactive OTA slot."})
    code, raw = _request(base_url, "/api/ota", token, method="POST", body=image_bytes, headers=headers, timeout=120)
    _json_response(code, raw, expected={202}, operation="upload")
    progress({"type": "progress", "stage": "rebooting", "percent": 60, "message": "Image accepted. Waiting for the board to boot and pass health checks."})
    deadline = monotonic() + 300
    sleep(4)
    while monotonic() < deadline:
        try:
            state = get_status()
        except OtaUpdateError:
            sleep(3)
            continue
        if state.get("device_id", "").lower() != str(expected["board_identity"]).lower():
            raise OtaUpdateError("board_identity_mismatch", "A different board answered after reboot. OTA confirmation was withheld.")
        running_revision = state.get("firmware_revision") or state.get("firmware")
        if running_revision == manifest["firmware_version"] and not state.get("ota_pending"):
            raise OtaUpdateError(
                "ota_confirmation_unavailable",
                "The board is running the target firmware but did not report pending rollback verification. Treat the update as unconfirmed; reconnect over USB to verify or reinitialize its rollback-capable bootloader before another OTA update.",
            )
        if running_revision == manifest["firmware_version"] and state.get("ota_pending") and state.get("ota_health_passed"):
            if int(state.get("ota_confirm_seconds_remaining", 0)) < 30:
                raise OtaUpdateError("ota_confirmation_window_short", "The board’s rollback confirmation window is too short; its bootloader will restore the previous image.")
            progress({"type": "progress", "stage": "confirming", "percent": 90, "message": "First-boot health checks passed. Confirming the new partition."})
            code, raw = _request(base_url, "/api/ota/confirm", token, method="POST", body=b"{}", headers={"Content-Type": "application/json"})
            confirmed = _json_response(code, raw, expected={200}, operation="confirmation")
            if confirmed.get("confirmed") is not True:
                raise OtaUpdateError("ota_confirmation_failed", "The board did not confirm the new firmware; automatic rollback remains available.")
            return {"status": "completed", "code": "ota_completed", "profile_id": profile_id, "target": manifest["target"], "artifact_id": artifact_id, "firmware_revision": manifest["firmware_version"], "board_identity": expected["board_identity"], "message": "The board rebooted, passed its health checks, and confirmed the firmware update."}
        sleep(3)
    raise OtaUpdateError("ota_boot_timeout", "The board did not return healthy before the rollback window. Check its current firmware and connection; reconnect USB if it is offline or did not return to its previous firmware.")
