from __future__ import annotations

import hashlib
import hmac
import os
from pathlib import Path
import socket
import subprocess
import tempfile
import time
import unittest
from unittest.mock import patch

from paper_agent.vault_client import VaultClient, VaultSecretNotFound, rpc_signature


class VaultClientTests(unittest.TestCase):
    def test_signature_binds_method_path_time_nonce_and_body_digest(self):
        key = bytes(range(32))
        body = b'{"profile_id":"desk","kind":"api_token"}'
        timestamp, nonce = "1730000000", "one-use-nonce"
        canonical = "\n".join(("POST", "/v1/secret/get", timestamp, nonce, hashlib.sha256(body).hexdigest())).encode()
        expected = hmac.new(key, canonical, hashlib.sha256).hexdigest()
        self.assertEqual(rpc_signature(key, "POST", "/v1/secret/get", timestamp, nonce, body), expected)

    def test_rejects_non_loopback_vault_addresses(self):
        with patch.dict(os.environ, {"PAPER_AGENT_DOCKER": "0"}):
            for url in (
                "http://example.com:19002",
                "http://host.docker.internal:19002",
                "https://127.0.0.1:19002",
                "http://127.0.0.1:19002/path",
            ):
                with self.subTest(url=url), self.assertRaises(ValueError):
                    VaultClient(base_url=url, capability_file="unused")

    def test_docker_can_reach_only_the_explicit_host_gateway_alias(self):
        with patch.dict(os.environ, {"PAPER_AGENT_DOCKER": "1"}):
            client = VaultClient("http://host.docker.internal:19002", "unused")
            self.assertEqual(client.base_url, "http://host.docker.internal:19002")

    @unittest.skipUnless(os.name == "nt", "DPAPI Vault service is Windows-only")
    def test_windows_vault_round_trip_keeps_secret_out_of_the_store_file(self):
        root = Path(__file__).resolve().parents[1]
        script = root / "windows" / "credential-vault.ps1"
        powershell = Path(os.environ["SystemRoot"]) / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe"
        with tempfile.TemporaryDirectory() as folder:
            appdata = Path(folder) / "AppData" / "Roaming"
            appdata.mkdir(parents=True)
            with socket.socket() as sock:
                sock.bind(("127.0.0.1", 0))
                port = sock.getsockname()[1]
            env = dict(os.environ, APPDATA=str(appdata))
            process = subprocess.Popen(
                [str(powershell), "-NoLogo", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(script), "-Port", str(port)],
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                env=env,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            capability = appdata / "Heltec Paper Agent" / "vault.capability"
            client = VaultClient(f"http://127.0.0.1:{port}", capability)
            try:
                for _ in range(50):
                    if process.poll() is not None:
                        detail = process.stdout.read().decode("utf-8", errors="replace") if process.stdout else ""
                        self.fail(f"DPAPI Vault exited before becoming ready: {detail[-1200:]}")
                    try:
                        self.assertTrue(client.health()["ready"])
                        break
                    except Exception:
                        time.sleep(0.1)
                else:
                    self.fail("DPAPI Vault did not become ready")
                secret = "d1" * 32
                client.put_secret("heltec-test", "api_token", secret)
                client.put_secret("heltec-test", "ota_key", "e2" * 32)
                client.put_secret("heltec-test", "api_token_next", "f3" * 32)
                self.assertEqual(client.get_secret("heltec-test", "api_token"), secret)
                client.delete_secret("heltec-test", "api_token_next")
                with self.assertRaises(VaultSecretNotFound):
                    client.get_secret("heltec-test", "api_token_next")
                client.rekey_profile("heltec-test", "001122334455")
                self.assertEqual(client.get_secret("001122334455", "api_token"), secret)
                self.assertEqual(client.get_secret("heltec-test", "ota_key"), "e2" * 32)
                client.put_secret("heltec-test", "wifi_ssid", "trusted-network")
                self.assertEqual(client.get_secret("001122334455", "wifi_ssid"), "trusted-network")
                protected_store = appdata / "Heltec Paper Agent" / "credential-vault.dpapi"
                self.assertNotIn(secret.encode("ascii"), protected_store.read_bytes())
                client.delete_profile("heltec-test")
                with self.assertRaises(VaultSecretNotFound):
                    client.get_secret("heltec-test", "api_token")
                with self.assertRaises(VaultSecretNotFound):
                    client.get_secret("001122334455", "ota_key")
            finally:
                process.terminate()
                try:
                    process.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=3)
                if process.stdout:
                    process.stdout.close()


if __name__ == "__main__":
    unittest.main()
