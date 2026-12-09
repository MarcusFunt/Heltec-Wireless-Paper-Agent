"""Confirmed USB flashing with exact-target revalidation and bounded writes."""

from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path
import subprocess
import sys
from typing import Any, Callable, Mapping

from .artifacts import ArtifactManifest, ArtifactStore
from .firmware_contracts import compare_versions, parse_semver, validate_artifact_manifest
from .usb_identity import UsbFingerprint, probe_usb


class UsbFlashError(RuntimeError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class JobResult:
    status: str
    code: str
    target: str
    profile_id: str
    artifact_id: str
    board_identity: str
    message: str

    def to_dict(self) -> dict[str, str]:
        return {
            "status": self.status,
            "code": self.code,
            "target": self.target,
            "profile_id": self.profile_id,
            "artifact_id": self.artifact_id,
            "board_identity": self.board_identity,
            "message": self.message,
        }


_TARGET_MODEL_SLUG = {"paper": "paper", "trmnl_og": "trmnl_og"}
_ALLOWED_IMAGE_OFFSETS = {
    "bootloader.bin": 0x0000,
    "partitions.bin": 0x8000,
    "otadata.bin": 0xE000,
    "firmware.bin": 0x10000,
}
_NVS_START = 0x9000
_NVS_END = 0xE000
_MAX_APP_IMAGE = 0x330000


def _validate_fingerprint(value: UsbFingerprint) -> None:
    if not isinstance(value, UsbFingerprint):
        raise UsbFlashError("usb_identity_unavailable", "A validated USB fingerprint is required.")
    if value.chip.upper() != "ESP32-S3":
        raise UsbFlashError("usb_chip_mismatch", "The selected USB target is not an ESP32-S3 board.")
    if value.flash_size <= 0 or len(value.board_identity) != 12:
        raise UsbFlashError("usb_identity_incomplete", "The USB target identity or flash capacity is incomplete.")


def _authorize_grant(write_grant: Any, grant_verifier: Callable[[Any], Mapping[str, Any]] | None) -> Mapping[str, Any]:
    if write_grant is None or grant_verifier is None:
        raise UsbFlashError("write_confirmation_required", "A fresh one-use browser confirmation is required before USB flash.")
    try:
        grant = grant_verifier(write_grant)
    except Exception:
        raise UsbFlashError("write_grant_invalid", "The USB write confirmation is invalid, expired, or already used.") from None
    if not isinstance(grant, Mapping):
        raise UsbFlashError("write_grant_invalid", "The USB write confirmation is invalid, expired, or already used.")
    return grant


def _validate_write_plan(manifest: Mapping[str, Any]) -> None:
    images = manifest.get("images", [])
    names = {entry.get("name") for entry in images if isinstance(entry, Mapping)}
    if not {"firmware.bin", "otadata.bin"}.issubset(names):
        raise UsbFlashError("firmware_image_missing", "The artifact needs an application image and the bounded OTA-slot initialization image.")
    for image in images:
        name, offset, size = image["name"], image["offset"], image["size"]
        allowed_offset = _ALLOWED_IMAGE_OFFSETS.get(name)
        if allowed_offset is None or offset != allowed_offset:
            raise UsbFlashError("flash_image_offset_rejected", "The artifact contains a flash range outside the approved board layout.")
        end = offset + size
        if offset < _NVS_END and end > _NVS_START:
            raise UsbFlashError("nvs_write_rejected", "The requested USB flash would overlap saved board settings.")
        if name == "bootloader.bin" and end > 0x8000:
            raise UsbFlashError("flash_image_size_rejected", "The bootloader image exceeds its reserved flash region.")
        if name == "partitions.bin" and size > 0x1000:
            raise UsbFlashError("flash_image_size_rejected", "The partition table image exceeds its reserved flash region.")
        if name == "otadata.bin" and size != 0x2000:
            raise UsbFlashError("flash_image_size_rejected", "The OTA selection initialization image must cover exactly its 0x2000-byte partition.")
        if name == "firmware.bin" and (size > min(int(manifest["app_capacity"]), _MAX_APP_IMAGE) or size > 0x330000):
            raise UsbFlashError("app_image_too_large", "The application image is larger than the board's confirmed OTA slot.")


def _esptool_flash_writer(port: str, manifest: Mapping[str, Any], artifact_directory: Path) -> None:
    args = [sys.executable, "-m", "esptool", "--chip", "esp32s3", "--port", port, "--baud", "460800", "write_flash"]
    flash_order = {"bootloader.bin": 0, "partitions.bin": 1, "firmware.bin": 2, "otadata.bin": 3}
    for image in sorted(manifest["images"], key=lambda entry: (flash_order.get(entry["name"], 99), entry["offset"])):
        args.extend((hex(image["offset"]), str(artifact_directory / image["name"])))
    try:
        completed = subprocess.run(args, capture_output=True, text=True, timeout=180, check=False)
    except (OSError, subprocess.SubprocessError):
        raise OSError("USB flash worker could not complete its bounded image write.") from None
    if completed.returncode != 0:
        # Do not expose subprocess stderr; serial output can contain user data.
        raise OSError("USB flash worker reported an incomplete image write.")


def flash_confirmed(
    manifest: ArtifactManifest | Mapping[str, Any],
    fingerprint: UsbFingerprint,
    write_grant: Any,
    *,
    grant_verifier: Callable[[Any], Mapping[str, Any]] | None,
    artifact_root: str | os.PathLike[str],
    probe: Callable[[str], UsbFingerprint] = probe_usb,
    flash_writer: Callable[[str, Mapping[str, Any], Path], Any] | None = None,
) -> JobResult:
    """Consume a one-use confirmation, re-identify, then write only listed images.

    No status/probe path can call this without passing a grant verifier. The
    Broker's verifier is expected to consume the grant durably before returning.
    """
    _validate_fingerprint(fingerprint)
    grant = _authorize_grant(write_grant, grant_verifier)
    try:
        clean_manifest = validate_artifact_manifest(dict(manifest))
    except (TypeError, ValueError):
        raise UsbFlashError("artifact_invalid", "The firmware artifact manifest is invalid.") from None
    target = clean_manifest["target"]
    profile_id = str(grant.get("profile_id", ""))
    artifact_id = clean_manifest["artifact_id"]
    if not profile_id or grant.get("operation") != "provision_usb":
        raise UsbFlashError("write_grant_invalid", "The write confirmation is not bound to a USB provisioning operation.")
    if grant.get("artifact_id") != artifact_id or grant.get("target") != target:
        raise UsbFlashError("write_grant_target_mismatch", "The write confirmation does not match the selected firmware artifact.")
    expected_slug = _TARGET_MODEL_SLUG.get(target)
    try:
        parse_semver(fingerprint.firmware_revision)
        version_known = True
    except ValueError:
        version_known = False
    bootstrap = fingerprint.model_slug is None or fingerprint.hardware_revision is None or not version_known
    if expected_slug is None:
        raise UsbFlashError("usb_model_mismatch", "The selected firmware target is unsupported.")
    if bootstrap:
        if grant.get("bootstrap") is not True or grant.get("manual_model_confirmation") is not True:
            if fingerprint.model_slug == expected_slug and fingerprint.hardware_revision == clean_manifest["hardware_revision"] and not version_known:
                raise UsbFlashError("usb_version_unknown", "The current USB firmware version is unknown; confirm the printed board and version before using USB recovery.")
            raise UsbFlashError("usb_model_unverified", "The board model or hardware revision is unavailable; confirm the printed board details in the browser first.")
        if grant.get("model_slug") != expected_slug or grant.get("hardware_revision") != clean_manifest["hardware_revision"]:
            raise UsbFlashError("write_grant_target_mismatch", "The manual board confirmation does not match this firmware artifact.")
    elif fingerprint.model_slug != expected_slug:
        raise UsbFlashError("usb_model_mismatch", "The connected board model does not match the selected firmware target.")
    if not bootstrap and fingerprint.hardware_revision != clean_manifest["hardware_revision"]:
        raise UsbFlashError("usb_hardware_revision_mismatch", "The connected board hardware revision is not supported by this artifact.")
    if fingerprint.board_identity != grant.get("board_identity"):
        raise UsbFlashError("usb_identity_mismatch", "The write confirmation is bound to a different physical board.")
    if fingerprint.device_instance_id != grant.get("device_instance_id"):
        raise UsbFlashError("usb_device_changed", "The USB device instance changed after confirmation.")
    if grant.get("model_slug") != expected_slug or grant.get("hardware_revision") != clean_manifest["hardware_revision"]:
        raise UsbFlashError("write_grant_target_mismatch", "The write confirmation does not match the board model and revision.")
    if fingerprint.flash_size < int(clean_manifest["flash_size"]):
        raise UsbFlashError("usb_flash_capacity_mismatch", "The connected board has less flash than the selected firmware layout requires.")
    if fingerprint.firmware_revision:
        try:
            source_order = compare_versions(clean_manifest["firmware_version"], fingerprint.firmware_revision)
        except ValueError:
            if not (grant.get("bootstrap") is True and grant.get("manual_model_confirmation") is True):
                raise UsbFlashError("usb_version_unknown", "The current USB firmware version is malformed; confirm the printed board and version before using USB recovery.") from None
        else:
            if source_order < 0:
                raise UsbFlashError("host_newer_required", "This board has newer firmware than the selected artifact. Leave it unchanged and update the host application first.")
            if source_order == 0:
                raise UsbFlashError("usb_version_current", "The board already runs this firmware revision. No USB write was started.")
    elif not (grant.get("bootstrap") is True and grant.get("manual_model_confirmation") is True):
        raise UsbFlashError("usb_version_unknown", "The USB board did not report its firmware version. Confirm the printed board before using USB recovery.")
    if "source_firmware_revision" in grant and grant.get("source_firmware_revision") != fingerprint.firmware_revision:
        raise UsbFlashError("write_grant_target_mismatch", "The board firmware revision changed after the write was confirmed.")

    try:
        stored_manifest = ArtifactStore(artifact_root).verify(artifact_id)
    except Exception:
        raise UsbFlashError("artifact_integrity_failed", "The firmware artifact failed its integrity check.") from None
    if stored_manifest != clean_manifest:
        raise UsbFlashError("artifact_integrity_failed", "The selected firmware artifact does not match its stored manifest.")
    _validate_write_plan(clean_manifest)

    try:
        current = probe(fingerprint.port)
    except Exception:
        raise UsbFlashError("usb_reprobe_failed", "The selected USB board could not be revalidated immediately before flash.") from None
    _validate_fingerprint(current)
    if current.port != fingerprint.port or current.device_instance_id != fingerprint.device_instance_id:
        raise UsbFlashError("usb_device_changed", "A different USB device is now attached to the selected port.")
    if current.board_identity != fingerprint.board_identity:
        raise UsbFlashError("usb_identity_mismatch", "The board identity changed after the confirmation screen was shown.")
    if current.firmware_revision != fingerprint.firmware_revision:
        raise UsbFlashError("usb_firmware_changed", "The board firmware revision changed after the confirmation screen was shown. Probe again before writing.")
    if bootstrap:
        if current.model_slug not in (None, expected_slug) or current.hardware_revision not in (None, clean_manifest["hardware_revision"]):
            raise UsbFlashError("usb_model_mismatch", "The reconnected board model or revision does not match the confirmed bootstrap target.")
    elif current.model_slug != expected_slug or current.hardware_revision != clean_manifest["hardware_revision"]:
        raise UsbFlashError("usb_model_mismatch", "The reconnected board model or revision does not match the selected artifact.")
    if current.flash_size < int(clean_manifest["flash_size"]):
        raise UsbFlashError("usb_flash_capacity_mismatch", "The reconnected board has less flash than the selected layout requires.")

    writer = flash_writer or _esptool_flash_writer
    try:
        writer(fingerprint.port, clean_manifest, Path(artifact_root).resolve() / artifact_id)
    except Exception:
        return JobResult(
            status="failed",
            code="usb_flash_interrupted",
            target=target,
            profile_id=profile_id,
            artifact_id=artifact_id,
            board_identity=fingerprint.board_identity,
            message="USB flashing stopped before completion. Saved NVS settings were not included in the write plan; reconnect and run a fresh probe before retrying.",
        )
    return JobResult(
        status="completed",
        code="usb_flash_completed",
        target=target,
        profile_id=profile_id,
        artifact_id=artifact_id,
        board_identity=fingerprint.board_identity,
        message="The confirmed firmware images were written. Reconnect and verify first boot before using the board.",
    )
