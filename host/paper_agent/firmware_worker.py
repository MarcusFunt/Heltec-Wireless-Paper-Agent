"""Entry point for the four allowlisted Windows firmware workers."""

from __future__ import annotations

import argparse
from dataclasses import asdict
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
from typing import Any, Callable

from .artifacts import ArtifactStore
from .build_worker import build_firmware
from .firmware_provision import ProvisioningError, usb_enroll_and_provision
from .ota_worker import OtaUpdateError, perform_ota_update
from .usb_identity import UsbFingerprint, UsbIdentityError, probe_usb
from .usb_worker import JobResult, UsbFlashError, flash_confirmed
from .vault_client import VaultSecretNotFound, get_client as get_vault


_WORKERS = {"FirmwareBuilder", "UsbEnumerator", "UsbProvisioner", "OtaUpdater"}


def _firmware_home() -> Path:
    configured = os.environ.get("PAPER_AGENT_FIRMWARE_HOME")
    if configured:
        return Path(configured).expanduser().resolve()
    if os.name == "nt" and Path("D:/").exists():
        return Path("D:/Heltec Paper Agent/firmware")
    root = Path(os.environ.get("LOCALAPPDATA", Path.home() / ".local"))
    return root / "Heltec Paper Agent" / "firmware"


def artifact_root() -> Path:
    return Path(os.environ.get("PAPER_AGENT_ARTIFACT_DIR", _firmware_home() / "artifacts")).expanduser().resolve()


def _emit(callback: Callable[[dict[str, Any]], None], stage: str, percent: int, message: str) -> None:
    callback({"type": "progress", "stage": stage, "percent": max(0, min(100, percent)), "message": message})


def _enumerate_usb(parameters: dict[str, Any]) -> dict[str, Any]:
    try:
        from serial.tools import list_ports
    except ImportError:
        return {"status": "failed", "code": "serial_support_missing", "message": "USB serial support is not installed. Run Install.cmd to repair the firmware tools."}
    try:
        ports = list(list_ports.comports())
    except Exception:
        return {"status": "failed", "code": "usb_enumeration_failed", "message": "Windows could not enumerate USB serial ports."}
    result = []
    for item in ports[:64]:
        result.append({
            "port": str(item.device).upper()[:16],
            "description": str(item.description or "Serial device")[:120],
            "vid": getattr(item, "vid", None),
            "pid": getattr(item, "pid", None),
            "usb_serial_number": str(item.serial_number)[:64] if getattr(item, "serial_number", None) else None,
        })
    selected = parameters.get("port")
    fingerprint = None
    if selected:
        if not isinstance(selected, str) or not re.fullmatch(r"COM[1-9][0-9]*", selected, re.IGNORECASE):
            return {"status": "failed", "code": "usb_port_invalid", "message": "Select a valid COM port."}
        try:
            fingerprint = asdict(probe_usb(selected.upper()))
        except UsbIdentityError as exc:
            return {"status": "failed", "code": exc.code, "message": str(exc), "ports": result}
    return {"status": "completed", "code": "usb_enumeration_completed", "ports": result, "fingerprint": fingerprint}


def _check_provisioning_secrets(profile_id: str) -> None:
    vault = get_vault()
    try:
        vault.get_secret(profile_id, "wifi_ssid")
        vault.get_secret(profile_id, "wifi_password")
        try:
            ota_key = vault.get_secret(profile_id, "ota_key")
        except VaultSecretNotFound:
            ota_key = ""
        if not re.fullmatch(r"[0-9a-fA-F]{64}", ota_key):
            password = vault.get_secret(profile_id, "ota_password")
            salt = vault.get_secret(profile_id, "ota_salt")
            if not 15 <= len(password) <= 128 or not re.fullmatch(r"[0-9a-fA-F]{32}", salt):
                raise VaultSecretNotFound("Custom OTA password or salt is missing")
    except VaultSecretNotFound:
        raise ProvisioningError("wifi_credentials_missing", "Save this board’s Wi-Fi and OTA credentials in the setup wizard before flashing.") from None


