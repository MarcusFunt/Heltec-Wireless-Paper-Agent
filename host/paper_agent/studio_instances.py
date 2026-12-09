"""Versioned Paper Studio instance discovery and arbitration."""

from __future__ import annotations

import hashlib
from importlib.metadata import PackageNotFoundError, version as distribution_version
import json
import os
from pathlib import Path
import re
import secrets
import time
from typing import Any, Mapping
from urllib.error import URLError
from urllib.request import ProxyHandler, Request, build_opener
import uuid

from .firmware_contracts import compare_versions


_VERSION_RE = re.compile(r"(?m)^\s*version\s*=\s*['\"]([^'\"]+)['\"]\s*$")
_INSTANCE_ID_RE = re.compile(r"^[0-9a-f]{32}$")


def _instance_control_host() -> str:
    """Use loopback except when a Docker Studio must reach host instances."""
    return "host.docker.internal" if os.environ.get("PAPER_AGENT_STUDIO_INSTANCE_HOST") == "host.docker.internal" else "127.0.0.1"


def build_info(
    package_dir: Path | None = None,
    metadata_file: Path | None = None,
) -> dict[str, Any]:
    """Return a stable package version, content fingerprint, and source time."""
    package = Path(package_dir or Path(__file__).resolve().parent).resolve()
    metadata = Path(metadata_file or package.parent / "pyproject.toml").resolve()
    version = "0.0.0"
    try:
        match = _VERSION_RE.search(metadata.read_text(encoding="utf-8"))
        if match:
            version = match.group(1).strip()
    except OSError:
        pass
    if version == "0.0.0":
        try:
            version = distribution_version("heltec-paper-agent")
        except PackageNotFoundError:
            pass

    files = [
        path for path in package.rglob("*")
        if path.is_file()
        and path.suffix.lower() in {".py", ".html", ".css", ".js", ".json", ".txt", ".md"}
        and "__pycache__" not in path.parts
    ]
    files = sorted(set(files), key=lambda path: str(path).lower())
    digest = hashlib.sha256()
    built_at_ns = 0
    for path in files:
        try:
            relative = path.relative_to(package).as_posix()
            content = path.read_bytes()
            modified = path.stat().st_mtime_ns
        except (OSError, ValueError):
            continue
        digest.update(relative.encode("utf-8", errors="replace"))
        digest.update(b"\0")
        digest.update(content)
        digest.update(b"\0")
        built_at_ns = max(built_at_ns, modified)
    return {
        "app_version": version,
        "build_id": digest.hexdigest()[:16],
        "built_at_ns": built_at_ns,
    }


def decide_instance(candidate: Mapping[str, Any], existing: Mapping[str, Any]) -> str:
    """Return duplicate, replace, or blocked without guessing unknown versions."""
    try:
        version_order = compare_versions(candidate.get("app_version"), existing.get("app_version"))
    except (TypeError, ValueError):
        return "blocked"
    if version_order > 0:
        return "replace"
    if version_order < 0:
        return "blocked"
    candidate_build = candidate.get("build_id")
    existing_build = existing.get("build_id")
    if isinstance(candidate_build, str) and candidate_build and candidate_build == existing_build:
        return "duplicate"
    try:
        candidate_time = int(candidate.get("built_at_ns"))
        existing_time = int(existing.get("built_at_ns"))
    except (TypeError, ValueError, OverflowError):
        return "blocked"
    if candidate_time > existing_time:
        return "replace"
    return "blocked"


def instance_directory() -> Path:
    """Return the per-user registry directory for local Paper Studio processes."""
    override = os.environ.get("PAPER_AGENT_STUDIO_INSTANCE_DIR", "").strip()
    if override:
        return Path(override).expanduser().resolve()
    local = os.environ.get("LOCALAPPDATA")
    root = Path(local) if local else Path.home() / ".local" / "share"
    return root / "paper-agent" / "studio-instances"


