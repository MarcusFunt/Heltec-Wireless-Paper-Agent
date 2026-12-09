from __future__ import annotations

import hashlib
from pathlib import Path
import subprocess
import tempfile
import unittest

from paper_agent.build_worker import BuildError, build_firmware


def fake_firmware(root: Path) -> Path:
    (root / "include").mkdir(parents=True)
    (root / "partitions").mkdir()
    (root / "platformio.ini").write_text(
        "[env:paper]\nplatform = espressif32@6.12.0\n"
        "[env:trmnl_og]\nplatform = https://github.com/pioarduino/platform-espressif32/releases/download/55.03.37/platform-espressif32.zip\n",
        encoding="utf-8",
    )
    (root / "include" / "firmware_version.h").write_text(
        '#define PAPER_AGENT_FIRMWARE_REVISION "1.5.0"\n'
        '#define PAPER_AGENT_LAYOUT_ID "paper-8mb-dual-v1"\n'
        "#define PAPER_AGENT_APP_CAPACITY_BYTES 0x330000\n",
        encoding="utf-8",
    )
    (root / "partitions" / "paper_ota_8mb.csv").write_text("nvs,data,nvs,0x9000,0x5000\n", encoding="utf-8")
    return root


class BuildWorkerTests(unittest.TestCase):
    def test_build_uses_pinned_core_and_emits_hashed_flash_images_without_uploading(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            firmware = fake_firmware(root / "firmware")
            artifact_root = root / "artifacts"
            calls = []

            def runner(args, *, cwd, env, timeout):
                calls.append((list(args), Path(cwd), env.get("PLATFORMIO_CACHE_DIR")))
                if args[-1:] == ["--version"]:
                    return subprocess.CompletedProcess(args, 0, "PlatformIO Core, version 6.2.0\n", "")
                if "run" in args:
                    output = Path(cwd) / ".pio" / "build" / "paper"
                    output.mkdir(parents=True)
                    (output / "bootloader.bin").write_bytes(b"boot")
                    (output / "partitions.bin").write_bytes(b"partition")
                    (output / "firmware.bin").write_bytes(b"app")
                    return subprocess.CompletedProcess(args, 0, "success\n", "")
                if "pkg" in args:
                    return subprocess.CompletedProcess(
                        args,
                        0,
                        "Platform espressif32 @ 6.12.0\n"
                        "framework-arduinoespressif32 @ 3.20017.241212\n"
                        "toolchain-xtensa-esp32s3 @ 12.2.0+20230208\n",
                        "",
                    )
                self.fail(f"Unexpected PlatformIO command: {args}")

            manifest = build_firmware(
                "paper",
                "512523bf25e9136eea68312c10a13b9fc621e31e",
                artifact_root,
                firmware_root=firmware,
                platformio_command=["platformio"],
                runner=runner,
            )

            self.assertEqual(manifest["target"], "paper")
            self.assertEqual(manifest["firmware_version"], "1.5.0")
            self.assertEqual(manifest["source_revision"], "512523bf25e9136eea68312c10a13b9fc621e31e")
            self.assertEqual(manifest["platformio_core"], "6.2.0")
            self.assertEqual(manifest["platform"], "espressif32@6.12.0")
            self.assertEqual(manifest["framework"], "arduino-esp32@3.20017.241212")
            self.assertEqual(manifest["toolchain"], "xtensa-esp32s3@12.2.0+20230208")
            self.assertEqual({image["offset"] for image in manifest["images"]}, {0, 0x8000, 0xE000, 0x10000})
            ota_data = next(image for image in manifest["images"] if image["name"] == "otadata.bin")
            self.assertEqual(ota_data["size"], 0x2000)
            self.assertEqual(ota_data["sha256"], hashlib.sha256(b"\xff" * 0x2000).hexdigest())
            self.assertTrue(all(image["size"] > 0 and len(image["sha256"]) == 64 for image in manifest["images"]))
            self.assertTrue(any("run" in args for args, _, _ in calls))
            self.assertFalse(any("upload" in args for args, _, _ in calls))
            self.assertTrue(all(cache == str(root / "build-cache" / "platformio-cache") for _, _, cache in calls))

    def test_builder_rejects_an_unpinned_platformio_core(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            firmware = fake_firmware(root / "firmware")

            def runner(args, *, cwd, env, timeout):
                return subprocess.CompletedProcess(args, 0, "PlatformIO Core, version 6.1.15\n", "")

            with self.assertRaises(BuildError) as raised:
                build_firmware(
                    "paper",
                    "512523bf25e9136eea68312c10a13b9fc621e31e",
                    root / "artifacts",
                    firmware_root=firmware,
                    platformio_command=["platformio"],
                    runner=runner,
                )
            self.assertEqual(raised.exception.code, "platformio_core_mismatch")


if __name__ == "__main__":
    unittest.main()
