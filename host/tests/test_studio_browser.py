"""Browser end-to-end coverage for multi-display Paper Studio workflows."""

from __future__ import annotations

from contextlib import contextmanager
import json
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

from paper_agent import config, studio

try:
    from playwright.sync_api import sync_playwright
except ImportError:  # Optional browser-test dependency.
    sync_playwright = None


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


class MockBoardHandler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass

    def _json(self, status, value):
        raw = json.dumps(value).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _authorized(self):
        return self.headers.get("Authorization") == f"Bearer {self.server.token}"

    def do_GET(self):
        if not self._authorized():
            self._json(401, {"error": "invalid token"})
            return
        if self.path == "/api/status":
            board = self.server
            self._json(200, {
                "width": board.width,
                "height": board.height,
                "frame_bytes": len(board.frame),
                "device": board.name,
                "board_model": board.name,
                "firmware": "test-1.0",
                "connected": True,
                "busy": False,
                "completed_job": board.completed_job,
                "failed_job": -1,
            })
            return
        if self.path == "/api/frame":
            raw = self.server.frame
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
            return
        self._json(404, {"error": "not found"})

    def do_POST(self):
        if not self._authorized():
            self._json(401, {"error": "invalid token"})
            return
        if self.path != "/api/frame":
            self._json(404, {"error": "not found"})
            return
        length = int(self.headers.get("Content-Length", "0"))
        frame = self.rfile.read(length)
        board = self.server
        board.frame = frame
        board.received_frames.append(frame)
        board.completed_job += 1
        self._json(202, {"job": board.completed_job})