def _provision_usb(envelope: dict[str, Any], emit) -> dict[str, Any]:
    params = envelope.get("parameters", {})
    claims = envelope.get("authorized_claims")
    profile_id = envelope.get("profile_id")
    if not isinstance(claims, dict) or not isinstance(profile_id, str):
        return {"status": "failed", "code": "write_grant_invalid", "message": "A confirmed board setup grant is missing."}
    try:
        _check_provisioning_secrets(profile_id)
    except ProvisioningError as exc:
        return {"status": "failed", "code": exc.code, "message": str(exc)}
    fingerprint_value = params.get("fingerprint")
    if not isinstance(fingerprint_value, dict):
        return {"status": "failed", "code": "usb_identity_missing", "message": "Run a read-only USB probe and confirm the exact board before flashing."}
    try:
        fingerprint = UsbFingerprint(**fingerprint_value)
    except (TypeError, ValueError):
        return {"status": "failed", "code": "usb_identity_invalid", "message": "The confirmed USB identity is incomplete. Probe the board again."}
    artifact_id = params.get("artifact_id")
    try:
        manifest = ArtifactStore(artifact_root()).verify(artifact_id)
    except Exception:
        return {"status": "failed", "code": "artifact_integrity_failed", "message": "The selected firmware artifact failed its integrity check."}
    _emit(emit, "flashing", 10, f"Writing confirmed firmware to {fingerprint.port}. Saved NVS settings are excluded from the write plan.")
    try:
        flashed = flash_confirmed(
            manifest,
            fingerprint,
            write_grant=claims,
            grant_verifier=lambda _proof: claims,
            artifact_root=artifact_root(),
        )
    except UsbFlashError as exc:
        return {"status": "failed", "code": exc.code, "message": str(exc), "recovery": "Reconnect the confirmed USB board and run a fresh identity probe before retrying."}
    except Exception:
        return {"status": "failed", "code": "usb_flash_failed", "message": "The USB firmware write did not complete. Reconnect USB and probe the board before retrying.", "recovery": "Saved NVS settings were not included in the write plan; inspect the board before another flash."}
    if flashed.status != "completed":
        return {"status": flashed.status, "code": flashed.code, "message": flashed.message, "recovery": "Reconnect USB and verify the board identity before retrying."}
    _emit(emit, "enrolling", 72, "Firmware is written. Enrolling the board and storing its Wi-Fi and OTA credentials.")
    try:
        provisioned = usb_enroll_and_provision(
            fingerprint.port, profile_id, fingerprint.board_identity, manifest["target"],
            manifest["hardware_revision"], manifest["firmware_version"],
        )
    except ProvisioningError as exc:
        return {"status": "failed", "code": exc.code, "artifact_id": artifact_id, "board_identity": fingerprint.board_identity,
                "message": f"Firmware was written, but setup stopped: {exc}", "recovery": "Reconnect USB and use the setup wizard’s Repair credentials action."}
    return {"status": "completed", "code": "usb_provision_completed", "target": manifest["target"], "profile_id": profile_id,
            "artifact_id": artifact_id, "board_identity": fingerprint.board_identity, "firmware_revision": manifest["firmware_version"],
            "message": provisioned["message"], "recovery": "Reconnect to Wi-Fi, then select Test connection in Manage displays."}


