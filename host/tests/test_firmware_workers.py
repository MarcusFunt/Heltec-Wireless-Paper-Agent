from __future__ import annotations

from pathlib import Path
import subprocess
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from paper_agent.artifacts import ArtifactStore
from paper_agent.usb_identity import UsbFingerprint, UsbIdentityError, _read_board_identity, _windows_instance_id, parse_probe_output
from paper_agent.usb_worker import UsbFlashError, _esptool_flash_writer, flash_confirmed


def metadata():
    return {
        "target": "paper",
        "model": "Heltec Wireless Paper",
        "hardware_revision": "1.1",
        "firmware_version": "1.5.0",
        "source_revision": "512523bf25e9136eea68312c10a13b9fc621e31e",
        "source_tree_sha256": "a" * 64,
        "platformio_core": "6.2.0",
        "platform": "espressif32@6.12.0",
        "framework": "arduino-esp32@2.0.17",
        "toolchain": "xtensa-esp32s3@8.4.0+2021r2-patch5",
        "dependency_lock_sha256": "b" * 64,
        "layout_id": "paper-8mb-dual-v1",
        "flash_size": 8 * 1024 * 1024,
        "app_capacity": 0x330000,
        "development_build": False,
    }


def fingerprint(**overrides):
    value = {
        "port": "COM7",
        "device_instance_id": r"USB\VID_303A&PID_1001\ABC123",
        "vid": 0x303A,
        "pid": 0x1001,
        "usb_serial_number": "ABC123",
        "chip": "ESP32-S3",
        "flash_vendor": "EF",
        "flash_size": 8 * 1024 * 1024,
        "board_identity": "001122334455",
        "model_slug": "paper",
        "hardware_revision": "1.1",
        "firmware_revision": "1.4.0",
    }
    value.update(overrides)
    return UsbFingerprint(**value)


def create_usb_artifact(store, root: Path, firmware: bytes = b"firmware"):
    return store.create(metadata(), {
        "bootloader.bin": (0x0000, _write_file(root / "bootloader.bin", b"bootloader")),
        "partitions.bin": (0x8000, _write_file(root / "partitions.bin", b"partitions")),
        "otadata.bin": (0xE000, _write_file(root / "otadata.bin", b"\xff" * 0x2000)),
        "firmware.bin": (0x10000, _write_file(root / "firmware.bin", firmware)),
    })


