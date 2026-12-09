from __future__ import annotations

import hashlib
import hmac
import unittest

from paper_agent.ota_protocol import canonical_ota_message, derive_ota_key, make_ota_proof


class OtaProtocolTests(unittest.TestCase):
    def test_chosen_password_uses_board_specific_pbkdf2_key(self):
        salt = bytes(range(16))
        first = derive_ota_key("a secure chosen password", "112233445566", salt)
        self.assertEqual(len(first), 32)
        self.assertEqual(first, derive_ota_key("a secure chosen password", "112233445566", salt))
        self.assertNotEqual(first, derive_ota_key("a secure chosen password", "112233445567", salt))
        self.assertNotEqual(first, derive_ota_key("a secure chosen password", "112233445566", bytes(reversed(range(16)))))
        with self.assertRaises(ValueError):
            derive_ota_key("short", "112233445566", salt)
        with self.assertRaises(ValueError):
            derive_ota_key("12345678901234", "112233445566", salt)
        with self.assertRaises(ValueError):
            derive_ota_key("a secure chosen password", "112233445566", b"short")

    def setUp(self):
        self.nonce = bytes(range(16))
        self.digest = bytes(range(16, 48))
        self.mac = bytes.fromhex("aabbccddeeff")
        self.fields = {
            "nonce": self.nonce,
            "image_sha256": self.digest,
            "efuse_mac": self.mac,
            "model_slug": "paper",
            "hardware_revision": "1.1",
            "target_semver": "1.6.0-rc.1",
            "layout_id": "paper-8mb-dual-v1",
        }

    def test_canonical_message_matches_protocol_byte_vector(self):
        expected = (
            b"PAPER-OTA\x00\x01"
            + self.nonce
            + self.digest
            + self.mac
            + b"\x00\x05paper"
            + b"\x00\x031.1"
            + b"\x00\x0a1.6.0-rc.1"
            + b"\x00\x11paper-8mb-dual-v1"
        )
        self.assertEqual(canonical_ota_message(**self.fields), expected)

    def test_proof_is_hmac_sha256_over_the_canonical_message(self):
        key = bytes(range(32))
        message = canonical_ota_message(**self.fields)
        self.assertEqual(make_ota_proof(key, **self.fields), hmac.new(key, message, hashlib.sha256).hexdigest())
        self.assertEqual(len(make_ota_proof(key, **self.fields)), 64)

    def test_identity_digest_and_target_substitution_change_proof(self):
        key = bytes(range(32))
        original = make_ota_proof(key, **self.fields)
        for field, value in (
            ("efuse_mac", bytes.fromhex("aabbccddeefe")),
            ("model_slug", "trmnl_og"),
            ("hardware_revision", "og"),
            ("image_sha256", bytes(reversed(range(32)))),
            ("target_semver", "1.6.1"),
            ("layout_id", "other-layout"),
        ):
            changed = dict(self.fields)
            changed[field] = value
            with self.subTest(field=field):
                self.assertNotEqual(make_ota_proof(key, **changed), original)

    def test_semver_rejects_unknown_prerelease_and_build_metadata_forms(self):
        key = bytes(range(32))
        for version in ("v1.2.3", "01.2.3", "1.2", "1.2.3+build.4", "1.2.3-rc..1", "1.2.3-01"):
            changed = dict(self.fields, target_semver=version)
            with self.subTest(version=version), self.assertRaises(ValueError):
                canonical_ota_message(**changed)
            with self.subTest(proof_version=version), self.assertRaises(ValueError):
                make_ota_proof(key, **changed)


if __name__ == "__main__":
    unittest.main()
