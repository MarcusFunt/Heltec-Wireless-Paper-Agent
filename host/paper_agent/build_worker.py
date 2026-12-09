"""Isolated PlatformIO builder that produces immutable, traceable artifacts."""

from __future__ import annotations

import configparser
import hashlib
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
from typing import Any, Callable, Sequence

from .artifacts import ArtifactManifest, ArtifactStore
from .firmware_contracts import parse_semver


PINNED_PLATFORMIO_CORE = "6.2.0"
TARGETS = {
    "paper": {
        "model": "Heltec Wireless Paper",
        "hardware_revision": "1.1",
        "flash_size": 8 * 1024 * 1024,
    },
    "trmnl_og": {
        "model": "TRMNL 7.5 OG (XIAO ESP32-S3 Plus)",
        "hardware_revision": "og",
        "flash_size": 16 * 1024 * 1024,
    },
}
_VERSION_RE = re.compile(r"P(?:latformIO Core|latformIO),\s*version\s+([0-9]+\.[0-9]+\.[0-9]+)", re.IGNORECASE)
_SOURCE_REVISION_RE = re.compile(r"^[0-9a-fA-F]{7,64}$")
_HASH_EXCLUDES = {".git", ".pio", "__pycache__", ".pytest_cache"}


class BuildError(RuntimeError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        while chunk := stream.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def _source_tree_sha256(root: Path) -> str:
    digest = hashlib.sha256()
    for path in sorted(p for p in root.rglob("*") if p.is_file() and not any(part in _HASH_EXCLUDES for part in p.relative_to(root).parts)):
        relative = path.relative_to(root).as_posix().encode("utf-8")
        digest.update(len(relative).to_bytes(4, "big"))
        digest.update(relative)
        size = path.stat().st_size
        digest.update(size.to_bytes(8, "big"))
        with path.open("rb") as stream:
            while chunk := stream.read(1024 * 1024):
                digest.update(chunk)
    return digest.hexdigest()


def _lock_sha256(root: Path) -> str:
    lock_files = [root / "platformio.ini", root / "include" / "firmware_version.h", root / "partitions" / "paper_ota_8mb.csv"]
    patch_script = root / "patch_seeed_gfx_uc8179.py"
    if patch_script.is_file():
        lock_files.append(patch_script)
    digest = hashlib.sha256()
    for path in lock_files:
        if not path.is_file():
            raise BuildError("build_lock_missing", "The firmware source is missing a pinned dependency or layout file.")
        relative = path.relative_to(root).as_posix().encode("utf-8")
        digest.update(relative + b"\0")
        digest.update(bytes.fromhex(_sha256_file(path)))
    return digest.hexdigest()


def _platform_spec(root: Path, target: str) -> str:
    parser = configparser.ConfigParser(interpolation=None, strict=False)
    try:
        with (root / "platformio.ini").open("r", encoding="utf-8") as stream:
            parser.read_file(stream)
    except (OSError, configparser.Error):
        raise BuildError("platformio_config_invalid", "The firmware PlatformIO configuration could not be read.") from None
    section = f"env:{target}"
    if section not in parser:
        raise BuildError("firmware_target_unsupported", "The requested firmware target is not defined in platformio.ini.")
    spec = parser[section].get("platform") or parser["env"].get("platform", "")
    if not spec:
        raise BuildError("platformio_platform_unpinned", "The firmware target has no pinned PlatformIO platform.")
    if "@" not in spec and not re.search(r"/releases/download/[0-9.]+/[^/]+\.zip$", spec):
        raise BuildError("platformio_platform_unpinned", "The firmware platform must use a pinned version or immutable release URL.")
    in_library_list = False
    for line in (root / "platformio.ini").read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith((";", "#")):
            continue
        if stripped.startswith("["):
            in_library_list = False
            continue
        if not line[:1].isspace() and "=" in stripped:
            in_library_list = stripped.split("=", 1)[0].strip().lower() == "lib_deps"
            continue
        if not in_library_list or stripped.startswith("${"):
            continue
        if stripped.startswith(("bblanchon/", "adafruit/")) and "@" not in stripped:
            raise BuildError("platformio_dependency_unpinned", "Every registry firmware library must have a pinned version.")
        if stripped.startswith("https://") and "github.com/" in stripped and not re.search(r"#[0-9a-fA-F]{40}$", stripped):
            raise BuildError("platformio_dependency_unpinned", "Every Git firmware library must use a pinned commit hash.")
    return spec


def _command_prefix(platformio_command: str | Sequence[str] | None) -> list[str]:
    if platformio_command is not None:
        if isinstance(platformio_command, str):
            return [platformio_command]
        command = [str(part) for part in platformio_command]
        if command:
            return command
    configured = os.environ.get("PAPER_AGENT_PLATFORMIO_PYTHON")
    if configured:
        return [configured, "-m", "platformio"]
    configured_command = os.environ.get("PAPER_AGENT_PLATFORMIO")
    if configured_command:
        # This is an administrator-controlled executable setting, never a request parameter.
        return configured_command.split()
    return [sys.executable, "-m", "platformio"]


def _run(
    runner: Callable[..., subprocess.CompletedProcess[str]],
    args: list[str],
    *,
    cwd: Path,
    env: dict[str, str],
    timeout: float,
) -> subprocess.CompletedProcess[str]:
    try:
        if runner is subprocess.run:
            return runner(
                args,
                cwd=str(cwd),
                env=env,
                timeout=timeout,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
        return runner(args, cwd=str(cwd), env=env, timeout=timeout)
    except (OSError, subprocess.SubprocessError, TimeoutError):
        raise BuildError("firmware_build_worker_failed", "The isolated firmware build worker could not complete its command.") from None


def _pio_package_versions(
    prefix: list[str], runner: Callable[..., subprocess.CompletedProcess[str]], cwd: Path, env: dict[str, str], target: str
) -> tuple[str, str, str]:
    result = _run(runner, prefix + ["pkg", "list", "--environment", target], cwd=cwd, env=env, timeout=60)
    if result.returncode != 0:
        raise BuildError("firmware_package_manifest_failed", "PlatformIO could not report the resolved firmware packages.")
    text = result.stdout
    platform_match = re.search(r"(?m)^Platform\s+(\S+)\s+@\s+([^\s(]+)", text)
    framework_match = re.search(r"(?m)^\s*(?:[├└]──\s+)?framework-arduinoespressif32\s+@\s+([^\s(]+)", text)
    toolchain_match = re.search(r"(?m)^\s*(?:[├└]──\s+)?(toolchain-xtensa(?:-esp32s3|-esp-elf)?)\s+@\s+([^\s(]+)", text)
    if not platform_match or not framework_match or not toolchain_match:
        raise BuildError("firmware_package_manifest_incomplete", "PlatformIO did not report pinned platform, framework, and toolchain versions.")
    platform_name, platform_version = platform_match.groups()
    framework_version = framework_match.group(1)
    toolchain_name, toolchain_version = toolchain_match.groups()
    platform = f"{platform_name}@{platform_version}"
    framework = f"arduino-esp32@{framework_version}"
    toolchain_suffix = "esp32s3" if toolchain_name.endswith("esp32s3") else "esp-elf"
    toolchain = f"xtensa-{toolchain_suffix}@{toolchain_version}"
    return platform, framework, toolchain


def _version_from_header(root: Path) -> tuple[str, str, int]:
    try:
        header = (root / "include" / "firmware_version.h").read_text(encoding="utf-8")
    except OSError:
        raise BuildError("firmware_identity_missing", "Firmware version and OTA layout identity are missing.") from None
    version_match = re.search(r'^\s*#define\s+PAPER_AGENT_FIRMWARE_REVISION\s+"([^\"]+)"', header, re.MULTILINE)
    layout_match = re.search(r'^\s*#define\s+PAPER_AGENT_LAYOUT_ID\s+"([^\"]+)"', header, re.MULTILINE)
    capacity_match = re.search(r"^\s*#define\s+PAPER_AGENT_APP_CAPACITY_BYTES\s+(0x[0-9a-fA-F]+|[0-9]+)", header, re.MULTILINE)
    if not version_match or not layout_match or not capacity_match:
        raise BuildError("firmware_identity_missing", "Firmware version and OTA layout identity are incomplete.")
    version = version_match.group(1)
    layout = layout_match.group(1)
    capacity_text = capacity_match.group(1)
    try:
        parse_semver(version)
        capacity = int(capacity_text, 0)
    except ValueError:
        raise BuildError("firmware_identity_invalid", "Firmware SemVer or OTA slot capacity is malformed.") from None
    if capacity != 0x330000:
        raise BuildError("firmware_layout_unsupported", "This firmware release requires the validated 0x330000-byte dual-slot layout.")
    return version, layout, capacity


def _git_development_build(root: Path, source_revision: str) -> bool:
    try:
        repo_root = subprocess.run(
            ["git", "rev-parse", "--show-toplevel"], cwd=root, capture_output=True, text=True, timeout=8, check=True
        ).stdout.strip()
        head = subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=repo_root, capture_output=True, text=True, timeout=8, check=True
        ).stdout.strip()
        if not head.lower().startswith(source_revision.lower()) and not source_revision.lower().startswith(head.lower()):
            raise BuildError("source_revision_mismatch", "The requested source revision is not the checked-out Git revision.")
        relative = root.resolve().relative_to(Path(repo_root).resolve()).as_posix()
        status = subprocess.run(
            ["git", "status", "--porcelain", "--", relative],
            cwd=repo_root,
            capture_output=True,
            text=True,
            timeout=8,
            check=True,
        ).stdout
        return bool(status.strip())
    except BuildError:
        raise
    except (OSError, subprocess.SubprocessError, ValueError):
        return False


def _copy_source(source: Path, destination: Path) -> None:
    def ignore(directory: str, names: list[str]) -> set[str]:
        return {name for name in names if name in _HASH_EXCLUDES or name.endswith((".pyc", ".pyo"))}
    shutil.copytree(source, destination, ignore=ignore, symlinks=False)


def _image_files(build_directory: Path) -> dict[str, tuple[int, Path]]:
    expected = {
        "bootloader.bin": 0x0000,
        "partitions.bin": 0x8000,
        "otadata.bin": 0xE000,
        "firmware.bin": 0x10000,
    }
    output: dict[str, tuple[int, Path]] = {}
    for name, offset in expected.items():
        path = build_directory / name
        if not path.is_file():
            raise BuildError("firmware_artifact_missing", "PlatformIO completed without producing all required flash images.")
        output[name] = (offset, path)
    if output["bootloader.bin"][1].stat().st_size > 0x8000:
        raise BuildError("bootloader_image_too_large", "The bootloader image exceeds its reserved flash region.")
    if output["partitions.bin"][1].stat().st_size > 0x1000:
        raise BuildError("partition_image_too_large", "The partition table image exceeds its reserved flash region.")
    if output["otadata.bin"][1].stat().st_size != 0x2000:
        raise BuildError("ota_data_image_invalid", "The initial OTA selection image must cover exactly the dedicated 0x2000-byte otadata partition.")
    if output["firmware.bin"][1].stat().st_size > 0x330000:
        raise BuildError("app_image_too_large", "The firmware application exceeds the validated dual-slot app capacity.")
    return output


def build_firmware(
    target: str,
    source_revision: str,
    artifact_root: str | os.PathLike[str],
    *,
    firmware_root: str | os.PathLike[str] | None = None,
    build_root: str | os.PathLike[str] | None = None,
    platformio_command: str | Sequence[str] | None = None,
    runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
) -> ArtifactManifest:
    """Compile a pinned firmware target and publish a verified content hash.

    The build copy and `.pio` cache live under `build_root` (or beside the
    artifact store), so callers can place large toolchain files on another disk.
    This function invokes `run` only; it has no upload or serial side effect.
    """
    if target not in TARGETS:
        raise BuildError("firmware_target_unsupported", "Choose the Heltec Paper or TRMNL OG firmware target.")
    if not isinstance(source_revision, str) or not _SOURCE_REVISION_RE.fullmatch(source_revision):
        raise BuildError("source_revision_invalid", "Source revision must be a Git commit hash.")
    source = Path(firmware_root).expanduser().resolve() if firmware_root else Path(__file__).resolve().parents[2] / "firmware"
    if not source.is_dir():
        raise BuildError("firmware_source_missing", "The firmware source directory is unavailable.")
    platform_spec = _platform_spec(source, target)
    firmware_version, layout_id, app_capacity = _version_from_header(source)
    artifact_path = Path(artifact_root).expanduser().resolve()
    scratch_root = Path(build_root).expanduser().resolve() if build_root else artifact_path.parent / "build-cache"
    scratch_root.mkdir(parents=True, exist_ok=True)
    prefix = _command_prefix(platformio_command)
    env = os.environ.copy()
    env["PYTHONIOENCODING"] = "utf-8"
    target_home = env.get(f"PAPER_AGENT_PLATFORMIO_HOME_{target.upper()}")
    env["PLATFORMIO_CORE_DIR"] = target_home or env.get("PAPER_AGENT_PLATFORMIO_HOME") or env.get("PLATFORMIO_CORE_DIR") or str(artifact_path.parent / "platformio-home")
    env["PLATFORMIO_CACHE_DIR"] = env.get("PAPER_AGENT_PLATFORMIO_CACHE") or str(scratch_root / "platformio-cache")
    env["PLATFORMIO_SETTING_ENABLE_TELEMETRY"] = "no"
    env["PLATFORMIO_DISABLE_PROGRESSBAR"] = "true"

    version_result = _run(runner, prefix + ["--version"], cwd=source, env=env, timeout=15)
    match = _VERSION_RE.search(version_result.stdout) if version_result.returncode == 0 else None
    if not match or match.group(1) != PINNED_PLATFORMIO_CORE:
        raise BuildError("platformio_core_mismatch", f"Firmware builds require the pinned PlatformIO Core {PINNED_PLATFORMIO_CORE}.")
    development_build = _git_development_build(source, source_revision)

    source_tree = _source_tree_sha256(source)
    project_directory = scratch_root / "projects" / target / source_tree
    if project_directory.exists():
        if _source_tree_sha256(project_directory) != source_tree:
            raise BuildError("build_cache_integrity_failed", "The cached firmware source copy failed its integrity check.")
    else:
        project_directory.parent.mkdir(parents=True, exist_ok=True)
        _copy_source(source, project_directory)
        if _source_tree_sha256(project_directory) != source_tree:
            raise BuildError("build_source_copy_mismatch", "The isolated firmware source copy did not match its recorded digest.")
    lock_hash = _lock_sha256(project_directory)
    build_result = _run(
        runner,
        prefix + ["run", "--environment", target],
        cwd=project_directory,
        env=env,
        timeout=20 * 60,
    )
    if build_result.returncode != 0:
        raise BuildError("firmware_build_failed", "PlatformIO failed to compile the selected firmware target.")
    platform, framework, toolchain = _pio_package_versions(prefix, runner, project_directory, env, target)
    if platform_spec.startswith("http"):
        # The pinned release URL is retained in the lock digest; this field records its resolved package version.
        pass
    elif not platform.lower().startswith(platform_spec.lower()):
        raise BuildError("platformio_platform_mismatch", "Resolved PlatformIO platform does not match the project's pinned platform.")
    metadata = {
        "target": target,
        **TARGETS[target],
        "firmware_version": firmware_version,
        "source_revision": source_revision.lower(),
        "source_tree_sha256": source_tree,
        "platformio_core": PINNED_PLATFORMIO_CORE,
        "platform": platform,
        "framework": framework,
        "toolchain": toolchain,
        "dependency_lock_sha256": lock_hash,
        "layout_id": layout_id,
        "app_capacity": app_capacity,
        "development_build": development_build,
    }
    build_directory = project_directory / ".pio" / "build" / target
    # Erased OTA data selects the first OTA app slot on a USB bootstrap. This is
    # a bounded 8 KiB sector erase/write; the NVS partition is outside the range.
    (build_directory / "otadata.bin").write_bytes(b"\xff" * 0x2000)
    return ArtifactStore(artifact_path).create(metadata, _image_files(build_directory))
