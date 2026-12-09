from __future__ import annotations

import http.client
import json
import os
import re
import threading
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from paper_agent import studio
from paper_agent.studio import StudioServer
from paper_agent.studio_instances import remove_instance_record, write_instance_record
from paper_agent import vault_client


class MemoryVault:
    def __init__(self):
        self.values = {}

    def get_secret(self, profile_id, kind):
        try:
            return self.values[(profile_id, kind)]
        except KeyError:
            raise vault_client.VaultSecretNotFound("missing") from None

    def put_secret(self, profile_id, kind, value):
        self.values[(profile_id, kind)] = value


class StudioSecurityTests(unittest.TestCase):
    def test_build_source_revision_loads_installer_metadata_for_native_studio(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "host").mkdir()
            (root / "host" / ".env").write_text(
                "PAPER_AGENT_SOURCE_REVISION=0123abcdef\n", encoding="utf-8"
            )
            with patch.dict(os.environ, {"PAPER_AGENT_SOURCE_REVISION": ""}):
                self.assertEqual(studio._configured_source_revision(root), "0123abcdef")

    def test_studio_refreshes_firmware_version_and_keeps_ota_warning_visible(self):
        html = (Path(__file__).parents[1] / "paper_agent" / "static" / "studio.html").read_text(encoding="utf-8")
        status_start = html.index("async function boardStatus(){")
        status_end = html.index("\nfunction firmwareTargetForProfile", status_start)
        self.assertIn("showFirmwareVersion(s);", html[status_start:status_end])

        ota_start = html.index("async function otaUpdateFirmware(){")
        ota_end = html.index("\nasync function cancelFirmwareJob", ota_start)
        ota_handler = html[ota_start:ota_end]
        self.assertRegex(ota_handler, r"finally\s*\{\s*await boardStatus\(\);")
        self.assertIn("msg(message,true", ota_handler)
        self.assertIn("Firmware is current on", html)

    def setUp(self):
        self.vault = MemoryVault()
        self.previous_vault = vault_client.set_client_for_testing(self.vault)
        self.server = StudioServer(("127.0.0.1", 0), "studio-test-token")
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.port = self.server.server_port
        self.origin = f"http://127.0.0.1:{self.port}"

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=3)
        vault_client.set_client_for_testing(self.previous_vault)

    def request(self, method, path, *, headers=None, body=None):
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=3)
        connection.request(method, path, body=body, headers=headers or {})
        response = connection.getresponse()
        data = response.read()
        result = response.status, dict(response.getheaders()), data
        connection.close()
        return result

    def api_headers(self, csrf=None):
        headers = {
            "Origin": self.origin,
            "Sec-Fetch-Site": "same-origin",
            "X-Studio-Token": "studio-test-token",
        }
        if csrf is not None:
            headers["X-Studio-CSRF"] = csrf
        return headers

    def test_rejects_untrusted_host_before_serving_api(self):
        status, _headers, _body = self.request(
            "GET", "/api/studio/devices", headers={"Host": f"attacker.example:{self.port}"}
        )
        self.assertEqual(status, 421)

    def test_loopback_health_check_is_available_without_browser_credentials(self):
        status, _headers, body = self.request("GET", "/__health")
        self.assertEqual(status, 200)
        value = json.loads(body)
        self.assertTrue(value["ready"])
        self.assertEqual(value["service"], "paper-studio")
        self.assertEqual(value["port"], self.port)
        self.assertRegex(value["build_id"], r"^[0-9a-f]{16}$")
        self.assertNotIn("shutdown_key", value)

    def test_internal_shutdown_requires_the_instance_capability(self):
        status, _headers, _body = self.request("POST", "/__internal/shutdown", headers={
            "Content-Type": "application/json",
            "X-Paper-Agent-Instance-Key": "not-the-instance-key",
        }, body=b"{}")
        self.assertEqual(status, 403)

    def test_same_version_instance_notice_identifies_its_port(self):
        with tempfile.TemporaryDirectory() as directory:
            path = write_instance_record(
                self.server.instance_info,
                port=self.port,
                pid=os.getpid(),
                instance_id=self.server.instance_id,
                shutdown_key=self.server.shutdown_key,
                directory=Path(directory),
            )
            try:
                with patch.object(studio, "_show_instance_notice") as notice:
                    result = studio._preflight_instance_start(self.server.instance_info, self.port, Path(directory))
                self.assertEqual(result, 0)
                self.assertIn(f"port {self.port}", notice.call_args.args[1])
            finally:
                remove_instance_record(path)

    def test_newer_instance_closes_older_server_before_starting(self):
        with tempfile.TemporaryDirectory() as directory:
            path = write_instance_record(
                self.server.instance_info,
                port=self.port,
                pid=os.getpid(),
                instance_id=self.server.instance_id,
                shutdown_key=self.server.shutdown_key,
                directory=Path(directory),
            )
            candidate = {**self.server.instance_info, "build_id": "f" * 16,
                         "built_at_ns": int(self.server.instance_info["built_at_ns"]) + 1}
            try:
                self.assertIsNone(studio._preflight_instance_start(candidate, self.port, Path(directory)))
                self.thread.join(timeout=3)
                self.assertFalse(self.thread.is_alive())
            finally:
                remove_instance_record(path)

    def test_older_instance_launch_shows_newer_port_and_stays_running(self):
        with tempfile.TemporaryDirectory() as directory:
            path = write_instance_record(
                self.server.instance_info,
                port=self.port,
                pid=os.getpid(),
                instance_id=self.server.instance_id,
                shutdown_key=self.server.shutdown_key,
                directory=Path(directory),
            )
            candidate = {**self.server.instance_info, "app_version": "0.0.1"}
            try:
                with patch.object(studio, "_show_instance_notice") as notice:
                    result = studio._preflight_instance_start(candidate, self.port, Path(directory))
                self.assertEqual(result, 1)
                self.assertIn(f"port {self.port}", notice.call_args.args[1])
                self.assertTrue(self.thread.is_alive())
            finally:
                remove_instance_record(path)

    def test_api_requires_same_origin_even_with_studio_token(self):
        headers = self.api_headers()
        headers.pop("Origin")
        headers.pop("Sec-Fetch-Site")
        status, _response_headers, _body = self.request("GET", "/api/studio/devices", headers=headers)
        self.assertEqual(status, 403)

        headers = self.api_headers()
        headers["Sec-Fetch-Site"] = "cross-site"
        status, _response_headers, _body = self.request("GET", "/api/studio/devices", headers=headers)
        self.assertEqual(status, 403)

    def test_page_issues_csrf_and_write_requires_the_page_value(self):
        status, response_headers, page = self.request("GET", "/")
        self.assertEqual(status, 200)
        self.assertEqual(response_headers.get("Cache-Control"), "no-store")
        match = re.search(rb'const STUDIO_CSRF="([^"]+)"', page)
        self.assertIsNotNone(match)
        csrf = match.group(1).decode("ascii")

        status, _headers, _body = self.request(
            "POST", "/api/studio/devices/unknown/test",
            headers={**self.api_headers("wrong"), "Content-Type": "application/json"}, body=b"{}",
        )
        self.assertEqual(status, 403)

        status, _headers, _body = self.request(
            "POST", "/api/studio/devices/unknown/test",
            headers={**self.api_headers(csrf), "Content-Type": "application/json"}, body=b"{}",
        )
        self.assertEqual(status, 404)

    def test_firmware_wizard_endpoints_use_the_same_origin_and_csrf_boundary(self):
        status, _headers, _body = self.request("GET", "/api/studio/firmware/status")
        self.assertEqual(status, 403)

        headers = self.api_headers()
        headers["Content-Type"] = "application/json"
        status, _headers, _body = self.request(
            "POST", "/api/studio/firmware/credentials", headers=headers, body=b"{}"
        )
        self.assertEqual(status, 403)

    def test_firmware_credentials_are_encrypted_by_vault_and_never_returned(self):
        status, _headers, page = self.request("GET", "/")
        self.assertEqual(status, 200)
        csrf = re.search(rb'const STUDIO_CSRF="([^\"]+)"', page).group(1).decode("ascii")
        payload = {
            "profile_id": "setup-profile",
            "wifi_ssid": "Marcus-WiFi",
            "wifi_password": "wifi-secret-value",
            "ota_mode": "generated",
            "ota_password": "",
        }
        status, _headers, body = self.request(
            "POST", "/api/studio/firmware/credentials",
            headers={**self.api_headers(csrf), "Content-Type": "application/json"},
            body=json.dumps(payload).encode("utf-8"),
        )
        self.assertEqual(status, 200)
        self.assertNotIn(b"wifi-secret-value", body)
        response = json.loads(body)
        self.assertTrue(response["stored"])
        self.assertNotIn("ota_key", response)
        self.assertEqual(self.vault.get_secret("setup-profile", "wifi_ssid"), "Marcus-WiFi")
        self.assertEqual(self.vault.get_secret("setup-profile", "wifi_password"), "wifi-secret-value")
        self.assertRegex(self.vault.get_secret("setup-profile", "ota_key"), r"^[0-9a-f]{64}$")
        status, _headers, body = self.request(
            "GET", "/api/studio/firmware/credential-status?profile_id=setup-profile", headers=self.api_headers()
        )
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body), {"profile_id": "setup-profile", "wifi_stored": True, "ota_stored": True})

    def test_custom_ota_password_requires_fifteen_characters_and_stores_a_random_salt(self):
        status, _headers, page = self.request("GET", "/")
        self.assertEqual(status, 200)
        csrf = re.search(rb'const STUDIO_CSRF="([^\"]+)"', page).group(1).decode("ascii")
        headers = {**self.api_headers(csrf), "Content-Type": "application/json"}
        payload = {
            "profile_id": "custom-ota",
            "wifi_ssid": "Marcus-WiFi",
            "wifi_password": "wifi-secret-value",
            "ota_mode": "custom",
            "ota_password": "12345678901234",
        }
        status, _headers, _body = self.request("POST", "/api/studio/firmware/credentials", headers=headers, body=json.dumps(payload).encode())
        self.assertEqual(status, 400)
        self.assertNotIn(("custom-ota", "ota_salt"), self.vault.values)

        payload["ota_password"] = "123456789012345"
        status, _headers, body = self.request("POST", "/api/studio/firmware/credentials", headers=headers, body=json.dumps(payload).encode())
        self.assertEqual(status, 200)
        self.assertNotIn(b"123456789012345", body)
        self.assertEqual(self.vault.get_secret("custom-ota", "ota_password"), "123456789012345")
        self.assertRegex(self.vault.get_secret("custom-ota", "ota_salt"), r"^[0-9a-f]{32}$")
        self.assertEqual(self.vault.get_secret("custom-ota", "ota_kdf_version"), "pbkdf2-sha256-600000-v1")
        self.assertEqual(self.vault.get_secret("custom-ota", "ota_key"), "")
        status, _headers, body = self.request(
            "GET", "/api/studio/firmware/credential-status?profile_id=custom-ota", headers=self.api_headers()
        )
        self.assertEqual(status, 200)
        self.assertTrue(json.loads(body)["ota_stored"])

    def test_firmware_status_uses_policy_without_issuing_a_write(self):
        status, _headers, body = self.request(
            "GET", "/api/studio/firmware/status", headers=self.api_headers()
        )
        self.assertEqual(status, 200)
        result = json.loads(body)
        self.assertEqual(result["firmware_check"]["action"], "unknown")
        self.assertEqual(result["host_firmware_revision"], "1.6.3")
        self.assertNotIn("write_grant", result)


if __name__ == "__main__":
    unittest.main()