class UsbIdentityTests(unittest.TestCase):
    def test_windows_instance_id_retries_a_transient_cim_miss(self):
        results = [
            subprocess.CompletedProcess(args=[], returncode=0, stdout="", stderr=""),
            subprocess.CompletedProcess(args=[], returncode=0, stdout=r"USB\VID_10C4&PID_EA60\0001" + "\n", stderr=""),
        ]
        with patch("paper_agent.usb_identity.os.name", "nt"), patch(
            "paper_agent.usb_identity.subprocess.run", side_effect=results
        ) as run:
            result = _windows_instance_id("COM7", SimpleNamespace(hwid="USB VID:PID=10C4:EA60"))

        self.assertEqual(result, r"USB\VID_10C4&PID_EA60\0001")
        self.assertEqual(run.call_count, 2)

    def test_identity_probe_retries_while_the_board_reboots_after_esptool(self):
        class DelayedBoard:
            def __init__(self):
                self.writes = 0
                self.closed = False
                self.in_waiting = 0

            def write(self, _request):
                self.writes += 1

            def flush(self):
                return None

            def readline(self):
                if self.writes >= 2:
                    return b'{"protocol":"PAPER-USB/1","ok":true,"device_id":"48ca433bf79c","model_slug":"paper","hardware_revision":"1.1","firmware_revision":"1.6.1"}\n'
                time.sleep(0.01)
                return b""

            def close(self):
                self.closed = True

        board = DelayedBoard()
        result = _read_board_identity("COM7", serial_factory=lambda *_args, **_kwargs: board, timeout=0.4, retry_interval=0.03)

        self.assertEqual(result["firmware_revision"], "1.6.1")
        self.assertGreaterEqual(board.writes, 2)
        self.assertTrue(board.closed)

    def test_probe_parser_reports_usb_instance_chip_flash_and_board_identity(self):
        result = parse_probe_output(
            port="COM7",
            device_instance_id=r"USB\VID_303A&PID_1001\ABC123",
            vid=0x303A,
            pid=0x1001,
            usb_serial_number="ABC123",
            chip_output="Chip is ESP32-S3 (QFN56) (revision v0.2)\nMAC: 00:11:22:33:44:55\n",
            flash_output="Manufacturer: ef\nDetected flash size: 8MB\n",
            enrollment={
                "protocol": "PAPER-USB/1",
                "ok": True,
                "device_id": "001122334455",
                "model_slug": "paper",
                "hardware_revision": "1.1",
                "firmware_revision": "1.4.0",
            },
        )
        self.assertEqual(result.port, "COM7")
        self.assertEqual(result.device_instance_id, r"USB\VID_303A&PID_1001\ABC123")
        self.assertEqual((result.vid, result.pid), (0x303A, 0x1001))
        self.assertEqual(result.chip, "ESP32-S3")
        self.assertEqual(result.flash_vendor, "EF")
        self.assertEqual(result.flash_size, 8 * 1024 * 1024)
        self.assertEqual(result.board_identity, "001122334455")
        self.assertEqual(result.model_slug, "paper")
        self.assertEqual(result.hardware_revision, "1.1")
        self.assertFalse(hasattr(result, "api_token"))

    def test_probe_normalizes_legacy_reversed_mac_and_rejects_unrelated_identity(self):
        common = dict(
            port="COM7",
            device_instance_id=r"USB\VID_303A&PID_1001\ABC123",
            vid=0x303A,
            pid=0x1001,
            usb_serial_number="ABC123",
            chip_output="Chip is ESP32-S3 (QFN56) (revision v0.2)\nMAC: 48:ca:43:3b:f7:9c\n",
            flash_output="Manufacturer: c8\nDetected flash size: 8MB\n",
        )
        legacy = parse_probe_output(
            **common,
            enrollment={
                "protocol": "PAPER-USB/1",
                "ok": True,
                "device_id": "9cf73b43ca48",
                "model_slug": "paper",
                "hardware_revision": "1.1",
                "firmware_revision": "1.6.0",
            },
        )
        self.assertEqual(legacy.board_identity, "48ca433bf79c")

        with self.assertRaises(UsbIdentityError) as error:
            parse_probe_output(
                **common,
                enrollment={
                    "protocol": "PAPER-USB/1",
                    "ok": True,
                    "device_id": "001122334455",
                    "model_slug": "paper",
                    "hardware_revision": "1.1",
                    "firmware_revision": "1.6.0",
                },
            )
        self.assertEqual(error.exception.code, "usb_identity_mismatch")

    def test_old_firmware_fingerprint_is_unverified_until_user_confirms_model(self):
        result = parse_probe_output(
            port="COM7",
            device_instance_id=r"USB\VID_303A&PID_1001\ABC123",
            vid=0x303A,
            pid=0x1001,
            usb_serial_number="ABC123",
            chip_output="Chip is ESP32-S3 (QFN56) (revision v0.2)\nMAC: 00:11:22:33:44:55\n",
            flash_output="Manufacturer: ef\nDetected flash size: 8MB\n",
            enrollment={"protocol": "PAPER-USB/1", "ok": False, "error": "unknown_operation"},
        )
        self.assertEqual(result.board_identity, "001122334455")
        self.assertIsNone(result.model_slug)
        self.assertIsNone(result.hardware_revision)

    def test_usb_flash_requires_an_explicit_valid_write_grant(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            store = ArtifactStore(root / "artifacts")
            manifest = create_usb_artifact(store, root)
            calls = []

            with self.assertRaises(UsbFlashError) as raised:
                flash_confirmed(
                    manifest,
                    fingerprint(),
                    write_grant=None,
                    grant_verifier=None,
                    artifact_root=store.root,
                    probe=lambda _port: fingerprint(),
                    flash_writer=lambda *_args, **_kwargs: calls.append("write"),
                )

            self.assertEqual(raised.exception.code, "write_confirmation_required")
            self.assertEqual(calls, [])

    def test_usb_flash_rejects_wrong_identity_capacity_and_oversized_app_before_write(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            store = ArtifactStore(root / "artifacts")
            manifest = create_usb_artifact(store, root)
            grant = {
                "operation": "provision_usb",
                "target": "paper",
                "profile_id": "heltec",
                "artifact_id": manifest["artifact_id"],
                "board_identity": "001122334455",
                "device_instance_id": fingerprint().device_instance_id,
                "model_slug": "paper",
                "hardware_revision": "1.1",
            }
            writes = []
            verifier = lambda _token: grant

            with self.assertRaises(UsbFlashError) as wrong_identity:
                flash_confirmed(manifest, fingerprint(board_identity="deadbeef0001"), grant, grant_verifier=verifier,
                                artifact_root=store.root, probe=lambda _port: fingerprint(board_identity="deadbeef0001"),
                                flash_writer=lambda *_args, **_kwargs: writes.append(True))
            self.assertEqual(wrong_identity.exception.code, "usb_identity_mismatch")

            with self.assertRaises(UsbFlashError) as wrong_capacity:
                flash_confirmed(manifest, fingerprint(flash_size=4 * 1024 * 1024), grant, grant_verifier=verifier,
                                artifact_root=store.root, probe=lambda _port: fingerprint(flash_size=4 * 1024 * 1024),
                                flash_writer=lambda *_args, **_kwargs: writes.append(True))
            self.assertEqual(wrong_capacity.exception.code, "usb_flash_capacity_mismatch")

            oversized = create_usb_artifact(store, root, b"x" * (0x330000 + 1))
            grant["artifact_id"] = oversized["artifact_id"]
            with self.assertRaises(UsbFlashError) as image_too_large:
                flash_confirmed(oversized, fingerprint(), grant, grant_verifier=verifier,
                                artifact_root=store.root, probe=lambda _port: fingerprint(),
                                flash_writer=lambda *_args, **_kwargs: writes.append(True))
            self.assertEqual(image_too_large.exception.code, "app_image_too_large")
            self.assertEqual(writes, [])

    def test_confirmed_flash_reprobes_exact_target_and_reports_interrupted_write(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            store = ArtifactStore(root / "artifacts")
            manifest = create_usb_artifact(store, root)
            expected = fingerprint()
            grant = {
                "operation": "provision_usb",
                "target": "paper",
                "profile_id": "heltec",
                "artifact_id": manifest["artifact_id"],
                "board_identity": expected.board_identity,
                "device_instance_id": expected.device_instance_id,
                "model_slug": "paper",
                "hardware_revision": "1.1",
            }
            verifier = lambda _token: grant
            changed = fingerprint(device_instance_id=r"USB\VID_303A&PID_1001\OTHER")
            with self.assertRaises(UsbFlashError) as changed_target:
                flash_confirmed(manifest, expected, grant, grant_verifier=verifier,
                                artifact_root=store.root, probe=lambda _port: changed,
                                flash_writer=lambda *_args, **_kwargs: None)
            self.assertEqual(changed_target.exception.code, "usb_device_changed")

            result = flash_confirmed(manifest, expected, grant, grant_verifier=verifier,
                                     artifact_root=store.root, probe=lambda _port: expected,
                                     flash_writer=lambda *_args, **_kwargs: (_ for _ in ()).throw(OSError("USB disconnected")))
            self.assertEqual(result.status, "failed")
            self.assertEqual(result.code, "usb_flash_interrupted")
            self.assertNotIn("USB disconnected", result.to_dict().__str__())

    def test_legacy_board_flash_needs_an_explicit_manual_model_confirmation(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            store = ArtifactStore(root / "artifacts")
            manifest = create_usb_artifact(store, root)
            legacy = fingerprint(model_slug=None, hardware_revision=None, firmware_revision=None)
            grant = {
                "operation": "provision_usb",
                "target": "paper",
                "profile_id": "heltec",
                "artifact_id": manifest["artifact_id"],
                "board_identity": legacy.board_identity,
                "device_instance_id": legacy.device_instance_id,
                "model_slug": "paper",
                "hardware_revision": "1.1",
            }
            writes = []
            verifier = lambda _token: grant

            with self.assertRaises(UsbFlashError) as unconfirmed:
                flash_confirmed(manifest, legacy, grant, grant_verifier=verifier, artifact_root=store.root,
                                probe=lambda _port: legacy, flash_writer=lambda *_args: writes.append(True))
            self.assertEqual(unconfirmed.exception.code, "usb_model_unverified")
            self.assertEqual(writes, [])

            grant["bootstrap"] = True
            grant["manual_model_confirmation"] = True
            result = flash_confirmed(manifest, legacy, grant, grant_verifier=verifier, artifact_root=store.root,
                                     probe=lambda _port: legacy, flash_writer=lambda *_args: writes.append(True))
            self.assertEqual(result.status, "completed")
            self.assertEqual(writes, [True])

    def test_usb_flash_never_downgrades_or_reflashes_the_same_revision(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            store = ArtifactStore(root / "artifacts")
            manifest = create_usb_artifact(store, root)
            writes = []

            def authorize(board):
                return {
                    "operation": "provision_usb", "target": "paper", "profile_id": "heltec",
                    "artifact_id": manifest["artifact_id"], "board_identity": board.board_identity,
                    "device_instance_id": board.device_instance_id, "model_slug": "paper",
                    "hardware_revision": "1.1", "source_firmware_revision": board.firmware_revision,
                }

            newer = fingerprint(firmware_revision="1.7.0")
            with self.assertRaises(UsbFlashError) as downgrade:
                flash_confirmed(manifest, newer, authorize(newer), grant_verifier=lambda _token: authorize(newer),
                                artifact_root=store.root, probe=lambda _port: newer,
                                flash_writer=lambda *_args: writes.append(True))
            self.assertEqual(downgrade.exception.code, "host_newer_required")

            current = fingerprint(firmware_revision="1.5.0")
            with self.assertRaises(UsbFlashError) as same_version:
                flash_confirmed(manifest, current, authorize(current), grant_verifier=lambda _token: authorize(current),
                                artifact_root=store.root, probe=lambda _port: current,
                                flash_writer=lambda *_args: writes.append(True))
            self.assertEqual(same_version.exception.code, "usb_version_current")
            self.assertEqual(writes, [])

    def test_usb_flash_requires_manual_recovery_confirmation_for_unknown_version(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            store = ArtifactStore(root / "artifacts")
            manifest = create_usb_artifact(store, root)
            board = fingerprint(firmware_revision="not-semver")
            grant = {
                "operation": "provision_usb", "target": "paper", "profile_id": "heltec",
                "artifact_id": manifest["artifact_id"], "board_identity": board.board_identity,
                "device_instance_id": board.device_instance_id, "model_slug": "paper",
                "hardware_revision": "1.1", "bootstrap": True,
                "manual_model_confirmation": False,
            }
            with self.assertRaises(UsbFlashError) as unconfirmed:
                flash_confirmed(manifest, board, grant, grant_verifier=lambda _token: grant,
                                artifact_root=store.root, probe=lambda _port: board,
                                flash_writer=lambda *_args: self.fail("unconfirmed USB write"))
            self.assertEqual(unconfirmed.exception.code, "usb_version_unknown")

            grant["manual_model_confirmation"] = True
            result = flash_confirmed(manifest, board, grant, grant_verifier=lambda _token: grant,
                                     artifact_root=store.root, probe=lambda _port: board,
                                     flash_writer=lambda *_args: None)
            self.assertEqual(result.status, "completed")

    def test_usb_flash_rejects_firmware_revision_change_after_confirmation(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            store = ArtifactStore(root / "artifacts")
            manifest = create_usb_artifact(store, root)
            confirmed = fingerprint(firmware_revision="1.4.0")
            changed = fingerprint(firmware_revision="1.4.1")
            grant = {
                "operation": "provision_usb", "target": "paper", "profile_id": "heltec",
                "artifact_id": manifest["artifact_id"], "board_identity": confirmed.board_identity,
                "device_instance_id": confirmed.device_instance_id, "model_slug": "paper",
                "hardware_revision": "1.1", "source_firmware_revision": confirmed.firmware_revision,
            }
            with self.assertRaises(UsbFlashError) as changed_version:
                flash_confirmed(manifest, confirmed, grant, grant_verifier=lambda _token: grant,
                                artifact_root=store.root, probe=lambda _port: changed,
                                flash_writer=lambda *_args: self.fail("changed target write"))
            self.assertEqual(changed_version.exception.code, "usb_firmware_changed")

    def test_esptool_writer_uses_only_manifested_offsets_and_never_erase_flash(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            images = []
            for name, offset in (("bootloader.bin", 0), ("firmware.bin", 0x10000), ("partitions.bin", 0x8000), ("otadata.bin", 0xE000)):
                path = root / name
                path.write_bytes(b"image")
                images.append({"name": name, "offset": offset})
            manifest = {"images": images}
            with patch("paper_agent.usb_worker.subprocess.run") as run:
                run.return_value.returncode = 0
                _esptool_flash_writer("COM7", manifest, root)

            args = run.call_args.args[0]
            self.assertIn("write_flash", args)
            self.assertNotIn("erase_flash", args)
            offsets = [args[index] for index, value in enumerate(args) if value in {"0x0", "0x8000", "0x10000", "0xe000"}]
            self.assertEqual(offsets, ["0x0", "0x8000", "0x10000", "0xe000"])


def _write_file(path: Path, content: bytes) -> Path:
    path.write_bytes(content)
    return path


if __name__ == "__main__":
    unittest.main()
