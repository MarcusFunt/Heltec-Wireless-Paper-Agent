import http.client
import json
import os
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

from paper_agent import config, store, studio
from paper_agent.cli import _parser, run
from paper_agent.device import Device, DeviceError
from paper_agent.design import default_design, render_design, resize_design
from paper_agent.locking import display_lock
from paper_agent.render import render_blank, render_notification, render_todos
from paper_agent.store import Store


@contextmanager
def temporary_env(**values):
    previous = {key: os.environ.get(key) for key in values}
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


class ConfigTests(unittest.TestCase):
    def test_saves_validated_credentials_with_private_permissions(self):
        with tempfile.TemporaryDirectory() as folder, temporary_env(
            PAPER_AGENT_CONFIG_DIR=folder,
            XDG_CONFIG_HOME=folder,
        ):
            path = config.save_settings("http://192.168.1.50/", "AB" * 32)
            saved = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(saved, {"board_url": "http://192.168.1.50", "api_token": "ab" * 32})
            if os.name != "nt":
                self.assertEqual(path.stat().st_mode & 0o777, 0o600)

    def test_rejects_malformed_url_and_token(self):
        for url in ("", "file:///tmp/x", "http://board/path", "http://board/?x=1"):
            with self.subTest(url=url), self.assertRaises(ValueError):
                config.validate_url(url)
        for token in ("", "x" * 64, "ab" * 31, "ab " * 21):
            with self.subTest(token=token), self.assertRaises(ValueError):
                config.validate_token(token)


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
                self.__class__.requests.append((self.command, self.path, self.headers.get("Authorization"), b""))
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
                self.__class__.requests.append((self.command, self.path, self.headers.get("Authorization"), body))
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


class StudioTests(unittest.TestCase):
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
            device = FakeDevice()
            server = studio.StudioServer(("127.0.0.1", 0), "studio-test-token")
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            with patch.object(studio.StudioHandler, "_device", return_value=device):
                thread.start()
                try:
                    connection = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=3)
                    connection.request("GET", "/api/studio/design")
                    design_response = connection.getresponse()
                    design = json.loads(design_response.read())["design"]
                    self.assertEqual((design["width"], design["height"]), (250, 122))

                    body = json.dumps({"design": design, "revision": design["revision"]}).encode("utf-8")
                    connection.request(
                        "POST",
                        "/api/studio/upload",
                        body=body,
                        headers={
                            "Content-Type": "application/json",
                            "X-Studio-Token": "studio-test-token",
                        },
                    )
                    response = connection.getresponse()
                    payload = json.loads(response.read())
                    self.assertEqual(response.status, 400)
                    self.assertIn("Resize the design before uploading", payload["error"])
                    self.assertFalse(device.show_called)
                    connection.close()
                finally:
                    server.shutdown()
                    server.server_close()
                    thread.join(timeout=3)


class CliTests(unittest.TestCase):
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
