"""Private local configuration for named e-paper display profiles."""

from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import shutil
import uuid
from urllib.parse import urlparse
from typing import Any

from .locking import named_lock
from .paths import config_dir, config_path

CONFIG_VERSION = 2
PROFILE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")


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
        raise ValueError("Board API token must be the 64-character hexadecimal token shown by the board over USB serial.")
    return value.lower()


def validate_profile_id(device_id: str) -> str:
    value = str(device_id).strip()
    if not PROFILE_ID_RE.fullmatch(value):
        raise ValueError("Device ID must use letters, numbers, dots, underscores, or hyphens.")
    return value


def _new_profile(name: str, url: str, token: str, device_id: str | None = None) -> dict[str, Any]:
    clean_name = str(name).strip()
    if not clean_name or len(clean_name) > 64:
        raise ValueError("Device name must contain 1 to 64 characters.")
    return {
        "id": validate_profile_id(device_id or uuid.uuid4().hex),
        "name": clean_name,
        "url": validate_url(url),
        "api_token": validate_token(token),
        "model": None,
        "width": None,
        "height": None,
        "firmware": None,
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


def _legacy_environment_profile() -> dict[str, Any] | None:
    url, token = os.environ.get("PAPER_AGENT_URL"), os.environ.get("PAPER_AGENT_TOKEN")
    if not url or not token:
        return None
    profile = _new_profile("Environment display", url, token, "environment")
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

    if "devices" not in data:
        try:
            profile = _new_profile("Current display", data["board_url"], data["api_token"])
        except (KeyError, TypeError, ValueError) as exc:
            raise RuntimeError(f"Could not migrate device configuration at {path}: {exc}") from exc
        settings = _empty_settings()
        settings.update(
            devices=[profile],
            active_device_id=profile["id"],
            default_device_id=profile["id"],
            legacy_design_device_id=profile["id"],
        )
        backup = path.with_name(path.name + ".backup." + datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S.%fZ"))
        shutil.copy2(path, backup)
        try:
            os.chmod(backup, 0o600)
        except OSError:
            pass
        _write_unlocked(settings)
        return settings

    devices = data.get("devices")
    if not isinstance(devices, list):
        raise RuntimeError(f"Could not read device configuration at {path}: devices must be a list")
    normalized = _empty_settings()
    for raw in devices:
        if not isinstance(raw, dict):
            raise RuntimeError(f"Could not read device configuration at {path}: each device must be an object")
        try:
            profile = _new_profile(raw.get("name", ""), raw.get("url", ""), raw.get("api_token", ""), raw.get("id"))
        except (TypeError, ValueError) as exc:
            raise RuntimeError(f"Could not read device configuration at {path}: {exc}") from exc
        for field in ("model", "width", "height", "firmware", "last_connection_result"):
            if field in raw:
                profile[field] = raw[field]
        normalized["devices"].append(profile)
    ids = {profile["id"] for profile in normalized["devices"]}
    for field in ("active_device_id", "default_device_id", "legacy_design_device_id"):
        candidate = data.get(field)
        normalized[field] = candidate if candidate in ids else None
    if normalized["devices"]:
        normalized["active_device_id"] = normalized["active_device_id"] or normalized["devices"][0]["id"]
        normalized["default_device_id"] = normalized["default_device_id"] or normalized["devices"][0]["id"]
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
        "model": profile.get("model"),
        "width": profile.get("width"),
        "height": profile.get("height"),
        "firmware": profile.get("firmware"),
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


def add_profile(name: str, url: str, token: str, device_id: str | None = None) -> dict[str, Any]:
    settings = _read()
    profile = _new_profile(name, url, token, device_id)
    if any(item["id"] == profile["id"] for item in settings["devices"]):
        raise ValueError(f"A display with ID {profile['id']!r} already exists.")
    settings["devices"].append(profile)
    if len(settings["devices"]) == 1:
        settings["active_device_id"] = profile["id"]
        settings["default_device_id"] = profile["id"]
        settings["legacy_design_device_id"] = profile["id"]
    _save(settings)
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
    return _public_profile(profile, settings)


def update_profile_status(device_id: str, status: dict[str, Any] | None = None, error: str | None = None) -> dict[str, Any]:
    settings = _read()
    device_id = validate_profile_id(device_id)
    profile = next((item for item in settings["devices"] if item["id"] == device_id), None)
    if profile is None:
        raise RuntimeError(f"Unknown display profile {device_id!r}.")
    data = status or {}
    if status:
        profile["model"] = data.get("board_model") or data.get("model") or data.get("device") or profile.get("model")
        profile["width"] = int(data["width"]) if data.get("width") is not None else profile.get("width")
        profile["height"] = int(data["height"]) if data.get("height") is not None else profile.get("height")
        profile["firmware"] = data.get("firmware") or data.get("firmware_version") or profile.get("firmware")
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
        profile.update(url=validate_url(url), api_token=validate_token(token))
        _save(settings)
    else:
        add_profile("Current display", url, token)
    return config_path()


def board_url() -> str:
    return get_profile(default=True)["url"]


def api_token() -> str:
    return get_profile(default=True)["api_token"]
