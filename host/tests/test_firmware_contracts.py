from __future__ import annotations

import unittest

from paper_agent.firmware_contracts import (
    BrowserRequestError,
    compare_versions,
    host_origin,
    validate_browser_request,
    validate_artifact_manifest,
    validate_job_envelope,
)


class SemVerTests(unittest.TestCase):
    def test_orders_numeric_prerelease_identifiers_and_release_after_prerelease(self):
        self.assertLess(compare_versions("1.0.0-alpha.2", "1.0.0-alpha.10"), 0)
        self.assertLess(compare_versions("1.0.0-alpha.10", "1.0.0"), 0)
        self.assertGreater(compare_versions("1.0.0", "1.0.0-rc.2"), 0)

    def test_ignores_build_metadata_for_precedence(self):
        self.assertEqual(compare_versions("2.1.0+build.7", "2.1.0+other"), 0)

    def test_rejects_unknown_or_malformed_versions(self):
        for value in (None, "", "v1.2.3", "1.2", "01.2.3", "1.2.3-01"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                compare_versions(value, "1.2.3")


class BrowserRequestContractTests(unittest.TestCase):
    def test_accepts_only_loopback_host_on_studio_port(self):
        self.assertEqual(host_origin("localhost:8765", 8765), "http://localhost:8765")
        self.assertEqual(host_origin("127.0.0.1:8765", 8765), "http://127.0.0.1:8765")
        for host in ("example.com:8765", "localhost:8766", "localhost:8765.evil"):
            with self.subTest(host=host), self.assertRaises(ValueError):
                host_origin(host, 8765)

    def test_requires_exact_origin_auth_and_csrf_for_writes(self):
        good = {
            "Origin": "http://127.0.0.1:8765",
            "Sec-Fetch-Site": "same-origin",
            "X-Studio-Token": "session-token",
            "X-Studio-CSRF": "page-csrf",
        }
        validate_browser_request(
            good, "http://127.0.0.1:8765", True,
            studio_token="session-token", csrf_token="page-csrf",
        )
        bad_cases = (
            ({**good, "Origin": "http://evil.example"}, "Origin"),
            ({**good, "Sec-Fetch-Site": "cross-site"}, "cross-site"),
            ({**good, "X-Studio-Token": "wrong"}, "authorized"),
            ({**good, "X-Studio-CSRF": "wrong"}, "CSRF"),
            ({k: v for k, v in good.items() if k != "Origin"}, "Origin"),
        )
        for headers, _message in bad_cases:
            with self.subTest(headers=headers), self.assertRaises(BrowserRequestError):
                validate_browser_request(
                    headers, "http://127.0.0.1:8765", True,
                    studio_token="session-token", csrf_token="page-csrf",
                )

    def test_allows_authenticated_same_origin_safe_fetch_without_origin_header(self):
        # Browsers omit Origin on same-origin GET fetches, but send Fetch Metadata.
        headers = {
            "Sec-Fetch-Site": "same-origin",
            "X-Studio-Token": "session-token",
        }
        validate_browser_request(
            headers, "http://127.0.0.1:8765", False,
            studio_token="session-token",
        )

    def test_safe_fetch_without_origin_requires_same_origin_metadata_or_referer(self):
        good_referer = {
            "Referer": "http://127.0.0.1:8765/studio/",
            "X-Studio-Token": "session-token",
        }
        validate_browser_request(
            good_referer, "http://127.0.0.1:8765", False,
            studio_token="session-token",
        )
        for headers in (
            {"Sec-Fetch-Site": "cross-site", "X-Studio-Token": "session-token"},
            {"Referer": "http://evil.example/", "X-Studio-Token": "session-token"},
            {"X-Studio-Token": "session-token"},
        ):
            with self.subTest(headers=headers), self.assertRaises(BrowserRequestError):
                validate_browser_request(
                    headers, "http://127.0.0.1:8765", False,
                    studio_token="session-token",
                )


class WorkerContractTests(unittest.TestCase):
    def test_job_envelope_rejects_secret_fields(self):
        envelope = {
            "schema_version": 1,
            "job_id": "4e62de1c-9190-4b67-8cb5-b09dd04a9ef4",
            "operation": "build",
            "target": "paper",
            "profile_id": None,
            "parameters": {"wifi_password": "must-not-cross-ipc"},
        }
        with self.assertRaises(ValueError):
            validate_job_envelope(envelope)

    def test_artifact_manifest_rejects_path_traversal_and_bad_digest(self):
        manifest = {
            "schema_version": 1,
            "artifact_id": "a" * 64,
            "target": "paper",
            "firmware_version": "0.3.4",
            "model": "heltec-wireless-paper-v1.1",
            "hardware_revision": "1.1",
            "layout_id": "paper-8mb-dual-v1",
            "images": [{"name": "../bootloader.bin", "offset": 4096, "size": 1, "sha256": "z" * 64}],
        }
        with self.assertRaises(ValueError):
            validate_artifact_manifest(manifest)


if __name__ == "__main__":
    unittest.main()
