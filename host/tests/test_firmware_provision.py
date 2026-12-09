from __future__ import annotations

import unittest
from unittest.mock import patch

from paper_agent.firmware_provision import ProvisioningError, usb_enroll_and_provision
from paper_agent.vault_client import VaultSecretNotFound, set_client_for_testing


class MemoryVault:
    def __init__(self):
        self.secrets = {
            ("heltec", "wifi_ssid"): "Test WiFi",
            ("heltec", "wifi_password"): "password123",
            ("heltec", "ota_key"): "b2" * 32,
            ("heltec", "api_token"): "a1" * 32,
        }

    def get_secret(self, profile_id, kind):
        try:
            return self.secrets[(profile_id, kind)]
        except KeyError:
            raise VaultSecretNotFound("missing") from None

    def put_secret(self, profile_id, kind, value):
        self.secrets[(profile_id, kind)] = value

    def delete_secret(self, profile_id, kind):
        self.secrets.pop((profile_id, kind), None)


class FirmwareProvisionTests(unittest.TestCase):
    def setUp(self):
        self.vault = MemoryVault()
        self.previous_vault = set_client_for_testing(self.vault)

    def tearDown(self):
        set_client_for_testing(self.previous_vault)

    def test_api_token_rotation_is_staged_until_board_commit(self):
        identity = "001122334455"
        next_token = "c3" * 32
        calls = []

        def serial_reply(_port, request):
            op = request["op"]
            calls.append(op)
            if op == "identify":
                return {"ok": True, "device_id": identity, "model_slug": "paper", "hardware_revision": "1.1", "firmware_revision": "1.6.0"}
            if op == "rotate_prepare":
                return {"ok": True, "device_id": identity, "model_slug": "paper", "hardware_revision": "1.1", "firmware_revision": "1.6.0", "api_token": next_token}
            if op == "rotate_commit":
                self.assertEqual(self.vault.secrets[("heltec", "api_token")], "a1" * 32)
                self.assertEqual(self.vault.secrets[("heltec", "api_token_next")], next_token)
                self.assertEqual(request["api_token"], next_token)
                return {"ok": True, "committed": True}
            if op == "provision":
                self.assertEqual(self.vault.secrets[("heltec", "api_token")], next_token)
                self.assertNotIn(("heltec", "api_token_next"), self.vault.secrets)
                self.assertEqual(request["ota_key"], "b2" * 32)
                return {"ok": True, "restarting": True}
            self.fail(f"Unexpected USB operation: {op}")

        with patch("paper_agent.firmware_provision._serial_reply", side_effect=serial_reply):
            result = usb_enroll_and_provision("COM7", "heltec", identity, "paper", "1.1", "1.6.0")

        self.assertEqual(calls, ["identify", "rotate_prepare", "rotate_commit", "provision"])
        self.assertEqual(self.vault.secrets[("heltec", "api_token")], next_token)
        self.assertNotIn("api_token", str(result))

    def test_failed_commit_keeps_old_token_and_staged_token_for_usb_recovery(self):
        identity = "001122334455"
        next_token = "c3" * 32
        calls = []

        def serial_reply(_port, request):
            op = request["op"]
            calls.append(op)
            if op == "identify":
                return {"ok": True, "device_id": identity, "model_slug": "paper", "hardware_revision": "1.1", "firmware_revision": "1.6.0"}
            if op == "rotate_prepare":
                return {"ok": True, "device_id": identity, "api_token": next_token}
            if op == "rotate_commit":
                return {"ok": False, "error": "token_storage_failed"}
            self.fail(f"Unexpected USB operation after failed commit: {op}")

        with patch("paper_agent.firmware_provision._serial_reply", side_effect=serial_reply):
            with self.assertRaises(ProvisioningError) as error:
                usb_enroll_and_provision("COM7", "heltec", identity, "paper", "1.1", "1.6.0")

        self.assertEqual(error.exception.code, "api_token_rotation_failed")
        self.assertEqual(self.vault.secrets[("heltec", "api_token")], "a1" * 32)
        self.assertEqual(self.vault.secrets[("heltec", "api_token_next")], next_token)
        self.assertEqual(calls, ["identify", "rotate_prepare", "rotate_commit"])

    def test_custom_ota_password_uses_persisted_random_salt(self):
        identity = "001122334455"
        salt = bytes(range(16))
        self.vault.secrets.pop(("heltec", "ota_key"))
        self.vault.secrets[("heltec", "ota_password")] = "a secure chosen password"
        self.vault.secrets[("heltec", "ota_salt")] = salt.hex()
        requests = []

        def serial_reply(_port, request):
            requests.append(request)
            if request["op"] == "identify":
                return {"ok": True, "device_id": identity, "model_slug": "paper", "hardware_revision": "1.1", "firmware_revision": "1.6.0"}
            if request["op"] == "rotate_prepare":
                return {"ok": True, "device_id": identity, "api_token": "c3" * 32}
            if request["op"] == "rotate_commit":
                return {"ok": True, "committed": True}
            if request["op"] == "provision":
                self.assertRegex(request["ota_key"], r"^[0-9a-f]{64}$")
                self.assertNotEqual(request["ota_key"], self.vault.secrets[("heltec", "ota_password")])
                return {"ok": True, "restarting": True}
            self.fail(f"Unexpected USB operation: {request['op']}")

        with patch("paper_agent.firmware_provision._serial_reply", side_effect=serial_reply):
            usb_enroll_and_provision("COM7", "heltec", identity, "paper", "1.1", "1.6.0")

        self.assertRegex(self.vault.secrets[("heltec", "ota_key")], r"^[0-9a-f]{64}$")
        self.assertEqual(self.vault.secrets[("heltec", "ota_salt")], salt.hex())
        self.assertEqual([request["op"] for request in requests], ["identify", "rotate_prepare", "rotate_commit", "provision"])


if __name__ == "__main__":
    unittest.main()
