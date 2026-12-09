"""Firmware job policy: signed single-use write grants and safe results."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
from pathlib import Path
import tempfile
import threading
import time
from typing import Any, Callable, Mapping

from .firmware_contracts import compare_versions


_LOCKS: dict[str, threading.Lock] = {}
_LOCKS_GUARD = threading.Lock()
_SECRET_PARTS = ("token", "password", "credential", "secret", "capability", "authorization")


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


def _unb64(value: str) -> bytes:
    return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))


def _canonical(value: Mapping[str, Any]) -> bytes:
    return json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(",", ":")).encode("ascii")


class GrantAuthority:
    """Issue and durably consume signed 60-second grants bound to one write."""

    def __init__(self, key: bytes, consumed_path: str | os.PathLike[str], *, clock: Callable[[], float] = time.time):
        if not isinstance(key, bytes) or len(key) < 32:
            raise ValueError("Write-grant key must contain at least 32 random bytes.")
        self._key = key
        self.consumed_path = Path(consumed_path)
        self.clock = clock
        identity = str(self.consumed_path.resolve())
        with _LOCKS_GUARD:
            self._lock = _LOCKS.setdefault(identity, threading.Lock())

    def issue(self, claims: Mapping[str, Any]) -> str:
        if not isinstance(claims, Mapping):
            raise ValueError("Write-grant claims must be an object.")
        normalized = dict(claims)
        required = ("operation", "profile_id", "target", "artifact_id", "target_revision", "board_identity")
        if any(not isinstance(normalized.get(name), str) or not normalized[name] for name in required):
            raise ValueError("Write-grant target binding is incomplete.")
        if normalized["operation"] not in {"provision_usb", "ota_update"}:
            raise ValueError("Write grants are valid only for USB provisioning and OTA updates.")
        now = int(self.clock())
        body = {"schema_version": 1, "jti": _b64(os.urandom(18)), "issued_at": now, "expires_at": now + 60, "claims": normalized}
        payload = _canonical(body)
        signature = hmac.new(self._key, b"PAPER-WRITE-GRANT/1\n" + payload, hashlib.sha256).digest()
        return _b64(payload) + "." + _b64(signature)

    def verify_and_consume(self, token: str, *, expected: Mapping[str, Any] | None = None) -> dict[str, Any]:
        if not isinstance(token, str) or len(token) > 16384 or token.count(".") != 1:
            raise ValueError("Write grant is malformed.")
        payload_text, signature_text = token.split(".", 1)
        try:
            payload, supplied = _unb64(payload_text), _unb64(signature_text)
            document = json.loads(payload.decode("ascii"))
        except (ValueError, UnicodeError, json.JSONDecodeError):
            raise ValueError("Write grant is malformed.") from None
        signature = hmac.new(self._key, b"PAPER-WRITE-GRANT/1\n" + payload, hashlib.sha256).digest()
        if not hmac.compare_digest(signature, supplied):
            raise ValueError("Write grant signature is invalid.")
        if not isinstance(document, dict) or document.get("schema_version") != 1 or not isinstance(document.get("claims"), dict):
            raise ValueError("Write grant is malformed.")
        now = int(self.clock())
        if not isinstance(document.get("issued_at"), int) or not isinstance(document.get("expires_at"), int):
            raise ValueError("Write grant expiry is invalid.")
        if document["issued_at"] > now + 5 or document["expires_at"] < now or document["expires_at"] - document["issued_at"] != 60:
            raise ValueError("Write grant has expired or has an invalid lifetime.")
        claims = document["claims"]
        if expected is not None:
            for key, value in expected.items():
                if key not in claims or claims[key] != value:
                    raise ValueError(f"Write grant target binding does not match {key}.")
        jti = document.get("jti")
        if not isinstance(jti, str) or not jti:
            raise ValueError("Write grant identifier is invalid.")
        with self._lock:
            self.consumed_path.parent.mkdir(parents=True, exist_ok=True)
            try:
                consumed = json.loads(self.consumed_path.read_text(encoding="utf-8"))
                if not isinstance(consumed, dict):
                    raise ValueError
            except FileNotFoundError:
                consumed = {}
            except (OSError, UnicodeError, json.JSONDecodeError, ValueError):
                raise ValueError("Write-grant use ledger is unreadable; refusing the write.") from None
            if jti in consumed:
                raise ValueError("Write grant was already used.")
            consumed = {key: expiry for key, expiry in consumed.items() if isinstance(expiry, int) and expiry >= now}
            consumed[jti] = document["expires_at"]
            encoded = json.dumps(consumed, sort_keys=True, separators=(",", ":")).encode("utf-8")
            descriptor, temporary = tempfile.mkstemp(prefix=".write-grants-", dir=self.consumed_path.parent)
            try:
                with os.fdopen(descriptor, "wb") as stream:
                    stream.write(encoded)
                    stream.flush()
                    os.fsync(stream.fileno())
                os.replace(temporary, self.consumed_path)
            finally:
                try:
                    os.unlink(temporary)
                except FileNotFoundError:
                    pass
        return dict(claims)


def compare_firmware_versions(host_version: Any, board_version: Any) -> dict[str, str]:
    """Return the prompt policy; malformed/unknown versions never authorize a write."""
    try:
        order = compare_versions(host_version, board_version)
    except (TypeError, ValueError):
        return {"action": "unknown", "message": "Firmware version could not be verified. Check the board and host versions before updating."}
    if order > 0:
        return {"action": "update_available", "message": "The host has newer firmware. Review the target and confirm before updating this board."}
    if order < 0:
        return {"action": "host_newer_required", "message": "This board has newer firmware. Leave it unchanged and update the host application first."}
    return {"action": "current", "message": "The board firmware matches this host."}


def sanitize_job_result(value: Any) -> Any:
    """Recursively drop secret-bearing fields before a job result reaches Studio."""
    if isinstance(value, Mapping):
        clean: dict[str, Any] = {}
        for key, child in value.items():
            name = str(key).lower().replace("-", "_")
            if any(part in name for part in _SECRET_PARTS):
                continue
            clean[str(key)] = sanitize_job_result(child)
        return clean
    if isinstance(value, (list, tuple)):
        return [sanitize_job_result(child) for child in value]
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return str(value)[:512]
