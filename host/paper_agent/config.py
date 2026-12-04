"""Per-user board URL and bearer-token configuration."""

import json
import os
from pathlib import Path
import re
from urllib.parse import urlparse

from .paths import config_dir, config_path


def validate_url(url: str) -> str:
    value = url.strip().rstrip("/")
    parsed = urlparse(value)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError("Board URL must look like http://192.168.1.50")
    if parsed.path not in ("", "/") or parsed.query or parsed.fragment:
        raise ValueError("Board URL must contain only the scheme and host, with an optional port")
    return value


def validate_token(token: str) -> str:
    value = token.strip()
    if not re.fullmatch(r"[0-9a-fA-F]{64}", value):
        raise ValueError("Board API token must be the 64-character hexadecimal token shown by the board over USB serial.")
    return value.lower()


def save_settings(url: str, token: str) -> Path:
    value = validate_url(url)
    secret = validate_token(token)
    path = config_path()
    config_dir().mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".json.tmp")
    temporary.write_text(json.dumps({"board_url": value, "api_token": secret}, indent=2) + "\n", encoding="utf-8")
    try:
        os.chmod(temporary, 0o600)
    except OSError:
        pass
    temporary.replace(path)
    return path


def board_url() -> str:
    override = os.environ.get("PAPER_AGENT_URL")
    if override:
        return validate_url(override)
    path = config_path()
    if not path.exists():
        raise RuntimeError("No board URL configured. Run: paperctl init --url http://BOARD-IP")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return validate_url(data["board_url"])
    except (OSError, ValueError, KeyError, TypeError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"Could not read board configuration at {path}: {exc}") from exc


def api_token() -> str:
    override = os.environ.get("PAPER_AGENT_TOKEN")
    if override:
        try:
            return validate_token(override)
        except ValueError as exc:
            raise RuntimeError(str(exc)) from exc
    path = config_path()
    if not path.exists():
        raise RuntimeError("No board token configured. Run paperctl init --url http://BOARD-IP")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return validate_token(data["api_token"])
    except (OSError, ValueError, KeyError, TypeError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"Could not read board token at {path}: {exc}") from exc
