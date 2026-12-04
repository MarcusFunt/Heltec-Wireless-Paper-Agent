#!/usr/bin/env python3
"""Live display and Wi-Fi API smoke test; changes the screen."""
import argparse
import atexit
import json
import os
import sys
import time

import requests

parser = argparse.ArgumentParser(description=__doc__, epilog="Provided as is, without warranty. You accept all risk from installation and use.")
parser.add_argument("--url", required=True)
args = parser.parse_args()
token = os.environ.get("PAPER_AGENT_TOKEN", "")
if len(token) != 64:
    raise SystemExit("Set PAPER_AGENT_TOKEN to the 64-character board API token from USB serial.")

base = args.url.rstrip("/")
session = requests.Session()
session.trust_env = False
session.headers["Authorization"] = "Bearer " + token
anonymous = requests.Session()
anonymous.trust_env = False
assert anonymous.get(base + "/api/status", timeout=10).status_code == 401
assert anonymous.get(base + "/api/status", headers={"Authorization": "Bearer " + "0" * 64}, timeout=10).status_code == 401


def get(path):
    response = session.get(base + path, timeout=10)
    response.raise_for_status()
    return response


def wait(job):
    for _ in range(120):
        data = get("/api/status").json()
        if data.get("failed_job") == job:
            raise AssertionError(f"Display job {job} failed: {data}")
        if data["completed_job"] == job and not data["busy"]:
            assert not data["display_error"], data
            return
        time.sleep(0.5)
    raise AssertionError("Display update timeout")


saved_frame = None
screen_may_have_changed = False


def restore_display():
    """Restore the board's original frame after a successful or failed run."""
    global screen_may_have_changed
    if saved_frame is None or not screen_may_have_changed:
        return
    status = get("/api/status").json()
    if status["busy"]:
        wait(status["accepted_job"])
    response = session.post(
        base + "/api/frame",
        data=saved_frame,
        headers={"Content-Type": "application/octet-stream"},
        timeout=20,
    )
    assert response.status_code == 202, (response.status_code, response.text)
    wait(response.json()["job"])
    assert get("/api/frame").content == saved_frame, "Original display frame was not restored"
    screen_may_have_changed = False


def restore_display_on_exit():
    try:
        restore_display()
    except Exception as exc:
        print(
            "WARNING: display restoration failed; run paperctl sync to restore the saved dashboard. "
            f"Details: {exc}",
            file=sys.stderr,
        )


atexit.register(restore_display_on_exit)


initial = get("/api/status").json()
width, height = initial["width"], initial["height"]
stride = (width + 7) // 8
frame_size = stride * height
assert initial["frame_bytes"] == frame_size and initial["http_port"] == 80
assert "ssid" not in initial and "ssid_configured" in initial
assert initial["lora_enabled"] is False, "Firmware must report the radio disabled"
assert initial["hotspot_active"] is initial["provisioning_mode"]
assert initial.get("wifi_shutdown_allowed") is False

portal = anonymous.get(base + "/", timeout=10)
portal.raise_for_status()
if initial["provisioning_mode"]:
    assert "Connect to Wi-Fi" in portal.text
    assert 'type="password"' in portal.text
    scan = anonymous.get(base + "/setup/networks", timeout=30)
    scan.raise_for_status()
    networks = scan.json()["networks"]
    assert isinstance(networks, list) and all("ssid" in item and "rssi" in item and "secure" in item for item in networks)
    # Invalid settings must be rejected before they replace a saved configuration.
    invalid = anonymous.post(base + "/setup/connect", json={"ssid": "", "password": ""}, timeout=10)
    assert invalid.status_code == 400
    assert get("/api/status").json()["ssid_configured"] == initial["ssid_configured"]
else:
    assert "Wireless Paper Agent" in portal.text
    assert anonymous.get(base + "/setup/networks", timeout=10).status_code == 403

# Old radio endpoints must not exist, even for an authenticated client.
for path in ("/api/lora/status", "/api/lora/config", "/api/lora/activate", "/api/lora/send", "/api/lora/messages", "/api/radio", "/api/hotspot"):
    response = session.get(base + path, timeout=10)
    assert response.status_code == 404, (path, response.status_code, response.text)
for path, payload in (("/api/lora/activate", {"enabled": True}), ("/api/lora/send", {"text": "must not transmit"})):
    response = session.post(base + path, json=payload, timeout=10)
    assert response.status_code == 404, (path, response.status_code, response.text)


