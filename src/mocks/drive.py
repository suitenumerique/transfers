"""Development stand-in for Drive (La Suite "Fichiers"): file picker and downloads.

It serves what ``@gouvfr-lasuite/drive-sdk`` and the Drive import task use:

* ``GET /sdk?token=`` is the picker popup. It posts the selection to the relay.
* ``GET|POST /api/v1.0/sdk-relay/events/<token>/`` is the relay that the
  SDK polls from the Transfers page (cross-origin, hence CORS).
* ``GET /media/<id>/`` is the permalink. It redirects to ``/download/<id>/``,
  as the real Drive redirects to its object storage.

The browser and the worker must reach Drive on the same URL (the backend only
imports from ``DRIVE_BASE_URL``). Compose gives this container the network
alias ``drive.localhost``, and browsers resolve ``*.localhost`` to loopback.

Standard library only. Configuration (environment variables):
MOCK_PORT, MOCK_DRIVE_BASE_URL (the public URL, used in the permalinks).
"""

# A dev-only server: it logs to stdout, listens on all interfaces of its
# container.
# ruff: noqa: T201, S104

import hashlib
import html
import json
import os
import re
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

PORT = int(os.environ.get("MOCK_PORT", "8990"))
BASE_URL = os.environ.get("MOCK_DRIVE_BASE_URL", f"http://drive.localhost:{PORT}")
MIB = 1024 * 1024
RELAY_PATH = re.compile(r"^/api/v1\.0/sdk-relay/events/([A-Za-z0-9_-]{1,128})/$")
MEDIA_PATH = re.compile(r"^/media/([a-z0-9-]+)/$")
DOWNLOAD_PATH = re.compile(r"^/download/([a-z0-9-]+)/$")


# Bounds the relay, which anyone who reaches the port can write to.
MAX_RELAY_BODY = 64 * 1024
MAX_RELAY_EVENTS = 100


class TextBody:
    def __init__(self, text):
        self.data = text.encode()
        self.size = len(self.data)

    def chunks(self, size, step):
        for start in range(0, size, step):
            yield self.data[start : min(start + step, size)]


class BinaryBody:
    """Deterministic, incompressible-looking bytes, generated one block at a
    time so that a large file never sits in memory."""

    def __init__(self, size):
        self.size = size

    def chunks(self, size, step):
        for index, start in enumerate(range(0, size, step)):
            seed = hashlib.shake_256(index.to_bytes(8, "big"))
            yield seed.digest(min(step, size - start))


# ``served_size``: what the download actually returns, when it differs from
# the size the picker announces. ``status``: an HTTP error instead of bytes.
# ``rate``: bytes per second, to watch the import progress.
FILES = {
    "notes": {
        "filename": "meeting-notes.txt",
        "mimetype": "text/plain",
        "body": TextBody("Meeting notes from the Drive mock.\n" * 40),
    },
    "budget": {
        "filename": "budget-2027.csv",
        "mimetype": "text/csv",
        "body": TextBody("item;amount\nservers;1200\nlicences;300\n"),
    },
    "large": {
        "filename": "survey-export-60MiB.bin",
        "mimetype": "application/octet-stream",
        "body": BinaryBody(60 * MIB),
    },
    "slow": {
        "filename": "slow-download-20MiB.bin",
        "mimetype": "application/octet-stream",
        "body": BinaryBody(20 * MIB),
        "rate": 2 * MIB,
    },
    "eicar": {
        "filename": "eicar-test.txt",
        "mimetype": "text/plain",
        "body": TextBody("The scanner mock reports this file as malware.\n"),
    },
    "gone": {
        "filename": "deleted-in-drive.pdf",
        "mimetype": "application/pdf",
        "body": TextBody("%PDF-1.4\n"),
        "status": 404,
    },
    "mismatch": {
        "filename": "wrong-size.txt",
        "mimetype": "text/plain",
        "body": TextBody("This file is longer than the picker says.\n"),
        "served_size": 20,
    },
}
_relay = {}
_relay_lock = threading.Lock()


def picker_item(file_id):
    entry = FILES[file_id]
    url = f"{BASE_URL}/media/{file_id}/"
    return {
        "id": file_id,
        "title": entry["filename"],
        "filename": entry["filename"],
        "mimetype": entry["mimetype"],
        "size": entry["body"].size,
        "type": "file",
        "url": url,
        "url_permalink": url,
        "url_preview": url,
    }