def start_mock_board(name: str, width: int, height: int, token: str):
    server = ThreadingHTTPServer(("127.0.0.1", 0), MockBoardHandler)
    server.name = name
    server.width = width
    server.height = height
    server.token = token
    server.frame = bytes(((width + 7) // 8) * height)
    server.completed_job = 0
    server.received_frames = []
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    server.thread = thread
    server.url = f"http://127.0.0.1:{server.server_port}"
    return server


@unittest.skipIf(sync_playwright is None, "Install host/tests/requirements-e2e.lock and a Playwright browser")
class StudioBrowserTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.TemporaryDirectory()
        root = Path(cls.temp.name)
        cls.env = temporary_env(
            PAPER_AGENT_CONFIG_DIR=str(root / "config"),
            PAPER_AGENT_DATA_DIR=str(root / "data"),
            PAPER_AGENT_DEVICE_PROXY=None,
            PAPER_AGENT_URL=None,
            PAPER_AGENT_TOKEN=None,
        )
        cls.env.__enter__()
        cls.heltec = start_mock_board("Heltec Wireless Paper V1.1", 250, 122, "a" * 64)
        cls.trmnl = start_mock_board("TRMNL 7.5 OG", 800, 480, "b" * 64)
        cls.studio_token = "browser-test-studio-token"
        cls.log_patch = patch.object(studio.StudioHandler, "log_message", lambda *_args, **_kwargs: None)
        cls.log_patch.start()
        cls.server = studio.StudioServer(("127.0.0.1", 0), cls.studio_token)
        cls.server_thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.server_thread.start()
        cls.url = f"http://127.0.0.1:{cls.server.server_port}/"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.server_thread.join(timeout=2)
        for board in (cls.heltec, cls.trmnl):
            board.shutdown()
            board.server_close()
            board.thread.join(timeout=2)
        cls.log_patch.stop()
        cls.env.__exit__(None, None, None)
        cls.temp.cleanup()

    def test_add_switch_edit_and_upload_to_native_device_profiles(self):
        with sync_playwright() as playwright:
            browser_name = os.environ.get("PAPER_AGENT_E2E_BROWSER")
            launch_options = {"headless": True}
            if browser_name:
                launch_options["channel"] = browser_name
            browser = playwright.chromium.launch(**launch_options)
            try:
                self._exercise_browser_workflow(browser)
            finally:
                browser.close()

    def _exercise_browser_workflow(self, browser):
        page = browser.new_page(viewport={"width": 1440, "height": 1000})
        page_errors = []
        page.on("pageerror", lambda exc: page_errors.append(str(exc)))
        page.goto(self.url)

        page.locator("#manageDevices").click()
        page.locator("#profileName").fill("Heltec desk")
        page.locator("#profileUrl").fill(self.heltec.url)
        page.locator("#profileToken").fill(self.heltec.token)
        page.locator("#addProfileButton").click()
        page.locator("#newDesignDialog").wait_for(state="visible")
        page.locator("#blankDesignChoice").click()
        page.wait_for_function("document.querySelector('#screen').width === 250 && document.querySelector('#screen').height === 122")
        page.locator("#addRect").click()
        page.wait_for_function("""async () => {
            const id = document.querySelector('#deviceSelector').value;
            const result = await fetch('/api/studio/design?device_id=' + encodeURIComponent(id)).then(r => r.json());
            return result.design.layers.length === 1;
        }""")
        page.wait_for_function("document.querySelector('#previewState').textContent.startsWith('Saved locally')")
        heltec_id = page.locator("#deviceSelector").input_value()

        page.locator("#manageDevices").click()
        page.locator("#profileName").fill("TRMNL desk")
        page.locator("#profileUrl").fill(self.trmnl.url)
        page.locator("#profileToken").fill(self.trmnl.token)
        page.locator("#addProfileButton").click()
        page.locator("#newDesignDialog").wait_for(state="visible")
        page.locator("#fitDesignChoice").click()
        page.wait_for_function("document.querySelector('#screen').width === 800 && document.querySelector('#screen').height === 480")
        page.locator("#addRect").click()
        page.wait_for_function("""async () => {
            const id = document.querySelector('#deviceSelector').value;
            const result = await fetch('/api/studio/design?device_id=' + encodeURIComponent(id)).then(r => r.json());
            return result.design.width === 800 && result.design.height === 480 && result.design.layers.length === 2;
        }""")
        page.wait_for_function("document.querySelector('#previewState').textContent.startsWith('Saved locally')")
        trmnl_id = page.locator("#deviceSelector").input_value()

        page.locator("#deviceSelector").select_option(heltec_id)
        page.wait_for_function("""document.querySelector('#screen').width === 250 &&
            document.querySelector('#screen').height === 122 &&
            document.querySelector('#uploadBoard').textContent.includes('Upload to Heltec desk')""")
        self.assertEqual(page.locator("#layerCount").inner_text(), "1")
        page.locator("#deviceSelector").select_option(trmnl_id)
        page.wait_for_function("""document.querySelector('#screen').width === 800 &&
            document.querySelector('#screen').height === 480 &&
            document.querySelector('#uploadBoard').textContent.includes('Upload to TRMNL desk')""")
        self.assertEqual(page.locator("#layerCount").inner_text(), "2")
        page.wait_for_function("document.querySelector('#uploadBoard').disabled === false")
        self.assertIn("Upload to TRMNL desk", page.locator("#uploadBoard").inner_text())
        page.locator("#uploadBoard").click()
        page.wait_for_function("document.querySelector('#uploadState').textContent.includes('Completed')")

        self.assertEqual(self.heltec.received_frames, [])
        self.assertEqual(len(self.trmnl.received_frames), 1)
        self.assertEqual(len(self.trmnl.received_frames[0]), 480 * 800 // 8)
        self.assertEqual(config.current_profile_id(), trmnl_id)
        self.assertEqual(config.get_profile(heltec_id)["width"], 250)
        self.assertEqual(config.get_profile(trmnl_id)["height"], 480)
        profiles = page.evaluate("fetch('/api/studio/devices').then(response => response.json())")
        serialized_profiles = json.dumps(profiles)
        self.assertEqual(profiles["active_device_id"], trmnl_id)
        self.assertNotIn(self.heltec.token, serialized_profiles)
        self.assertNotIn(self.trmnl.token, serialized_profiles)
        self.assertEqual(page.evaluate("JSON.stringify({...localStorage})"), "{}")
        self.assertEqual(page_errors, [])
