import http.client
import io
import json
import os
import subprocess
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, redirect_stdout
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import tempfile
import threading
import time
import urllib.error
import urllib.request
import unittest
from unittest.mock import patch

from paper_agent import config, design, mcp_server, store, studio, vault_client
from paper_agent.cli import _parser, main as cli_main, run
from paper_agent.device import Device, DeviceError, DeviceOfflineError
from paper_agent.design import default_design, render_design, resize_design
from paper_agent.locking import display_lock
from paper_agent.render import render_blank, render_notification, render_todos
from paper_agent.store import Store


@contextmanager
def temporary_env(**values):
    previous = {key: os.environ.get(key) for key in values}
    previous_vault = vault_client.set_client_for_testing(MemoryCredentialVault())
    for key, value in values.items():
        if value is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = value
    try:
        yield
    finally:
        for key, value in previous.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        vault_client.set_client_for_testing(previous_vault)


class MemoryCredentialVault:
    def __init__(self):
        self.values = {}
        self.aliases = {}

    def _owner(self, profile_id):
        seen = set()
        while profile_id in self.aliases and profile_id not in seen:
            seen.add(profile_id)
            profile_id = self.aliases[profile_id]
        return profile_id

    def get_secret(self, profile_id, kind):
        key = (self._owner(profile_id), kind)
        if key not in self.values:
            raise vault_client.VaultSecretNotFound("Credential is not stored in the test vault.")
        return self.values[key]

    def put_secret(self, profile_id, kind, value):
        self.values[(self._owner(profile_id), kind)] = value

    def rekey_profile(self, old_profile_id, new_profile_id):
        old_owner = self._owner(old_profile_id)
        new_owner = self._owner(new_profile_id)
        if old_owner == new_owner:
            return
        for key, value in list(self.values.items()):
            if key[0] != old_owner:
                continue
            replacement = (new_owner, key[1])
            if replacement in self.values and self.values[replacement] != value:
                raise RuntimeError("Conflicting test Vault values")
            self.values[replacement] = value
            del self.values[key]
        for alias, owner in list(self.aliases.items()):
            if owner == old_owner:
                self.aliases[alias] = new_owner
        self.aliases[old_profile_id] = new_owner

    def delete_profile(self, profile_id):
        owner = self._owner(profile_id)
        self.values = {key: value for key, value in self.values.items() if key[0] not in {profile_id, owner}}
        self.aliases = {
            alias: target for alias, target in self.aliases.items()
            if alias != profile_id and target not in {profile_id, owner}
        }

    def health(self):
        return {"ready": True}


def studio_headers(server, *, write=False, extra=None):
    headers = {
        "Origin": f"http://127.0.0.1:{server.server_port}",
        "Sec-Fetch-Site": "same-origin",
        "X-Studio-Token": server.studio_token,
    }
    if write:
        headers["X-Studio-CSRF"] = server.issue_page_csrf()
    if extra:
        headers.update(extra)
    return headers


