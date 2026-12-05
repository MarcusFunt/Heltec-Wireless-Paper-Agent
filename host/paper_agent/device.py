"""Minimal HTTP client for the agent's monochrome e-paper full-frame API."""

import json
import os
import time
from urllib.error import HTTPError, URLError
from urllib.request import ProxyHandler, Request, build_opener


class DeviceError(RuntimeError):
    pass


class Device:
    def __init__(self, base_url: str, token: str):
        self.base_url = base_url.rstrip("/")
        # Docker Desktop host networking can reach a loopback-only Windows
        # relay; the relay forwards only the board's status/frame API. Native
        # installs leave this unset and talk directly to the board.
        self.request_base_url = os.environ.get("PAPER_AGENT_DEVICE_PROXY", "").rstrip("/") or self.base_url
        self.token = token
        # These requests target a device on the local link. Do not send them
        # through a workstation's configured HTTP proxy.
        self.opener = build_opener(ProxyHandler({}))

    def _request(self, path: str, method: str = "GET", body: bytes | None = None, content_type: str = "application/json"):
        headers = {"Accept": "application/json", "Authorization": f"Bearer {self.token}"}
        if body is not None:
            headers["Content-Type"] = content_type
        request = Request(self.request_base_url + path, data=body, headers=headers, method=method)
        try:
            with self.opener.open(request, timeout=15) as response:
                payload = response.read()
                return response.status, payload
        except HTTPError as exc:
            return exc.code, exc.read()
        except (URLError, TimeoutError, OSError) as exc:
            raise DeviceError(f"Could not reach {self.base_url}: {exc}") from exc

    def status(self) -> dict:
        code, raw = self._request("/api/status")
        if code != 200:
            raise DeviceError(f"Board status request returned HTTP {code}: {raw[:300].decode(errors='replace')}")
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
            raise DeviceError(f"Frame has {len(frame)} bytes; board requires {expected} for {status['width']}×{status['height']}")
        # A previous refresh can still be active. Wait for the board's 409 gate.
        deadline = time.monotonic() + timeout
        while True:
            code, raw = self._request("/api/frame", "POST", frame, "application/octet-stream")
            if code == 202:
                break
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
                    raise DeviceError("Board reported a panel refresh error")
                return {"job": job, "completed": True, "board": state.get("device"), "ip": state.get("ip")}
            if int(state.get("failed_job", -1)) == job:
                raise DeviceError("Board reported a panel refresh error")
            time.sleep(1)
        raise DeviceError(f"Timed out waiting for display job {job}; run paperctl status or paperctl sync")