def write_instance_record(
    info: Mapping[str, Any],
    *,
    port: int,
    pid: int,
    instance_id: str,
    shutdown_key: str,
    directory: Path | None = None,
) -> Path:
    """Atomically register a running instance and its local shutdown capability."""
    if not _INSTANCE_ID_RE.fullmatch(instance_id):
        raise ValueError("Invalid Studio instance identifier.")
    if not 1 <= int(port) <= 65535 or int(pid) <= 0 or len(shutdown_key) < 32:
        raise ValueError("Invalid Studio instance registration.")
    root = Path(directory or instance_directory())
    root.mkdir(parents=True, exist_ok=True)
    target = root / f"studio-{instance_id}.json"
    temporary = root / f".{instance_id}.{secrets.token_hex(8)}.tmp"
    record = {
        **dict(info),
        "port": int(port),
        "pid": int(pid),
        "instance_id": instance_id,
        "shutdown_key": shutdown_key,
    }
    try:
        with temporary.open("x", encoding="utf-8") as stream:
            json.dump(record, stream, separators=(",", ":"), sort_keys=True)
            stream.flush()
            os.fsync(stream.fileno())
        try:
            os.chmod(temporary, 0o600)
        except OSError:
            pass
        os.replace(temporary, target)
    finally:
        try:
            temporary.unlink()
        except FileNotFoundError:
            pass
    return target


def read_instance_records(directory: Path | None = None) -> list[dict[str, Any]]:
    """Read valid local records; callers must confirm each one through /__health."""
    root = Path(directory or instance_directory())
    try:
        paths = list(root.glob("studio-*.json"))
    except OSError:
        return []
    records: list[dict[str, Any]] = []
    for path in paths:
        try:
            value = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(value, dict):
            continue
        try:
            port, pid = int(value.get("port")), int(value.get("pid"))
        except (TypeError, ValueError):
            continue
        if (
            not _INSTANCE_ID_RE.fullmatch(str(value.get("instance_id", "")))
            or not 1 <= port <= 65535
            or pid <= 0
            or not isinstance(value.get("shutdown_key"), str)
            or len(value["shutdown_key"]) < 32
        ):
            continue
        value["port"], value["pid"], value["_path"] = port, pid, path
        records.append(value)
    return records


def remove_instance_record(path: Path | str | None) -> None:
    if not path:
        return
    try:
        Path(path).unlink()
    except FileNotFoundError:
        pass
    except OSError:
        pass


def health_for_port(port: int, timeout: float = 0.4) -> dict[str, Any] | None:
    """Read an instance's loopback health record without using system proxies."""
    try:
        port = int(port)
        if not 1 <= port <= 65535:
            return None
        request = Request(f"http://{_instance_control_host()}:{port}/__health", headers={"Accept": "application/json"})
        opener = build_opener(ProxyHandler({}))
        with opener.open(request, timeout=timeout) as response:
            value = json.loads(response.read(4096).decode("utf-8"))
        return value if isinstance(value, dict) and value.get("ready") is True else None
    except (OSError, URLError, ValueError, json.JSONDecodeError):
        return None


def request_shutdown(record: Mapping[str, Any], timeout: float = 1.0) -> bool:
    """Ask a registered Studio process to close using its private local capability."""
    try:
        port = int(record["port"])
        key = str(record["shutdown_key"])
        if not 1 <= port <= 65535 or len(key) < 32:
            return False
        request = Request(
            f"http://{_instance_control_host()}:{port}/__internal/shutdown",
            data=b"{}",
            headers={"Content-Type": "application/json", "X-Paper-Agent-Instance-Key": key},
            method="POST",
        )
        opener = build_opener(ProxyHandler({}))
        with opener.open(request, timeout=timeout) as response:
            return response.status == 202
    except (OSError, URLError, ValueError, KeyError):
        return False


def wait_for_port_release(port: int, timeout: float = 8.0) -> bool:
    deadline = time.monotonic() + max(0.0, timeout)
    while time.monotonic() < deadline:
        if health_for_port(port, timeout=0.2) is None:
            return True
        time.sleep(0.1)
    return False


def new_instance_id() -> str:
    return uuid.uuid4().hex


def new_shutdown_key() -> str:
    return secrets.token_urlsafe(32)


if __name__ == "__main__":  # pragma: no cover - used by Windows launcher
    print(json.dumps(build_info(), separators=(",", ":")))
