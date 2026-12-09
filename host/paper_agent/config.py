"""Private local configuration for named e-paper display profiles."""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import uuid
from urllib.parse import urlparse
from typing import Any

from .locking import named_lock
from .paths import config_dir, config_path
from .vault_client import VaultSecretNotFound, get_client

CONFIG_VERSION = 3
PROFILE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
BOARD_IDENTITY_RE = re.compile(r"^[0-9a-fA-F]{12}$")
_migration_hook = None


def validate_url(url: str) -> str:
    value = str(url).strip().rstrip("/")
    parsed = urlparse(value)
    if parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.username or parsed.password:
        raise ValueError("Board URL must look like http://192.168.1.50")
    if parsed.path not in ("", "/") or parsed.query or parsed.fragment:
        raise ValueError("Board URL must contain only the scheme and host, with an optional port")
    try:
        parsed.port
    except ValueError:
        raise ValueError("Board URL contains an invalid port") from None
    return value


def validate_token(token: str) -> str:
    value = str(token).strip()
    if not re.fullmatch(r"[0-9a-fA-F]{64}", value):
        raise ValueError("Board API token must be the 64-character hexadecimal token returned by explicit USB enrollment.")
    return value.lower()


def validate_profile_id(device_id: str) -> str:
    value = str(device_id).strip()
    if not PROFILE_ID_RE.fullmatch(value):
        raise ValueError("Device ID must use letters, numbers, dots, underscores, or hyphens.")
    return value


def validate_board_identity(identity: str) -> str:
    value = str(identity).strip()
    if not BOARD_IDENTITY_RE.fullmatch(value):
        raise ValueError("Board identity must be the 12-character eFuse MAC without separators.")
    return value.lower()


def _new_profile(name: str, url: str, device_id: str | None = None) -> dict[str, Any]:
    clean_name = str(name).strip()
    if not clean_name or len(clean_name) > 64:
        raise ValueError("Device name must contain 1 to 64 characters.")
    return {
        "id": validate_profile_id(device_id or uuid.uuid4().hex),
        "name": clean_name,
        "url": validate_url(url),
        "board_identity": None,
        "model": None,
        "model_slug": None,
        "hardware_revision": None,
        "width": None,
        "height": None,
        "firmware": None,
        "firmware_revision": None,
        "ota_protocol": None,
        "layout_id": None,
        "app_capacity": None,
        "last_connection_result": {"connected": False, "checked_at": None, "error": "Not checked"},
    }


def _empty_settings() -> dict[str, Any]:
    return {
        "version": CONFIG_VERSION,
        "devices": [],
        "active_device_id": None,
        "default_device_id": None,
        "legacy_design_device_id": None,
    }


