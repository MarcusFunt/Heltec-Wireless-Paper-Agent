import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from paper_agent.studio_instances import build_info, decide_instance


class StudioInstancePolicyTests(unittest.TestCase):
    def test_same_code_is_reported_as_duplicate(self):
        build = {"app_version": "0.3.3", "build_id": "same", "built_at_ns": 100}
        self.assertEqual(decide_instance(build, build), "duplicate")

    def test_newer_application_version_replaces_older_instance(self):
        self.assertEqual(
            decide_instance(
                {"app_version": "0.4.0", "build_id": "new", "built_at_ns": 200},
                {"app_version": "0.3.3", "build_id": "old", "built_at_ns": 100},
            ),
            "replace",
        )

    def test_older_application_version_is_blocked_by_newer_instance(self):
        self.assertEqual(
            decide_instance(
                {"app_version": "0.3.2", "build_id": "old", "built_at_ns": 200},
                {"app_version": "0.3.3", "build_id": "new", "built_at_ns": 100},
            ),
            "blocked",
        )

    def test_same_release_uses_build_time_to_order_different_code(self):
        candidate = {"app_version": "0.3.3", "build_id": "new", "built_at_ns": 200}
        existing = {"app_version": "0.3.3", "build_id": "old", "built_at_ns": 100}
        self.assertEqual(decide_instance(candidate, existing), "replace")
        self.assertEqual(decide_instance(existing, candidate), "blocked")

    def test_different_builds_with_equal_timestamp_are_not_automatically_replaced(self):
        candidate = {"app_version": "0.3.3", "build_id": "new", "built_at_ns": 100}
        existing = {"app_version": "0.3.3", "build_id": "old", "built_at_ns": 100}
        self.assertEqual(decide_instance(candidate, existing), "blocked")

    def test_malformed_version_is_not_used_to_close_an_instance(self):
        candidate = {"app_version": "latest", "build_id": "new", "built_at_ns": 200}
        existing = {"app_version": "0.3.3", "build_id": "old", "built_at_ns": 100}
        self.assertEqual(decide_instance(candidate, existing), "blocked")

    def test_build_info_hashes_source_and_reads_package_version(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            package = root / "paper_agent"
            package.mkdir()
            (root / "pyproject.toml").write_text('[project]\nname="paper-agent"\nversion="1.2.3"\n', encoding="utf-8")
            (package / "studio.py").write_text("VERSION=1\n", encoding="utf-8")
            first = build_info(package_dir=package, metadata_file=root / "pyproject.toml")
            (package / "studio.py").write_text("VERSION=2\n", encoding="utf-8")
            second = build_info(package_dir=package, metadata_file=root / "pyproject.toml")
        self.assertEqual(first["app_version"], "1.2.3")
        self.assertNotEqual(first["build_id"], second["build_id"])

    def test_build_id_is_stable_across_source_and_installed_package_paths(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "checkout" / "paper_agent"
            installed = root / "site-packages" / "paper_agent"
            source.mkdir(parents=True)
            installed.mkdir(parents=True)
            (source / "studio.py").write_text("VERSION=1\n", encoding="utf-8")
            (installed / "studio.py").write_text("VERSION=1\n", encoding="utf-8")
            (source.parent / "pyproject.toml").write_text(
                '[project]\nname="heltec-paper-agent"\nversion="0.3.3"\n', encoding="utf-8"
            )
            source_info = build_info(package_dir=source, metadata_file=source.parent / "pyproject.toml")
            with patch("paper_agent.studio_instances.distribution_version", return_value="0.3.3"):
                installed_info = build_info(package_dir=installed, metadata_file=root / "missing-pyproject.toml")
        self.assertEqual(source_info["app_version"], "0.3.3")
        self.assertEqual(installed_info["app_version"], "0.3.3")
        self.assertEqual(source_info["build_id"], installed_info["build_id"])


if __name__ == "__main__":
    unittest.main()
