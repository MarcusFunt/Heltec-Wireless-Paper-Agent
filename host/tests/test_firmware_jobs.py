from __future__ import annotations

import tempfile
import http.client
import json
import os
import unittest
from pathlib import Path
import threading
import time
from unittest.mock import patch

from paper_agent.firmware_broker import BrokerError, FirmwareBrokerServer, FirmwareJobManager
from paper_agent.firmware_jobs import GrantAuthority, compare_firmware_versions, sanitize_job_result
from paper_agent.job_broker_client import JobBrokerClient, rpc_signature


class FirmwareJobPolicyTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.now = 1_800_000_000
        self.authority = GrantAuthority(b"g" * 32, Path(self.temp.name) / "consumed.json", clock=lambda: self.now)
        self.claims = {
            "operation": "provision_usb",
            "profile_id": "heltec-desk",
            "target": "paper",
            "artifact_id": "a" * 64,
            "target_revision": "1.6.0",
            "source_firmware_revision": "1.5.0",
            "board_identity": "112233445566",
            "model_slug": "paper",
            "hardware_revision": "1.1",
            "port": "COM7",
            "device_instance_id": "USB\\VID_303A&PID_1001\\SERIAL",
        }
        self.manager = FirmwareJobManager(
            self.authority,
            Path(self.temp.name) / "jobs",
            worker_launcher=lambda worker, envelope, report, cancel: {"status": "completed", "worker": worker},
        )

    def tearDown(self):
        self.temp.cleanup()

    def test_job_broker_host_gateway_is_allowed_only_inside_docker(self):
        with patch.dict(os.environ, {"PAPER_AGENT_DOCKER": "0"}):
            with self.assertRaises(ValueError):
                JobBrokerClient("http://host.docker.internal:19003", "unused")
        with patch.dict(os.environ, {"PAPER_AGENT_DOCKER": "1"}):
            client = JobBrokerClient("http://host.docker.internal:19003", "unused")
            self.assertEqual(client.base_url, "http://host.docker.internal:19003")

    def test_signed_grant_is_one_use_and_survives_broker_restart(self):
        token = self.authority.issue(self.claims)
        grant = self.authority.verify_and_consume(token, expected=self.claims)
        self.assertEqual(grant["artifact_id"], self.claims["artifact_id"])

        restarted = GrantAuthority(b"g" * 32, Path(self.temp.name) / "consumed.json", clock=lambda: self.now)
        with self.assertRaisesRegex(ValueError, "already used"):
            restarted.verify_and_consume(token, expected=self.claims)

    def test_expired_or_retargeted_grants_are_rejected(self):
        token = self.authority.issue(self.claims)
        with self.assertRaisesRegex(ValueError, "target"):
            self.authority.verify_and_consume(token, expected={**self.claims, "artifact_id": "b" * 64})
        self.now += 61
        with self.assertRaisesRegex(ValueError, "expired"):
            self.authority.verify_and_consume(token, expected=self.claims)

    def test_version_prompt_policy_never_treats_malformed_values_as_old(self):
        self.assertEqual(compare_firmware_versions("1.6.0", "1.5.0")["action"], "update_available")
        self.assertEqual(compare_firmware_versions("1.5.0", "1.6.0")["action"], "host_newer_required")
        self.assertEqual(compare_firmware_versions("1.6.0", "1.6.0")["action"], "current")
        for host, board in (("unknown", "1.5.0"), ("1.6.0", "bad-version"), (None, "1.5.0")):
            with self.subTest(host=host, board=board):
                self.assertEqual(compare_firmware_versions(host, board)["action"], "unknown")

    def test_job_results_redact_credentials_and_capabilities_recursively(self):
        value = sanitize_job_result({
            "status": "completed",
            "target": "paper",
            "api_token": "secret-token",
            "details": {"wifi_password": "secret-wifi", "artifact_id": "a" * 64},
            "messages": [{"capability": "private-cap"}],
        })
        self.assertNotIn("api_token", value)
        self.assertNotIn("wifi_password", value["details"])
        self.assertNotIn("capability", value["messages"][0])
        self.assertEqual(value["details"]["artifact_id"], "a" * 64)

    def test_broker_rejects_unauthenticated_rpc_calls(self):
        server = FirmwareBrokerServer(("127.0.0.1", 0), b"r" * 32, self.manager)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            connection = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=3)
            connection.request("GET", "/v1/health")
            response = connection.getresponse()
            self.assertEqual(response.status, 403)
            self.assertEqual(json.loads(response.read())["code"], "broker_unauthorized")
            connection.close()
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)

    def test_broker_consumes_grant_before_start_and_rejects_target_substitution(self):
        grant = self.authority.issue(self.claims)
        envelope = {
            "schema_version": 1,
            "job_id": "12345678-1234-4234-8234-123456789abc",
            "operation": "provision_usb",
            "target": "paper",
            "profile_id": "heltec-desk",
            "parameters": {key: self.claims[key] for key in (
                "artifact_id", "target_revision", "source_firmware_revision", "board_identity", "model_slug", "hardware_revision", "port", "device_instance_id"
            )},
            "write_grant": grant,
        }
        changed = {**envelope, "parameters": {**envelope["parameters"], "artifact_id": "b" * 64}}
        with self.assertRaises(BrokerError) as caught:
            self.manager.submit(changed)
        self.assertEqual(caught.exception.code, "write_grant_target_mismatch")

        version_changed = {**envelope, "parameters": {**envelope["parameters"], "source_firmware_revision": "1.5.1"}}
        with self.assertRaises(BrokerError) as caught:
            self.manager.submit(version_changed)
        self.assertEqual(caught.exception.code, "write_grant_target_mismatch")

        result = self.manager.submit(envelope)
        self.assertEqual(result["job_id"], envelope["job_id"])
        self.assertEqual(result["operation"], "provision_usb")
        self.assertNotIn("write_grant", result)
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline and self.manager.get(envelope["job_id"])["status"] == "running":
            time.sleep(0.01)
        replay = {**envelope, "job_id": "12345678-1234-4234-8234-123456789abd"}
        with self.assertRaises(BrokerError) as caught:
            self.manager.submit(replay)
        self.assertEqual(caught.exception.code, "write_grant_replayed")

    def test_broker_rejects_expired_grant_and_secret_fields(self):
        grant = self.authority.issue(self.claims)
        self.now += 61
        envelope = {
            "schema_version": 1,
            "job_id": "22345678-1234-4234-8234-123456789abc",
            "operation": "provision_usb",
            "target": "paper",
            "profile_id": "heltec-desk",
            "parameters": {key: self.claims[key] for key in (
                "artifact_id", "target_revision", "source_firmware_revision", "board_identity", "model_slug", "hardware_revision", "port", "device_instance_id"
            )},
            "write_grant": grant,
        }
        with self.assertRaises(BrokerError) as caught:
            self.manager.submit(envelope)
        self.assertEqual(caught.exception.code, "write_grant_expired")
        with self.assertRaises(BrokerError) as caught:
            self.manager.submit({**envelope, "job_id": "32345678-1234-4234-8234-123456789abc", "api_token": "never"})
        self.assertEqual(caught.exception.code, "secret_in_job")


if __name__ == "__main__":
    unittest.main()
