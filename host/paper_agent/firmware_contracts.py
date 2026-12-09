"""Shared, side-effect-free contracts for firmware jobs and browser requests."""

from __future__ import annotations

from dataclasses import dataclass
import hmac
import re
from urllib.parse import urlsplit
import uuid
from typing import Any, Mapping


class BrowserRequestError(ValueError):
    """A local API request did not originate from an authorized Studio page."""


@dataclass(frozen=True)
class SemanticVersion:
    major: int
    minor: int
    patch: int
    prerelease: tuple[str, ...]
    build: tuple[str, ...]


_SEMVER_RE = re.compile(
    r"^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)"
    r"(?:-([0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?"
    r"(?:\+([0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?$"
)
_PROFILE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_IMAGE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_SECRET_FIELD_PARTS = ("token", "password", "credential", "secret", "capability")


def parse_semver(value: Any) -> SemanticVersion:
    """Parse strict SemVer 2.0.0; unknown values are never coerced."""
    if not isinstance(value, str):
        raise ValueError("Firmware version is unknown or malformed.")
    match = _SEMVER_RE.fullmatch(value)
    if match is None:
        raise ValueError("Firmware version must be a SemVer 2.0.0 value.")
    prerelease = tuple(match.group(4).split(".")) if match.group(4) else ()
    for identifier in prerelease:
        if identifier.isdigit() and len(identifier) > 1 and identifier.startswith("0"):
            raise ValueError("Numeric SemVer prerelease identifiers cannot have leading zeroes.")
    build = tuple(match.group(5).split(".")) if match.group(5) else ()
    return SemanticVersion(int(match.group(1)), int(match.group(2)), int(match.group(3)), prerelease, build)


def _compare_identifiers(left: str, right: str) -> int:
    left_numeric, right_numeric = left.isdigit(), right.isdigit()
    if left_numeric and right_numeric:
        left_num, right_num = int(left), int(right)
        return (left_num > right_num) - (left_num < right_num)
    if left_numeric != right_numeric:
        return -1 if left_numeric else 1
    return (left > right) - (left < right)


def compare_versions(left: Any, right: Any) -> int:
    """Return -1, 0, or 1 using SemVer precedence; build metadata is ignored."""
    a, b = parse_semver(left), parse_semver(right)
    a_core, b_core = (a.major, a.minor, a.patch), (b.major, b.minor, b.patch)
    if a_core != b_core:
        return (a_core > b_core) - (a_core < b_core)
    if not a.prerelease and not b.prerelease:
        return 0
    if not a.prerelease:
        return 1
    if not b.prerelease:
        return -1
    for a_id, b_id in zip(a.prerelease, b.prerelease):
        result = _compare_identifiers(a_id, b_id)
        if result:
            return result
    return (len(a.prerelease) > len(b.prerelease)) - (len(a.prerelease) < len(b.prerelease))


def host_origin(host: str, port: int) -> str:
    """Validate and canonicalize an HTTP Host value for loopback Studio."""
    if not isinstance(host, str) or not host or any(char in host for char in "\r\n\\"):
        raise ValueError("Invalid Host header.")
    try:
        parsed = urlsplit("//" + host)
        hostname, actual_port = parsed.hostname, parsed.port
    except ValueError:
        raise ValueError("Invalid Host header.") from None
    if parsed.username is not None or parsed.password is not None or parsed.path or parsed.query or parsed.fragment:
        raise ValueError("Invalid Host header.")
    if hostname is None or hostname.lower() not in {"localhost", "127.0.0.1"}:
        raise ValueError("Studio accepts loopback Host values only.")
    if actual_port != int(port):
        raise ValueError("Host port does not match the Studio port.")
    return f"http://{hostname.lower()}:{actual_port}"


def _header(headers: Mapping[str, Any], name: str) -> str:
    value = headers.get(name)
    if value is None:
        value = next((v for k, v in headers.items() if str(k).lower() == name.lower()), "")
    return str(value).strip()


