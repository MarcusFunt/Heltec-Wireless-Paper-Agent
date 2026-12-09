"""Canonical OTA challenge proof shared by Studio and the board protocol tests."""

from __future__ import annotations

import hashlib
import hmac
import re


_SEMVER = re.compile(
    r"(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)(?:-([0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?\Z"
)


def derive_ota_key(password: str, board_identity: str, salt: bytes) -> bytes:
    """Derive a board-specific 32-byte OTA key from a chosen password.

    PBKDF2-HMAC-SHA-256 uses 600,000 iterations and a fresh 16-byte per-board
    salt bound to the eFuse MAC. The salt and password remain encrypted in the
    Windows DPAPI Vault; the board receives only the derived key.
    """
    if not isinstance(password, str) or not 15 <= len(password) <= 128:
        raise ValueError("A chosen OTA password must contain 15 to 128 characters.")
    if not isinstance(board_identity, str) or not re.fullmatch(r"[0-9a-fA-F]{12}", board_identity):
        raise ValueError("Board identity must be a 12-character eFuse MAC.")
    if not isinstance(salt, bytes) or len(salt) != 16:
        raise ValueError("A chosen OTA password needs a fresh 16-byte per-board salt.")
    derivation_salt = b"PAPER-OTA-PASSWORD/1\0" + bytes.fromhex(board_identity) + salt
    return hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), derivation_salt, 600_000, dklen=32)


def _ascii_field(name: str, value: str) -> bytes:
    if not isinstance(value, str) or not value:
        raise ValueError(f"{name} must be a non-empty ASCII string")
    try:
        encoded = value.encode("ascii")
    except UnicodeEncodeError as exc:
        raise ValueError(f"{name} must be ASCII") from exc
    if b"\x00" in encoded or len(encoded) > 0xFFFF:
        raise ValueError(f"{name} is outside the OTA protocol bounds")
    return encoded


def _target_semver(value: str) -> bytes:
    encoded = _ascii_field("target_semver", value)
    match = _SEMVER.fullmatch(value)
    if match is None:
        raise ValueError("target_semver must be canonical SemVer without a leading v or build metadata")
    prerelease = match.group(4)
    if prerelease is not None:
        for identifier in prerelease.split("."):
            if identifier.isdigit() and len(identifier) > 1 and identifier.startswith("0"):
                raise ValueError("numeric SemVer prerelease identifiers cannot have leading zeroes")
    return encoded


def canonical_ota_message(
    *,
    nonce: bytes,
    image_sha256: bytes,
    efuse_mac: bytes,
    model_slug: str,
    hardware_revision: str,
    target_semver: str,
    layout_id: str,
) -> bytes:
    """Return the exact PAPER-OTA v1 bytes specified by the firmware contract."""
    if not isinstance(nonce, bytes) or len(nonce) != 16:
        raise ValueError("nonce must contain exactly 16 bytes")
    if not isinstance(image_sha256, bytes) or len(image_sha256) != 32:
        raise ValueError("image_sha256 must contain exactly 32 bytes")
    if not isinstance(efuse_mac, bytes) or len(efuse_mac) != 6:
        raise ValueError("efuse_mac must contain exactly 6 network-order bytes")

    fields = (
        _ascii_field("model_slug", model_slug),
        _ascii_field("hardware_revision", hardware_revision),
        _target_semver(target_semver),
        _ascii_field("layout_id", layout_id),
    )
    return b"PAPER-OTA\x00\x01" + nonce + image_sha256 + efuse_mac + b"".join(
        len(field).to_bytes(2, "big") + field for field in fields
    )


def make_ota_proof(key: bytes, **fields: object) -> str:
    """Return lowercase hex HMAC-SHA-256 proof for a 32-byte board OTA key."""
    if not isinstance(key, bytes) or len(key) != 32:
        raise ValueError("OTA key must contain exactly 32 bytes")
    message = canonical_ota_message(**fields)  # type: ignore[arg-type]
    return hmac.new(key, message, hashlib.sha256).hexdigest()