class ConfigTests(unittest.TestCase):
    def test_saves_validated_credentials_with_private_permissions(self):
        with tempfile.TemporaryDirectory() as folder, temporary_env(
            PAPER_AGENT_CONFIG_DIR=folder,
            XDG_CONFIG_HOME=folder,
        ):
            path = config.save_settings("http://192.168.1.50/", "AB" * 32)
            saved = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(saved["version"], 3)
            self.assertEqual(saved["devices"][0]["url"], "http://192.168.1.50")
            self.assertNotIn("api_token", saved["devices"][0])
            self.assertEqual(config.api_token(saved["devices"][0]["id"]), "ab" * 32)
            if os.name != "nt":
                self.assertEqual(path.stat().st_mode & 0o777, 0o600)

    def test_rejects_malformed_url_and_token(self):
        for url in ("", "file:///tmp/x", "http://board/path", "http://board/?x=1"):
            with self.subTest(url=url), self.assertRaises(ValueError):
                config.validate_url(url)
        for token in ("", "x" * 64, "ab" * 31, "ab " * 21):
            with self.subTest(token=token), self.assertRaises(ValueError):
                config.validate_token(token)

    def test_legacy_config_migrates_secrets_and_leaves_no_plaintext_backup(self):
        legacy = {"board_url": "http://192.168.1.50", "api_token": "ab" * 32}
        with tempfile.TemporaryDirectory() as folder, temporary_env(
            PAPER_AGENT_CONFIG_DIR=folder,
            PAPER_AGENT_URL=None,
            PAPER_AGENT_TOKEN=None,
        ):
            path = Path(folder) / "config.json"
            path.write_text(json.dumps(legacy), encoding="utf-8")

            profiles = config.list_profiles()
            migrated = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(len(profiles), 1)
            self.assertEqual(profiles[0]["name"], "Current display")
            self.assertEqual(profiles[0]["url"], legacy["board_url"])
            self.assertNotIn("api_token", profiles[0])
            self.assertNotIn("api_token", config.get_profile(profiles[0]["id"]))
            self.assertEqual(config.api_token(profiles[0]["id"]), legacy["api_token"])
            self.assertEqual(migrated["version"], 3)
            self.assertEqual(migrated["devices"][0]["id"], profiles[0]["id"])
            self.assertNotIn(legacy["api_token"], path.read_text(encoding="utf-8"))
            for candidate in Path(folder).rglob("*"):
                if candidate.is_file():
                    self.assertNotIn(legacy["api_token"], candidate.read_text(encoding="utf-8", errors="ignore"))

    def test_multi_profile_legacy_config_moves_each_token_to_the_vault(self):
        tokens = {"heltec-panel": "ab" * 32, "trmnl-panel": "cd" * 32}
        legacy = {
            "version": 2,
            "devices": [
                {"id": device_id, "name": name, "url": url, "api_token": token}
                for (device_id, token), (name, url) in zip(
                    tokens.items(),
                    (("Heltec", "http://192.168.1.50"), ("TRMNL", "http://192.168.1.51")),
                )
            ],
            "active_device_id": "heltec-panel",
            "default_device_id": "trmnl-panel",
        }
        with tempfile.TemporaryDirectory() as folder, temporary_env(
            PAPER_AGENT_CONFIG_DIR=folder,
            PAPER_AGENT_URL=None,
            PAPER_AGENT_TOKEN=None,
        ):
            path = Path(folder) / "config.json"
            path.write_text(json.dumps(legacy), encoding="utf-8")
            profiles = config.list_profiles()
            self.assertEqual({profile["id"] for profile in profiles}, set(tokens))
            self.assertEqual(config.current_profile_id(), "heltec-panel")
            self.assertEqual(config.default_profile_id(), "trmnl-panel")
            for device_id, token in tokens.items():
                self.assertEqual(config.api_token(device_id), token)
                self.assertNotIn("api_token", config.get_profile(device_id))
            migrated = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(migrated["version"], 3)
            self.assertNotIn("api_token", path.read_text(encoding="utf-8"))

    def test_profiles_keep_status_and_default_selection_without_exposing_tokens(self):
        with tempfile.TemporaryDirectory() as folder, temporary_env(
            PAPER_AGENT_CONFIG_DIR=folder,
            PAPER_AGENT_URL=None,
            PAPER_AGENT_TOKEN=None,
        ):
            heltec = config.add_profile("Heltec", "http://192.168.1.50", "ab" * 32)
            trmnl = config.add_profile("TRMNL", "http://192.168.1.51", "cd" * 32)
            config.update_profile_status(trmnl["id"], {
                "device_id": "001122334455",
                "width": 800,
                "height": 480,
                "board_model": "TRMNL 7.5 OG",
                "model_slug": "trmnl_og",
                "hardware_revision": "og",
                "firmware": "0.3.3",
                "firmware_revision": "1.5.0",
                "ota_protocol": 1,
                "layout_id": "paper-8mb-dual-v1",
                "app_capacity": 0x330000,
            })
            config.set_default_profile(trmnl["id"])
            config.select_profile(heltec["id"])

            public = config.public_settings()
            trmnl_public = next(item for item in public["devices"] if item["id"] == trmnl["id"])

            self.assertEqual(public["default_device_id"], trmnl["id"])
            self.assertEqual(public["active_device_id"], heltec["id"])
            self.assertEqual((trmnl_public["width"], trmnl_public["height"]), (800, 480))
            self.assertEqual(trmnl_public["model"], "TRMNL 7.5 OG")
            self.assertEqual(trmnl_public["board_identity"], "001122334455")
            self.assertEqual(trmnl_public["model_slug"], "trmnl_og")
            self.assertEqual(trmnl_public["hardware_revision"], "og")
            self.assertEqual(trmnl_public["firmware_revision"], "1.5.0")
            self.assertEqual(trmnl_public["ota_protocol"], 1)
            self.assertEqual(trmnl_public["layout_id"], "paper-8mb-dual-v1")
            self.assertEqual(trmnl_public["app_capacity"], 0x330000)
            self.assertEqual(trmnl_public["firmware"], "0.3.3")
            self.assertNotIn("api_token", json.dumps(public))
            self.assertNotIn("api_token", config.get_profile(trmnl["id"]))
            self.assertEqual(config.api_token(trmnl["id"]), "cd" * 32)

    def test_usb_enrollment_binds_profile_to_unique_efuse_identity(self):
        with tempfile.TemporaryDirectory() as folder, temporary_env(
            PAPER_AGENT_CONFIG_DIR=folder,
            PAPER_AGENT_URL=None,
            PAPER_AGENT_TOKEN=None,
        ):
            heltec = config.add_profile("Heltec", "http://192.168.1.50", "ab" * 32)
            trmnl = config.add_profile("TRMNL", "http://192.168.1.51", "cd" * 32)
            identity = "a1b2c3d4e5f6"

            bound = config.bind_board_identity(heltec["id"], identity)

            self.assertEqual(bound["board_identity"], identity)
            self.assertEqual(config.get_profile(heltec["id"])["board_identity"], identity)
            self.assertEqual(config.credential_owner_id(heltec["id"]), identity)
            self.assertEqual(config.api_token(heltec["id"]), "ab" * 32)
            self.assertNotIn("api_token", json.dumps(config.public_settings()))
            with self.assertRaises(ValueError):
                config.bind_board_identity(heltec["id"], "001122334455")
            with self.assertRaises(ValueError):
                config.bind_board_identity(trmnl["id"], identity)
            with self.assertRaises(ValueError):
                config.bind_board_identity(trmnl["id"], "not-a-mac")

    def test_legacy_migration_resumes_after_each_checkpoint_without_plaintext_files(self):
        checkpoints = ("journal_created", "backup_verified", "credentials_verified", "metadata_written", "plaintext_removed")
        for checkpoint in checkpoints:
            with self.subTest(checkpoint=checkpoint), tempfile.TemporaryDirectory() as folder, temporary_env(
                PAPER_AGENT_CONFIG_DIR=folder,
                PAPER_AGENT_URL=None,
                PAPER_AGENT_TOKEN=None,
            ):
                token = "ab" * 32
                config_file = Path(folder) / "config.json"
                config_file.write_text(json.dumps({"board_url": "http://192.168.1.50", "api_token": token}), encoding="utf-8")
                interrupted = False

                def stop_at_checkpoint(current):
                    nonlocal interrupted
                    if current == checkpoint and not interrupted:
                        interrupted = True
                        raise RuntimeError("simulated migration interruption")

                with patch.object(config, "_migration_hook", stop_at_checkpoint, create=True):
                    with self.assertRaises(RuntimeError):
                        config.public_settings()
                with patch.object(config, "_migration_hook", None, create=True):
                    profiles = config.list_profiles()
                    self.assertEqual(len(profiles), 1)
                    self.assertEqual(config.api_token(profiles[0]["id"]), token)
                self.assertNotIn(token, config_file.read_text(encoding="utf-8"))
                for candidate in Path(folder).rglob("*"):
                    if candidate.is_file():
                        self.assertNotIn(token, candidate.read_text(encoding="utf-8", errors="ignore"))


class StoreTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.folder = Path(self.temp.name)
        self.env = temporary_env(
            PAPER_AGENT_DATA_DIR=str(self.folder / "data"),
            XDG_DATA_HOME=str(self.folder / "data"),
        )
        self.env.__enter__()
        self.addCleanup(self.env.__exit__, None, None, None)
        self.path = self.folder / "state.sqlite3"
        self.db = Store(self.path)
        self.addCleanup(self.db.close)

    def test_todo_lifecycle_and_notification_deduplication(self):
        first = self.db.add_todo("  check panel  ")
        self.assertEqual(self.db.todos()[0]["text"], "check panel")
        self.assertTrue(self.db.complete_todo(first))
        self.assertEqual(self.db.todos(), [])
        self.assertEqual(len(self.db.todos(include_done=True)), 1)
        self.assertTrue(self.db.remove_todo(first))
        self.assertFalse(self.db.remove_todo(first))

        note1 = self.db.add_notification("first", "body", 1, None, "stable-key")
        note2 = self.db.add_notification("updated", "new body", 2, 60, "stable-key")
        self.assertEqual(note1["id"], note2["id"])
        self.assertEqual(len(self.db.active_notifications()), 1)
        self.assertEqual(self.db.active_notifications()[0]["title"], "updated")

    def test_expired_notification_is_not_active(self):
        with patch("paper_agent.store.time.time", return_value=100):
            self.db.add_notification("temporary", "", 1, 10, None)
        with patch("paper_agent.store.time.time", return_value=111):
            self.assertEqual(self.db.active_notifications(), [])

    def test_concurrent_dedupe_writes_share_one_notification(self):
        self.db.close()

        def update(index):
            connection = Store(self.path)
            try:
                return connection.add_notification(f"note {index}", "", 1, None, "one-key")["id"]
            finally:
                connection.close()

        with ThreadPoolExecutor(max_workers=6) as pool:
            ids = list(pool.map(update, range(12)))
        self.assertEqual(len(set(ids)), 1)
        self.db = Store(self.path)
        self.addCleanup(self.db.close)
        self.assertEqual(len(self.db.active_notifications()), 1)


