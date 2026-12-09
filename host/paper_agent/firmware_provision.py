"""USB provisioning helpers used only by the confirmed Windows worker."""

from __future__ import annotations

import json
import re
import time
from typing import Any, Callable, Mapping

from .ota_protocol import derive_ota_key
from .vault_client import VaultSecretNotFound, get_client


class ProvisioningError(RuntimeError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def _serial_reply(port: str, request: Mapping[str, Any], *, timeout: float = 8, serial_factory=None) -> dict[str, Any]:
    if serial_factory is None:
        try:
            import serial
        except ImportError:
            raise ProvisioningError("serial_support_missing", "USB serial support is not installed in the firmware worker.") from None
        serial_factory = serial.Serial
    body = json.dumps({"protocol": "PAPER-USB/1", **dict(request)}, separators=(",", ":")).encode("utf-8") + b"\n"
    if len(body) > 512:
        raise ProvisioningError("provisioning_request_too_large", "The board provisioning request exceeds the USB protocol limit.")
    try:
        connection = serial_factory(port, 115200, timeout=0.15, write_timeout=1)
    except Exception:
        raise ProvisioningError("usb_serial_open_failed", "The selected USB board could not be opened for provisioning.") from None
    try:
        time.sleep(0.2)
        while connection.in_waiting:
            connection.readline()
        connection.write(body)
        connection.flush()
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            line = connection.readline()
            if not line:
                continue
            try:
                value = json.loads(line.decode("utf-8", errors="strict"))
            except (UnicodeError, json.JSONDecodeError):
                continue
            if isinstance(value, dict) and value.get("protocol") == "PAPER-USB/1":
                return value
    except Exception:
        raise ProvisioningError("usb_serial_exchange_failed", "The board stopped responding during USB provisioning.") from None
    finally:
        try:
            connection.close()
        except Exception:
            pass
    raise ProvisioningError("usb_serial_timeout", "The board did not answer the USB provisioning request.")


def usb_enroll_and_provision(port: str, profile_id: str, board_identity: str, target: str, hardware_revision: str, firmware_revision: str) -> dict[str, Any]:
    """Enroll the API token and configure Wi-Fi/OTA without returning secrets."""
    if not isinstance(board_identity, str) or not re.fullmatch(r"[0-9a-f]{12}", board_identity.lower()):
        raise ProvisioningError("usb_identity_invalid", "The confirmed board identity is invalid.")
    vault = get_client()
    try:
        ssid = vault.get_secret(profile_id, "wifi_ssid")
        wifi_password = vault.get_secret(profile_id, "wifi_password")
        try:
            ota_key = vault.get_secret(profile_id, "ota_key")
        except VaultSecretNotFound:
            ota_key = ""
        if ota_key:
            if not re.fullmatch(r"[0-9a-fA-F]{64}", ota_key):
                raise ProvisioningError("ota_key_invalid", "The stored OTA key is invalid.")
        else:
            ota_password = vault.get_secret(profile_id, "ota_password")
            try:
                salt_hex = vault.get_secret(profile_id, "ota_salt")
            except VaultSecretNotFound:
                salt_hex = ""
            if not salt_hex:
                import secrets
                salt_hex = secrets.token_hex(16)
                vault.put_secret(profile_id, "ota_salt", salt_hex)
            if not re.fullmatch(r"[0-9a-fA-F]{32}", salt_hex):
                raise ProvisioningError("ota_salt_invalid", "The stored OTA password salt is invalid. Save credentials again in the wizard.")
            ota_key = derive_ota_key(ota_password, board_identity, bytes.fromhex(salt_hex)).hex()
            vault.put_secret(profile_id, "ota_key", ota_key)
    except VaultSecretNotFound:
        raise ProvisioningError("wifi_credentials_missing", "Save this board’s Wi-Fi and OTA credentials in the setup wizard before flashing.") from None

    expected_model = "paper" if target == "paper" else "trmnl_og" if target == "trmnl_og" else None
    identity = _serial_reply(port, {"op": "identify"})
    if (identity.get("ok") is not True or identity.get("device_id", "").lower() != board_identity.lower()
            or identity.get("model_slug") != expected_model or identity.get("hardware_revision") != hardware_revision
            or identity.get("firmware_revision") != firmware_revision):
        raise ProvisioningError("usb_identity_mismatch", "The board identity, model, hardware revision, or firmware changed before credential provisioning.")
    rotation = _serial_reply(port, {"op": "rotate_prepare"})
    if rotation.get("ok") is not True or rotation.get("device_id", "").lower() != board_identity.lower():
        raise ProvisioningError("api_token_rotation_failed", "The board could not prepare API-token rotation. Reconnect USB and retry the setup wizard.")
    api_token = rotation.get("api_token")
    if not isinstance(api_token, str) or not re.fullmatch(r"[0-9a-fA-F]{64}", api_token):
        raise ProvisioningError("api_token_rotation_failed", "The board did not provide a valid staged API credential.")
    api_token = api_token.lower()
    vault.put_secret(profile_id, "api_token_next", api_token)
    committed = _serial_reply(port, {"op": "rotate_commit", "api_token": api_token})
    if committed.get("ok") is not True or committed.get("committed") is not True:
        raise ProvisioningError("api_token_rotation_failed", "The board kept its existing API token. Reconnect USB and rerun setup to finish credential rotation.")
    vault.put_secret(profile_id, "api_token", api_token)
    try:
        vault.delete_secret(profile_id, "api_token_next")
    except Exception:
        # A stale encrypted staged value is harmless and will be replaced on recovery.
        pass

    response = _serial_reply(port, {"op": "provision", "ssid": ssid, "wifi_password": wifi_password, "ota_key": ota_key})
    if response.get("ok") is not True or response.get("restarting") is not True:
        raise ProvisioningError("usb_provision_failed", "Firmware was flashed and enrolled, but the board rejected its Wi-Fi/OTA settings. Reconnect USB and save credentials again.")
    return {"provisioned": True, "board_identity": board_identity.lower(), "message": "API access, Wi-Fi, and OTA credentials were stored on this board and encrypted in the Windows Vault."}
