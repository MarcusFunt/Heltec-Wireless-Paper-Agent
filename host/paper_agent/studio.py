"""Local-only design studio for composing and previewing display frames."""

from __future__ import annotations

import argparse
import base64
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import secrets
import subprocess
import sys
import threading
import time
import uuid
from urllib.parse import parse_qs, unquote, urlsplit
import webbrowser

from PIL import Image

from . import config
from .design import (
    DEFAULT_HEIGHT,
    DEFAULT_WIDTH,
    DesignError,
    RevisionConflict,
    _icon_image,
    icon_names,
    read_design,
    render_design,
    resize_design,
    save_design,
    validate_design,
)
from . import design as design_module
from .device import Device, DeviceError, DeviceOfflineError
from .firmware_contracts import BrowserRequestError, compare_versions, host_origin, validate_browser_request
from .firmware_jobs import compare_firmware_versions, sanitize_job_result
from .firmware_version import HOST_FIRMWARE_REVISION
from .artifacts import ArtifactStore
from .job_broker_client import JobBrokerError, get_client as get_job_broker
from .locking import display_lock
from .studio_instances import (
    build_info,
    decide_instance,
    health_for_port,
    instance_directory,
    new_instance_id,
    new_shutdown_key,
    read_instance_records,
    remove_instance_record,
    request_shutdown,
    wait_for_port_release,
    write_instance_record,
)


def _configured_source_revision(repo_root: Path | None = None) -> str | None:
    root = Path(repo_root or Path(__file__).resolve().parents[2]).resolve()
    revision = os.environ.get("PAPER_AGENT_SOURCE_REVISION", "").strip().lower()
    if not revision:
        env_file = root / "host" / ".env"
        try:
            for line in env_file.read_text(encoding="utf-8").splitlines():
                key, separator, value = line.partition("=")
                if separator and key.strip() == "PAPER_AGENT_SOURCE_REVISION":
                    revision = value.strip().strip("\"'").lower()
                    break
        except OSError:
            pass
    if not revision:
        try:
            revision = subprocess.run(
                ["git", "-C", str(root), "rev-parse", "--verify", "HEAD"],
                check=True,
                capture_output=True,
                text=True,
                timeout=2,
            ).stdout.strip().lower()
        except (OSError, subprocess.SubprocessError):
            return None
    return revision if re.fullmatch(r"[0-9a-f]{7,64}", revision) else None
from .vault_client import VaultError, VaultSecretNotFound, get_client as get_vault

STATIC_HTML = Path(__file__).parent / "static" / "studio.html"
MAX_BODY = 8 * 1024 * 1024


def _frame_image(frame: bytes, width: int, height: int) -> Image.Image:
    stride = (width + 7) // 8
    if len(frame) != stride * height:
        raise DeviceError("The board returned a frame with the wrong size.")
    image = Image.new("L", (width, height), 255)
    pixels = image.load()
    for y in range(height):
        row = y * stride
        for x in range(width):
            if frame[row + x // 8] & (0x80 >> (x & 7)):
                pixels[x, y] = 0
    return image


def _png_bytes(image: Image.Image) -> bytes:
    out = io.BytesIO()
    image.save(out, format="PNG", optimize=True)
    return out.getvalue()


def _profile_target(profile: dict, status: dict | None = None) -> dict:
    data = status or {}
    return {
        "device_id": profile["id"],
        "name": profile.get("name", "Display"),
        "model": data.get("board_model") or data.get("model") or data.get("device") or profile.get("model"),
        "width": data.get("width") or profile.get("width"),
        "height": data.get("height") or profile.get("height"),
    }


class StudioServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address: tuple[str, int], token: str, instance_info: dict | None = None):
        self.studio_token = token
        self.instance_info = dict(instance_info or build_info())
        self.instance_id = new_instance_id()
        self.shutdown_key = new_shutdown_key()
        self._csrf_lock = threading.Lock()
        self._csrf_tokens: dict[str, float] = {}
        super().__init__(address, StudioHandler)

    def issue_page_csrf(self) -> str:
        token = secrets.token_urlsafe(32)
        now = time.monotonic()
        with self._csrf_lock:
            self._csrf_tokens = {key: expiry for key, expiry in self._csrf_tokens.items() if expiry > now}
            if len(self._csrf_tokens) >= 512:
                oldest = min(self._csrf_tokens, key=self._csrf_tokens.get)
                del self._csrf_tokens[oldest]
            self._csrf_tokens[token] = now + 8 * 60 * 60
        return token

    def has_page_csrf(self, token: str) -> bool:
        if not token:
            return False
        now = time.monotonic()
        with self._csrf_lock:
            self._csrf_tokens = {key: expiry for key, expiry in self._csrf_tokens.items() if expiry > now}
            return token in self._csrf_tokens

    def handle_error(self, request, client_address) -> None:
        error = sys.exc_info()[1]
        if isinstance(error, (BrokenPipeError, ConnectionResetError)) or getattr(error, "winerror", None) in (10053, 10054):
            return
        super().handle_error(request, client_address)


