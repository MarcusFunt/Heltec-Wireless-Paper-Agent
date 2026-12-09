from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from paper_agent.artifacts import ArtifactStore
from paper_agent.ota_worker import OtaUpdateError, perform_ota_update


class _MemoryVault:
    def get_secret(self, profile_id: str, name: str) -> str:
        if profile_id != "heltec-profile":
            raise AssertionError("OTA worker requested a credential for the wrong profile")
        return {"api_token": "a1" * 32, "ota_key": "b2" * 32}[name]


class _FakeClock:
    def __init__(self) -> None:
        self.now = 0.0

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds


class OtaUpdateWorkerTests(unittest.TestCase):
    def test_target_firmware_without_pending_rollback_is_reported_as_unconfirmed(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            image_path = root / "firmware.bin"
            image_path.write_bytes(b"verified application image")
            manifest = ArtifactStore(root / "artifacts").create(
                {
                    "target": "paper",
                    "model": "Heltec Wireless Paper",
                    "hardware_revision": "1.1",
                    "firmware_version": "1.6.2",
                    "source_revision": "1" * 40,
                    "source_tree_sha256": "2" * 64,
                    "platformio_core": "6.1.0",
                    "platform": "espressif32@6.12.0",
                    "framework": "arduino",
                    "toolchain": "xtensa-esp32s3",
                    "dependency_lock_sha256": "3" * 64,
                    "layout_id": "paper-8mb-dual-v1",
                    "flash_size": 8 * 1024 * 1024,
                    "app_capacity": 0x330000,
                    "development_build": True,
                },
                {"firmware.bin": (0x10000, image_path)},
            )
            expected = {
                "artifact_id": manifest["artifact_id"],
                "board_identity": "48ca433bf79c",
                "model_slug": "paper",
                "hardware_revision": "1.1",
                "layout_id": "paper-8mb-dual-v1",
                "target_revision": "1.6.2",
                "source_firmware_revision": "1.6.1",
                "ota_protocol": 1,
                "app_capacity": 0x330000,
            }
            original_state = {
                "device_id": expected["board_identity"],
                "firmware_revision": "1.6.1",
                "model_slug": "paper",
                "hardware_revision": "1.1",
                "layout_id": "paper-8mb-dual-v1",
                "ota_protocol": 1,
                "app_capacity": 0x330000,
                "ota_pending": False,
                "ota_health_passed": False,
            }
            updated_without_rollback_state = {
                **original_state,
                "firmware_revision": "1.6.2",
                "ota_pending": False,
                "ota_health_passed": False,
            }
            challenge = {
                "device_id": expected["board_identity"],
                "model_slug": "paper",
                "hardware_revision": "1.1",
                "layout_id": "paper-8mb-dual-v1",
                "ota_protocol": 1,
                "nonce": "4c" * 16,
            }
            calls = []

            def request(_base_url, path, _token, *, method="GET", body=None, headers=None, timeout=15):
                calls.append((path, method))
                if path == "/api/status":
                    status = original_state if calls.count((path, method)) == 1 else updated_without_rollback_state
                    return 200, json.dumps(status).encode()
                if path == "/api/ota/challenge":
                    return 200, json.dumps(challenge).encode()
                if path == "/api/ota" and method == "POST":
                    return 202, b'{"accepted":true}'
                if path == "/api/ota/confirm":
                    self.fail("The worker must not confirm an update without pending rollback verification")
                self.fail(f"Unexpected board request: {method} {path}")

            clock = _FakeClock()
            with patch("paper_agent.ota_worker.get_client", return_value=_MemoryVault()), patch(
                "paper_agent.ota_worker._request", side_effect=request
            ):
                with self.assertRaises(OtaUpdateError) as error:
                    perform_ota_update(
                        profile_id="heltec-profile",
                        board_url="http://192.168.1.37",
                        artifact_id=manifest["artifact_id"],
                        expected=expected,
                        artifact_root=str(root / "artifacts"),
                        sleep=clock.sleep,
                        monotonic=clock.monotonic,
                    )

        self.assertEqual(error.exception.code, "ota_confirmation_unavailable")
        self.assertIn("USB", str(error.exception))
        self.assertEqual(calls.count(("/api/status", "GET")), 2)
        self.assertEqual(clock.now, 4.0)


if __name__ == "__main__":
    unittest.main()
