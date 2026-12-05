"""Local-only design studio for composing and previewing display frames."""

from __future__ import annotations

import argparse
import base64
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import os
from pathlib import Path
import secrets
import sys
from urllib.parse import unquote, urlsplit
import webbrowser

from PIL import Image

from .config import api_token, board_url
from .design import (
    DEFAULT_HEIGHT,
    DEFAULT_WIDTH,
    DesignError,
    RevisionConflict,
    _icon_image,
    icon_names,
    read_design,
    render_design,
    resize_design,
    save_design,
    validate_design,
)
from .device import Device, DeviceError
from .locking import display_lock

STATIC_HTML = Path(__file__).parent / "static" / "studio.html"
MAX_BODY = 8 * 1024 * 1024


def _frame_image(frame: bytes, width: int, height: int) -> Image.Image:
    stride = (width + 7) // 8
    if len(frame) != stride * height:
        raise DeviceError("The board returned a frame with the wrong size.")
    image = Image.new("L", (width, height), 255)
    pixels = image.load()
    for y in range(height):
        row = y * stride
        for x in range(width):
            if frame[row + x // 8] & (0x80 >> (x & 7)):
                pixels[x, y] = 0
    return image


def _png_bytes(image: Image.Image) -> bytes:
    out = io.BytesIO()
    image.save(out, format="PNG", optimize=True)
    return out.getvalue()


class StudioServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address: tuple[str, int], token: str):
        self.studio_token = token
        super().__init__(address, StudioHandler)

    def handle_error(self, request, client_address) -> None:
        error = sys.exc_info()[1]
        if isinstance(error, (BrokenPipeError, ConnectionResetError)) or getattr(error, "winerror", None) in (10053, 10054):
            return
        super().handle_error(request, client_address)


