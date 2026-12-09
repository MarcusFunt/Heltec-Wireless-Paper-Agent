"""Authenticated loopback client for the Windows firmware job Broker."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import ProxyHandler, Request, build_opener
import uuid
from typing import Any

from .firmware_contracts import validate_job_envelope
from .firmware_jobs import sanitize_job_result


class JobBrokerError(RuntimeError):
    """The Windows firmware Broker is unavailable or rejected a job."""

    def __init__(self, message: str, *, status: int | None = None, code: str | None = None):
        super().__init__(message)
        self.status = status
        self.code = code


_JOB_ID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[1-8][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$")


def rpc_signature(key: bytes, method: str, path: str, timestamp: str, nonce: str, body: bytes) -> str:
    digest = hashlib.sha256(body).hexdigest()
    canonical = "\n".join((method.upper(), path, timestamp, nonce, digest)).encode("utf-8")
    return hmac.new(key, canonical, hashlib.sha256).hexdigest()


class JobBrokerClient:
    def __init__(
        self,
        base_url: str | None = None,
        capability_file: str | os.PathLike[str] | None = None,
        timeout: float = 6.0,
    ):
        self.base_url = (base_url or os.environ.get("PAPER_AGENT_JOB_BROKER_URL", "http://127.0.0.1:19003")).rstrip("/")
        parsed = urlsplit(self.base_url)
        try:
            parsed_port = parsed.port
        except ValueError:
            raise ValueError("Firmware Broker URL contains an invalid port.") from None
        allowed_hosts = {"127.0.0.1", "localhost"}
        if os.environ.get("PAPER_AGENT_DOCKER") == "1":
            allowed_hosts.add("host.docker.internal")
        if (
            parsed.scheme != "http"
            or parsed.hostname not in allowed_hosts
            or parsed.username is not None
            or parsed.password is not None
            or parsed.path
            or parsed.query
            or parsed.fragment
            or parsed_port is None
        ):
            raise ValueError("Firmware Broker URL must be a local HTTP address with an explicit port.")
        configured_capability = capability_file or os.environ.get("PAPER_AGENT_JOB_BROKER_CAPABILITY_FILE")
        if configured_capability is None:
            appdata = os.environ.get("APPDATA")
            if appdata:
                configured_capability = Path(appdata) / "Heltec Paper Agent" / "job-broker.capability"
            else:
                configured_capability = Path.home() / ".config" / "Heltec Paper Agent" / "job-broker.capability"
        self.capability_file = Path(configured_capability)
        self.timeout = float(timeout)
        self._opener = build_opener(ProxyHandler({}))

    def _key(self) -> bytes:
        try:
            encoded = self.capability_file.read_text(encoding="ascii").strip()
            key = base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4))
        except (OSError, UnicodeError, ValueError):
            raise JobBrokerError("The local firmware Broker capability is unavailable.") from None
        if len(key) < 32:
            raise JobBrokerError("The local firmware Broker capability is invalid.")
        return key

    def _request(self, method: str, path: str, value: dict[str, Any] | None = None, *, redact: bool = True) -> dict[str, Any]:
        if not path.startswith("/v1/") or "?" in path or "#" in path:
            raise ValueError("Firmware Broker RPC path is invalid.")
        body = b"" if value is None else json.dumps(value, ensure_ascii=True, separators=(",", ":")).encode("ascii")
        timestamp = str(int(time.time()))
        nonce = base64.urlsafe_b64encode(os.urandom(18)).decode("ascii").rstrip("=")
        key = self._key()
        headers = {
            "Accept": "application/json",
            "X-Paper-Timestamp": timestamp,
            "X-Paper-Nonce": nonce,
            "X-Paper-Signature": rpc_signature(key, method, path, timestamp, nonce, body),
        }
        if body:
            headers["Content-Type"] = "application/json"
        request = Request(self.base_url + path, data=body if method.upper() != "GET" else None, headers=headers, method=method.upper())
        try:
            with self._opener.open(request, timeout=self.timeout) as response:
                payload = response.read(1024 * 1024)
        except HTTPError as exc:
            code = exc.code
            try:
                error = json.loads(exc.read(2048).decode("utf-8"))
                message = error.get("error") if isinstance(error, dict) else None
                error_code = error.get("code") if isinstance(error, dict) else None
            except (UnicodeDecodeError, json.JSONDecodeError):
                message, error_code = None, None
            exc.close()
            safe_message = message if isinstance(message, str) else f"Firmware Broker rejected the request (HTTP {code})."
            safe_code = error_code if isinstance(error_code, str) else None
            raise JobBrokerError(safe_message, status=code, code=safe_code) from None
        except (URLError, TimeoutError, OSError):
            raise JobBrokerError("Could not reach the local Windows firmware Broker.") from None
        try:
            result = json.loads(payload.decode("utf-8")) if payload else {}
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise JobBrokerError("The local firmware Broker returned an invalid response.") from None
        if not isinstance(result, dict):
            raise JobBrokerError("The local firmware Broker returned an invalid response.")
        return sanitize_job_result(result) if redact else result

    def issue_write_grant(self, claims: dict[str, Any], *, confirmed: bool) -> str:
        """Obtain a write grant for Studio's internal use; never return it to a browser."""
        result = self._request("POST", "/v1/grants", {"confirmed": confirmed, "claims": claims}, redact=False)
        grant = result.get("write_grant")
        if not isinstance(grant, str) or len(grant) > 16384:
            raise JobBrokerError("The local firmware Broker returned an invalid write grant.")
        return grant

    def submit(self, envelope: dict[str, Any]) -> dict[str, Any]:
        clean = validate_job_envelope(envelope)
        return self._request("POST", "/v1/jobs", clean)

    def get(self, job_id: str) -> dict[str, Any]:
        if not isinstance(job_id, str) or not _JOB_ID.fullmatch(job_id):
            raise ValueError("Firmware job ID is invalid.")
        return self._request("GET", f"/v1/jobs/{job_id}")

    def cancel(self, job_id: str) -> dict[str, Any]:
        if not isinstance(job_id, str) or not _JOB_ID.fullmatch(job_id):
            raise ValueError("Firmware job ID is invalid.")
        return self._request("POST", f"/v1/jobs/{job_id}/cancel", {})


_test_client: Any | None = None


def get_client() -> JobBrokerClient:
    return _test_client if _test_client is not None else JobBrokerClient()


def set_client_for_testing(client: Any | None) -> Any | None:
    global _test_client
    previous, _test_client = _test_client, client
    return previous
