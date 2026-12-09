"""Loopback-only authenticated job broker for the named Windows workers."""

from __future__ import annotations

import argparse
import base64
import hashlib
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import secrets
import subprocess
import sys
import threading
import time
from typing import Any, Callable, Mapping
import uuid

from .firmware_contracts import validate_job_envelope
from .firmware_jobs import GrantAuthority, sanitize_job_result
from .job_broker_client import rpc_signature


_WORKERS = {
    "build": "FirmwareBuilder",
    "enumerate_usb": "UsbEnumerator",
    "provision_usb": "UsbProvisioner",
    "ota_update": "OtaUpdater",
}
_UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[1-8][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$")
_MAX_REQUEST = 1024 * 1024
_MAX_EVENTS = 64


class BrokerError(RuntimeError):
    def __init__(self, code: str, message: str, status: int = 400):
        super().__init__(message)
        self.code = code
        self.status = status


def _contains_secrets(value: Any) -> bool:
    if isinstance(value, Mapping):
        for key, child in value.items():
            name = str(key).lower().replace("-", "_")
            if name == "write_grant":
                continue
            if any(part in name for part in ("token", "password", "credential", "secret", "capability", "authorization")):
                return True
            if _contains_secrets(child):
                return True
    elif isinstance(value, (list, tuple)):
        return any(_contains_secrets(child) for child in value)
    return False


class FirmwareJobManager:
    """Runs only fixed worker names and stores bounded, redacted job state."""

    def __init__(
        self,
        grant_authority: GrantAuthority,
        state_directory: str | os.PathLike[str],
        *,
        worker_launcher: Callable[[str, dict[str, Any], Callable[[dict[str, Any]], None], threading.Event], dict[str, Any]] | None = None,
    ):
        self.grants = grant_authority
        self.state_directory = Path(state_directory)
        self.state_directory.mkdir(parents=True, exist_ok=True)
        self.worker_launcher = worker_launcher or self._launch_worker
        self._lock = threading.RLock()
        self._jobs: dict[str, dict[str, Any]] = {}
        self._cancel: dict[str, threading.Event] = {}
        self._processes: dict[str, subprocess.Popen[str]] = {}
        self._recover_job_records()

    def _recover_job_records(self) -> None:
        for path in self.state_directory.glob("????????-????-????-????-????????????.json"):
            try:
                record = json.loads(path.read_text(encoding="utf-8"))
                if not isinstance(record, dict) or not _UUID.fullmatch(str(record.get("job_id", ""))):
                    continue
                if record.get("status") in {"queued", "running"}:
                    record["status"] = "failed"
                    record["events"] = (record.get("events") if isinstance(record.get("events"), list) else [])[-_MAX_EVENTS:]
                    record["result"] = {
                        "status": "failed",
                        "code": "broker_restarted",
                        "message": "The firmware Broker restarted before this job completed. Check the board state, then run a fresh identity probe before retrying.",
                        "recovery": "A consumed write confirmation cannot be reused; request a new confirmation after verifying the board.",
                    }
                    self._write_record(record["job_id"], record)
                self._jobs[record["job_id"]] = sanitize_job_result(record)
            except (OSError, UnicodeError, json.JSONDecodeError, TypeError, ValueError):
                continue

    def issue_grant(self, payload: Any) -> str:
        if not isinstance(payload, dict) or payload.get("confirmed") is not True:
            raise BrokerError("confirmation_required", "Confirm the exact board and firmware before granting a write.", 403)
        claims = payload.get("claims")
        if not isinstance(claims, dict):
            raise BrokerError("grant_binding_invalid", "Write-grant binding is invalid.")
        try:
            return self.grants.issue(claims)
        except ValueError as exc:
            raise BrokerError("grant_binding_invalid", str(exc)) from None

    def submit(self, envelope_value: Any) -> dict[str, Any]:
        if _contains_secrets(envelope_value):
            raise BrokerError("secret_in_job", "Firmware jobs cannot contain credentials or capabilities.")
        try:
            envelope = validate_job_envelope(envelope_value)
        except (ValueError, TypeError) as exc:
            raise BrokerError("job_invalid", str(exc)) from None
        job_id = envelope["job_id"]
        if job_id in self._jobs:
            raise BrokerError("job_replay", "This firmware job ID was already submitted.", 409)
        operation = envelope["operation"]
        if operation in {"provision_usb", "ota_update"}:
            params = envelope.get("parameters", {})
            fields = ("artifact_id", "target_revision", "source_firmware_revision", "board_identity", "model_slug", "hardware_revision", "layout_id", "ota_protocol", "app_capacity")
            expected = {"operation": operation, "profile_id": envelope.get("profile_id"), "target": envelope.get("target")}
            expected.update({key: params[key] for key in fields if key in params})
            if operation == "provision_usb":
                expected.update({key: params[key] for key in ("port", "device_instance_id", "bootstrap", "manual_model_confirmation") if key in params})
            try:
                claims = self.grants.verify_and_consume(envelope["write_grant"], expected=expected)
            except ValueError as exc:
                code = "write_grant_rejected"
                if "already used" in str(exc):
                    code = "write_grant_replayed"
                elif "expired" in str(exc):
                    code = "write_grant_expired"
                elif "binding" in str(exc):
                    code = "write_grant_target_mismatch"
                raise BrokerError(code, str(exc), 403) from None
            envelope = {key: value for key, value in envelope.items() if key != "write_grant"}
            envelope["authorized_claims"] = claims
        safe_envelope = dict(envelope)
        safe_envelope.pop("authorized_claims", None)
        record = {
            "schema_version": 1,
            "job_id": job_id,
            "operation": operation,
            "target": envelope.get("target"),
            "profile_id": envelope.get("profile_id"),
            "status": "queued",
            "created_at": int(time.time()),
            "events": [],
            "result": None,
        }
        self._write_record(job_id, record)
        with self._lock:
            self._jobs[job_id] = record
            cancel_event = threading.Event()
            self._cancel[job_id] = cancel_event
        thread = threading.Thread(target=self._run, args=(job_id, envelope, cancel_event), daemon=True)
        thread.start()
        return self.get(job_id)

    def _write_record(self, job_id: str, record: Mapping[str, Any]) -> None:
        path = self.state_directory / f"{job_id}.json"
        temporary = path.with_suffix(".json.tmp")
        temporary.write_text(json.dumps(sanitize_job_result(dict(record)), ensure_ascii=True, separators=(",", ":")), encoding="utf-8")
        os.replace(temporary, path)

    def _run(self, job_id: str, envelope: dict[str, Any], cancel_event: threading.Event) -> None:
        with self._lock:
            record = self._jobs[job_id]
            record["status"] = "running"
            self._write_record(job_id, record)

        def progress(event: dict[str, Any]) -> None:
            clean = sanitize_job_result(event)
            encoded = json.dumps(clean, ensure_ascii=True, separators=(",", ":"))
            if len(encoded) > 4096:
                return
            with self._lock:
                current = self._jobs.get(job_id)
                if current is None or current["status"] in {"cancelled", "failed", "completed"}:
                    return
                current["events"].append(clean)
                current["events"] = current["events"][-_MAX_EVENTS:]
                self._write_record(job_id, current)

        try:
            worker_name = _WORKERS[envelope["operation"]]
            result = self.worker_launcher(worker_name, envelope, progress, cancel_event)
            result = sanitize_job_result(result)
            status = "cancelled" if cancel_event.is_set() else ("completed" if result.get("status") == "completed" else "failed")
            with self._lock:
                record = self._jobs[job_id]
                record["status"] = status
                record["result"] = result
                self._write_record(job_id, record)
        except Exception:
            with self._lock:
                record = self._jobs[job_id]
                record["status"] = "cancelled" if cancel_event.is_set() else "failed"
                record["result"] = {"status": record["status"], "code": "worker_failed", "message": "The firmware worker stopped. Review the board state and recovery steps before retrying."}
                self._write_record(job_id, record)
        finally:
            with self._lock:
                self._processes.pop(job_id, None)

    def _launch_worker(self, worker_name: str, envelope: dict[str, Any], progress, cancel_event: threading.Event) -> dict[str, Any]:
        if worker_name not in set(_WORKERS.values()):
            raise BrokerError("worker_not_allowed", "The requested firmware worker is not allowed.", 403)
        repo_root = Path(os.environ.get("PAPER_AGENT_REPO_ROOT", Path(__file__).resolve().parents[2])).resolve()
        worker_script = repo_root / "host" / "windows" / "firmware_worker.ps1"
        if not worker_script.is_file():
            raise OSError("Firmware worker is unavailable.")
        powershell = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe"
        process = subprocess.Popen(
            [str(powershell), "-NoLogo", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", str(worker_script), "-WorkerName", worker_name],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            encoding="utf-8",
            errors="replace",
            cwd=str(repo_root),
            env={**os.environ, "PYTHONPATH": str(repo_root / "host") + os.pathsep + os.environ.get("PYTHONPATH", "")},
            creationflags=getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0),
        )
        with self._lock:
            self._processes[envelope["job_id"]] = process
        try:
            assert process.stdin is not None
            process.stdin.write(json.dumps(envelope, ensure_ascii=True, separators=(",", ":")) + "\n")
            process.stdin.close()
            assert process.stdout is not None
            deadline = time.monotonic() + (1200 if worker_name == "FirmwareBuilder" else 360)
            final: dict[str, Any] | None = None
            while process.poll() is None or process.stdout.readable():
                if cancel_event.is_set():
                    self._terminate_process(process)
                    raise RuntimeError("Firmware job was cancelled.")
                if time.monotonic() > deadline:
                    self._terminate_process(process)
                    raise TimeoutError("Firmware worker time limit reached.")
                line = process.stdout.readline()
                if not line:
                    if process.poll() is not None:
                        break
                    time.sleep(0.05)
                    continue
                if len(line) > 8192:
                    continue
                try:
                    message = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(message, dict):
                    continue
                if message.get("type") == "progress":
                    progress(message)
                elif message.get("type") == "result" and isinstance(message.get("result"), dict):
                    final = message["result"]
            returncode = process.wait(timeout=2)
            if returncode != 0 or final is None:
                raise RuntimeError("Firmware worker returned without a structured result.")
            return final
        finally:
            if process.poll() is None:
                self._terminate_process(process)

    @staticmethod
    def _terminate_process(process: subprocess.Popen[str]) -> None:
        if os.name == "nt" and process.poll() is None:
            subprocess.run(["taskkill.exe", "/PID", str(process.pid), "/T", "/F"], capture_output=True, timeout=5, check=False)
        elif process.poll() is None:
            process.terminate()

    def get(self, job_id: str) -> dict[str, Any]:
        if not _UUID.fullmatch(job_id):
            raise BrokerError("job_id_invalid", "Firmware job ID is invalid.")
        with self._lock:
            record = self._jobs.get(job_id)
            if record is None:
                try:
                    record = json.loads((self.state_directory / f"{job_id}.json").read_text(encoding="utf-8"))
                except FileNotFoundError:
                    raise BrokerError("job_not_found", "Firmware job was not found.", 404) from None
                except (OSError, json.JSONDecodeError):
                    raise BrokerError("job_state_invalid", "Firmware job state could not be read.", 500) from None
            return sanitize_job_result(dict(record))

    def cancel(self, job_id: str) -> dict[str, Any]:
        self.get(job_id)
        with self._lock:
            event = self._cancel.get(job_id)
            if event is None:
                return self.get(job_id)
            event.set()
            process = self._processes.get(job_id)
        if process is not None:
            self._terminate_process(process)
        return self.get(job_id)


class FirmwareBrokerHandler(BaseHTTPRequestHandler):
    server: "FirmwareBrokerServer"
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt: str, *args) -> None:
        # Requests can carry opaque grants. Keep RPC details out of persistent logs.
        return

    def _send(self, status: int, value: Mapping[str, Any]) -> None:
        body = json.dumps(sanitize_job_result(dict(value)), ensure_ascii=True, separators=(",", ":")).encode("ascii")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(body)

    def _body(self) -> bytes:
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            raise BrokerError("request_invalid", "Request length is invalid.") from None
        if length < 0 or length > _MAX_REQUEST:
            raise BrokerError("request_too_large", "Firmware Broker request is too large.", 413)
        return self.rfile.read(length) if length else b""

    def _authorized(self, body: bytes) -> bool:
        peer = self.client_address[0]
        try:
            if not __import__("ipaddress").ip_address(peer).is_loopback:
                return False
        except ValueError:
            return False
        if "?" in self.path or "#" in self.path:
            return False
        timestamp = self.headers.get("X-Paper-Timestamp", "")
        nonce = self.headers.get("X-Paper-Nonce", "")
        signature = self.headers.get("X-Paper-Signature", "")
        if not re.fullmatch(r"\d{10}", timestamp) or not re.fullmatch(r"[A-Za-z0-9_-]{16,96}", nonce) or not re.fullmatch(r"[0-9a-f]{64}", signature):
            return False
        now = int(time.time())
        if abs(now - int(timestamp)) > 30:
            return False
        with self.server.nonce_lock:
            self.server.used_nonces = {key: expiry for key, expiry in self.server.used_nonces.items() if expiry >= now}
            if nonce in self.server.used_nonces:
                return False
            self.server.used_nonces[nonce] = now + 120
        expected = rpc_signature(self.server.rpc_key, self.command, self.path, timestamp, nonce, body)
        return hmac.compare_digest(signature, expected)

    def _dispatch(self, method: str) -> None:
        try:
            body = self._body()
            if not self._authorized(body):
                self._send(403, {"error": "unauthorized", "code": "broker_unauthorized"})
                return
            if body:
                try:
                    value = json.loads(body.decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError):
                    raise BrokerError("request_invalid", "Firmware Broker request must be valid JSON.") from None
                if not isinstance(value, dict):
                    raise BrokerError("request_invalid", "Firmware Broker request must be a JSON object.")
            else:
                value = {}
            path = self.path
            manager = self.server.manager
            if method == "GET" and path == "/v1/health":
                self._send(200, {"ready": True, "service": "firmware-job-broker/1"})
            elif method == "POST" and path == "/v1/grants":
                grant = manager.issue_grant(value)
                # This internal Studio-to-Broker response never goes to the browser.
                raw = json.dumps({"write_grant": grant}, separators=(",", ":")).encode("ascii")
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(raw)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(raw)
            elif method == "POST" and path == "/v1/jobs":
                self._send(202, manager.submit(value))
            elif method == "GET" and re.fullmatch(r"/v1/jobs/[0-9a-f-]{36}", path):
                self._send(200, manager.get(path.rsplit("/", 1)[-1]))
            elif method == "POST" and re.fullmatch(r"/v1/jobs/[0-9a-f-]{36}/cancel", path):
                self._send(200, manager.cancel(path.split("/")[-2]))
            else:
                self._send(404, {"error": "not_found", "code": "not_found"})
        except BrokerError as exc:
            self._send(exc.status, {"error": str(exc), "code": exc.code})
        except Exception:
            self._send(500, {"error": "Firmware Broker could not complete the request.", "code": "broker_failure"})

    def do_GET(self) -> None:
        self._dispatch("GET")

    def do_POST(self) -> None:
        self._dispatch("POST")


class FirmwareBrokerServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address: tuple[str, int], rpc_key: bytes, manager: FirmwareJobManager):
        if not __import__("ipaddress").ip_address(address[0]).is_loopback:
            raise ValueError("Firmware Broker must bind to loopback.")
        self.rpc_key = rpc_key
        self.manager = manager
        self.used_nonces: dict[str, int] = {}
        self.nonce_lock = threading.Lock()
        super().__init__(address, FirmwareBrokerHandler)


def _read_capability(path: Path) -> bytes:
    try:
        encoded = path.read_text(encoding="ascii").strip()
        key = base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4))
    except (OSError, UnicodeError, ValueError):
        raise RuntimeError("The Windows firmware Broker capability is unavailable.") from None
    if len(key) < 32:
        raise RuntimeError("The Windows firmware Broker capability is invalid.")
    return key


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="firmware-job-broker")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=int(os.environ.get("PAPER_AGENT_JOB_BROKER_PORT", "19003")))
    args = parser.parse_args(argv)
    if args.host not in {"127.0.0.1", "::1", "localhost"}:
        parser.error("The firmware job Broker binds to loopback only.")
    appdata = Path(os.environ.get("APPDATA", Path.home() / ".config"))
    capability = Path(os.environ.get("PAPER_AGENT_JOB_BROKER_CAPABILITY_FILE", appdata / "Heltec Paper Agent" / "job-broker.capability"))
    rpc_key = _read_capability(capability)
    state_dir = Path(os.environ.get("PAPER_AGENT_JOB_STATE_DIR", appdata / "Heltec Paper Agent" / "firmware-jobs"))
    grant_key = hmac.new(rpc_key, b"PAPER-WRITE-GRANT-KEY/1", hashlib.sha256).digest()
    manager = FirmwareJobManager(GrantAuthority(grant_key, state_dir / "consumed-grants.json"), state_dir)
    server = FirmwareBrokerServer((args.host, args.port), rpc_key, manager)
    try:
        server.serve_forever(poll_interval=0.25)
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