class StudioHandler(BaseHTTPRequestHandler):
    server: StudioServer
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt: str, *args) -> None:
        print("paperstudio: " + (fmt % args), file=sys.stderr)

    def _send(self, status: int, body: bytes, content_type: str, headers: dict[str, str] | None = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        if headers:
            for name, value in headers.items():
                self.send_header(name, value)
        self.end_headers()
        self.wfile.write(body)

    def _json(self, status: int, value: dict) -> None:
        self._send(status, json.dumps(value, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8")

    def _read_json(self) -> dict:
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            raise DesignError("Invalid Content-Length.") from None
        if length < 1 or length > MAX_BODY:
            raise DesignError("Request must contain JSON and be smaller than 8 MB.")
        try:
            value = json.loads(self.rfile.read(length))
        except (json.JSONDecodeError, UnicodeDecodeError):
            raise DesignError("Request body must be valid JSON.") from None
        if not isinstance(value, dict):
            raise DesignError("Request body must be a JSON object.")
        return value

    def _device(self) -> Device:
        return Device(board_url(), api_token())

    def do_GET(self) -> None:
        path = urlsplit(self.path).path
        if path == "/favicon.ico":
            self._send(204, b"", "image/x-icon")
            return
        if path in ("/", "/index.html"):
            try:
                page = STATIC_HTML.read_text(encoding="utf-8").replace("__STUDIO_TOKEN__", self.server.studio_token)
                self._send(200, page.encode("utf-8"), "text/html; charset=utf-8")
            except OSError as exc:
                self._json(500, {"error": f"Could not read the Studio page: {exc}"})
            return
        if path == "/api/studio/design":
            try:
                design = read_design()
                frame, preview = render_design(design)
                self._json(200, {"design": design, "preview_png": base64.b64encode(preview).decode("ascii")})
            except DesignError as exc:
                self._json(500, {"error": str(exc)})
            return
        if path == "/api/studio/revision":
            try:
                self._json(200, {"revision": read_design()["revision"]})
            except DesignError as exc:
                self._json(500, {"error": str(exc)})
            return
        if path == "/api/studio/icons":
            self._json(200, {"library": "Lucide", "icons": [{"name": name} for name in icon_names()]})
            return
        if path.startswith("/api/studio/icons/") and path.endswith(".png"):
            name = unquote(path.rsplit("/", 1)[-1][:-4])
            try:
                self._send(200, _png_bytes(_icon_image(name)), "image/png")
            except DesignError as exc:
                self._json(404, {"error": str(exc)})
            return
        if path == "/api/studio/preview.png":
            try:
                _, preview = render_design(read_design())
                self._send(200, preview, "image/png")
            except DesignError as exc:
                self._json(500, {"error": str(exc)})
            return
        if path == "/api/studio/frame.pbm":
            try:
                design = read_design()
                frame, _ = render_design(design)
                header = f"P4\n{design['width']} {design['height']}\n".encode("ascii")
                self._send(200, header + frame, "image/x-portable-bitmap", {"Content-Disposition": 'attachment; filename="wireless-paper-frame.pbm"'})
            except DesignError as exc:
                self._json(500, {"error": str(exc)})
            return
        if path == "/api/studio/status":
            try:
                status = self._device().status()
                self._json(200, {"connected": bool(status.get("connected")), "ip": status.get("ip"), "device": status.get("device"), "board_model": status.get("board_model"), "firmware": status.get("firmware"), "width": status.get("width"), "height": status.get("height"), "frame_bytes": status.get("frame_bytes"), "message": "Board connected" if status.get("connected") else "Board is not connected to Wi-Fi"})
            except (DeviceError, RuntimeError) as exc:
                self._json(200, {"connected": False, "message": str(exc)})
            return
        if path == "/api/studio/board-image":
            try:
                device = self._device()
                status = device.status()
                frame = device.load_frame()
                png = _png_bytes(_frame_image(frame, int(status["width"]), int(status["height"])))
                self._json(200, {"width": int(status["width"]), "height": int(status["height"]), "png_base64": base64.b64encode(png).decode("ascii")})
            except (DeviceError, RuntimeError, KeyError, ValueError) as exc:
                self._json(503, {"error": str(exc)})
            return
        self._json(404, {"error": "Not found"})

    def do_POST(self) -> None:
        if not secrets.compare_digest(self.headers.get("X-Studio-Token", ""), self.server.studio_token):
            self._json(403, {"error": "This local Studio request is not authorized."})
            return
        try:
            value = self._read_json()
            path = urlsplit(self.path).path
            if path == "/api/studio/design":
                design = value.get("design")
                if not isinstance(design, dict):
                    raise DesignError("Request needs a design object.")
                expected = value.get("expected_revision")
                if expected is not None:
                    expected = int(expected)
                saved = save_design(design, expected_revision=expected)
                _, preview = render_design(saved)
                self._json(200, {"design": saved, "preview_png": base64.b64encode(preview).decode("ascii")})
                return
            if path == "/api/studio/match-device-size":
                expected = value.get("expected_revision")
                current = read_design()
                if expected is None or int(expected) != current["revision"]:
                    raise RevisionConflict(current)
                status = self._device().status()
                resized = resize_design(current, int(status["width"]), int(status["height"]))
                saved = save_design(resized, expected_revision=current["revision"])
                _, preview = render_design(saved)
                self._json(200, {"design": saved, "board_model": status.get("board_model"), "preview_png": base64.b64encode(preview).decode("ascii")})
                return
            if path == "/api/studio/upload":
                design = validate_design(value.get("design"))
                current = read_design()
                if int(value.get("revision", -1)) != current["revision"] or design["revision"] != current["revision"]:
                    raise RevisionConflict(current)
                frame, preview = render_design(design)
                with display_lock():
                    device = self._device()
                    status = device.status()
                    if (design["width"], design["height"]) != (int(status["width"]), int(status["height"])):
                        raise DeviceError(f"Design is {design['width']}×{design['height']}; board is {status['width']}×{status['height']}. Resize the design before uploading.")
                    result = device.show(frame)
                self._json(200, {"display": result, "revision": design["revision"], "preview_png": base64.b64encode(preview).decode("ascii")})
                return
            self._json(404, {"error": "Not found"})
        except RevisionConflict as exc:
            self._json(409, {"error": str(exc), "design": exc.current})
        except (DesignError, ValueError, TypeError) as exc:
            self._json(400, {"error": str(exc)})
        except (DeviceError, RuntimeError) as exc:
            self._json(503, {"error": str(exc)})


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="paperstudio", description="Open a local visual editor for the Wireless Paper display.")
    parser.add_argument("--host", default="127.0.0.1", help="Use loopback; Docker may bind 0.0.0.0 behind a localhost-only port mapping")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--no-browser", action="store_true", help="Do not open a browser window")
    args = parser.parse_args(argv)
    loopback_hosts = {"127.0.0.1", "localhost", "::1"}
    docker_bind = args.host == "0.0.0.0" and os.environ.get("PAPER_AGENT_DOCKER") == "1"
    if args.host not in loopback_hosts and not docker_bind:
        parser.error("Paper Studio binds to loopback by default. 0.0.0.0 is allowed only for the Docker Compose service.")
    token = secrets.token_urlsafe(24)
    try:
        server = StudioServer((args.host, args.port), token)
    except OSError as exc:
        parser.error(f"Could not start the local Studio server: {exc}")
    host, port = server.server_address[:2]
    url_host = "[::1]" if host == "::1" else "127.0.0.1"
    url = f"http://{url_host}:{port}/"
    print(f"Wireless Paper Studio is available at {url}")
    if docker_bind:
        print("The Docker Compose port mapping must remain bound to 127.0.0.1. Press Ctrl+C to stop.")
    else:
        print("This server accepts connections from this computer only. Press Ctrl+C to stop.")
    if not args.no_browser:
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopping Wireless Paper Studio.")
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