class RenderTests(unittest.TestCase):
    @staticmethod
    def _row_has_ink(frame, width, row):
        stride = (width + 7) // 8
        return any(frame[row * stride + x // 8] & (0x80 >> (x % 8)) for x in range(width))

    def test_task_overflow_reserves_nonoverlapping_footer(self):
        frame = render_todos([{"id": i, "text": f"task {i}"} for i in range(1, 8)])
        self.assertEqual(len(frame), 3904)
        self.assertFalse(any(self._row_has_ink(frame, 250, y) for y in range(96, 108)))
        self.assertTrue(any(self._row_has_ink(frame, 250, y) for y in range(108, 122)))

    def test_blank_frame_has_expected_size_and_polarity(self):
        self.assertEqual(render_blank(), bytes(3904))
        self.assertEqual(len(render_blank(160, 80)), 1600)

    def test_task_and_notification_render_for_trmnl_geometry(self):
        tasks = [{"id": i, "text": f"task {i}"} for i in range(1, 15)]
        notification = {"id": "abc123", "title": "Agent needs a decision", "body": "Please review the new dashboard design and choose a layout.", "priority": 2}
        self.assertEqual(len(render_todos(tasks, 800, 480)), 48000)
        self.assertEqual(len(render_notification(notification, 1, 800, 480)), 48000)


class DesignTests(unittest.TestCase):
    def test_resize_preserves_aspect_and_renders_target_frame(self):
        design = default_design()
        design["revision"] = 4
        design["layers"] = [
            {"type": "rect", "x": 10, "y": 12, "width": 30, "height": 20, "fill": False},
            {"type": "text", "x": 20, "y": 8, "text": "Status", "size": 2},
        ]
        resized = resize_design(design, 800, 480)
        self.assertEqual((resized["width"], resized["height"], resized["revision"]), (800, 480, 4))
        self.assertEqual((resized["layers"][0]["x"], resized["layers"][0]["y"]), (32, 83))
        self.assertEqual((resized["layers"][0]["width"], resized["layers"][0]["height"]), (96, 64))
        self.assertEqual(resized["layers"][1]["size"], 11)
        frame, preview = render_design(resized)
        self.assertEqual(len(frame), 48000)
        self.assertTrue(preview.startswith(b"\x89PNG"))

    def test_designs_keep_independent_revisions_and_migrate_the_current_design(self):
        with tempfile.TemporaryDirectory() as folder, temporary_env(
            PAPER_AGENT_CONFIG_DIR=folder + "/config",
            PAPER_AGENT_DATA_DIR=folder + "/data",
            PAPER_AGENT_URL=None,
            PAPER_AGENT_TOKEN=None,
            XDG_CONFIG_HOME=folder + "/config",
            XDG_DATA_HOME=folder + "/data",
        ):
            old_path = Path(folder) / "data" / "studio-design.json"
            old_path.parent.mkdir(parents=True)
            old_design = {
                "width": 250,
                "height": 122,
                "background": "white",
                "layers": [{"type": "text", "x": 4, "y": 5, "text": "Heltec", "size": 2}],
                "revision": 9,
            }
            old_path.write_text(json.dumps(old_design), encoding="utf-8")
            heltec = config.add_profile("Heltec", "http://192.168.1.50", "ab" * 32)
            trmnl = config.add_profile("TRMNL", "http://192.168.1.51", "cd" * 32)
            config.update_profile_status(trmnl["id"], {"width": 800, "height": 480})

            preserved = design.read_design(heltec["id"])
            first = design.save_design(preserved, expected_revision=9, device_id=heltec["id"])
            second = design.read_design(trmnl["id"])
            second["layers"].append({"type": "text", "x": 10, "y": 10, "text": "TRMNL", "size": 2})
            second = design.save_design(second, expected_revision=0, device_id=trmnl["id"])

            self.assertEqual(first["revision"], 10)
            self.assertEqual((second["width"], second["height"], second["revision"]), (800, 480, 1))
            self.assertEqual(design.read_design(heltec["id"])["revision"], 10)
            self.assertEqual(design.read_design(trmnl["id"])["revision"], 1)
            self.assertTrue(old_path.exists(), "legacy design remains as a recoverable copy")

    def test_cross_device_design_reuse_requires_an_explicit_mode(self):
        with tempfile.TemporaryDirectory() as folder, temporary_env(
            PAPER_AGENT_CONFIG_DIR=folder + "/config",
            PAPER_AGENT_DATA_DIR=folder + "/data",
            PAPER_AGENT_URL=None,
            PAPER_AGENT_TOKEN=None,
            XDG_CONFIG_HOME=folder + "/config",
            XDG_DATA_HOME=folder + "/data",
        ):
            source = config.add_profile("Heltec", "http://192.168.1.50", "ab" * 32)
            target = config.add_profile("TRMNL", "http://192.168.1.51", "cd" * 32)
            config.update_profile_status(target["id"], {"width": 800, "height": 480})
            source_design = design.default_design()
            source_design["layers"] = [{"type": "rect", "x": 10, "y": 12, "width": 30, "height": 20}]
            design.save_design(source_design, expected_revision=0, device_id=source["id"])

            with self.assertRaisesRegex(design.DesignError, "mode"):
                design.initialize_design(target["id"], "automatic", source["id"])
            copied = design.initialize_design(target["id"], "copy", source["id"])
            self.assertEqual((copied["width"], copied["height"]), (250, 122))

            blank_target = config.add_profile("Blank target", "http://192.168.1.52", "ef" * 32)
            config.update_profile_status(blank_target["id"], {"width": 800, "height": 480})
            fitted = design.initialize_design(blank_target["id"], "fit", source["id"])
            self.assertEqual((fitted["width"], fitted["height"]), (800, 480))
            blank = config.add_profile("Blank", "http://192.168.1.53", "12" * 32)
            config.update_profile_status(blank["id"], {"width": 800, "height": 480})
            empty = design.initialize_design(blank["id"], "blank")
            self.assertEqual((empty["width"], empty["height"], empty["layers"]), (800, 480, []))


class DeviceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        class Handler(BaseHTTPRequestHandler):
            requests = []
            fail_job = False
            width = 250
            height = 122
            frame_bytes = 3904

            def log_message(self, *_):
                pass

            def _send(self, code, payload, content_type="application/json"):
                body = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
                self.send_response(code)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                self.__class__.requests.append((self.command, self.path, self.headers.get("Authorization"), b"", self.headers.get("X-Paper-Device-ID")))
                if self.headers.get("Authorization") != "Bearer " + "a" * 64:
                    return self._send(401, {"error": "unauthorized"})
                if self.path == "/api/status":
                    job = 8 if self.__class__.fail_job else 7
                    return self._send(200, {
                        "width": self.__class__.width, "height": self.__class__.height, "frame_bytes": self.__class__.frame_bytes,
                        "completed_job": job, "failed_job": job if self.__class__.fail_job else 0,
                        "busy": False, "display_error": self.__class__.fail_job,
                        "device": "fixture", "ip": "127.0.0.1",
                    })
                return self._send(404, {"error": "not found"})

            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                body = self.rfile.read(length)
                self.__class__.requests.append((self.command, self.path, self.headers.get("Authorization"), body, self.headers.get("X-Paper-Device-ID")))
                if self.headers.get("Authorization") != "Bearer " + "a" * 64:
                    return self._send(401, {"error": "unauthorized"})
                if self.path == "/api/frame":
                    return self._send(202, {"accepted": True, "job": 8 if self.__class__.fail_job else 7})
                return self._send(404, {"error": "not found"})

        cls.handler = Handler
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.base_url = f"http://127.0.0.1:{cls.server.server_port}"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=3)

    def setUp(self):
        self.handler.requests.clear()
        self.handler.fail_job = False
        self.handler.width = 250
        self.handler.height = 122
        self.handler.frame_bytes = 3904

    def test_auth_header_and_proxy_bypass(self):
        device = Device(self.base_url, "a" * 64)
        with temporary_env(HTTP_PROXY="http://127.0.0.1:1", http_proxy="http://127.0.0.1:1", NO_PROXY="", no_proxy=""):
            status = device.status()
        self.assertEqual(status["frame_bytes"], 3904)
        self.assertTrue(self.handler.requests)
        self.assertTrue(all(request[2] == "Bearer " + "a" * 64 for request in self.handler.requests))

    def test_device_requests_carry_the_selected_profile_id(self):
        Device(self.base_url, "a" * 64, profile_id="heltec-panel").status()
        self.assertTrue(self.handler.requests)
        self.assertTrue(all(request[4] == "heltec-panel" for request in self.handler.requests))

    def test_proxy_registers_profile_before_routing_board_requests(self):
        class RelayHandler(BaseHTTPRequestHandler):
            registrations = []
            routed_ids = []

            def log_message(self, *_):
                pass

            def _send(self, payload):
                body = json.dumps(payload).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                payload = json.loads(self.rfile.read(length))
                self.__class__.registrations.append((self.path, self.headers.get("X-Paper-Device-ID"), payload, self.headers.get("Authorization")))
                self._send({"registered": True, "width": 800, "height": 480})

            def do_GET(self):
                self.__class__.routed_ids.append((self.path, self.headers.get("X-Paper-Device-ID"), self.headers.get("Authorization")))
                self._send({"width": 800, "height": 480, "frame_bytes": 48000, "device": "TRMNL", "board_model": "TRMNL 7.5 OG", "firmware": "0.3.3"})

        RelayHandler.registrations.clear()
        RelayHandler.routed_ids.clear()
        relay = ThreadingHTTPServer(("127.0.0.1", 0), RelayHandler)
        thread = threading.Thread(target=relay.serve_forever, daemon=True)
        thread.start()
        try:
            proxy = f"http://127.0.0.1:{relay.server_port}"
            with temporary_env(PAPER_AGENT_DEVICE_PROXY=proxy):
                status = Device(self.base_url, "a" * 64, profile_id="trmnl-panel").status()
            self.assertEqual((status["width"], status["height"]), (800, 480))
            self.assertEqual(RelayHandler.registrations[0][0], "/__profiles/register")
            self.assertEqual(RelayHandler.registrations[0][1], "trmnl-panel")
            self.assertEqual(RelayHandler.registrations[0][2], {"id": "trmnl-panel", "url": self.base_url})
            self.assertIsNone(RelayHandler.registrations[0][3])
            self.assertEqual(RelayHandler.routed_ids, [("/api/status", "trmnl-panel", "Bearer " + "a" * 64)])
        finally:
            relay.shutdown()
            relay.server_close()
            thread.join(timeout=3)

    def test_display_failure_is_reported_immediately(self):
        self.handler.fail_job = True
        with self.assertRaisesRegex(DeviceError, "panel refresh error"):
            Device(self.base_url, "a" * 64).show(bytes(3904), timeout=1)

    def test_display_job_success(self):
        result = Device(self.base_url, "a" * 64).show(bytes(3904), timeout=1)
        self.assertEqual(result["job"], 7)
        post = next(request for request in self.handler.requests if request[0] == "POST")
        self.assertEqual(post[3], bytes(3904))

    def test_trmnl_status_and_frame_upload(self):
        self.handler.width = 800
        self.handler.height = 480
        self.handler.frame_bytes = 48000
        frame = bytes(48000)
        device = Device(self.base_url, "a" * 64)
        self.assertEqual(device.status()["frame_bytes"], 48000)
        result = device.show(frame, timeout=1)
        self.assertEqual(result["job"], 7)
        post = next(request for request in self.handler.requests if request[0] == "POST")
        self.assertEqual(len(post[3]), 48000)

    def test_frame_size_mismatch_is_rejected_before_upload(self):
        self.handler.width = 800
        self.handler.height = 480
        self.handler.frame_bytes = 48000
        with self.assertRaisesRegex(DeviceError, "requires 48000"):
            Device(self.base_url, "a" * 64).show(bytes(3904), timeout=1)
        self.assertFalse(any(request[0] == "POST" for request in self.handler.requests))

    def test_rejected_token_is_reported(self):
        with self.assertRaisesRegex(DeviceError, "HTTP 401"):
            Device(self.base_url, "b" * 64).status()


@unittest.skipUnless(os.name == "nt", "the Windows loopback relay runs only on Windows")
class RelayTests(unittest.TestCase):
    def test_registered_device_routes_are_limited_to_board_endpoints(self):
        class RedirectSinkHandler(BaseHTTPRequestHandler):
            requests = []

            def log_message(self, *_):
                pass

            def do_GET(self):
                self.__class__.requests.append(self.path)
                self.send_response(200)
                self.send_header("Content-Length", "0")
                self.end_headers()

        sink = ThreadingHTTPServer(("127.0.0.1", 0), RedirectSinkHandler)
        sink_thread = threading.Thread(target=sink.serve_forever, daemon=True)
        sink_thread.start()

        class RedirectBoardHandler(BaseHTTPRequestHandler):
            requests = []

            def log_message(self, *_):
                pass

            def do_GET(self):
                self.__class__.requests.append((self.path, self.headers.get("Authorization")))
                self.send_response(302)
                self.send_header("Location", f"http://127.0.0.1:{sink.server_port}/captured")
                self.send_header("Content-Length", "0")
                self.end_headers()

        redirect_board = ThreadingHTTPServer(("127.0.0.1", 0), RedirectBoardHandler)
        redirect_thread = threading.Thread(target=redirect_board.serve_forever, daemon=True)
        redirect_thread.start()

        class BoardHandler(BaseHTTPRequestHandler):
            requests = []

            def log_message(self, *_):
                pass

            def _send(self, code, payload, content_type="application/json"):
                body = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
                self.send_response(code)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                self.__class__.requests.append((self.path, self.headers.get("Authorization")))
                if self.headers.get("Authorization") != "Bearer " + "a" * 64:
                    return self._send(401, {"error": "unauthorized"})
                if self.path == "/api/status":
                    return self._send(200, {"width": 250, "height": 122, "frame_bytes": 3904, "device": "fixture", "board_model": "Heltec Wireless Paper V1.1", "firmware": "0.3.3"})
                if self.path == "/api/frame":
                    return self._send(200, bytes(3904), "application/octet-stream")
                return self._send(404, {"error": "not found"})

            def do_POST(self):
                if self.headers.get("Authorization") != "Bearer " + "a" * 64:
                    return self._send(401, {"error": "unauthorized"})
                if self.path == "/api/frame":
                    return self._send(202, {"accepted": True, "job": 3})
                return self._send(404, {"error": "not found"})

        board = ThreadingHTTPServer(("127.0.0.1", 0), BoardHandler)
        board_thread = threading.Thread(target=board.serve_forever, daemon=True)
        board_thread.start()
        with tempfile.TemporaryDirectory() as folder:
            probe = ThreadingHTTPServer(("127.0.0.1", 0), BaseHTTPRequestHandler)
            relay_port = probe.server_port
            probe.server_close()
            root = Path(__file__).resolve().parents[2]
            relay_script = root / "board-relay.ps1"
            pid_path = Path(folder) / "relay.pid"
            powershell = str(Path(os.environ["SystemRoot"]) / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe")
            process = subprocess.Popen(
                [powershell, "-NoLogo", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(relay_script), "-RunServer", "-Port", str(relay_port), "-PidFile", str(pid_path)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            relay_url = f"http://127.0.0.1:{relay_port}"
            try:
                for _ in range(60):
                    if process.poll() is not None:
                        self.fail("Relay exited before becoming ready")
                    try:
                        with urllib.request.urlopen(relay_url + "/__health", timeout=0.25) as response:
                            if response.status == 200:
                                break
                    except (OSError, urllib.error.URLError):
                        time.sleep(0.2)
                else:
                    self.fail("Relay did not become ready")

                registration = json.dumps({"id": "heltec-test", "url": f"http://127.0.0.1:{board.server_port}"}).encode()
                request = urllib.request.Request(relay_url + "/__profiles/register", data=registration, headers={"Content-Type": "application/json", "X-Paper-Device-ID": "heltec-test"}, method="POST")
                with urllib.request.urlopen(request, timeout=3) as response:
                    result = json.loads(response.read())
                    self.assertTrue(result["registered"])

                request = urllib.request.Request(relay_url + "/api/status", headers={"X-Paper-Device-ID": "heltec-test", "Authorization": "Bearer " + "a" * 64})
                with urllib.request.urlopen(request, timeout=3) as response:
                    status = json.loads(response.read())
                    self.assertEqual((status["width"], status["height"]), (250, 122))

                redirect_registration = json.dumps({"id": "redirect-test", "url": f"http://127.0.0.1:{redirect_board.server_port}"}).encode()
                request = urllib.request.Request(relay_url + "/__profiles/register", data=redirect_registration, headers={"Content-Type": "application/json", "X-Paper-Device-ID": "redirect-test"}, method="POST")
                with urllib.request.urlopen(request, timeout=3) as response:
                    self.assertTrue(json.loads(response.read())["registered"])
                request = urllib.request.Request(relay_url + "/api/status", headers={"X-Paper-Device-ID": "redirect-test", "Authorization": "Bearer " + "a" * 64})
                with self.assertRaises(urllib.error.HTTPError) as redirect_result:
                    urllib.request.urlopen(request, timeout=3)
                self.assertIn(redirect_result.exception.code, (302, 502))
                self.assertEqual(RedirectBoardHandler.requests, [("/api/status", "Bearer " + "a" * 64)])
                self.assertEqual(RedirectSinkHandler.requests, [])

                for path, headers in (
                    ("/api/admin", {"X-Paper-Device-ID": "heltec-test", "Authorization": "Bearer " + "a" * 64}),
                    ("/api/status?url=http%3A%2F%2Fexample.com", {"X-Paper-Device-ID": "heltec-test", "Authorization": "Bearer " + "a" * 64}),
                    ("/api/status", {"X-Paper-Device-ID": "unregistered", "Authorization": "Bearer " + "a" * 64}),
                    ("/api/status", {"Authorization": "Bearer " + "a" * 64}),
                ):
                    with self.subTest(path=path, headers=headers):
                        try:
                            urllib.request.urlopen(urllib.request.Request(relay_url + path, headers=headers), timeout=3)
                        except urllib.error.HTTPError as exc:
                            self.assertIn(exc.code, (400, 404))
                        else:
                            self.fail(f"Relay unexpectedly allowed {path}")
                self.assertEqual(BoardHandler.requests, [("/api/status", "Bearer " + "a" * 64)])
            finally:
                try:
                    urllib.request.urlopen(urllib.request.Request(relay_url + "/__stop", data=b"{}", method="POST"), timeout=1).read()
                except OSError:
                    pass
                try:
                    process.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    process.terminate()
                    process.wait(timeout=3)
                board.shutdown()
                board.server_close()
                board_thread.join(timeout=3)
                redirect_board.shutdown()
                redirect_board.server_close()
                redirect_thread.join(timeout=3)
                sink.shutdown()
                sink.server_close()
                sink_thread.join(timeout=3)


class StudioTests(unittest.TestCase):
    def test_completed_usb_firmware_job_updates_offline_profile_metadata(self):
        with tempfile.TemporaryDirectory() as folder, temporary_env(
            PAPER_AGENT_DATA_DIR=folder + "/data",
            PAPER_AGENT_CONFIG_DIR=folder + "/config",
            XDG_DATA_HOME=folder + "/data",
            XDG_CONFIG_HOME=folder + "/config",
            PAPER_AGENT_URL=None,
            PAPER_AGENT_TOKEN=None,
        ):
            profile = config.add_profile("Current display", "http://127.0.0.1:1", "ab" * 32)
            config.update_profile_status(profile["id"], {
                "width": 800,
                "height": 480,
                "board_model": "TRMNL 7.5 OG (XIAO ESP32-S3 Plus)",
                "firmware": "1.4.0",
                "firmware_revision": "1.4.0",
            })
            job = {
                "job_id": "usb-job",
                "operation": "provision_usb",
                "target": "trmnl_og",
                "profile_id": profile["id"],
                "status": "completed",
                "result": {
                    "status": "completed",
                    "code": "usb_provision_completed",
                    "target": "trmnl_og",
                    "profile_id": profile["id"],
                    "artifact_id": "c" * 64,
                    "board_identity": "b" * 12,
                    "firmware_revision": "1.6.2",
                    "message": "USB setup completed.",
                },
            }
            manifest = {
                "target": "trmnl_og",
                "model": "TRMNL 7.5 OG (XIAO ESP32-S3 Plus)",
                "hardware_revision": "og",
                "firmware_version": "1.6.2",
                "layout_id": "paper-8mb-dual-v1",
                "app_capacity": 0x330000,
            }

            class Broker:
                def get(self, _job_id):
                    return job

            server = studio.StudioServer(("127.0.0.1", 0), "studio-test-token")
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                with patch.object(studio, "get_job_broker", return_value=Broker()), patch.object(studio, "ArtifactStore") as artifacts:
                    artifacts.return_value.verify.return_value = manifest
                    connection = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=3)
                    connection.request("GET", "/api/studio/firmware/jobs/usb-job", headers=studio_headers(server))
                    response = connection.getresponse()
                    payload = json.loads(response.read())
                    connection.close()

                updated = config.get_profile(profile["id"])
                self.assertEqual(response.status, 200)
                self.assertEqual(payload["result"]["firmware_revision"], "1.6.2")
                self.assertEqual(updated["board_identity"], "b" * 12)
                self.assertEqual(updated["model_slug"], "trmnl_og")
                self.assertEqual(updated["hardware_revision"], "og")
                self.assertEqual(updated["firmware_revision"], "1.6.2")
                self.assertEqual((updated["width"], updated["height"]), (800, 480))
                self.assertFalse(updated["last_connection_result"]["connected"])
                self.assertEqual(config.api_token(profile["id"]), "ab" * 32)
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=3)

    def test_device_management_api_redacts_tokens_and_keeps_offline_profile_selectable(self):
        with tempfile.TemporaryDirectory() as folder, temporary_env(
            PAPER_AGENT_DATA_DIR=folder + "/data",
            PAPER_AGENT_CONFIG_DIR=folder + "/config",
            XDG_DATA_HOME=folder + "/data",
            XDG_CONFIG_HOME=folder + "/config",
            PAPER_AGENT_URL=None,
            PAPER_AGENT_TOKEN=None,
        ):
            server = studio.StudioServer(("127.0.0.1", 0), "studio-test-token")
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                connection = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=3)
                token = "ab" * 32
                body = json.dumps({"name": "TRMNL desk", "url": "http://127.0.0.1:1", "token": token}).encode()
                connection.request("POST", "/api/studio/devices", body=body, headers=studio_headers(server, write=True, extra={"Content-Type": "application/json"}))
                response = connection.getresponse()
                added = json.loads(response.read())
                self.assertEqual(response.status, 201)
                self.assertFalse(added["connected"])
                self.assertNotIn(token, json.dumps(added))
                device_id = added["profile"]["id"]

                connection.request("POST", f"/api/studio/devices/{device_id}/select", body=b"{}", headers=studio_headers(server, write=True, extra={"Content-Type": "application/json"}))
                selected_response = connection.getresponse()
                selected = json.loads(selected_response.read())
                self.assertEqual(selected_response.status, 200)
                self.assertEqual(selected["profile"]["id"], device_id)
                self.assertFalse(selected["design_exists"])

                connection.request("GET", "/api/studio/devices", headers=studio_headers(server))
                list_response = connection.getresponse()
                listing = json.loads(list_response.read())
                self.assertEqual(list_response.status, 200)
                self.assertEqual(listing["active_device_id"], device_id)
                self.assertNotIn(token, json.dumps(listing))
                connection.close()
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=3)

    def test_design_api_reads_the_selected_profiles_own_layout(self):
        with tempfile.TemporaryDirectory() as folder, temporary_env(
            PAPER_AGENT_DATA_DIR=folder + "/data",
            PAPER_AGENT_CONFIG_DIR=folder + "/config",
            XDG_DATA_HOME=folder + "/data",
            XDG_CONFIG_HOME=folder + "/config",
            PAPER_AGENT_URL=None,
            PAPER_AGENT_TOKEN=None,
        ):
            heltec = config.add_profile("Heltec", "http://127.0.0.1:1", "ab" * 32)
            trmnl = config.add_profile("TRMNL", "http://127.0.0.1:2", "cd" * 32)
            config.update_profile_status(trmnl["id"], {"width": 800, "height": 480})
            small = design.default_design()
            small["layers"] = [{"type": "text", "x": 1, "y": 1, "text": "Heltec", "size": 1}]
            design.save_design(small, expected_revision=0, device_id=heltec["id"])
            large = design.default_design(800, 480)
            large["layers"] = [{"type": "text", "x": 2, "y": 2, "text": "TRMNL", "size": 3}]
            design.save_design(large, expected_revision=0, device_id=trmnl["id"])
            server = studio.StudioServer(("127.0.0.1", 0), "studio-test-token")
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                connection = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=3)
                connection.request("GET", f"/api/studio/design?device_id={trmnl['id']}", headers=studio_headers(server))
                large_response = connection.getresponse()
                large_payload = json.loads(large_response.read())
                connection.request("GET", f"/api/studio/design?device_id={heltec['id']}", headers=studio_headers(server))
                small_response = connection.getresponse()
                small_payload = json.loads(small_response.read())
                self.assertEqual((large_payload["design"]["width"], large_payload["design"]["height"]), (800, 480))
                self.assertEqual(large_payload["design"]["layers"][0]["text"], "TRMNL")
                self.assertEqual((small_payload["design"]["width"], small_payload["design"]["height"]), (250, 122))
                self.assertEqual(small_payload["design"]["layers"][0]["text"], "Heltec")
                connection.close()
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=3)

    def test_display_size_mismatch_is_client_error_without_upload(self):
        class FakeDevice:
            show_called = False

            def status(self):
                return {"width": 800, "height": 480, "frame_bytes": 48000}

            def show(self, frame):
                self.show_called = True
                return {"job": 1}

        with tempfile.TemporaryDirectory() as folder, temporary_env(
            PAPER_AGENT_DATA_DIR=folder + "/data",
            PAPER_AGENT_CONFIG_DIR=folder + "/config",
            XDG_DATA_HOME=folder + "/data",
            XDG_CONFIG_HOME=folder + "/config",
        ):
            profile = config.add_profile("TRMNL", "http://127.0.0.1:1", "cd" * 32)
            device = FakeDevice()
            server = studio.StudioServer(("127.0.0.1", 0), "studio-test-token")
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            with patch.object(studio.StudioHandler, "_device", return_value=device):
                thread.start()
                try:
                    connection = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=3)
                    connection.request("GET", "/api/studio/design", headers=studio_headers(server))
                    design_response = connection.getresponse()
                    design = json.loads(design_response.read())["design"]
                    self.assertEqual((design["width"], design["height"]), (250, 122))

                    body = json.dumps({"design": design, "revision": design["revision"]}).encode("utf-8")
                    connection.request(
                        "POST",
                        "/api/studio/upload",
                        body=body,
                        headers=studio_headers(server, write=True, extra={"Content-Type": "application/json"}),
                    )
                    response = connection.getresponse()
                    payload = json.loads(response.read())
                    self.assertEqual(response.status, 400)
                    self.assertIn("Resize the design before uploading", payload["error"])
                    self.assertEqual(payload["target"]["device_id"], profile["id"])
                    self.assertEqual((payload["target"]["width"], payload["target"]["height"]), (800, 480))
                    self.assertFalse(device.show_called)
                    connection.close()
                finally:
                    server.shutdown()
                    server.server_close()
                    thread.join(timeout=3)

    def test_concurrent_uploads_to_separate_devices_can_finish_together(self):
        with tempfile.TemporaryDirectory() as folder, temporary_env(
            PAPER_AGENT_DATA_DIR=folder + "/data",
            PAPER_AGENT_CONFIG_DIR=folder + "/config",
            XDG_DATA_HOME=folder + "/data",
            XDG_CONFIG_HOME=folder + "/config",
            PAPER_AGENT_URL=None,
            PAPER_AGENT_TOKEN=None,
        ):
            heltec = config.add_profile("Heltec", "http://127.0.0.1:1", "ab" * 32)
            trmnl = config.add_profile("TRMNL", "http://127.0.0.1:2", "cd" * 32)
            heltec_design = design.default_design()
            heltec_design["layers"] = [{"type": "text", "x": 1, "y": 1, "text": "Heltec", "size": 1}]
            design.save_design(heltec_design, expected_revision=0, device_id=heltec["id"])
            trmnl_design = design.default_design(800, 480)
            trmnl_design["layers"] = [{"type": "text", "x": 5, "y": 5, "text": "TRMNL", "size": 2}]
            design.save_design(trmnl_design, expected_revision=0, device_id=trmnl["id"])
            both_uploads_entered = threading.Barrier(2)
            completed = set()
            completed_lock = threading.Lock()

            class FakeDevice:
                def __init__(self, device_id):
                    self.device_id = device_id

                def status(self):
                    if self.device_id == heltec["id"]:
                        width, height, model = 250, 122, "Heltec Wireless Paper V1.1"
                    else:
                        width, height, model = 800, 480, "TRMNL 7.5 OG"
                    return {"width": width, "height": height, "frame_bytes": ((width + 7) // 8) * height, "board_model": model, "connected": True}

                def show(self, frame):
                    expected = 3904 if self.device_id == heltec["id"] else 48000
                    if len(frame) != expected:
                        raise DeviceError(f"Unexpected frame size for {self.device_id}")
                    try:
                        both_uploads_entered.wait(timeout=2)
                    except threading.BrokenBarrierError as exc:
                        raise DeviceError("Uploads to separate displays were serialized") from exc
                    with completed_lock:
                        completed.add(self.device_id)
                    return {"job": 1, "completed": True, "device_id": self.device_id}

            def post_upload(server_port, device_id):
                document = design.read_design(device_id)
                body = json.dumps({"design": document, "revision": document["revision"]}).encode("utf-8")
                connection = http.client.HTTPConnection("127.0.0.1", server_port, timeout=5)
                connection.request(
                    "POST",
                    f"/api/studio/upload?device_id={device_id}",
                    body=body,
                    headers=studio_headers(server, write=True, extra={"Content-Type": "application/json"}),
                )
                response = connection.getresponse()
                payload = json.loads(response.read())
                connection.close()
                return response.status, payload

            server = studio.StudioServer(("127.0.0.1", 0), "studio-test-token")
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            with patch.object(studio.StudioHandler, "_device", lambda _self, device_id=None: FakeDevice(device_id)):
                thread.start()
                try:
                    with ThreadPoolExecutor(max_workers=2) as pool:
                        results = list(pool.map(lambda device: post_upload(server.server_port, device["id"]), (heltec, trmnl)))
                    self.assertEqual([status for status, _ in results], [200, 200])
                    self.assertEqual(completed, {heltec["id"], trmnl["id"]})
                    self.assertEqual({payload["target"]["device_id"] for _, payload in results}, {heltec["id"], trmnl["id"]})
                finally:
                    server.shutdown()
                    server.server_close()
                    thread.join(timeout=3)


class CliTests(unittest.TestCase):
    def test_device_list_and_use_select_a_default_without_exposing_tokens(self):
        with tempfile.TemporaryDirectory() as folder, temporary_env(
            PAPER_AGENT_DATA_DIR=folder + "/data",
            PAPER_AGENT_CONFIG_DIR=folder + "/config",
            XDG_DATA_HOME=folder + "/data",
            XDG_CONFIG_HOME=folder + "/config",
            PAPER_AGENT_URL=None,
            PAPER_AGENT_TOKEN=None,
        ):
            config.add_profile("Heltec", "http://127.0.0.1:1", "ab" * 32)
            trmnl = config.add_profile("TRMNL", "http://127.0.0.1:2", "cd" * 32)
            listing, list_code = run(_parser().parse_args(["--json", "device", "list"]))
            selected, use_code = run(_parser().parse_args(["--json", "device", "use", trmnl["id"]]))

            self.assertEqual(list_code, 0)
            self.assertNotIn("ab" * 32, json.dumps(listing))
            self.assertNotIn("cd" * 32, json.dumps(listing))
            self.assertEqual(use_code, 0)
            self.assertEqual(config.default_profile_id(), trmnl["id"])
            self.assertEqual(config.current_profile_id(), trmnl["id"])
            self.assertEqual(selected["target"]["device_id"], trmnl["id"])

    def test_device_status_reports_the_requested_target_and_native_size(self):
        with tempfile.TemporaryDirectory() as folder, temporary_env(
            PAPER_AGENT_DATA_DIR=folder + "/data",
            PAPER_AGENT_CONFIG_DIR=folder + "/config",
            XDG_DATA_HOME=folder + "/data",
            XDG_CONFIG_HOME=folder + "/config",
            PAPER_AGENT_URL=None,
            PAPER_AGENT_TOKEN=None,
        ):
            trmnl = config.add_profile("TRMNL", "http://127.0.0.1:1", "cd" * 32)
            status = {"width": 800, "height": 480, "frame_bytes": 48000, "device": "TRMNL", "board_model": "TRMNL 7.5 OG", "firmware": "0.3.3", "connected": True}
            with patch("paper_agent.cli.Device") as device_type:
                device_type.return_value.status.return_value = status
                result, code = run(_parser().parse_args(["--json", "device", "status", trmnl["id"]]))

            self.assertEqual(code, 0)
            self.assertEqual(result["target"]["device_id"], trmnl["id"])
            self.assertEqual(result["status"]["board_model"], "TRMNL 7.5 OG")
            self.assertEqual((result["status"]["width"], result["status"]["height"]), (800, 480))
            self.assertNotIn("cd" * 32, json.dumps(result))

    def test_sync_dry_run_previews_selected_target_without_uploading(self):
        with tempfile.TemporaryDirectory() as folder, temporary_env(
            PAPER_AGENT_DATA_DIR=folder + "/data",
            PAPER_AGENT_CONFIG_DIR=folder + "/config",
            XDG_DATA_HOME=folder + "/data",
            XDG_CONFIG_HOME=folder + "/config",
            PAPER_AGENT_URL=None,
            PAPER_AGENT_TOKEN=None,
        ):
            heltec = config.add_profile("Heltec", "http://127.0.0.1:1", "ab" * 32)
            status = {"width": 250, "height": 122, "frame_bytes": 3904, "device": "Heltec", "board_model": "Heltec Wireless Paper V1.1", "firmware": "0.3.3", "connected": True}
            with patch("paper_agent.cli.Device") as device_type:
                device_type.return_value.status.return_value = status
                result, code = run(_parser().parse_args(["--json", "sync", "--device-id", heltec["id"], "--dry-run"]))

            self.assertEqual(code, 0)
            self.assertTrue(result["dry_run"])
            self.assertEqual(result["target"]["device_id"], heltec["id"])
            self.assertEqual(result["frame_bytes"], 3904)
            device_type.return_value.show.assert_not_called()

    def test_cli_dry_run_error_still_identifies_the_selected_target(self):
        with tempfile.TemporaryDirectory() as folder, temporary_env(
            PAPER_AGENT_DATA_DIR=folder + "/data",
            PAPER_AGENT_CONFIG_DIR=folder + "/config",
            XDG_DATA_HOME=folder + "/data",
            XDG_CONFIG_HOME=folder + "/config",
            PAPER_AGENT_URL=None,
            PAPER_AGENT_TOKEN=None,
        ):
            profile = config.add_profile("TRMNL", "http://127.0.0.1:1", "cd" * 32)
            stdout = io.StringIO()
            with patch("paper_agent.cli.Device") as device_type, redirect_stdout(stdout):
                device_type.return_value.status.side_effect = DeviceOfflineError("Display is offline")
                code = cli_main(["--json", "sync", "--device-id", profile["id"], "--dry-run"])

            result = json.loads(stdout.getvalue())
            self.assertEqual(code, 2)
            self.assertEqual(result["target"]["device_id"], profile["id"])
            self.assertEqual(result["error"]["code"], "offline")
            self.assertNotIn("cd" * 32, stdout.getvalue())

    def test_clear_dry_run_uses_the_board_reported_native_resolution(self):
        with tempfile.TemporaryDirectory() as folder, temporary_env(
            PAPER_AGENT_DATA_DIR=folder + "/data",
            PAPER_AGENT_CONFIG_DIR=folder + "/config",
            XDG_DATA_HOME=folder + "/data",
            XDG_CONFIG_HOME=folder + "/config",
            PAPER_AGENT_URL=None,
            PAPER_AGENT_TOKEN=None,
        ):
            profile = config.add_profile("TRMNL", "http://127.0.0.1:1", "cd" * 32)
            status = {"width": 800, "height": 480, "frame_bytes": 48000, "board_model": "TRMNL 7.5 OG", "connected": True}
            with patch("paper_agent.cli.Device") as device_type:
                device_type.return_value.status.return_value = status
                result, code = run(_parser().parse_args(["--json", "clear", "--device-id", profile["id"], "--dry-run"]))

            self.assertEqual(code, 0)
            self.assertEqual(result["target"]["device_id"], profile["id"])
            self.assertEqual((result["target"]["width"], result["target"]["height"]), (800, 480))
            self.assertEqual(result["frame_bytes"], 48000)
            device_type.return_value.show.assert_not_called()

    def test_upload_locks_are_independent_per_device(self):
        with tempfile.TemporaryDirectory() as folder, temporary_env(
            PAPER_AGENT_DATA_DIR=folder,
            XDG_DATA_HOME=folder,
        ):
            first_entered = threading.Event()
            release_first = threading.Event()
            second_entered = threading.Event()

            def first():
                with display_lock("heltec-id"):
                    first_entered.set()
                    release_first.wait(timeout=2)

            def second():
                with display_lock("trmnl-id"):
                    second_entered.set()

            thread_a = threading.Thread(target=first)
            thread_a.start()
            self.assertTrue(first_entered.wait(timeout=1))
            thread_b = threading.Thread(target=second)
            thread_b.start()
            self.assertTrue(second_entered.wait(timeout=1), "a separate display should not wait for this upload")
            release_first.set()
            thread_a.join(timeout=2)
            thread_b.join(timeout=2)
            self.assertFalse(thread_a.is_alive() or thread_b.is_alive())


class McpTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        folder = self.temp.name
        self.env = temporary_env(
            PAPER_AGENT_DATA_DIR=folder + "/data",
            PAPER_AGENT_CONFIG_DIR=folder + "/config",
            XDG_DATA_HOME=folder + "/data",
            XDG_CONFIG_HOME=folder + "/config",
            PAPER_AGENT_URL=None,
            PAPER_AGENT_TOKEN=None,
        )
        self.env.__enter__()
        self.addCleanup(self.env.__exit__, None, None, None)

    def test_device_tools_select_and_report_profiles_without_credentials(self):
        config.add_profile("Heltec", "http://127.0.0.1:1", "ab" * 32)
        trmnl = config.add_profile("TRMNL", "http://127.0.0.1:2", "cd" * 32)
        status = {"width": 800, "height": 480, "frame_bytes": 48000, "device": "TRMNL", "board_model": "TRMNL 7.5 OG", "firmware": "0.3.3", "connected": True}

        listing = mcp_server.paper_device_list()
        with patch.object(mcp_server, "Device") as device_type:
            device_type.return_value.status.return_value = status
            checked = mcp_server.paper_device_status(trmnl["id"])
        selected = mcp_server.paper_device_use(trmnl["id"])

        self.assertNotIn("ab" * 32, json.dumps(listing))
        self.assertNotIn("cd" * 32, json.dumps(listing))
        self.assertEqual(checked["target"]["model"], "TRMNL 7.5 OG")
        self.assertEqual((checked["status"]["width"], checked["status"]["height"]), (800, 480))
        self.assertEqual(selected["target"]["device_id"], trmnl["id"])
        self.assertEqual(config.default_profile_id(), trmnl["id"])

    def test_upload_targets_the_requested_device_and_returns_completion_with_preview(self):
        heltec = config.add_profile("Heltec", "http://127.0.0.1:1", "ab" * 32)
        trmnl = config.add_profile("TRMNL", "http://127.0.0.1:2", "cd" * 32)
        config.update_profile_status(trmnl["id"], {"width": 800, "height": 480, "board_model": "TRMNL 7.5 OG"})
        small = design.default_design()
        small["layers"] = [{"type": "text", "x": 1, "y": 1, "text": "Heltec", "size": 1}]
        design.save_design(small, expected_revision=0, device_id=heltec["id"])
        large = design.default_design(800, 480)
        large["layers"] = [{"type": "text", "x": 5, "y": 5, "text": "TRMNL", "size": 2}]
        design.save_design(large, expected_revision=0, device_id=trmnl["id"])

        class FakeDevice:
            def __init__(self, base_url, token, profile_id):
                self.profile_id = profile_id

            def status(self):
                return {"width": 800, "height": 480, "frame_bytes": 48000, "device": "TRMNL", "board_model": "TRMNL 7.5 OG", "firmware": "0.3.3", "connected": True}

            def show(self, frame):
                self.frame_size = len(frame)
                return {"job": 21, "completed": True, "device_id": self.profile_id}

        with patch.object(mcp_server, "Device", FakeDevice):
            content = mcp_server.paper_upload_design(trmnl["id"])

        result = json.loads(content[0].text)
        self.assertEqual(result["target"]["device_id"], trmnl["id"])
        self.assertEqual(result["target"]["name"], "TRMNL")
        self.assertTrue(result["completed"])
        self.assertEqual(result["display"]["job"], 21)
        self.assertEqual(content[1].to_image_content().mimeType, "image/png")
        self.assertNotIn("cd" * 32, content[0].text)

    def test_display_updates_are_serialized_across_callers(self):
        with tempfile.TemporaryDirectory() as folder, temporary_env(
            PAPER_AGENT_DATA_DIR=folder,
            XDG_DATA_HOME=folder,
        ):
            first_entered = threading.Event()
            release_first = threading.Event()
            second_attempted = threading.Event()
            second_entered = threading.Event()

            def first():
                with display_lock():
                    first_entered.set()
                    release_first.wait(timeout=2)

            def second():
                second_attempted.set()
                with display_lock():
                    second_entered.set()

            thread_a = threading.Thread(target=first)
            thread_b = threading.Thread(target=second)
            thread_a.start()
            self.assertTrue(first_entered.wait(timeout=1))
            thread_b.start()
            self.assertTrue(second_attempted.wait(timeout=1))
            self.assertFalse(second_entered.wait(timeout=0.1))
            release_first.set()
            thread_a.join(timeout=2)
            thread_b.join(timeout=2)
            self.assertTrue(second_entered.is_set())
            self.assertFalse(thread_a.is_alive() or thread_b.is_alive())

    def test_offline_status_still_reports_local_queue(self):
        with tempfile.TemporaryDirectory() as folder, temporary_env(
            PAPER_AGENT_DATA_DIR=folder + "/data",
            PAPER_AGENT_CONFIG_DIR=folder + "/config",
            XDG_DATA_HOME=folder + "/data",
            XDG_CONFIG_HOME=folder + "/config",
            PAPER_AGENT_URL=None,
            PAPER_AGENT_TOKEN=None,
        ):
            db = Store()
            db.add_todo("saved while offline")
            db.add_notification("queued", "", 1, None, None)
            db.close()
            args = _parser().parse_args(["status"])
            result, code = run(args)
            self.assertEqual(code, 2)
            self.assertEqual(result["pending_todos"], 1)
            self.assertEqual(result["active_notifications"], 1)
            self.assertIsNone(result["board"])
            self.assertIn("board_error", result)


if __name__ == "__main__":
    unittest.main()
