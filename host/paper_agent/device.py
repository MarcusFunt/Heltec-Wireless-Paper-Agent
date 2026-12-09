"""Authenticated HTTP client for the selected e-paper display profile."""

from __future__ import annotations

import json
import os
import threading
import time
from urllib.error import HTTPError, URLError
from urllib.request import ProxyHandler, Request, build_opener

from . import config


class DeviceError(RuntimeError):
    code = "device_error"


class DeviceOfflineError(DeviceError):
    code = "offline"


class InvalidCredentialsError(DeviceError):
    code = "invalid_credentials"


class DimensionMismatchError(DeviceError):
    code = "dimension_mismatch"


class RelayFailureError(DeviceError):
    code = "relay_failure"


class RefreshFailureError(DeviceError):
    code = "refresh_failure"


_registered_routes: set[tuple[str, str, str]] = set()
_registration_lock = threading.Lock()


class Device:
    def __init__(self, base_url: str, token: str, profile_id: str | None = None):
        self.base_url = base_url.rstrip("/")
        try:
            self.profile_id = config.validate_profile_id(profile_id or config.current_profile_id() or "default")
        except ValueError as exc:
            raise DeviceError(str(exc)) from exc
        # Docker Desktop reaches this loopback-only Windows relay. Native installs
        # leave it unset and talk directly to the board.
        self.proxy_url = os.environ.get("PAPER_AGENT_DEVICE_PROXY", "").rstrip("/")
        self.request_base_url = self.proxy_url or self.base_url
        self.token = token
        self.opener = build_opener(ProxyHandler({}))

    def _raw_request(
        self,
        url: str,
        method: str = "GET",
        body: bytes | None = None,
        content_type: str = "application/json",
        extra_headers: dict[str, str] | None = None,
        include_authorization: bool = True,
    ):
        headers = {"Accept": "application/json"}
        if include_authorization:
            headers["Authorization"] = f"Bearer {self.token}"
        if body is not None:
            headers["Content-Type"] = content_type
        if extra_headers:
            headers.update(extra_headers)
        request = Request(url, data=body, headers=headers, method=method)
        try:
            with self.opener.open(request, timeout=15) as response:
                return response.status, response.read()
        except HTTPError as exc:
            try:
                return exc.code, exc.read()
            finally:
                exc.close()
        except (URLError, TimeoutError, OSError) as exc:
            if self.proxy_url:
                raise RelayFailureError(f"Could not reach the local board relay: {exc}") from exc
            raise DeviceOfflineError(f"Could not reach {self.base_url}: {exc}") from exc

    def _register_profile(self, *, force: bool = False) -> None:
        if not self.proxy_url:
            return
        key = (self.proxy_url, self.profile_id, self.base_url)
        with _registration_lock:
            if key in _registered_routes and not force:
                return
            body = json.dumps({"id": self.profile_id, "url": self.base_url}).encode("utf-8")
            code, raw = self._raw_request(
                self.proxy_url + "/__profiles/register",
                "POST",
                body,
                extra_headers={"X-Paper-Device-ID": self.profile_id},
                include_authorization=False,
            )
            if code != 200:
                detail = raw[:300].decode(errors="replace")
                raise RelayFailureError(f"Could not register display {self.profile_id!r} with the loopback relay (HTTP {code}): {detail}")
            try:
                result = json.loads(raw)
                if not result.get("registered"):
                    raise ValueError("registration was not confirmed")
            except (ValueError, TypeError, json.JSONDecodeError) as exc:
                raise RelayFailureError("The loopback relay returned an invalid profile registration response") from exc
            _registered_routes.add(key)

    def _request(self, path: str, method: str = "GET", body: bytes | None = None, content_type: str = "application/json"):
        route_header = {"X-Paper-Device-ID": self.profile_id}
        if self.proxy_url:
            self._register_profile()
        code, raw = self._raw_request(
            self.request_base_url + path,
            method,
            body,
            content_type,
            route_header,
        )
        if self.proxy_url and code == 404 and b"profile is not registered" in raw.lower():
            self._register_profile(force=True)
            code, raw = self._raw_request(self.request_base_url + path, method, body, content_type, route_header)
        return code, raw

    def _raise_status_error(self, operation: str, code: int, raw: bytes) -> None:
        detail = raw[:300].decode(errors="replace")
        if code in (401, 403):
            raise InvalidCredentialsError(f"Board credentials were rejected during {operation} (HTTP {code}). Check the token for this display.")
        if self.proxy_url and code in (502, 503):
            raise RelayFailureError(f"The loopback relay could not reach the selected display during {operation} (HTTP {code}): {detail}")
        raise DeviceError(f"Board {operation} request returned HTTP {code}: {detail}")

    def status(self) -> dict:
        code, raw = self._request("/api/status")
        if code != 200:
            self._raise_status_error("status", code, raw)
        try:
            data = json.loads(raw)
            width, height, frame_bytes = int(data["width"]), int(data["height"]), int(data["frame_bytes"])
        except (ValueError, KeyError, TypeError, json.JSONDecodeError) as exc:
            raise DeviceError("Board returned an invalid status response") from exc
        if width < 1 or width > 800 or height < 1 or height > 480 or frame_bytes != ((width + 7) // 8) * height or frame_bytes > 65536:
            raise DeviceError("Board reported unsupported display dimensions or frame size")
        return data

    def load_frame(self) -> bytes:
        """Return the board's last completed full-frame bitmap."""
        code, raw = self._request("/api/frame")
        if code != 200:
            if code in (401, 403):
                self._raise_status_error("frame download", code, raw)
            if self.proxy_url and code in (502, 503):
                self._raise_status_error("frame download", code, raw)
            detail = raw[:300].decode(errors="replace")
            raise DeviceError(f"Frame download returned HTTP {code}: {detail}")
        status = self.status()
        expected = int(status["frame_bytes"])
        if len(raw) != expected:
            raise DeviceError(f"Board returned {len(raw)} frame bytes; expected {expected}")
        return raw

    def show(self, frame: bytes, timeout: int = 75) -> dict:
        status = self.status()
        expected = int(status["frame_bytes"])
        if len(frame) != expected:
            raise DimensionMismatchError(f"Frame has {len(frame)} bytes; board requires {expected} for {status['width']}×{status['height']}")
        deadline = time.monotonic() + timeout
        while True:
            code, raw = self._request("/api/frame", "POST", frame, "application/octet-stream")
            if code == 202:
                break
            if code in (401, 403):
                self._raise_status_error("frame upload", code, raw)
            if self.proxy_url and code in (502, 503):
                self._raise_status_error("frame upload", code, raw)
            if code == 409 and time.monotonic() < deadline:
                time.sleep(1)
                continue
            detail = raw[:300].decode(errors="replace")
            raise DeviceError(f"Frame upload returned HTTP {code}: {detail}")
        try:
            job = int(json.loads(raw)["job"])
        except (ValueError, KeyError, TypeError, json.JSONDecodeError) as exc:
            raise DeviceError("Board accepted the frame but did not return a job number") from exc
        while time.monotonic() < deadline:
            state = self.status()
            if int(state.get("completed_job", -1)) == job and not state.get("busy", False):
                if int(state.get("failed_job", -1)) == job or state.get("display_error"):
                    raise RefreshFailureError("Board reported a panel refresh error")
                return {"job": job, "completed": True, "device_id": self.profile_id, "board": state.get("device"), "ip": state.get("ip")}
            if int(state.get("failed_job", -1)) == job:
                raise RefreshFailureError("Board reported a panel refresh error")
            time.sleep(1)
        raise RefreshFailureError(f"Timed out waiting for display job {job}; run paperctl device status {self.profile_id} or paperctl sync")