def _write_unlocked(settings: dict[str, Any]) -> Path:
    path = config_path()
    config_dir().mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".json.tmp")
    temporary.write_text(json.dumps(settings, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    try:
        os.chmod(temporary, 0o600)
    except OSError:
        pass
    temporary.replace(path)
    return path


def _write_atomic_json(path: Path, value: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    try:
        os.chmod(temporary, 0o600)
    except OSError:
        pass
    temporary.replace(path)


def _migration_journal_path() -> Path:
    return config_path().with_name("credential-migration.json")


def _migration_checkpoint(name: str) -> None:
    if _migration_hook is not None:
        _migration_hook(name)


def _normalized_settings(data: dict[str, Any]) -> dict[str, Any]:
    raw_devices = data.get("devices", [])
    if not isinstance(raw_devices, list):
        raise RuntimeError("Could not read device configuration: devices must be a list")
    normalized = _empty_settings()
    for raw in raw_devices:
        if not isinstance(raw, dict):
            raise RuntimeError("Could not read device configuration: each device must be an object")
        try:
            profile = _new_profile(raw.get("name", ""), raw.get("url", ""), raw.get("id"))
        except (TypeError, ValueError) as exc:
            raise RuntimeError(f"Could not read device configuration: {exc}") from exc
        for field in (
            "model",
            "model_slug",
            "hardware_revision",
            "width",
            "height",
            "firmware",
            "firmware_revision",
            "ota_protocol",
            "layout_id",
            "app_capacity",
            "last_connection_result",
        ):
            if field in raw:
                profile[field] = raw[field]
        if raw.get("board_identity"):
            try:
                profile["board_identity"] = validate_board_identity(raw["board_identity"])
            except (TypeError, ValueError) as exc:
                raise RuntimeError(f"Could not read device configuration: {exc}") from exc
        normalized["devices"].append(profile)
    ids = {profile["id"] for profile in normalized["devices"]}
    identities: set[str] = set()
    for profile in normalized["devices"]:
        identity = profile["board_identity"]
        if identity:
            if identity in identities:
                raise RuntimeError("Could not read device configuration: board identity is assigned to multiple profiles")
            identities.add(identity)
    for field in ("active_device_id", "default_device_id", "legacy_design_device_id"):
        candidate = data.get(field)
        normalized[field] = candidate if candidate in ids else None
    if normalized["devices"]:
        normalized["active_device_id"] = normalized["active_device_id"] or normalized["devices"][0]["id"]
        normalized["default_device_id"] = normalized["default_device_id"] or normalized["devices"][0]["id"]
    return normalized


def _legacy_source_profiles(data: dict[str, Any], saved_profiles: list[dict[str, Any]] | None = None) -> list[tuple[dict[str, Any], str | None]]:
    if "devices" not in data:
        raw_devices = [{"name": "Current display", "url": data.get("board_url"), "api_token": data.get("api_token")}]
    else:
        raw_devices = data.get("devices")
    if not isinstance(raw_devices, list):
        raise RuntimeError("Could not migrate device configuration: devices must be a list")
    entries = []
    for index, raw in enumerate(raw_devices):
        if not isinstance(raw, dict):
            raise RuntimeError("Could not migrate device configuration: each device must be an object")
        saved_id = saved_profiles[index]["id"] if saved_profiles and index < len(saved_profiles) else None
        try:
            profile = _new_profile(raw.get("name", "Current display"), raw.get("url", ""), raw.get("id") or saved_id)
            token = validate_token(raw["api_token"]) if raw.get("api_token") else None
        except (KeyError, TypeError, ValueError) as exc:
            raise RuntimeError(f"Could not migrate device configuration: {exc}") from exc
        for field in ("model", "width", "height", "firmware", "last_connection_result"):
            if field in raw:
                profile[field] = raw[field]
        entries.append((profile, token))
    return entries


def _vault_put_if_same(vault, profile_id: str, kind: str, value: str) -> None:
    try:
        existing = vault.get_secret(profile_id, kind)
    except VaultSecretNotFound:
        existing = None
    if existing is not None and existing != value:
        raise RuntimeError(f"Credential migration found a different protected value for {profile_id!r}/{kind}.")
    if existing is None:
        vault.put_secret(profile_id, kind, value)
    if vault.get_secret(profile_id, kind) != value:
        raise RuntimeError(f"Credential Vault verification failed for {profile_id!r}/{kind}.")


def _cleanup_migration_plaintext(path: Path, journal_path: Path) -> None:
    for backup in path.parent.glob(path.name + ".backup.*"):
        backup.unlink(missing_ok=True)
    path.with_name(path.name + ".tmp").unlink(missing_ok=True)
    journal_path.unlink(missing_ok=True)


def _migrate_plaintext_config(data: dict[str, Any]) -> dict[str, Any]:
    path = config_path()
    journal_path = _migration_journal_path()
    if journal_path.exists():
        try:
            journal = json.loads(journal_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise RuntimeError("Credential migration journal is unreadable; the original config is preserved.") from exc
        if not isinstance(journal, dict) or journal.get("version") != 1:
            raise RuntimeError("Credential migration journal has an unsupported format.")
    else:
        initial = _legacy_source_profiles(data)
        backup_id = "migration-" + hashlib.sha256(str(path.resolve()).encode("utf-8")).hexdigest()[:32]
        journal = {
            "version": 1,
            "phase": "starting",
            "backup_id": backup_id,
            "profiles": [{"id": profile["id"], "name": profile["name"], "url": profile["url"]} for profile, _ in initial],
        }
        _write_atomic_json(journal_path, journal)
        _migration_checkpoint("journal_created")

    entries = _legacy_source_profiles(data, journal.get("profiles"))
    vault = get_client()
    raw_backup = json.dumps(data, ensure_ascii=False, sort_keys=True)
    _vault_put_if_same(vault, journal["backup_id"], "migration_backup", raw_backup)
    _migration_checkpoint("backup_verified")
    for profile, token in entries:
        if token:
            _vault_put_if_same(vault, profile["id"], "api_token", token)
    _migration_checkpoint("credentials_verified")

    converted = _empty_settings()
    converted["devices"] = [profile for profile, _ in entries]
    ids = {profile["id"] for profile, _ in entries}
    for field in ("active_device_id", "default_device_id", "legacy_design_device_id"):
        candidate = data.get(field)
        converted[field] = candidate if candidate in ids else None
    if converted["devices"]:
        converted["active_device_id"] = converted["active_device_id"] or converted["devices"][0]["id"]
        converted["default_device_id"] = converted["default_device_id"] or converted["devices"][0]["id"]
    _write_unlocked(converted)
    _migration_checkpoint("metadata_written")
    _cleanup_migration_plaintext(path, journal_path)
    _migration_checkpoint("plaintext_removed")
    return converted


def _legacy_environment_profile() -> dict[str, Any] | None:
    url, token = os.environ.get("PAPER_AGENT_URL"), os.environ.get("PAPER_AGENT_TOKEN")
    if not url or not token:
        return None
    profile = _new_profile("Environment display", url, "environment")
    get_client().put_secret(profile["id"], "api_token", validate_token(token))
    return profile


def _read_unlocked() -> dict[str, Any]:
    path = config_path()
    if not path.exists():
        settings = _empty_settings()
        profile = _legacy_environment_profile()
        if profile:
            settings["devices"] = [profile]
            settings["active_device_id"] = profile["id"]
            settings["default_device_id"] = profile["id"]
            settings["legacy_design_device_id"] = profile["id"]
        return settings
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"Could not read device configuration at {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise RuntimeError(f"Could not read device configuration at {path}: expected a JSON object")

    raw_devices = data.get("devices")
    has_plaintext_tokens = "api_token" in data or (
        isinstance(raw_devices, list) and any(isinstance(raw, dict) and "api_token" in raw for raw in raw_devices)
    )
    journal_path = _migration_journal_path()
    if has_plaintext_tokens:
        return _migrate_plaintext_config(data)
    if journal_path.exists():
        _cleanup_migration_plaintext(path, journal_path)
    if "devices" not in data:
        raise RuntimeError(f"Could not read device configuration at {path}: no device profiles were found")
    normalized = _normalized_settings(data)
    if data.get("version") != CONFIG_VERSION:
        _write_unlocked(normalized)
    return normalized


def _read() -> dict[str, Any]:
    with named_lock("device-config.lock"):
        return _read_unlocked()


def _save(settings: dict[str, Any]) -> Path:
    with named_lock("device-config.lock"):
        return _write_unlocked(settings)


def _public_profile(profile: dict[str, Any], settings: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": profile["id"],
        "name": profile["name"],
        "url": profile["url"],
        "board_identity": profile.get("board_identity"),
        "model": profile.get("model"),
        "model_slug": profile.get("model_slug"),
        "hardware_revision": profile.get("hardware_revision"),
        "width": profile.get("width"),
        "height": profile.get("height"),
        "firmware": profile.get("firmware"),
        "firmware_revision": profile.get("firmware_revision"),
        "ota_protocol": profile.get("ota_protocol"),
        "layout_id": profile.get("layout_id"),
        "app_capacity": profile.get("app_capacity"),
        "last_connection_result": profile.get("last_connection_result"),
        "is_active": profile["id"] == settings.get("active_device_id"),
        "is_default": profile["id"] == settings.get("default_device_id"),
    }


def list_profiles() -> list[dict[str, Any]]:
    settings = _read()
    return [_public_profile(profile, settings) for profile in settings["devices"]]


def public_settings() -> dict[str, Any]:
    settings = _read()
    return {
        "devices": [_public_profile(profile, settings) for profile in settings["devices"]],
        "active_device_id": settings["active_device_id"],
        "default_device_id": settings["default_device_id"],
    }


def _resolve_id(settings: dict[str, Any], device_id: str | None, *, default: bool = False) -> str | None:
    candidate = device_id
    if candidate is None:
        candidate = os.environ.get("PAPER_AGENT_DEVICE_ID")
    if candidate is None:
        candidate = settings.get("default_device_id" if default else "active_device_id")
    if candidate is not None:
        candidate = validate_profile_id(candidate)
        if not any(item["id"] == candidate for item in settings["devices"]):
            raise RuntimeError(f"Unknown display profile {candidate!r}. Run paperctl device list.")
    return candidate


def current_profile_id() -> str | None:
    return _resolve_id(_read(), None)


def default_profile_id() -> str | None:
    return _resolve_id(_read(), None, default=True)


def get_profile(device_id: str | None = None, *, default: bool = False) -> dict[str, Any]:
    settings = _read()
    resolved = _resolve_id(settings, device_id, default=default)
    if resolved is None:
        raise RuntimeError("No display profile configured. Add a display with paperctl device add or use Paper Studio.")
    return next(profile.copy() for profile in settings["devices"] if profile["id"] == resolved)


def _assign_board_identity(settings: dict[str, Any], profile: dict[str, Any], identity: str) -> None:
    board_identity = validate_board_identity(identity)
    for other in settings["devices"]:
        if other["id"] != profile["id"] and other.get("board_identity") == board_identity:
            raise ValueError("This physical board is already assigned to another device profile.")
    current = profile.get("board_identity")
    if current and current != board_identity:
        raise ValueError("This profile is already bound to a different physical board. Remove or repair the profile before rebinding it.")
    old_owner = current or profile["id"]
    if old_owner != board_identity:
        get_client().rekey_profile(old_owner, board_identity)
    profile["board_identity"] = board_identity


def bind_board_identity(device_id: str, identity: str) -> dict[str, Any]:
    """Bind a named profile to the eFuse MAC confirmed by USB enrollment."""
    settings = _read()
    device_id = validate_profile_id(device_id)
    profile = next((item for item in settings["devices"] if item["id"] == device_id), None)
    if profile is None:
        raise RuntimeError(f"Unknown display profile {device_id!r}.")
    _assign_board_identity(settings, profile, identity)
    _save(settings)
    return _public_profile(profile, settings)


def add_profile(name: str, url: str, token: str, device_id: str | None = None) -> dict[str, Any]:
    settings = _read()
    profile = _new_profile(name, url, device_id)
    if any(item["id"] == profile["id"] for item in settings["devices"]):
        raise ValueError(f"A display with ID {profile['id']!r} already exists.")
    secret = validate_token(token)
    vault = get_client()
    owner_id = profile.get("board_identity") or profile["id"]
    vault.put_secret(owner_id, "api_token", secret)
    if vault.get_secret(owner_id, "api_token") != secret:
        raise RuntimeError("Credential Vault verification failed while adding a display.")
    settings["devices"].append(profile)
    if len(settings["devices"]) == 1:
        settings["active_device_id"] = profile["id"]
        settings["default_device_id"] = profile["id"]
        settings["legacy_design_device_id"] = profile["id"]
    try:
        _save(settings)
    except Exception:
        vault.delete_profile(profile["id"])
        raise
    return _public_profile(profile, settings)


def rename_profile(device_id: str, name: str) -> dict[str, Any]:
    clean_name = str(name).strip()
    if not clean_name or len(clean_name) > 64:
        raise ValueError("Device name must contain 1 to 64 characters.")
    settings = _read()
    device_id = validate_profile_id(device_id)
    profile = next((item for item in settings["devices"] if item["id"] == device_id), None)
    if profile is None:
        raise RuntimeError(f"Unknown display profile {device_id!r}.")
    profile["name"] = clean_name
    _save(settings)
    return _public_profile(profile, settings)


def select_profile(device_id: str) -> dict[str, Any]:
    settings = _read()
    device_id = validate_profile_id(device_id)
    if not any(item["id"] == device_id for item in settings["devices"]):
        raise RuntimeError(f"Unknown display profile {device_id!r}.")
    settings["active_device_id"] = device_id
    _save(settings)
    return next(_public_profile(item, settings) for item in settings["devices"] if item["id"] == device_id)


def set_default_profile(device_id: str) -> dict[str, Any]:
    settings = _read()
    device_id = validate_profile_id(device_id)
    if not any(item["id"] == device_id for item in settings["devices"]):
        raise RuntimeError(f"Unknown display profile {device_id!r}.")
    settings["default_device_id"] = device_id
    _save(settings)
    return next(_public_profile(item, settings) for item in settings["devices"] if item["id"] == device_id)


def remove_profile(device_id: str) -> dict[str, Any]:
    settings = _read()
    device_id = validate_profile_id(device_id)
    profile = next((item for item in settings["devices"] if item["id"] == device_id), None)
    if profile is None:
        raise RuntimeError(f"Unknown display profile {device_id!r}.")
    settings["devices"] = [item for item in settings["devices"] if item["id"] != device_id]
    fallback = settings["devices"][0]["id"] if settings["devices"] else None
    if settings["active_device_id"] == device_id:
        settings["active_device_id"] = fallback
    if settings["default_device_id"] == device_id:
        settings["default_device_id"] = fallback
    if settings["legacy_design_device_id"] == device_id:
        settings["legacy_design_device_id"] = None
    _save(settings)
    get_client().delete_profile(device_id)
    return _public_profile(profile, settings)


def update_profile_status(device_id: str, status: dict[str, Any] | None = None, error: str | None = None) -> dict[str, Any]:
    settings = _read()
    device_id = validate_profile_id(device_id)
    profile = next((item for item in settings["devices"] if item["id"] == device_id), None)
    if profile is None:
        raise RuntimeError(f"Unknown display profile {device_id!r}.")
    data = status or {}
    if status:
        if data.get("device_id"):
            _assign_board_identity(settings, profile, data["device_id"])
        profile["model"] = data.get("board_model") or data.get("model") or data.get("device") or profile.get("model")
        profile["model_slug"] = data.get("model_slug") or profile.get("model_slug")
        profile["hardware_revision"] = data.get("hardware_revision") or profile.get("hardware_revision")
        profile["width"] = int(data["width"]) if data.get("width") is not None else profile.get("width")
        profile["height"] = int(data["height"]) if data.get("height") is not None else profile.get("height")
        profile["firmware"] = data.get("firmware") or data.get("firmware_version") or profile.get("firmware")
        profile["firmware_revision"] = data.get("firmware_revision") or profile.get("firmware_revision")
        profile["ota_protocol"] = int(data["ota_protocol"]) if data.get("ota_protocol") is not None else profile.get("ota_protocol")
        profile["layout_id"] = data.get("layout_id") or profile.get("layout_id")
        profile["app_capacity"] = int(data["app_capacity"]) if data.get("app_capacity") is not None else profile.get("app_capacity")
    profile["last_connection_result"] = {
        "connected": bool(status) and bool(data.get("connected", True)) and error is None,
        "checked_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "error": str(error)[:300] if error else None,
    }
    _save(settings)
    return _public_profile(profile, settings)


def legacy_design_device_id() -> str | None:
    return _read().get("legacy_design_device_id")


def save_settings(url: str, token: str) -> Path:
    """Compatibility helper used by older integrations to create the first profile."""
    settings = _read()
    if settings["devices"]:
        device_id = _resolve_id(settings, None, default=True)
        profile = next(item for item in settings["devices"] if item["id"] == device_id)
        secret = validate_token(token)
        vault = get_client()
        owner_id = profile.get("board_identity") or device_id
        vault.put_secret(owner_id, "api_token", secret)
        if vault.get_secret(owner_id, "api_token") != secret:
            raise RuntimeError("Credential Vault verification failed while saving board settings.")
        profile.update(url=validate_url(url))
        _save(settings)
    else:
        add_profile("Current display", url, token)
    return config_path()


def board_url() -> str:
    return get_profile(default=True)["url"]


def credential_owner_id(device_id: str | None = None, *, default: bool = True) -> str:
    profile = get_profile(device_id, default=default)
    return profile.get("board_identity") or profile["id"]


def api_token(device_id: str | None = None, *, default: bool = True) -> str:
    profile = get_profile(device_id, default=default)
    try:
        return get_client().get_secret(profile.get("board_identity") or profile["id"], "api_token")
    except VaultSecretNotFound as exc:
        raise RuntimeError(f"No API token is stored for display {profile['id']!r}. Reconnect it over USB.") from exc