PICKER_PAGE = """<!DOCTYPE html>
<html lang="en">
<head><meta charset="utf-8"><title>Drive mock - pick files</title>
<style>
body {{ font-family: sans-serif; margin: 2rem; }}
li {{ list-style: none; margin: .4rem 0; }}
small {{ color: #666; }}
button {{ margin-right: 1rem; padding: .5rem 1rem; }}
</style></head>
<body>
<h1>Drive mock</h1>
<p>Select files to attach. See <code>src/mocks/README.md</code> for the
behaviour of each file.</p>
<form id="picker"><ul>{items}</ul>
<button type="submit">Select</button>
<button type="button" id="cancel">Cancel</button></form>
<p id="status"></p>
<script>
const token = new URLSearchParams(location.search).get("token");
const items = {catalogue};
async function send(event) {{
  await fetch(`/api/v1.0/sdk-relay/events/${{token}}/`, {{
    method: "POST",
    headers: {{"Content-Type": "application/json"}},
    body: JSON.stringify(event),
  }});
  document.getElementById("status").textContent = "Sent. You can close this window.";
}}
document.getElementById("picker").addEventListener("submit", (e) => {{
  e.preventDefault();
  const picked = [...document.querySelectorAll("input:checked")].map((i) => items[i.value]);
  send({{type: "ITEMS_SELECTED", data: {{items: picked}}}});
}});
document.getElementById("cancel").addEventListener("click", () => send({{type: "CANCEL", data: {{}}}}));
</script>
</body></html>
"""


def render_picker():
    catalogue = {file_id: picker_item(file_id) for file_id in FILES}
    rows = "".join(
        f'<li><label><input type="checkbox" name="file" value="{file_id}"> '
        f"{html.escape(item['filename'])} <small>{item['size']} bytes</small>"
        f"</label></li>"
        for file_id, item in catalogue.items()
    )
    # "</" would end the script element early.
    data = json.dumps(catalogue).replace("</", "<\\/")
    return PICKER_PAGE.format(items=rows, catalogue=data).encode()


def log(message, *args):
    print(f"[drive] {message % args}", flush=True)


class Handler(BaseHTTPRequestHandler):
    def send_body(self, status, body, content_type, extra_headers=()):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        for name, value in extra_headers:
            self.send_header(name, value)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def send_json(self, status, payload):
        # The SDK polls the relay from the Transfers origin, without cookies.
        self.send_body(
            status,
            json.dumps(payload).encode(),
            "application/json",
            [("Access-Control-Allow-Origin", "*")],
        )

    def do_OPTIONS(self):
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.end_headers()

    def do_GET(self):
        url = urlsplit(self.path)
        if url.path == "/health":
            self.send_json(200, {"status": "ok"})
        elif url.path in ("/sdk", "/sdk/"):
            if not parse_qs(url.query).get("token"):
                self.send_body(400, b"token is required", "text/plain")
            else:
                self.send_body(200, render_picker(), "text/html; charset=utf-8")
        elif match := RELAY_PATH.match(url.path):
            with _relay_lock:
                event = _relay.pop(match.group(1), {})
            self.send_json(200, event)
        elif match := MEDIA_PATH.match(url.path):
            self.redirect_to_download(match.group(1))
        elif match := DOWNLOAD_PATH.match(url.path):
            self.download(match.group(1))
        else:
            self.send_json(404, {"detail": "Not found."})

    do_HEAD = do_GET

    def do_POST(self):
        match = RELAY_PATH.match(urlsplit(self.path).path)
        if not match:
            self.send_json(404, {"detail": "Not found."})
            return
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = -1
        # read(-1) would read to the end of the stream, past the limit.
        if length < 0:
            self.send_json(400, {"detail": "Invalid Content-Length."})
            return
        if length > MAX_RELAY_BODY:
            self.send_json(413, {"detail": "Event too large."})
            return
        body = self.rfile.read(length)
        try:
            event = json.loads(body)
        except ValueError:
            self.send_json(400, {"detail": "Body must be JSON."})
            return
        with _relay_lock:
            _relay[match.group(1)] = event
            while len(_relay) > MAX_RELAY_EVENTS:
                del _relay[next(iter(_relay))]
        log("picker sent %s", event.get("type"))
        self.send_json(201, {})

    def redirect_to_download(self, file_id):
        if file_id not in FILES:
            self.send_json(404, {"detail": "Not found."})
            return
        self.send_response(302)
        self.send_header("Location", f"/download/{file_id}/")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def download(self, file_id):
        entry = FILES.get(file_id)
        if entry is None or "status" in entry:
            log("download of %s answered with an error", file_id)
            self.send_json(entry["status"] if entry else 404, {"detail": "Not found."})
            return
        size = entry.get("served_size", entry["body"].size)
        log("download of %s (%d bytes)", entry["filename"], size)
        self.send_response(200)
        self.send_header("Content-Type", entry["mimetype"])
        self.send_header("Content-Length", str(size))
        self.end_headers()
        if self.command == "HEAD":
            return
        rate = entry.get("rate")
        for chunk in entry["body"].chunks(size, rate or MIB):
            self.wfile.write(chunk)
            if rate:
                time.sleep(1)

    def log_message(self, *args):
        pass


if __name__ == "__main__":
    log("listening on port %d, public URL %s", PORT, BASE_URL)
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