def check_connectivity_policy():
    for mode in ("off", "sleep", "deep-sleep"):
        response = session.post(base + "/api/power", json={"mode": mode}, timeout=10)
        assert response.status_code == 403, (mode, response.status_code, response.text)
    for action in ({"action": "wifi", "seconds": 15}, {"action": "wifi", "enabled": False}, {"action": "off"}):
        response = session.post(base + "/api/display", json=action, timeout=10)
        assert response.status_code == 400, (action, response.status_code, response.text)
    response = session.post(base + "/api/power", json={"mode": "online"}, timeout=10)
    response.raise_for_status()
    status = get("/api/status").json()
    assert status["hotspot_active"] == initial["hotspot_active"]
    assert status["provisioning_mode"] == initial["provisioning_mode"]
    assert not status["wifi_shutdown_allowed"]
    assert status["power_mode"] == "online" and status["ip"] == initial["ip"]


check_connectivity_policy()
if initial["busy"]:
    wait(initial["accepted_job"])
before = get("/api/frame").content
saved_frame = before
for document in ([], {"ops": "bad"}, {"ops": [{"type": "line", "x": 1, "y": 2}]},
                 {"text": "bad", "size": 99}, {"clear": "bad"}, {"text": "bad", "color": "red"},
                 {"text": "bad", "background": "blue"}, {"text": "bad", "x": "8"},
                 {"text": "bad", "wrap": "yes"},
                 {"ops": [{"type": "text", "x": 0, "y": 0, "text": "bad", "color": "red"}]}):
    response = session.post(base + "/api/display", json=document, timeout=10)
    assert response.status_code == 400, (document, response.status_code, response.text)
response = session.post(base + "/api/frame", data=b"\0invalid", headers={"Content-Type": "application/octet-stream"}, timeout=10)
assert response.status_code == 400
assert get("/api/frame").content == before

frame = bytes(0 if i % 7 == 0 else 255 if i % 7 == 1 else (i * 17) & 255 for i in range(frame_size))
screen_may_have_changed = True
response = session.post(base + "/api/frame", data=frame, headers={"Content-Type": "application/octet-stream"}, timeout=10)
assert response.status_code == 202, (response.status_code, response.text)
job = response.json()["job"]
if initial["board_model"].startswith("Heltec Wireless Paper"):
    response = session.post(base + "/api/display", json={"text": "Must be rejected while updating"}, timeout=10)
    assert response.status_code == 409, (response.status_code, response.text)
wait(job)
assert get("/api/frame").content == frame, "Binary image did not round trip exactly"


def draw(document):
    response = session.post(base + "/api/display", json=document, timeout=10)
    assert response.status_code == 202, (document, response.status_code, response.text)
    wait(response.json()["job"])
    return get("/api/frame").content


small = draw({"text": "A", "size": 1, "x": 0, "y": 0, "color": "black", "background": "white", "wrap": False})
large = draw({"text": "A", "size": 3, "x": 12, "y": 15, "color": "white", "background": "black", "wrap": False})
expected = bytearray(frame_size)
for y in range(height):
    for x in range(width):
        expected[y * stride + x // 8] |= 128 >> (x % 8)
for y in range(8):
    for x in range(6):
        if small[y * stride + x // 8] & (128 >> (x % 8)):
            for dy in range(3):
                for dx in range(3):
                    xx, yy = 12 + x * 3 + dx, 15 + y * 3 + dy
                    expected[yy * stride + xx // 8] &= ~(128 >> (xx % 8))
assert large == bytes(expected), "Text size, position, ink, or background pixels are wrong"
inherited = draw({"size": 3, "color": "#FFFFFF", "background": "#000000", "wrap": False,
                  "ops": [{"type": "text", "x": 12, "y": 15, "text": "A"}]})
assert inherited == large, "Text operation did not inherit settings"
layered = draw({"clear": False, "ops": [{"type": "rect", "x": width - 40, "y": height - 22,
                                         "w": 10, "h": 10, "fill": True, "color": "white"}]})
for y in range(height - 22, height - 12):
    for x in range(width - 40, width - 30):
        expected[y * stride + x // 8] &= ~(128 >> (x % 8))
assert layered == bytes(expected), "Named shape color or retained background is wrong"
assert "Text and drawing" in get("/api").text

message = "Agent ready\n" + initial["ip"] + ("\n\nWi-Fi setup:\n192.168.4.1" if initial["provisioning_mode"] else "")
response = session.post(base + "/api/display", json={"text": message, "size": 1 if width < 200 else 2}, timeout=10)
assert response.status_code == 202, (response.status_code, response.text)
wait(response.json()["job"])
assert any(get("/api/frame").content), "Text produced a blank frame"
restore_display()
atexit.unregister(restore_display_on_exit)
final = get("/api/status").json()
passed = ["bearer authentication", "radio disabled and legacy endpoints absent", "Wi-Fi provisioning portal and access control",
          "malformed input rejection", "rejected requests do not change the screen", "binary bitmap including null bytes",
          "busy rejection", "completed image round trip", "text size and positioning", "named ink and background colors",
          "global text settings inherited by operations", "retained image with named shape colors", "API reference", "text pixels",
          "original display frame restored"]
print(json.dumps({"passed": passed, "final_status": final}, indent=2))
