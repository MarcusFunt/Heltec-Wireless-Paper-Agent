"""Authenticated loopback client for the Windows DPAPI credential Vault."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
from pathlib import Path
import time
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import ProxyHandler, Request, build_opener


class VaultError(RuntimeError):
    """The Windows credential Vault is unavailable or rejected an operation."""


class VaultSecretNotFound(VaultError):
    """The Vault has no value for the requested profile and secret kind."""


def rpc_signature(key: bytes, method: str, path: str, timestamp: str, nonce: str, body: bytes) -> str:
    body_digest = hashlib.sha256(body).hexdigest()
    canonical = "\n".join((method.upper(), path, timestamp, nonce, body_digest)).encode("utf-8")
    return hmac.new(key, canonical, hashlib.sha256).hexdigest()


class VaultClient:
    def __init__(self, base_url: str | None = None, capability_file: str | os.PathLike[str] | None = None, timeout: float = 4.0):
        self.base_url = (base_url or os.environ.get("PAPER_AGENT_VAULT_URL", "http://127.0.0.1:19002")).rstrip("/")
        parsed = urlsplit(self.base_url)
        try:
            parsed_port = parsed.port
        except ValueError:
            raise ValueError("Vault URL contains an invalid port.") from None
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
            raise ValueError("Vault URL must be a local HTTP address with an explicit port.")
        configured_capability = capability_file or os.environ.get("PAPER_AGENT_VAULT_CAPABILITY_FILE")
        if configured_capability is None:
            appdata = os.environ.get("APPDATA")
            if appdata:
                configured_capability = Path(appdata) / "Heltec Paper Agent" / "vault.capability"
            else:
                configured_capability = Path.home() / ".config" / "Heltec Paper Agent" / "vault.capability"
        self.capability_file = Path(configured_capability)
        self.timeout = float(timeout)
        self._opener = build_opener(ProxyHandler({}))

    def _key(self) -> bytes:
        try:
            encoded = self.capability_file.read_text(encoding="ascii").strip()
            key = base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4))
        except (OSError, UnicodeError, ValueError) as exc:
            raise VaultError("The local credential Vault capability is unavailable.") from exc
        if len(key) < 32:
            raise VaultError("The local credential Vault capability is invalid.")
        return key

    def _request(self, method: str, path: str, value: dict[str, Any] | None = None) -> dict[str, Any]:
        body = b"" if value is None else json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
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
                error_payload = json.loads(exc.read(2048).decode("utf-8"))
                reason = error_payload.get("reason") if isinstance(error_payload, dict) else None
            except (UnicodeDecodeError, json.JSONDecodeError):
                reason = None
            exc.close()
            if code == 404:
                raise VaultSecretNotFound("The requested credential is not stored in the local Vault.") from None
            suffix = f", {reason}" if isinstance(reason, str) else ""
            raise VaultError(f"Credential Vault rejected the request (HTTP {code}{suffix}).") from None
        except (URLError, TimeoutError, OSError) as exc:
            raise VaultError("Could not reach the local Windows credential Vault.") from exc
        try:
            result = json.loads(payload.decode("utf-8")) if payload else {}
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise VaultError("The local credential Vault returned an invalid response.") from None
        if not isinstance(result, dict):
            raise VaultError("The local credential Vault returned an invalid response.")
        return result

    def health(self) -> dict[str, Any]:
        return self._request("GET", "/v1/health")

    def get_secret(self, profile_id: str, kind: str) -> str:
        result = self._request("POST", "/v1/secret/get", {"profile_id": profile_id, "kind": kind})
        value = result.get("value")
        if not isinstance(value, str):
            raise VaultSecretNotFound("The requested credential is not stored in the local Vault.")
        return value

    def put_secret(self, profile_id: str, kind: str, value: str) -> None:
        if not isinstance(value, str):
            raise ValueError("Vault secret values must be strings.")
        result = self._request("POST", "/v1/secret/put", {"profile_id": profile_id, "kind": kind, "value": value})
        if result.get("stored") is not True:
            raise VaultError("The local credential Vault did not confirm storage.")

    def delete_secret(self, profile_id: str, kind: str) -> None:
        result = self._request("POST", "/v1/secret/delete", {"profile_id": profile_id, "kind": kind})
        if result.get("deleted") is not True:
            raise VaultError("The local credential Vault did not confirm secret removal.")

    def delete_profile(self, profile_id: str) -> None:
        result = self._request("POST", "/v1/profile/delete", {"profile_id": profile_id})
        if result.get("deleted") is not True:
            raise VaultError("The local credential Vault did not confirm profile removal.")

    def rekey_profile(self, old_profile_id: str, new_profile_id: str) -> None:
        """Move a profile's encrypted secrets to its verified physical identity."""
        result = self._request(
            "POST",
            "/v1/profile/rekey",
            {"old_profile_id": old_profile_id, "new_profile_id": new_profile_id},
        )
        if result.get("rekeyed") is not True:
            raise VaultError("The local credential Vault did not confirm identity binding.")


_test_client: Any | None = None


def get_client() -> VaultClient:
    if _test_client is not None:
        return _test_client
    return VaultClient()


def set_client_for_testing(client: Any | None) -> Any | None:
    """Inject an in-memory provider in host tests; production uses DPAPI RPC."""
    global _test_client
    previous, _test_client = _test_client, client
    return previous