def run_worker(worker_name: str, envelope: dict[str, Any], emit: Callable[[dict[str, Any]], None]) -> dict[str, Any]:
    if worker_name not in _WORKERS:
        return {"status": "failed", "code": "worker_not_allowed", "message": "The requested firmware worker is not allowed."}
    operation = envelope.get("operation")
    parameters = envelope.get("parameters", {})
    if worker_name == "FirmwareBuilder" and operation == "build":
        target = envelope.get("target")
        revision = parameters.get("source_revision")
        if not isinstance(revision, str):
            return {"status": "failed", "code": "source_revision_missing", "message": "The host did not provide a traceable source revision."}
        home = _firmware_home()
        temp = Path(os.environ.get("PAPER_AGENT_BUILD_TEMP", home / "tmp"))
        temp.mkdir(parents=True, exist_ok=True)
        os.environ["TEMP"] = str(temp)
        os.environ["TMP"] = str(temp)
        os.environ["TMPDIR"] = str(temp)
        os.environ.setdefault("PAPER_AGENT_PLATFORMIO_PYTHON", sys.executable)
        os.environ.setdefault("PAPER_AGENT_PLATFORMIO_HOME_PAPER", str(home / "platformio-paper"))
        os.environ.setdefault("PAPER_AGENT_PLATFORMIO_HOME_TRMNL_OG", str(home / "platformio-trmnl-og"))
        _emit(emit, "compiling", 10, f"Compiling {target} firmware with the pinned PlatformIO toolchain.")
        try:
            manifest = build_firmware(
                target,
                revision,
                artifact_root(),
                build_root=home / "build-cache" / target,
                firmware_root=Path(os.environ.get("PAPER_AGENT_REPO_ROOT", Path(__file__).resolve().parents[2])) / "firmware",
            )
        except Exception as exc:
            return {"status": "failed", "code": getattr(exc, "code", "firmware_build_failed"), "target": target,
                    "message": str(exc)[:300], "recovery": "Check available space on the firmware build drive and rerun Build firmware."}
        _emit(emit, "artifact_ready", 100, "Build complete. The content-addressed firmware artifact passed integrity verification.")
        return {"status": "completed", "code": "firmware_build_completed", "target": target, "artifact_id": manifest["artifact_id"],
                "firmware_revision": manifest["firmware_version"], "artifact_manifest": manifest,
                "message": f"Firmware {manifest['firmware_version']} compiled and saved as artifact {manifest['artifact_id'][:12]}."}
    if worker_name == "UsbEnumerator" and operation == "enumerate_usb":
        _emit(emit, "enumerating_usb", 10, "Reading Windows USB serial ports. No board data will be changed.")
        return _enumerate_usb(parameters)
    if worker_name == "UsbProvisioner" and operation == "provision_usb":
        return _provision_usb(envelope, emit)
    if worker_name == "OtaUpdater" and operation == "ota_update":
        params = dict(parameters)
        claims = envelope.get("authorized_claims")
        if not isinstance(claims, dict):
            return {"status": "failed", "code": "write_grant_invalid", "message": "A confirmed OTA update grant is missing."}
        try:
            return perform_ota_update(
                profile_id=str(envelope.get("profile_id")),
                board_url=str(params["board_url"]),
                artifact_id=str(params["artifact_id"]),
                expected=claims,
                artifact_root=str(artifact_root()),
                progress=emit,
            )
        except OtaUpdateError as exc:
            return {"status": "failed", "code": exc.code, "target": envelope.get("target"), "profile_id": envelope.get("profile_id"),
                    "artifact_id": params.get("artifact_id"), "message": str(exc),
                    "recovery": "Check the board status. If it is offline after reboot, wait for automatic rollback, then reconnect USB."}
    return {"status": "failed", "code": "worker_operation_mismatch", "message": "The firmware operation did not match its named worker."}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="firmware-worker")
    parser.add_argument("--worker-name", required=True, choices=sorted(_WORKERS))
    args = parser.parse_args(argv)
    try:
        envelope = json.loads(sys.stdin.buffer.readline(1024 * 1024).decode("utf-8"))
        if not isinstance(envelope, dict):
            raise ValueError
    except (UnicodeError, json.JSONDecodeError, ValueError):
        result = {"status": "failed", "code": "worker_request_invalid", "message": "The firmware worker received an invalid job."}
    else:
        def emit(event: dict[str, Any]) -> None:
            print(json.dumps(event, ensure_ascii=True, separators=(",", ":")), flush=True)
        try:
            result = run_worker(args.worker_name, envelope, emit)
        except Exception:
            result = {"status": "failed", "code": "worker_failed", "message": "The firmware worker stopped unexpectedly."}
    print(json.dumps({"type": "result", "result": result}, ensure_ascii=True, separators=(",", ":")), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
