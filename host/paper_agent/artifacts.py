"""Content-addressed, integrity-checked firmware artifacts."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import tempfile
from typing import Any, Mapping, TypedDict

from .firmware_contracts import parse_semver, validate_artifact_manifest


class ArtifactManifest(TypedDict, total=False):
    schema_version: int
    artifact_id: str
    target: str
    model: str
    hardware_revision: str
    firmware_version: str
    source_revision: str
    source_tree_sha256: str
    platformio_core: str
    platform: str
    framework: str
    toolchain: str
    dependency_lock_sha256: str
    layout_id: str
    flash_size: int
    app_capacity: int
    development_build: bool
    images: list[dict[str, Any]]


class ArtifactIntegrityError(RuntimeError):
    """Stored firmware bytes or their manifest no longer match their digest."""


_IMAGE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_SOURCE_REVISION_RE = re.compile(r"^[0-9a-fA-F]{7,64}$")
_REQUIRED_METADATA = {
    "target",
    "model",
    "hardware_revision",
    "firmware_version",
    "source_revision",
    "source_tree_sha256",
    "platformio_core",
    "platform",
    "framework",
    "toolchain",
    "dependency_lock_sha256",
    "layout_id",
    "flash_size",
    "app_capacity",
    "development_build",
}


def _canonical_json(value: Any) -> bytes:
    return json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(",", ":")).encode("ascii")


def _sha256_file(path: Path) -> tuple[int, str]:
    digest = hashlib.sha256()
    size = 0
    with path.open("rb") as stream:
        while chunk := stream.read(1024 * 1024):
            size += len(chunk)
            digest.update(chunk)
    return size, digest.hexdigest()


def _validate_metadata(metadata: Mapping[str, Any]) -> dict[str, Any]:
    if not isinstance(metadata, Mapping):
        raise ValueError("Artifact metadata must be an object.")
    document = dict(metadata)
    missing = _REQUIRED_METADATA - document.keys()
    if missing:
        raise ValueError("Artifact metadata is missing required build provenance fields.")
    if document.get("target") not in {"paper", "trmnl_og"}:
        raise ValueError("Unsupported firmware target.")
    parse_semver(document.get("firmware_version"))
    for field in ("model", "hardware_revision", "platformio_core", "platform", "framework", "toolchain", "layout_id"):
        value = document.get(field)
        if not isinstance(value, str) or not value.strip() or len(value) > 256:
            raise ValueError(f"Artifact metadata needs a valid {field}.")
    if not isinstance(document.get("source_revision"), str) or not _SOURCE_REVISION_RE.fullmatch(document["source_revision"]):
        raise ValueError("Source revision must be a Git commit hash.")
    for field in ("source_tree_sha256", "dependency_lock_sha256"):
        value = document.get(field)
        if not isinstance(value, str) or not _SHA256_RE.fullmatch(value):
            raise ValueError(f"Artifact metadata needs a lowercase SHA-256 {field}.")
    for field in ("flash_size", "app_capacity"):
        value = document.get(field)
        if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
            raise ValueError(f"Artifact metadata needs a positive integer {field}.")
    if document["app_capacity"] > document["flash_size"]:
        raise ValueError("Firmware app capacity cannot exceed flash size.")
    if not isinstance(document.get("development_build"), bool):
        raise ValueError("development_build must be a boolean.")
    # validate_artifact_manifest checks the complete recursive object for secret-like keys.
    probe = {"schema_version": 1, "artifact_id": "0" * 64, **document, "images": [{
        "name": "probe.bin", "offset": 0, "size": 1, "sha256": "0" * 64,
    }]}
    validate_artifact_manifest(probe)
    return document


def _artifact_id(manifest: Mapping[str, Any]) -> str:
    payload = dict(manifest)
    payload.pop("artifact_id", None)
    return hashlib.sha256(_canonical_json(payload)).hexdigest()


class ArtifactStore:
    """Write artifacts atomically and reject any later change to their contents."""

    def __init__(self, root: str | os.PathLike[str]):
        self.root = Path(root).expanduser().resolve()

    def create(self, metadata: Mapping[str, Any], images: Mapping[str, tuple[int, Path]]) -> ArtifactManifest:
        clean_metadata = _validate_metadata(metadata)
        if not isinstance(images, Mapping) or not images or len(images) > 16:
            raise ValueError("An artifact must contain between 1 and 16 firmware images.")

        image_entries: list[dict[str, Any]] = []
        source_paths: dict[str, Path] = {}
        intervals: list[tuple[int, int, str]] = []
        for name, spec in sorted(images.items()):
            if not isinstance(name, str) or not _IMAGE_NAME_RE.fullmatch(name):
                raise ValueError("Firmware image name is invalid.")
            if name in source_paths or not isinstance(spec, tuple) or len(spec) != 2:
                raise ValueError("Firmware image specification is invalid.")
            offset, source_value = spec
            if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
                raise ValueError("Firmware image offset must be a non-negative integer.")
            source = Path(source_value).expanduser()
            if source.is_symlink() or not source.is_file():
                raise ValueError("Firmware image must be a regular, non-symlink file.")
            size, digest = _sha256_file(source)
            if size < 1:
                raise ValueError("Firmware images cannot be empty.")
            end = offset + size
            if end > clean_metadata["flash_size"]:
                raise ValueError("Firmware image extends beyond the declared flash capacity.")
            intervals.append((offset, end, name))
            image_entries.append({"name": name, "offset": offset, "size": size, "sha256": digest})
            source_paths[name] = source
        intervals.sort()
        for previous, current in zip(intervals, intervals[1:]):
            if current[0] < previous[1]:
                raise ValueError("Firmware image write ranges overlap.")

        manifest: ArtifactManifest = {
            "schema_version": 1,
            **clean_metadata,
            "images": image_entries,
        }
        manifest["artifact_id"] = _artifact_id(manifest)
        validate_artifact_manifest(manifest)

        self.root.mkdir(parents=True, exist_ok=True)
        final_dir = self.root / manifest["artifact_id"]
        if final_dir.exists() or final_dir.is_symlink():
            existing = self.verify(manifest["artifact_id"])
            if existing != manifest:
                raise ArtifactIntegrityError("An existing content-addressed artifact has different metadata.")
            return existing

        stage = Path(tempfile.mkdtemp(prefix=f".{manifest['artifact_id']}-", dir=self.root))
        try:
            for name, source in source_paths.items():
                target = stage / name
                shutil.copyfile(source, target)
                copied_size, copied_digest = _sha256_file(target)
                expected_image = next(item for item in image_entries if item["name"] == name)
                if copied_size != expected_image["size"] or copied_digest != expected_image["sha256"]:
                    raise ArtifactIntegrityError("Firmware image changed while it was being copied into the artifact store.")
                self._mark_read_only(target)
            manifest_path = stage / "manifest.json"
            with manifest_path.open("wb") as stream:
                stream.write(_canonical_json(manifest) + b"\n")
                stream.flush()
                os.fsync(stream.fileno())
            self._mark_read_only(manifest_path)
            try:
                os.rename(stage, final_dir)
            except FileExistsError:
                existing = self.verify(manifest["artifact_id"])
                if existing != manifest:
                    raise ArtifactIntegrityError("An existing content-addressed artifact has different metadata.")
                return existing
            self._mark_read_only(final_dir)
            return self.verify(manifest["artifact_id"])
        finally:
            if stage.exists():
                try:
                    for child in stage.iterdir():
                        try:
                            child.chmod(0o600)
                        except OSError:
                            pass
                    stage.chmod(0o700)
                    shutil.rmtree(stage)
                except OSError:
                    pass

    def verify(self, artifact_id: str) -> ArtifactManifest:
        if not isinstance(artifact_id, str) or not _SHA256_RE.fullmatch(artifact_id):
            raise ArtifactIntegrityError("Artifact identifier is invalid.")
        directory = self.root / artifact_id
        if directory.is_symlink() or not directory.is_dir():
            raise ArtifactIntegrityError("Artifact directory is missing or unsafe.")
        manifest_path = directory / "manifest.json"
        try:
            if manifest_path.is_symlink():
                raise ArtifactIntegrityError("Artifact manifest path is unsafe.")
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            validate_artifact_manifest(manifest)
            metadata = {
                key: value for key, value in manifest.items()
                if key not in {"schema_version", "artifact_id", "images"}
            }
            _validate_metadata(metadata)
            if manifest["artifact_id"] != artifact_id or _artifact_id(manifest) != artifact_id:
                raise ArtifactIntegrityError("Artifact manifest digest does not match its directory.")
            expected_names = {"manifest.json", *(entry["name"] for entry in manifest["images"])}
            actual_names = {entry.name for entry in directory.iterdir()}
            if actual_names != expected_names:
                raise ArtifactIntegrityError("Artifact directory contains missing or unlisted files.")
            intervals = sorted(
                (image["offset"], image["offset"] + image["size"], image["name"])
                for image in manifest["images"]
            )
            for index, (start, end, _name) in enumerate(intervals):
                if end > metadata["flash_size"] or (index and start < intervals[index - 1][1]):
                    raise ArtifactIntegrityError("Artifact image ranges exceed flash or overlap.")
            for image in manifest["images"]:
                image_path = directory / image["name"]
                if image_path.is_symlink() or not image_path.is_file():
                    raise ArtifactIntegrityError("Artifact image path is missing or unsafe.")
                size, digest = _sha256_file(image_path)
                if size != image["size"] or digest != image["sha256"]:
                    raise ArtifactIntegrityError("Artifact image failed its SHA-256 integrity check.")
            return manifest
        except ArtifactIntegrityError:
            raise
        except (OSError, UnicodeError, json.JSONDecodeError, TypeError, ValueError):
            raise ArtifactIntegrityError("Artifact manifest or files could not be verified.") from None

    @staticmethod
    def _mark_read_only(path: Path) -> None:
        try:
            path.chmod(0o444 if path.is_file() else 0o555)
        except OSError:
            # Integrity is rechecked before every consumer; ACL/chmod is defense in depth.
            pass
