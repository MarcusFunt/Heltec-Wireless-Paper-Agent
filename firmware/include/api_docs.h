#pragma once
static const char API_DOCS[] PROGMEM = R"DOC(<!doctype html>
<html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>E-Paper Agent API</title>
<style>body{font:16px system-ui;max-width:850px;margin:32px auto;padding:0 18px;line-height:1.5;color:#20382b}table{border-collapse:collapse;width:100%;display:block;overflow:auto}td,th{padding:9px;border:1px solid #ccc;text-align:left}pre{padding:16px;background:#f1f3ef;white-space:pre-wrap;overflow-wrap:anywhere}code{font-size:14px;overflow-wrap:anywhere}a{color:#265745}</style>
<a href="/">← Display controls</a><h1>E-Paper Agent API</h1>
<p>LoRa is disabled on Heltec boards: the SX1262 is held in reset and this firmware has no radio driver, radio routes, or radio sender. The TRMNL profile has no radio. Device API endpoints, including <code>/api/status</code>, <code>/api/frame</code>, and OTA routes, require <code>Authorization: Bearer TOKEN</code>; unknown <code>/api/…</code> paths also require it. The API token is generated on first boot and is returned only after an explicit <code>PAPER-USB/1</code> enrollment request over USB. Routine <code>identify</code> requests return board identity without credentials. Normal startup never prints the token. Wi-Fi credentials can be set through the setup access point or the host's USB provisioning flow; the per-board OTA key is provisioned over USB. The setup page scans nearby Wi-Fi networks; its scan and credential-saving routes accept requests only from setup-access-point clients. Wi-Fi credentials and OTA key are stored in Preferences NVS, and neither is returned by status or printed to serial. The setup-access-point password is shown on the physical display while Wi-Fi setup is active. If no network is saved, or the saved network cannot be reached at startup, the setup access point opens. Static pages <code>/</code> and <code>/api</code> are public. This API uses HTTP rather than TLS; keep traffic on trusted Wi-Fi. Resolution comes from <code>GET /api/status</code>: Heltec Wireless Paper is 250 × 122, Wireless Tracker V1.1 is 160 × 80, and TRMNL 7.5 OG is 800 × 480.</p>
<h2>Text and drawing</h2><p>Send JSON to <code>POST /api/display</code>, with <code>Content-Type: application/json</code>.</p>
<pre>{
  "text": "Hello!",
  "size": 3,
  "x": 8,
  "y": 8,
  "color": "white",
  "background": "black",
  "wrap": true,
  "clear": true
}</pre>
<table><tr><th>Setting</th><th>Values</th><th>Default</th></tr>
<tr><td>text</td><td>Text, up to 2,000 bytes. Built-in bitmap font; render a bitmap for Unicode or custom fonts.</td><td>Omitted</td></tr>
<tr><td>size</td><td>Integer 1–8. Scale of a 6 × 8 pixel font: size 2 uses a 12 × 16 pixel character cell.</td><td>2 for top-level text; 1 for text operations unless a global size is supplied</td></tr>
<tr><td>x, y</td><td>Text origin in pixels from top left. x: −500 to 1,300; y: −500 to 980. Off-screen pixels are clipped.</td><td>4, 4</td></tr>
<tr><td>color</td><td>"black", "white", "#000000", "#ffffff", or numeric 1 = black / 0 = white. Names are case-insensitive. Sets the default ink for text and all operations.</td><td>"black"</td></tr>
<tr><td>background</td><td>Same color values. Fills the canvas when clear is true; ignored when clear is false.</td><td>"white"</td></tr>
<tr><td>wrap</td><td>true wraps text at the screen edge; false clips long lines. Newlines start at the left edge.</td><td>true</td></tr>
<tr><td>clear</td><td>true starts with the background color; false draws over the last completed picture.</td><td>true</td></tr>
<tr><td>ops</td><td>Array of drawing operations, executed in order after top-level text. Maximum 100 operations.</td><td>No operations</td></tr></table>
<p>The shared API renders black and white on both displays, including the Tracker TFT. Photos can use black-and-white dithering. Large text is clipped if it does not fit; automatic font fitting is not enabled.</p>
<h2>Drawing operations</h2><p>Every operation requires <code>type</code>, <code>x</code>, and <code>y</code>. All accept <code>color</code>, which overrides the global ink. Coordinates use the same ranges as top-level x/y.</p>
<table><tr><th>Type</th><th>Additional settings</th></tr>
<tr><td>text</td><td>text (required), size (1–8), wrap (true/false)</td></tr>
<tr><td>line</td><td>x2, y2 (required end point); one pixel wide</td></tr>
<tr><td>rect</td><td>w (1–800), h (1–480), required, fill (true for solid, default false)</td></tr>
<tr><td>circle</td><td>r (required radius, 1–480), fill (true for solid, default false)</td></tr>
<tr><td>pixel</td><td>No extra settings</td></tr></table>
<pre>{
  "clear": true,
  "background": "white",
  "color": "black",
  "ops": [
    {"type":"rect","x":0,"y":0,"w":250,"h":32,"fill":true},
    {"type":"text","x":8,"y":8,"text":"STATUS","size":2,"color":"white"},
    {"type":"text","x":8,"y":48,"text":"All systems ready","size":1},
    {"type":"circle","x":225,"y":90,"r":12,"fill":false}
  ]
}</pre>
<h2>Images</h2><p>Send exactly <strong>frame_bytes</strong> from <code>GET /api/status</code> (3,904 for Paper, 1,600 for Tracker, 48,000 for TRMNL 7.5 OG) to <code>POST /api/frame</code> with <code>Content-Type: application/octet-stream</code>. Rows are top to bottom. Each row has ceil(width / 8) bytes, most significant bit first; 1 means black. Paper has six padding bits per row; Tracker has none. <code>GET /api/frame</code> returns the last completed frame. The browser controls convert pictures for you.</p>
<h2>Progress and errors</h2><p>Display writes return <code>202 {"accepted":true,"job":NUMBER}</code>. Poll <a href="/api/status">GET /api/status</a> until <code>completed_job</code> matches the job and <code>busy</code> is false. A panel timeout sets <code>display_error</code> and identifies <code>failed_job</code>. The server returns 409 while the screen is busy and 400 for invalid input. JSON is limited to 8,192 bytes. Rejected input does not alter the screen.</p>
<h2>Firmware updates</h2><p>Supported Paper and TRMNL firmware exposes <code>GET /api/ota/challenge</code> and <code>POST /api/ota</code>. The challenge returns a fresh one-use nonce and board identity. The authenticated uploader streams the app image as <code>application/octet-stream</code> and sends <code>X-Paper-OTA-Nonce</code>, <code>X-Paper-OTA-Device</code>, <code>X-Paper-OTA-Digest</code>, <code>X-Paper-OTA-Target</code>, <code>X-Paper-OTA-Model</code>, <code>X-Paper-OTA-Hardware</code>, <code>X-Paper-OTA-Protocol</code>, <code>X-Paper-OTA-Layout</code>, <code>X-Paper-OTA-Proof</code>, and <code>X-Paper-OTA-Size</code>. The proof is HMAC-SHA-256 with that board's separately provisioned 32-byte OTA key over the canonical PAPER-OTA v1 message; the key and passphrase are never sent over Wi-Fi. Nonces expire after 60 seconds and are consumed on the first proof attempt. Five invalid proofs lock OTA for five minutes; a reboot restarts that delay. The board rejects wrong identities, layouts, image digests, unsupported versions, downgrades, and images larger than the inactive application slot.</p><p>After accepting an image, the board reboots into a pending-verification slot. <code>GET /api/status</code> reports <code>ota_pending</code>, <code>ota_health_passed</code>, and <code>ota_confirm_seconds_remaining</code>. After checking identity and health, the host calls authenticated <code>POST /api/ota/confirm</code>. If local checks fail or confirmation does not arrive within 300 seconds, ESP-IDF rolls back to the previous slot. A successful upload response alone does not mean the update is complete.</p>
<h2>Wi-Fi setup</h2><p>If no network is saved, the board starts its WPA2 setup access point. If a saved network cannot be reached after 15 seconds at startup, it starts the access point again. The display shows the setup network name, password, and URL. Join it and open <code>http://192.168.4.1/</code>.</p>
<p><code>GET /setup/networks</code> scans nearby Wi-Fi networks and returns SSID, signal strength, and whether a password is required. <code>POST /setup/connect</code> accepts <code>{"ssid":"Network name","password":"Network password"}</code>, saves both in Preferences NVS, and tries to connect. These two setup routes are restricted to clients in the setup-access-point subnet and do not require the API bearer token. A successful connection restarts the board into station mode. Failed credentials remain saved and the setup page stays available so they can be corrected.</p>
<p>The API token is returned only by explicit USB enrollment; the setup-access-point password is shown on the display while setup mode is active. Station Wi-Fi credentials are not printed. <code>POST /api/power</code> accepts only mode online; off/sleep modes return 403.</p>
<p>Based on the MIT-licensed Wireless Paper API by Ramazan Yavuz. Modified for the Heltec Wireless Paper Agent. Provided as is, without warranty of any kind. You accept all risk from installation and use.</p>
</html>)DOC";
