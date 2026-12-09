from __future__ import annotations

from pathlib import Path
import re
import unittest


ROOT = Path(__file__).parents[1]
SOURCE = (ROOT / "src" / "main.cpp").read_text(encoding="utf-8")
BOARD_HEADER = (ROOT / "include" / "board_screen.h").read_text(encoding="utf-8")
WEB_UI = (ROOT / "include" / "web_ui.h").read_text(encoding="utf-8")
VERSION_HEADER = (ROOT / "include" / "firmware_version.h").read_text(encoding="utf-8")
PLATFORMIO = (ROOT / "platformio.ini").read_text(encoding="utf-8")
API_DOCS = (ROOT / "include" / "api_docs.h").read_text(encoding="utf-8")


class FirmwareUpdateSecurityTests(unittest.TestCase):
    def test_api_token_is_not_printed_on_boot_or_persisted_by_board_browser(self):
        self.assertNotIn('Serial.printf("API bearer token', SOURCE)
        self.assertNotIn("localStorage", WEB_UI)
        self.assertIn("PAPER-USB/1", SOURCE)
        self.assertIn('op == "enroll"', SOURCE)

    def test_routine_usb_identity_does_not_return_api_credentials(self):
        identity = SOURCE[SOURCE.index('if (op == "identify"'):SOURCE.index('if (op == "provision"')]
        self.assertIn('op == "identify" || op == "enroll"', identity)
        self.assertIn('if (op == "enroll") d["api_token"] = apiToken', identity)
        self.assertNotIn('d["api_token"] = apiToken;', identity.replace('if (op == "enroll") d["api_token"] = apiToken;', ""))

    def test_usb_enrollment_provisions_wifi_and_ota_key_without_boot_disclosure(self):
        for expected in (
            'op == "provision"',
            'op == "rotate_prepare"',
            'op == "rotate_commit"',
            'prefs.putString("wifi_ssid"',
            'prefs.putString("wifi_password"',
            'prefs.putString("ota_key"',
            'd["api_token"]',
        ):
            with self.subTest(expected=expected):
                self.assertIn(expected, SOURCE)

    def test_status_reports_identity_firmware_layout_and_capacity(self):
        status = SOURCE[SOURCE.index("void status()"):SOURCE.index("void acceptedReply")]
        for field in ("device_id", "model_slug", "hardware_revision", "firmware_revision", "ota_protocol", "layout_id", "app_capacity"):
            with self.subTest(field=field):
                self.assertIn(f'd["{field}"]', status)
        self.assertIn('#define PAPER_AGENT_FIRMWARE_REVISION "1.6.3"', VERSION_HEADER)
        self.assertIn('d["firmware_revision"] = PAPER_AGENT_FIRMWARE_REVISION', status)

    def test_device_api_requests_are_authenticated_and_status_does_not_expose_tokens(self):
        status = SOURCE[SOURCE.index("void status()"):SOURCE.index("void acceptedReply")]
        self.assertNotIn('d["api_token"]', status)
        self.assertIn('apiRoute("/api/status",HTTP_GET,status)', SOURCE)
        self.assertIn('apiRoute("/api/frame",HTTP_GET', SOURCE)
        self.assertIn('if (server.uri().startsWith("/api/"))', SOURCE)
        self.assertIn('if (!authorizedRequest()) { errorReply(401', SOURCE)
        self.assertIn('server.on("/api",HTTP_GET', SOURCE)

    def test_repo_owned_partition_table_keeps_nvs_and_has_two_equal_ota_slots(self):
        partition_file = ROOT / "partitions" / "paper_ota_8mb.csv"
        self.assertTrue(partition_file.exists())
        rows = {}
        for line in partition_file.read_text(encoding="utf-8").splitlines():
            if not line.strip() or line.lstrip().startswith("#"):
                continue
            name, kind, subtype, offset, size, *_ = [value.strip() for value in line.split(",")]
            rows[name] = (kind, subtype, int(offset, 0), int(size, 0))
        self.assertEqual(rows["nvs"], ("data", "nvs", 0x9000, 0x5000))
        self.assertEqual(rows["otadata"], ("data", "ota", 0xE000, 0x2000))
        self.assertEqual(rows["ota_0"], ("app", "ota_0", 0x10000, 0x330000))
        self.assertEqual(rows["ota_1"], ("app", "ota_1", 0x340000, 0x330000))
        self.assertEqual(rows["spiffs"], ("data", "spiffs", 0x670000, 0x180000))
        self.assertEqual(rows["coredump"], ("data", "coredump", 0x7F0000, 0x10000))

    def test_both_supported_targets_use_the_same_table_and_compile_with_rollback(self):
        for target in ("paper", "trmnl_og"):
            with self.subTest(target=target):
                block = PLATFORMIO.split(f"[env:{target}]", 1)[1].split("\n[env:", 1)[0]
                self.assertIn("board_build.partitions = partitions/paper_ota_8mb.csv", block)
        self.assertRegex(SOURCE, r"#if\s*!CONFIG_BOOTLOADER_APP_ROLLBACK_ENABLE")

    def test_ota_routes_are_authenticated_streamed_and_rollback_gated(self):
        for expected in (
            'apiRoute("/api/ota/challenge",HTTP_GET',
            'apiRoute("/api/ota",HTTP_POST',
            'apiRoute("/api/ota/confirm",HTTP_POST',
            "mbedtls_md_hmac",
            "esp_ota_write",
            "esp_ota_set_boot_partition",
            "esp_ota_mark_app_valid_cancel_rollback",
            "esp_ota_mark_app_invalid_rollback_and_reboot",
            "ESP_OTA_IMG_PENDING_VERIFY",
            "ota_failures",
            "PENDING_CONFIRM_TIMEOUT_MS",
        ):
            with self.subTest(expected=expected):
                self.assertIn(expected, SOURCE)

    def test_ota_status_never_exposes_board_secret(self):
        status = SOURCE[SOURCE.index("void status()"):SOURCE.index("void acceptedReply")]
        self.assertNotIn('d["ota_key"]', status)
        self.assertNotIn('d["api_token"]', status)
        self.assertIn('d["ota_pending"]', status)
        self.assertIn('d["ota_confirm_seconds_remaining"]', status)

    def test_api_docs_describe_ota_authentication_and_do_not_claim_startup_credential_printing(self):
        self.assertIn("/api/ota/challenge", API_DOCS)
        self.assertIn("/api/ota/confirm", API_DOCS)
        self.assertIn("HMAC-SHA-256", API_DOCS)
        self.assertIn("300 seconds", API_DOCS)
        self.assertNotIn("API token and setup access-point password are printed over USB serial", API_DOCS)

    def test_ota_proof_uses_efuse_mac_in_network_byte_order_and_persists_lockout(self):
        self.assertIn("otaFailures.consecutive", SOURCE)
        self.assertIn('prefs.putUInt("ota_failures"', SOURCE)
        self.assertIn('prefs.putBool("ota_locked"', SOURCE)
        self.assertIn("esp_efuse_mac_get_default(mac)", SOURCE)
        self.assertIn("deviceMacBytes(ownMac)", SOURCE)
        self.assertNotIn("uint64_t mac = ESP.getEfuseMac() & 0xffffffffffffULL", SOURCE)

    def test_device_identity_uses_canonical_efuse_mac_byte_order(self):
        self.assertIn("#include <esp_mac.h>", SOURCE)
        identity = SOURCE[SOURCE.index("String deviceIdentity()"):SOURCE.index("void clearOtaFailureState()")]
        self.assertIn("deviceMacBytes(mac)", identity)
        self.assertIn("value[i * 2] = hex[mac[i] >> 4]", identity)
        self.assertIn("value[i * 2 + 1] = hex[mac[i] & 0x0f]", identity)
        self.assertNotIn("ESP.getEfuseMac()", identity)


if __name__ == "__main__":
    unittest.main()
