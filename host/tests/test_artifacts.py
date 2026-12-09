from __future__ import annotations

from pathlib import Path
import tempfile
import unittest

from paper_agent.artifacts import ArtifactIntegrityError, ArtifactStore


def build_metadata(**overrides):
    value = {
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
    value.update(overrides)
    return value


class ArtifactStoreTests(unittest.TestCase):
    def test_artifact_manifest_hashes_each_image_and_uses_content_addressed_storage(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            image = root / "firmware.bin"
            image.write_bytes(b"first immutable image")
            store = ArtifactStore(root / "artifacts")

            manifest = store.create(build_metadata(), {
                "bootloader.bin": (0x0000, image),
                "firmware.bin": (0x10000, image),
            })

            self.assertEqual(len(manifest["artifact_id"]), 64)
            self.assertTrue((store.root / manifest["artifact_id"] / "manifest.json").is_file())
            self.assertEqual(store.verify(manifest["artifact_id"]), manifest)
            self.assertEqual(
                {item["name"]: (item["size"], item["sha256"]) for item in manifest["images"]},
                {"bootloader.bin": (len(b"first immutable image"), manifest["images"][0]["sha256"]),
                 "firmware.bin": (len(b"first immutable image"), manifest["images"][1]["sha256"])},
            )

    def test_existing_content_addressed_artifact_is_never_replaced_after_tampering(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            source = root / "firmware.bin"
            source.write_bytes(b"trusted image")
            store = ArtifactStore(root / "artifacts")
            manifest = store.create(build_metadata(), {"firmware.bin": (0x10000, source)})
            stored_image = store.root / manifest["artifact_id"] / "firmware.bin"
            stored_image.chmod(0o600)
            stored_image.write_bytes(b"replacement")

            with self.assertRaises(ArtifactIntegrityError):
                store.create(build_metadata(), {"firmware.bin": (0x10000, source)})

            self.assertEqual(stored_image.read_bytes(), b"replacement")

    def test_manifest_rejects_secrets_and_unsafe_image_names(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            source = root / "firmware.bin"
            source.write_bytes(b"image")
            store = ArtifactStore(root / "artifacts")

            with self.assertRaises(ValueError):
                store.create(build_metadata(ota_password="must-not-enter-manifest"), {"firmware.bin": (0x10000, source)})
            with self.assertRaises(ValueError):
                store.create(build_metadata(), {"../outside.bin": (0x10000, source)})


if __name__ == "__main__":
    unittest.main()
