from __future__ import annotations

from pathlib import Path
import os
import shutil
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).parents[1]


class OtaPolicyBinaryTests(unittest.TestCase):
    def test_native_ota_policy_vectors_and_state_transitions(self):
        compiler = shutil.which("g++")
        if not compiler:
            self.skipTest("g++ is not installed; PlatformIO builds still compile the board policy header")
        compiler_root = Path(compiler).anchor
        if os.name == "nt" and compiler_root and shutil.disk_usage(compiler_root).free < 64 * 1024 * 1024:
            self.skipTest("The native compiler is on a full volume; both ESP32 target builds compile this policy header")
        temporary_root = os.environ.get("PAPER_AGENT_TEST_TEMP")
        with tempfile.TemporaryDirectory(dir=temporary_root) as folder:
            compiler_probe = Path(folder) / "compiler_probe.cpp"
            compiler_probe.write_text("int main() { return 0; }\n", encoding="utf-8")
            compiler_probe_executable = Path(folder) / "compiler_probe.exe"
            probe_result = subprocess.run(
                [compiler, str(compiler_probe), "-o", str(compiler_probe_executable)],
                capture_output=True,
                text=True,
                check=False,
                timeout=30,
            )
            if probe_result.returncode != 0:
                self.skipTest("g++ is present but cannot compile a trivial program on this host; PlatformIO builds still compile the board policy header")
            executable = Path(folder) / "ota_policy_test.exe"
            test_environment = os.environ.copy()
            test_environment["TMP"] = folder
            test_environment["TEMP"] = folder
            test_environment["TMPDIR"] = folder
            compile_result = subprocess.run(
                [compiler, "-std=c++11", f"-I{ROOT / 'include'}", str(ROOT / "tests" / "ota_policy_test.cpp"), "-o", str(executable)],
                capture_output=True,
                text=True,
                env=test_environment,
                check=False,
                timeout=60,
            )
            self.assertEqual(compile_result.returncode, 0, compile_result.stdout + compile_result.stderr)
            run_result = subprocess.run([str(executable)], capture_output=True, text=True, env=test_environment, check=False, timeout=10)
            self.assertEqual(run_result.returncode, 0, run_result.stdout + run_result.stderr)
            self.assertIn("OTA canonical encoding", run_result.stdout)


if __name__ == "__main__":
    unittest.main()
