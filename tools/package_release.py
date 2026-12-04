#!/usr/bin/env python3
"""Build a clean, versioned source ZIP for distribution."""

from __future__ import annotations

import argparse
import hashlib
import re
import zipfile
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
PROJECT_NAME = "Heltec-Wireless-Paper-Agent"
EXCLUDED_DIRS = {
    ".git",
    ".pio",
    ".local",
    ".venv",
    "venv",
    "__pycache__",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    "build",
    "dist",
    "paper-agent-data",
}
EXCLUDED_SUFFIXES = {".pyc", ".pyo", ".bin", ".elf", ".map", ".log", ".pid"}
EXCLUDED_FILES = {"mcp-server-config.json", ".DS_Store", "Thumbs.db"}


def project_version() -> str:
    pyproject = (ROOT / "host" / "pyproject.toml").read_text(encoding="utf-8")
    match = re.search(r"(?ms)^\[project\]\s*.*?^version\s*=\s*['\"]([^'\"]+)['\"]", pyproject)
    if not match:
        raise RuntimeError("Could not find [project].version in host/pyproject.toml")
    version = match.group(1)
    if not re.fullmatch(r"\d+\.\d+\.\d+(?:[-+][0-9A-Za-z.-]+)?", version):
        raise RuntimeError(f"Unsupported project version for archive naming: {version}")
    return version


def should_include(path: Path) -> bool:
    relative = path.relative_to(ROOT)
    if any(part in EXCLUDED_DIRS for part in relative.parts):
        return False
    if path.is_symlink() or not path.is_file():
        return False
    name = path.name
    if name in EXCLUDED_FILES or path.suffix.lower() in EXCLUDED_SUFFIXES:
        return False
    if name == ".env" or (name.startswith(".env.") and name != ".env.example"):
        return False
    return True


def build_archive(output: Path) -> tuple[Path, int]:
    output = output.expanduser().resolve()
    output.parent.mkdir(parents=True, exist_ok=True)
    count = 0
    with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as archive:
        for path in sorted(ROOT.rglob("*")):
            if not should_include(path):
                continue
            arcname = Path(PROJECT_NAME) / path.relative_to(ROOT)
            archive.write(path, arcname.as_posix())
            count += 1
    if count == 0:
        output.unlink(missing_ok=True)
        raise RuntimeError("No project files were added to the archive")
    return output, count


def write_checksum(archive_path: Path) -> Path:
    digest = hashlib.sha256()
    with archive_path.open("rb") as archive:
        for chunk in iter(lambda: archive.read(1024 * 1024), b""):
            digest.update(chunk)
    checksum_path = archive_path.with_suffix(archive_path.suffix + ".sha256")
    checksum_path.write_text(f"{digest.hexdigest()}  {archive_path.name}\n", encoding="ascii")
    return checksum_path


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, help="Output ZIP path (default: dist/<project>-<version>.zip)")
    args = parser.parse_args()
    version = project_version()
    output = args.output or (ROOT / "dist" / f"{PROJECT_NAME}-{version}.zip")
    archive_path, count = build_archive(output)
    checksum_path = write_checksum(archive_path)
    print(f"Created {archive_path} with {count} files")
    print(f"SHA-256 saved to {checksum_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