class StudioHandler(BaseHTTPRequestHandler):
    server: StudioServer
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt: str, *args) -> None:
        print("paperstudio: " + (fmt % args), file=sys.stderr)

    def _send(self, status: int, body: bytes, content_type: str, headers: dict[str, str] | None = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        if headers:
            for name, value in headers.items():
                self.send_header(name, value)
        self.end_headers()
        self.wfile.write(body)

    def _json(self, status: int, value: dict) -> None:
        self._send(status, json.dumps(value, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8")

    def _validate_host(self) -> bool:
        try:
            host_origin(self.headers.get("Host", ""), int(self.server.server_port))
            return True
        except ValueError:
            self._json(421, {"error": "Paper Studio accepts loopback Host values on its configured port only.", "code": "invalid_host"})
            return False

    def _validate_studio_request(self, csrf_required: bool) -> bool:
        try:
            expected_origin = host_origin(self.headers.get("Host", ""), int(self.server.server_port))
            supplied_csrf = self.headers.get("X-Studio-CSRF", "")
            expected_csrf = supplied_csrf if self.server.has_page_csrf(supplied_csrf) else None
            validate_browser_request(
                self.headers,
                expected_origin,
                csrf_required,
                studio_token=self.server.studio_token,
                csrf_token=expected_csrf,
            )
            return True
        except (BrowserRequestError, ValueError):
            self._json(403, {"error": "This local Studio request is not authorized.", "code": "browser_request_rejected"})
            return False

    def _read_json(self) -> dict:
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            raise DesignError("Invalid Content-Length.") from None
        if length < 1 or length > MAX_BODY:
            raise DesignError("Request must contain JSON and be smaller than 8 MB.")
        try:
            value = json.loads(self.rfile.read(length))
        except (json.JSONDecodeError, UnicodeDecodeError):
            raise DesignError("Request body must be valid JSON.") from None
        if not isinstance(value, dict):
            raise DesignError("Request body must be a JSON object.")
        return value

    def _device(self, device_id: str | None = None) -> Device:
        profile = config.get_profile(device_id)
        return Device(profile["url"], config.api_token(profile["id"]), profile["id"])

    def _selected_device_id(self, value: dict | None = None) -> str | None:
        query = parse_qs(urlsplit(self.path).query)
        candidate = (value or {}).get("device_id") or (query.get("device_id") or [None])[0]
        return config.validate_profile_id(candidate) if candidate else config.current_profile_id()

    def _connect_profile(self, device_id: str) -> dict:
        profile = config.get_profile(device_id)
        try:
            status = Device(profile["url"], config.api_token(profile["id"]), profile["id"]).status()
            connected = bool(status.get("connected", True))
            saved = config.update_profile_status(device_id, status, None if connected else "Board is not connected to Wi-Fi")
            return {"connected": connected, "profile": saved, "status": status if connected else None,
                    "error": None if connected else {"code": "offline", "message": "Board is not connected to Wi-Fi"}}
        except DeviceError as exc:
            saved = config.update_profile_status(device_id, error=str(exc))
            return {"connected": False, "profile": saved, "status": None, "error": {"code": exc.code, "message": str(exc)}}

    def _firmware_status_payload(self, device_id: str | None) -> dict:
        if device_id is None:
            return {
                "connected": False,
                "device_id": None,
                "host_firmware_revision": HOST_FIRMWARE_REVISION,
                "board_firmware_revision": None,
                "firmware_check": compare_firmware_versions(HOST_FIRMWARE_REVISION, None),
                "message": "Add a display profile to check its firmware.",
                "error": {"code": "not_configured", "message": "No display profile is configured."},
            }
        result = self._connect_profile(device_id)
        profile = result["profile"]
        status = result["status"] or {}
        board_revision = status.get("firmware_revision") or status.get("firmware") if result["connected"] else None
        check = compare_firmware_versions(HOST_FIRMWARE_REVISION, board_revision)
        return {
            "connected": result["connected"],
            "device_id": device_id,
            "device_name": profile["name"],
            "profile": profile,
            "ip": status.get("ip"),
            "device": status.get("device"),
            "board_model": status.get("board_model") or profile.get("model"),
            "model_slug": status.get("model_slug") or profile.get("model_slug"),
            "hardware_revision": status.get("hardware_revision") or profile.get("hardware_revision"),
            "firmware": board_revision or profile.get("firmware"),
            "board_firmware_revision": board_revision,
            "host_firmware_revision": HOST_FIRMWARE_REVISION,
            "firmware_check": check,
            "ota_protocol": status.get("ota_protocol") or profile.get("ota_protocol"),
            "layout_id": status.get("layout_id") or profile.get("layout_id"),
            "app_capacity": status.get("app_capacity") or profile.get("app_capacity"),
            "width": status.get("width") or profile.get("width"),
            "height": status.get("height") or profile.get("height"),
            "frame_bytes": status.get("frame_bytes"),
            "message": "Display connected" if result["connected"] else result["error"]["message"],
            "error": result["error"],
        }

    def _firmware_job(self, value: dict) -> dict:
        operation = value.get("operation")
        if operation not in {"build", "enumerate_usb", "provision_usb", "ota_update"}:
            raise ValueError("Choose a supported firmware operation.")
        target = value.get("target")
        if operation != "enumerate_usb" and target not in {"paper", "trmnl_og"}:
            raise ValueError("Choose Heltec Paper or TRMNL 7.5 OG as the firmware target.")
        profile_id = value.get("profile_id")
        if profile_id is not None:
            profile_id = config.validate_profile_id(profile_id)
        parameters = value.get("parameters", {})
        if not isinstance(parameters, dict):
            raise ValueError("Firmware job parameters must be an object.")
        if operation == "build":
            revision = _configured_source_revision()
            if not revision:
                raise RuntimeError("The host is missing firmware source revision metadata. Run Install.cmd or start Studio from a Git checkout to repair it.")
            parameters = {"source_revision": revision}
        if operation in {"provision_usb", "ota_update"}:
            if value.get("confirmed") is not True:
                raise PermissionError("Confirm the exact board and firmware before starting a write.")
            if not profile_id:
                raise ValueError("Select a named display profile before provisioning or updating firmware.")
            artifact_id = parameters.get("artifact_id")
            artifact_root = Path(os.environ.get("PAPER_AGENT_ARTIFACT_DIR", "/firmware/artifacts"))
            try:
                manifest = ArtifactStore(artifact_root).verify(artifact_id)
            except Exception:
                raise ValueError("The selected firmware artifact is missing or failed its integrity check.") from None
            if manifest["target"] != target or manifest["firmware_version"] != HOST_FIRMWARE_REVISION:
                raise ValueError("The firmware artifact target or revision does not match this host.")
            if operation == "provision_usb":
                fingerprint = parameters.get("fingerprint")
                if not isinstance(fingerprint, dict):
                    raise ValueError("Run a read-only USB identity probe before confirming a flash.")
                port = fingerprint.get("port")
                identity = fingerprint.get("board_identity")
                device_instance_id = fingerprint.get("device_instance_id")
                if not isinstance(port, str) or not re.fullmatch(r"COM[1-9][0-9]*", port, re.IGNORECASE):
                    raise ValueError("The selected board needs a valid USB COM port.")
                if not isinstance(identity, str) or not re.fullmatch(r"[0-9a-fA-F]{12}", identity):
                    raise ValueError("The selected board does not have a verifiable eFuse identity.")
                if not isinstance(device_instance_id, str) or not device_instance_id.startswith("USB\\"):
                    raise ValueError("Windows did not provide a USB device instance ID for this board.")
                model_slug = "paper" if target == "paper" else "trmnl_og"
                hardware_revision = manifest["hardware_revision"]
                board_revision = fingerprint.get("firmware_revision")
                host_check = compare_firmware_versions(HOST_FIRMWARE_REVISION, board_revision)
                version_known = host_check["action"] != "unknown"
                bootstrap = (
                    fingerprint.get("model_slug") is None
                    or fingerprint.get("hardware_revision") is None
                    or not version_known
                )
                if fingerprint.get("model_slug") not in (None, model_slug) or fingerprint.get("hardware_revision") not in (None, hardware_revision):
                    raise ValueError("The detected USB board does not match the selected firmware model and revision.")
                if bootstrap and value.get("manual_model_confirmation") is not True:
                    raise ValueError("The board model, hardware revision, or firmware version cannot be verified; confirm the printed board details in the wizard before USB recovery.")
                if host_check["action"] == "host_newer_required":
                    raise PermissionError("This USB board has newer firmware. Leave it unchanged and update the host application first.")
                if host_check["action"] == "current":
                    raise ValueError("This board already has the host firmware revision. No USB write is needed.")
                if host_check["action"] == "unknown" and not bootstrap:
                    raise ValueError("The USB board firmware version is unknown. Use the confirmed recovery flow after checking the printed board details.")
                parameters.update({
                    "artifact_id": artifact_id, "target_revision": manifest["firmware_version"],
                    "board_identity": identity.lower(), "model_slug": model_slug,
                    "hardware_revision": hardware_revision, "port": port.upper(),
                    "device_instance_id": device_instance_id, "bootstrap": bootstrap,
                    "source_firmware_revision": board_revision,
                    "manual_model_confirmation": value.get("manual_model_confirmation") is True,
                })
            else:
                status_result = self._firmware_status_payload(profile_id)
                if not status_result["connected"]:
                    raise RuntimeError("The selected board is offline. Reconnect it before requesting an OTA update.")
                if status_result["firmware_check"]["action"] == "host_newer_required":
                    raise PermissionError("This board has newer firmware. Leave it unchanged and update the host application first.")
                if status_result["firmware_check"]["action"] != "update_available":
                    raise ValueError("This board does not need an OTA update from the current host.")
                if compare_firmware_versions(manifest["firmware_version"], status_result["board_firmware_revision"])["action"] != "update_available":
                    raise PermissionError("The selected artifact is not newer than the board. No update was started.")
                if status_result.get("ota_protocol") != 1:
                    raise ValueError("This board does not report the supported OTA protocol. Use the USB recovery setup.")
                parameters.update({
                    "artifact_id": artifact_id, "target_revision": manifest["firmware_version"],
                    "board_identity": status_result["profile"].get("board_identity"),
                    "model_slug": status_result.get("model_slug"),
                    "hardware_revision": status_result.get("hardware_revision"),
                    "layout_id": status_result.get("layout_id"),
                    "ota_protocol": status_result.get("ota_protocol"),
                    "app_capacity": status_result.get("app_capacity"),
                    "source_firmware_revision": status_result["board_firmware_revision"],
                    "board_url": status_result["profile"]["url"],
                })
            claims = {"operation": operation, "profile_id": profile_id, "target": target}
            for key in ("artifact_id", "target_revision", "source_firmware_revision", "board_identity", "model_slug", "hardware_revision", "layout_id", "ota_protocol", "app_capacity", "port", "device_instance_id"):
                if key in parameters:
                    claims[key] = parameters[key]
            if operation == "provision_usb":
                claims["bootstrap"] = bootstrap
                claims["manual_model_confirmation"] = value.get("manual_model_confirmation") is True
            broker = get_job_broker()
            grant = broker.issue_write_grant(claims, confirmed=True)
        else:
            grant = None
        envelope = {
            "schema_version": 1,
            "job_id": str(uuid.uuid4()),
            "operation": operation,
            "target": target,
            "profile_id": profile_id,
            "parameters": parameters,
        }
        if grant is not None:
            envelope["write_grant"] = grant
        broker = get_job_broker()
        return broker.submit(envelope)

    def _sync_profile_from_firmware_job(self, job: dict) -> None:
        """Apply verified build metadata after a USB or OTA write completes."""
        if not isinstance(job, dict) or job.get("status") != "completed":
            return
        operation = job.get("operation")
        if operation not in {"provision_usb", "ota_update"}:
            return
        result = job.get("result")
        if not isinstance(result, dict) or result.get("status") != "completed":
            return
        profile_id = job.get("profile_id")
        target = job.get("target")
        artifact_id = result.get("artifact_id")
        identity = result.get("board_identity")
        if (not isinstance(profile_id, str) or not isinstance(target, str)
                or not isinstance(artifact_id, str) or not re.fullmatch(r"[0-9a-f]{64}", artifact_id)
                or not isinstance(identity, str) or not re.fullmatch(r"[0-9a-fA-F]{12}", identity)):
            return
        try:
            manifest = ArtifactStore(Path(os.environ.get("PAPER_AGENT_ARTIFACT_DIR", "/firmware/artifacts"))).verify(artifact_id)
            if (manifest.get("target") != target or result.get("target") != target
                    or result.get("firmware_revision") != manifest.get("firmware_version")):
                return
            width, height = {"paper": (250, 122), "trmnl_og": (800, 480)}[target]
            profile = config.get_profile(profile_id)
            if profile.get("board_identity") not in (None, identity.lower()):
                return
            updated_metadata = {
                "board_identity": identity.lower(),
                "model": manifest["model"],
                "model_slug": target,
                "hardware_revision": manifest["hardware_revision"],
                "width": width,
                "height": height,
                "firmware": manifest["firmware_version"],
                "firmware_revision": manifest["firmware_version"],
                "ota_protocol": 1,
                "layout_id": manifest["layout_id"],
                "app_capacity": manifest["app_capacity"],
            }
            if all(profile.get(key) == value for key, value in updated_metadata.items()):
                return
            status = {
                "device_id": identity.lower(),
                "board_model": manifest["model"],
                "model_slug": target,
                "hardware_revision": manifest["hardware_revision"],
                "width": width,
                "height": height,
                "firmware": manifest["firmware_version"],
                "firmware_revision": manifest["firmware_version"],
                "ota_protocol": 1,
                "layout_id": manifest["layout_id"],
                "app_capacity": manifest["app_capacity"],
                "connected": operation == "ota_update",
            }
            error = None if operation == "ota_update" else "USB firmware setup completed; waiting for the board to reconnect to Wi-Fi."
            config.update_profile_status(profile_id, status, error=error)
        except (KeyError, RuntimeError, TypeError, ValueError):
            # The completed job remains visible even if metadata synchronization
            # cannot safely bind its profile to the reported physical identity.
            return

    def do_GET(self) -> None:
        if not self._validate_host():
            return
        path = urlsplit(self.path).path
        if path == "/__health":
            self._json(200, {
                "ready": True,
                "service": "paper-studio",
                **self.server.instance_info,
                "instance_id": self.server.instance_id,
                "port": int(self.server.server_address[1]),
                "pid": os.getpid(),
            })
            return
        if path.startswith("/api/studio/") and not self._validate_studio_request(csrf_required=False):
            return
        if path == "/favicon.ico":
            self._send(204, b"", "image/x-icon")
            return
        if path == "/api/studio/devices":
            self._json(200, config.public_settings())
            return
        if path == "/api/studio/firmware/status":
            try:
                self._json(200, self._firmware_status_payload(self._selected_device_id()))
            except RuntimeError as exc:
                self._json(200, {
                    "connected": False, "device_id": None,
                    "host_firmware_revision": HOST_FIRMWARE_REVISION,
                    "board_firmware_revision": None,
                    "firmware_check": compare_firmware_versions(HOST_FIRMWARE_REVISION, None),
                    "message": str(exc), "error": {"code": "not_configured", "message": str(exc)},
                })
            return
        if path == "/api/studio/firmware/credential-status":
            query = parse_qs(urlsplit(self.path).query)
            try:
                profile_id = config.validate_profile_id((query.get("profile_id") or [""])[0])
                vault = get_vault()
                try:
                    wifi_stored = bool(vault.get_secret(profile_id, "wifi_ssid"))
                    vault.get_secret(profile_id, "wifi_password")
                    wifi_stored = wifi_stored
                except VaultSecretNotFound:
                    wifi_stored = False
                try:
                    try:
                        ota_key = vault.get_secret(profile_id, "ota_key")
                    except VaultSecretNotFound:
                        ota_key = ""
                    if re.fullmatch(r"[0-9a-fA-F]{64}", ota_key):
                        ota_stored = True
                    else:
                        password = vault.get_secret(profile_id, "ota_password")
                        salt = vault.get_secret(profile_id, "ota_salt")
                        ota_stored = len(password) >= 15 and bool(re.fullmatch(r"[0-9a-fA-F]{32}", salt))
                except VaultSecretNotFound:
                    ota_stored = False
                self._json(200, {"profile_id": profile_id, "wifi_stored": wifi_stored, "ota_stored": ota_stored})
            except ValueError as exc:
                self._json(400, {"error": str(exc), "code": "invalid_profile"})
            except VaultError as exc:
                self._json(503, {"error": str(exc), "code": "credential_vault_unavailable"})
            return
        if path.startswith("/api/studio/firmware/jobs/"):
            job_id = path.rsplit("/", 1)[-1]
            try:
                job = get_job_broker().get(job_id)
                self._sync_profile_from_firmware_job(job)
                self._json(200, job)
            except JobBrokerError as exc:
                self._json(exc.status if exc.status in {400, 404, 409} else 503,
                           {"error": str(exc), "code": exc.code or "job_status_unavailable", "recovery": "Restart Paper Agent services and check this job again."})
            return
        if path in ("/", "/index.html"):
            try:
                page = STATIC_HTML.read_text(encoding="utf-8")
                page = page.replace("__STUDIO_TOKEN__", self.server.studio_token)
                page = page.replace("__STUDIO_CSRF__", self.server.issue_page_csrf())
                self._send(200, page.encode("utf-8"), "text/html; charset=utf-8")
            except OSError as exc:
                self._json(500, {"error": f"Could not read the Studio page: {exc}"})
            return
        if path == "/api/studio/design":
            try:
                device_id = self._selected_device_id()
                document = read_design(device_id)
                _, preview = render_design(document)
                self._json(200, {"device_id": device_id, "design_exists": design_module.has_saved_design(device_id), "design": document, "preview_png": base64.b64encode(preview).decode("ascii")})
            except DesignError as exc:
                self._json(500, {"error": str(exc)})
            return
        if path == "/api/studio/revision":
            try:
                device_id = self._selected_device_id()
                self._json(200, {"device_id": device_id, "revision": read_design(device_id)["revision"]})
            except DesignError as exc:
                self._json(500, {"error": str(exc)})
            return
        if path == "/api/studio/icons":
            self._json(200, {"library": "Lucide", "icons": [{"name": name} for name in icon_names()]})
            return
        if path.startswith("/api/studio/icons/") and path.endswith(".png"):
            name = unquote(path.rsplit("/", 1)[-1][:-4])
            try:
                self._send(200, _png_bytes(_icon_image(name)), "image/png")
            except DesignError as exc:
                self._json(404, {"error": str(exc)})
            return
        if path == "/api/studio/preview.png":
            try:
                _, preview = render_design(read_design(self._selected_device_id()))
                self._send(200, preview, "image/png")
            except DesignError as exc:
                self._json(500, {"error": str(exc)})
            return
        if path == "/api/studio/frame.pbm":
            try:
                document = read_design(self._selected_device_id())
                frame, _ = render_design(document)
                header = f"P4\n{document['width']} {document['height']}\n".encode("ascii")
                self._send(200, header + frame, "image/x-portable-bitmap", {"Content-Disposition": 'attachment; filename="wireless-paper-frame.pbm"'})
            except DesignError as exc:
                self._json(500, {"error": str(exc)})
            return
        if path == "/api/studio/status":
            try:
                self._json(200, self._firmware_status_payload(self._selected_device_id()))
            except (DeviceError, RuntimeError) as exc:
                self._json(200, {"connected": False, "device_id": None, "host_firmware_revision": HOST_FIRMWARE_REVISION,
                                 "board_firmware_revision": None, "firmware_check": compare_firmware_versions(HOST_FIRMWARE_REVISION, None),
                                 "message": str(exc), "error": {"code": "not_configured", "message": str(exc)}})
            return
        if path == "/api/studio/board-image":
            try:
                device_id = self._selected_device_id()
                device = self._device(device_id)
                status = device.status()
                frame = device.load_frame()
                png = _png_bytes(_frame_image(frame, int(status["width"]), int(status["height"])))
                self._json(200, {"device_id": device_id, "width": int(status["width"]), "height": int(status["height"]), "png_base64": base64.b64encode(png).decode("ascii")})
            except (DeviceError, RuntimeError, KeyError, ValueError) as exc:
                self._json(503, {"error": str(exc), "code": getattr(exc, "code", "offline")})
            return
        self._json(404, {"error": "Not found"})

    def do_POST(self) -> None:
        if not self._validate_host():
            return
        request_path = urlsplit(self.path).path
        if request_path == "/__internal/shutdown":
            supplied = self.headers.get("X-Paper-Agent-Instance-Key", "")
            if not hmac.compare_digest(supplied, self.server.shutdown_key):
                self._json(403, {"error": "Invalid local instance capability."})
                return
            self._json(202, {"accepted": True})
            threading.Thread(target=self.server.shutdown, daemon=True).start()
            return
        if request_path.startswith("/api/studio/") and not self._validate_studio_request(csrf_required=True):
            return
        upload_target = None
        try:
            value = self._read_json()
            path = request_path
            if path == "/api/studio/firmware/profiles/register":
                profile_id = config.validate_profile_id(value.get("profile_id", ""))
                name = value.get("name", "")
                url = value.get("url", "")
                if any(profile["id"] == profile_id for profile in config.list_profiles()):
                    raise ValueError("That firmware setup ID is already a display profile. Select it from the display menu.")
                try:
                    api_token = get_vault().get_secret(profile_id, "api_token")
                except VaultError:
                    raise ValueError("The board has not completed USB enrollment yet. Complete the confirmed setup job, then add its network address.") from None
                profile = config.add_profile(name, url, api_token, device_id=profile_id)
                config.select_profile(profile_id)
                result = self._connect_profile(profile_id)
                self._json(201, {"profile": result["profile"], "connected": result["connected"], "error": result["error"]})
                return
            if path == "/api/studio/firmware/credentials":
                profile_id = config.validate_profile_id(value.get("profile_id", ""))
                ssid = value.get("wifi_ssid")
                wifi_password = value.get("wifi_password")
                mode = value.get("ota_mode")
                ota_password = value.get("ota_password", "")
                if not isinstance(ssid, str) or not 1 <= len(ssid) <= 32 or any(ord(char) < 32 for char in ssid):
                    raise ValueError("Wi-Fi network name must contain 1 to 32 printable characters.")
                if not isinstance(wifi_password, str) or len(wifi_password) > 63 or (wifi_password and len(wifi_password) < 8):
                    raise ValueError("Wi-Fi password must be empty for an open network or contain 8 to 63 characters.")
                if mode not in {"generated", "custom"}:
                    raise ValueError("Choose a generated OTA password or enter one yourself.")
                if mode == "custom" and (not isinstance(ota_password, str) or not 15 <= len(ota_password) <= 128):
                    raise ValueError("A chosen OTA password must contain 15 to 128 characters.")
                vault = get_vault()
                vault.put_secret(profile_id, "wifi_ssid", ssid)
                vault.put_secret(profile_id, "wifi_password", wifi_password)
                if mode == "generated":
                    vault.put_secret(profile_id, "ota_key", secrets.token_hex(32))
                    vault.put_secret(profile_id, "ota_password", "")
                    vault.put_secret(profile_id, "ota_salt", "")
                    vault.put_secret(profile_id, "ota_kdf_version", "random-256-v1")
                else:
                    vault.put_secret(profile_id, "ota_password", ota_password)
                    vault.put_secret(profile_id, "ota_key", "")
                    vault.put_secret(profile_id, "ota_salt", secrets.token_hex(16))
                    vault.put_secret(profile_id, "ota_kdf_version", "pbkdf2-sha256-600000-v1")
                self._json(200, {"stored": True, "profile_id": profile_id, "ota_mode": mode,
                                 "message": "Wi-Fi and OTA credentials are encrypted in the Windows Vault. They are never returned to the browser."})
                return
            if path == "/api/studio/firmware/jobs":
                result = self._firmware_job(value)
                self._json(202, sanitize_job_result(result))
                return
            if path == "/api/studio/firmware/jobs/cancel":
                job_id = value.get("job_id")
                self._json(200, get_job_broker().cancel(job_id))
                return
            if path == "/api/studio/devices":
                profile = config.add_profile(value.get("name", ""), value.get("url", ""), value.get("token", ""))
                result = self._connect_profile(profile["id"])
                self._json(201, result)
                return
            device_routes = path.strip("/").split("/")
            if len(device_routes) == 5 and device_routes[:3] == ["api", "studio", "devices"]:
                device_id, action = config.validate_profile_id(device_routes[3]), device_routes[4]
                if action == "test":
                    self._json(200, self._connect_profile(device_id))
                    return
                if action == "select":
                    profile = config.select_profile(device_id)
                    document = read_design(device_id)
                    _, preview = render_design(document)
                    self._json(200, {"profile": profile, "design_exists": design_module.has_saved_design(device_id), "design": document, "preview_png": base64.b64encode(preview).decode("ascii")})
                    return
                if action == "default":
                    self._json(200, {"profile": config.set_default_profile(device_id)})
                    return
                if action == "rename":
                    self._json(200, {"profile": config.rename_profile(device_id, value.get("name", ""))})
                    return
                if action == "remove":
                    self._json(200, {"profile": config.remove_profile(device_id)})
                    return
            if len(device_routes) == 6 and device_routes[:3] == ["api", "studio", "devices"] and device_routes[5] == "initialize":
                device_id = config.validate_profile_id(device_routes[3])
                if device_routes[4] != "design":
                    self._json(404, {"error": "Not found", "code": "not_found"})
                    return
                document = design_module.initialize_design(device_id, str(value.get("mode", "")), value.get("source_device_id"))
                _, preview = render_design(document)
                self._json(200, {"device_id": device_id, "design": document, "preview_png": base64.b64encode(preview).decode("ascii")})
                return
            if path == "/api/studio/design":
                design = value.get("design")
                if not isinstance(design, dict):
                    raise DesignError("Request needs a design object.")
                device_id = self._selected_device_id(value)
                expected = value.get("expected_revision")
                if expected is not None:
                    expected = int(expected)
                saved = save_design(design, expected_revision=expected, device_id=device_id)
                _, preview = render_design(saved)
                self._json(200, {"device_id": device_id, "design": saved, "preview_png": base64.b64encode(preview).decode("ascii")})
                return
            if path == "/api/studio/match-device-size":
                expected = value.get("expected_revision")
                device_id = self._selected_device_id(value)
                current = read_design(device_id)
                if expected is None or int(expected) != current["revision"]:
                    raise RevisionConflict(current)
                status = self._device(device_id).status()
                resized = resize_design(current, int(status["width"]), int(status["height"]))
                saved = save_design(resized, expected_revision=current["revision"], device_id=device_id)
                _, preview = render_design(saved)
                self._json(200, {"device_id": device_id, "design": saved, "board_model": status.get("board_model"), "preview_png": base64.b64encode(preview).decode("ascii")})
                return
            if path == "/api/studio/upload":
                device_id = self._selected_device_id(value)
                try:
                    profile = config.get_profile(device_id)
                except RuntimeError:
                    profile = {"id": device_id, "name": "Active display"}
                upload_target = _profile_target(profile)
                design = validate_design(value.get("design"))
                current = read_design(device_id)
                if int(value.get("revision", -1)) != current["revision"] or design["revision"] != current["revision"]:
                    raise RevisionConflict(current)
                frame, preview = render_design(design)
                with display_lock(device_id):
                    device = self._device(device_id)
                    status = device.status()
                    upload_target = _profile_target(profile, status)
                    if (design["width"], design["height"]) != (int(status["width"]), int(status["height"])):
                        raise DesignError(f"Design is {design['width']}×{design['height']}; display is {status['width']}×{status['height']}. Resize the design before uploading. Match the display size and review the preview before uploading.")
                    result = device.show(frame)
                result.update(device_id=device_id, device_name=profile["name"], width=status["width"], height=status["height"])
                self._json(200, {"target": upload_target, "display": result, "revision": design["revision"], "preview_png": base64.b64encode(preview).decode("ascii")})
                return
            self._json(404, {"error": "Not found"})
        except RevisionConflict as exc:
            payload = {"error": str(exc), "code": "revision_conflict", "design": exc.current}
            if request_path == "/api/studio/upload" and upload_target is not None:
                payload["target"] = upload_target
            self._json(409, payload)
        except PermissionError as exc:
            self._json(409, {"error": str(exc), "code": "firmware_update_policy", "recovery": "Check the board and host firmware versions. A newer board must be left unchanged while the host is updated."})
        except JobBrokerError as exc:
            self._json(exc.status if exc.status in {400, 403, 404, 409, 413} else 503,
                       {"error": str(exc), "code": exc.code or "firmware_broker_unavailable", "recovery": "Restart Paper Agent services, then retry the firmware job."})
        except VaultError as exc:
            self._json(503, {"error": str(exc), "code": "credential_vault_unavailable", "recovery": "Restart Paper Agent services before saving board credentials."})
        except (DesignError, ValueError, TypeError) as exc:
            code = "dimension_mismatch" if "display is" in str(exc) else "invalid_request"
            payload = {"error": str(exc), "code": code}
            if request_path == "/api/studio/upload" and upload_target is not None:
                payload["target"] = upload_target
            self._json(400, payload)
        except DeviceError as exc:
            payload = {"error": str(exc), "code": exc.code}
            if request_path == "/api/studio/upload" and upload_target is not None:
                payload["target"] = upload_target
            self._json(503, payload)
        except RuntimeError as exc:
            payload = {"error": str(exc), "code": "invalid_profile"}
            if request_path == "/api/studio/upload" and upload_target is not None:
                payload["target"] = upload_target
            self._json(404, payload)


def _show_instance_notice(title: str, message: str, *, error: bool = False) -> None:
    """Show a small Windows notice with a single Close button."""
    if os.name == "nt":
        try:
            import tkinter as tk
            from tkinter import ttk

            root = tk.Tk()
            root.title(title)
            root.resizable(False, False)
            root.attributes("-topmost", True)
            frame = ttk.Frame(root, padding=18)
            frame.pack(fill="both", expand=True)
            ttk.Label(frame, text=message, justify="left", wraplength=460).pack(fill="x")
            button = ttk.Button(frame, text="Close", command=root.destroy)
            button.pack(anchor="e", pady=(16, 0))
            root.bind("<Return>", lambda _event: root.destroy())
            root.protocol("WM_DELETE_WINDOW", root.destroy)
            root.update_idletasks()
            width, height = root.winfo_width(), root.winfo_height()
            x = max(0, (root.winfo_screenwidth() - width) // 2)
            y = max(0, (root.winfo_screenheight() - height) // 2)
            root.geometry(f"{width}x{height}+{x}+{y}")
            button.focus_set()
            root.mainloop()
            return
        except Exception:
            pass
    prefix = "Paper Studio error" if error else "Paper Studio"
    print(f"{prefix}: {message}", file=sys.stderr)


def _registered_running_instances(directory: Path, requested_port: int) -> list[dict]:
    by_port: dict[int, dict] = {}
    for record in read_instance_records(directory):
        port = int(record["port"])
        health = health_for_port(port)
        if not health or health.get("instance_id") != record.get("instance_id"):
            remove_instance_record(record.get("_path"))
            continue
        by_port[port] = {**record, **health, "shutdown_key": record["shutdown_key"], "_path": record.get("_path")}
    if requested_port not in by_port:
        health = health_for_port(requested_port)
        if health:
            by_port[requested_port] = {**health, "port": requested_port}
    return list(by_port.values())


def _preflight_instance_start(candidate: dict, requested_port: int, directory: Path) -> int | None:
    """Resolve existing local Studios before binding a new server socket.

    Returns ``None`` to continue, ``0`` after a duplicate notice, or ``1``
    when an older/unverifiable launch must stop behind a newer instance.
    """
    existing = _registered_running_instances(directory, requested_port)
    if not existing:
        return None
    decisions = [(item, decide_instance(candidate, item)) for item in existing]
    blocked = [(item, action) for item, action in decisions if action == "blocked"]
    if blocked:
        item, _ = blocked[0]
        version = str(item.get("app_version") or "unknown")
        port = int(item.get("port", requested_port))
        try:
            older = compare_versions(candidate.get("app_version"), item.get("app_version")) < 0
        except (TypeError, ValueError):
            older = False
        if older:
            message = (
                f"Paper Studio {candidate.get('app_version', 'unknown')} is older than the code already running "
                f"(version {version}) on port {port}. Close this message and use the newer Paper Studio window."
            )
        else:
            message = (
                f"Paper Studio could not verify that this code is newer than the instance already running "
                f"(version {version}) on port {port}. Close this message and use that window or update it first."
            )
        _show_instance_notice("Newer Paper Studio is already running", message, error=True)
        return 1

    for item, action in decisions:
        if action != "replace":
            continue
        port = int(item["port"])
        if not item.get("shutdown_key") or not request_shutdown(item):
            message = (
                f"The older Paper Studio instance on port {port} could not be closed safely. "
                "Close that instance and try again."
            )
            _show_instance_notice("Paper Studio update could not start", message, error=True)
            return 1
        if not wait_for_port_release(port):
            message = f"The older Paper Studio instance on port {port} did not close in time."
            _show_instance_notice("Paper Studio update could not start", message, error=True)
            return 1
        remove_instance_record(item.get("_path"))

    duplicates = [item for item, action in decisions if action == "duplicate"]
    if duplicates:
        item = duplicates[0]
        port = int(item.get("port", requested_port))
        version = str(item.get("app_version") or candidate.get("app_version", "unknown"))
        _show_instance_notice(
            "Paper Studio is already open",
            f"Another Paper Studio window is already running the latest code (version {version}) on port {port}. "
            "Close this message and switch to the existing Paper Studio window.",
        )
        return 0
    return None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="paperstudio", description="Open a local visual editor for the Wireless Paper display.")
    parser.add_argument("--host", default="127.0.0.1", help="Use loopback; Docker may bind 0.0.0.0 behind a localhost-only port mapping")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--no-browser", action="store_true", help="Do not open a browser window")
    args = parser.parse_args(argv)
    loopback_hosts = {"127.0.0.1", "localhost", "::1"}
    docker_bind = args.host == "0.0.0.0" and os.environ.get("PAPER_AGENT_DOCKER") == "1"
    if args.host not in loopback_hosts and not docker_bind:
        parser.error("Paper Studio binds to loopback by default. 0.0.0.0 is allowed only for the Docker Compose service.")
    info = build_info()
    registry = instance_directory()
    preflight = _preflight_instance_start(info, args.port, registry)
    if preflight is not None:
        return preflight
    token = secrets.token_urlsafe(24)
    try:
        server = StudioServer((args.host, args.port), token, instance_info=info)
    except OSError as exc:
        parser.error(f"Could not start the local Studio server: {exc}")
    host, port = server.server_address[:2]
    registration = None
    register_instance = not docker_bind or os.environ.get("PAPER_AGENT_STUDIO_REGISTER") == "1"
    if register_instance:
        try:
            registration = write_instance_record(
                info,
                port=port,
                pid=os.getpid(),
                instance_id=server.instance_id,
                shutdown_key=server.shutdown_key,
                directory=registry,
            )
        except OSError as exc:
            print(f"Warning: Paper Studio instance discovery is unavailable: {exc}", file=sys.stderr)
    url_host = "[::1]" if host == "::1" else "127.0.0.1"
    url = f"http://{url_host}:{port}/"
    print(f"Wireless Paper Studio is available at {url}")
    if docker_bind:
        print("The Docker Compose port mapping must remain bound to 127.0.0.1. Press Ctrl+C to stop.")
    else:
        print("This server accepts connections from this computer only. Press Ctrl+C to stop.")
    if not args.no_browser:
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopping Wireless Paper Studio.")
    finally:
        server.server_close()
        remove_instance_record(registration)
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