def validate_browser_request(
    headers: Mapping[str, Any],
    expected_origin: str,
    csrf_required: bool,
    *,
    studio_token: str | None = None,
    csrf_token: str | None = None,
) -> None:
    """Enforce same-origin, page authentication, and write-CSRF checks."""
    origin = _header(headers, "Origin")
    fetch_site = _header(headers, "Sec-Fetch-Site").lower()
    if fetch_site == "cross-site":
        raise BrowserRequestError("Cross-site Studio requests are not allowed.")
    if origin:
        if not hmac.compare_digest(origin, expected_origin):
            raise BrowserRequestError("This request must come from the same Studio origin.")
    elif csrf_required:
        # State-changing browser requests must carry Origin in addition to the
        # page-scoped CSRF token. Browser fetch omits Origin on safe GETs.
        raise BrowserRequestError("This request must come from the same Studio origin.")
    else:
        referer = _header(headers, "Referer")
        if referer:
            try:
                parsed = urlsplit(referer)
                if parsed.username is not None or parsed.password is not None or not parsed.hostname:
                    raise ValueError
                port = parsed.port or (443 if parsed.scheme.lower() == "https" else 80)
                referer_origin = f"{parsed.scheme.lower()}://{parsed.hostname.lower()}:{port}"
            except ValueError:
                raise BrowserRequestError("This request must come from the same Studio origin.") from None
            if not hmac.compare_digest(referer_origin, expected_origin):
                raise BrowserRequestError("This request must come from the same Studio origin.")
        elif fetch_site != "same-origin":
            raise BrowserRequestError("This request must come from the same Studio origin.")
    if studio_token is None or not hmac.compare_digest(_header(headers, "X-Studio-Token"), studio_token):
        raise BrowserRequestError("This local Studio request is not authorized.")
    if csrf_required:
        supplied = _header(headers, "X-Studio-CSRF")
        if csrf_token is None or not supplied or not hmac.compare_digest(supplied, csrf_token):
            raise BrowserRequestError("This write request needs a valid page CSRF token.")


def _contains_secret_field(value: Any) -> bool:
    if isinstance(value, Mapping):
        for key, child in value.items():
            key_text = str(key).lower().replace("-", "_")
            if any(part in key_text for part in _SECRET_FIELD_PARTS) or _contains_secret_field(child):
                return True
    elif isinstance(value, (list, tuple)):
        return any(_contains_secret_field(child) for child in value)
    return False


def validate_job_envelope(value: Any) -> dict[str, Any]:
    """Validate a secret-free, versioned Broker job envelope."""
    if not isinstance(value, dict) or value.get("schema_version") != 1:
        raise ValueError("Unsupported firmware job envelope.")
    try:
        uuid.UUID(str(value.get("job_id", "")))
    except (ValueError, TypeError, AttributeError):
        raise ValueError("Firmware job ID must be a UUID.") from None
    operation = value.get("operation")
    if operation not in {"build", "enumerate_usb", "provision_usb", "ota_update"}:
        raise ValueError("Unsupported firmware job operation.")
    target = value.get("target")
    if target not in {"paper", "trmnl_og"} and not (operation == "enumerate_usb" and target is None):
        raise ValueError("Unsupported firmware target.")
    profile_id = value.get("profile_id")
    if profile_id is not None and (not isinstance(profile_id, str) or not _PROFILE_ID_RE.fullmatch(profile_id)):
        raise ValueError("Firmware job profile ID is invalid.")
    parameters = value.get("parameters", {})
    if not isinstance(parameters, dict) or _contains_secret_field(parameters):
        raise ValueError("Firmware job parameters must not contain credentials or capabilities.")
    if operation in {"provision_usb", "ota_update"} and not isinstance(value.get("write_grant"), str):
        raise ValueError("A confirmed write grant is required for this firmware job.")
    return dict(value)


def validate_artifact_manifest(value: Any) -> dict[str, Any]:
    """Validate manifest identity and safe image names before worker use."""
    if not isinstance(value, dict) or value.get("schema_version") != 1:
        raise ValueError("Unsupported firmware artifact manifest.")
    if not isinstance(value.get("artifact_id"), str) or not _SHA256_RE.fullmatch(value["artifact_id"]):
        raise ValueError("Artifact ID must be a lowercase SHA-256 digest.")
    if value.get("target") not in {"paper", "trmnl_og"}:
        raise ValueError("Unsupported firmware artifact target.")
    parse_semver(value.get("firmware_version"))
    for field in ("model", "hardware_revision", "layout_id"):
        if not isinstance(value.get(field), str) or not value[field].strip():
            raise ValueError(f"Artifact manifest needs {field}.")
    images = value.get("images")
    if not isinstance(images, list) or not images:
        raise ValueError("Artifact manifest must contain images.")
    names: set[str] = set()
    for image in images:
        if not isinstance(image, dict):
            raise ValueError("Artifact image entry must be an object.")
        name, offset, size, digest = image.get("name"), image.get("offset"), image.get("size"), image.get("sha256")
        if not isinstance(name, str) or not _IMAGE_NAME_RE.fullmatch(name) or name in names:
            raise ValueError("Artifact image name is invalid or duplicated.")
        names.add(name)
        if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
            raise ValueError("Artifact image offset must be a non-negative integer.")
        if isinstance(size, bool) or not isinstance(size, int) or size <= 0:
            raise ValueError("Artifact image size must be a positive integer.")
        if not isinstance(digest, str) or not _SHA256_RE.fullmatch(digest):
            raise ValueError("Artifact image SHA-256 is invalid.")
    if _contains_secret_field(value):
        raise ValueError("Artifact manifest must not contain credentials or capabilities.")
    return dict(value)
