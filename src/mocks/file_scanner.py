"""Development stand-in for the file-scanner service (API v2.0).

It accepts ``POST /api/v2.0/scan-async``, fetches the file from its presigned
URL, then posts a verdict to the webhook. It does not scan the content: a
marker in the file name selects the verdict (see ``VERDICT_MARKERS``).

It checks every claim of the request JWT (iss, aud, exp, htm, htu, bh), but
not its Ed25519 signature: the Python standard library cannot verify it.

Standard library only. Configuration (environment variables):
MOCK_PORT, MOCK_SCAN_DELAY (seconds), MOCK_SCAN_ISSUER, MOCK_SCAN_AUDIENCE.
"""

# A dev-only server: it logs to stdout, listens on all interfaces of its
# container, and fetches the URLs that the backend sends.
# ruff: noqa: T201, S104, S310

import base64
import hashlib
import json
import os
import threading
import time
import urllib.error
import urllib.request
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PORT = int(os.environ.get("MOCK_PORT", "8000"))
DELAY = float(os.environ.get("MOCK_SCAN_DELAY", "3"))
ISSUER = os.environ.get("MOCK_SCAN_ISSUER", "transfers")
AUDIENCE = os.environ.get("MOCK_SCAN_AUDIENCE", "file-scanner")
API_VERSION = "v2.0"
SCAN_PATH = f"/api/{API_VERSION}/scan-async"

# The first marker found in the lower-cased file name wins. "lost" sends no
# webhook at all, so the file stays PENDING until the reaper submits it again.
VERDICT_MARKERS = (
    ("lost", "lost"),
    ("eicar", "malware"),
    ("flagged", "flagged"),
    ("password", "partial"),
    ("engine-error", "error"),
    ("undecryptable", "file_error"),
    ("unreachable", "transient_error"),
)
SLOW_MARKER = "slow"
SLOW_FACTOR = 10


def log(message, *args):
    print(f"[file-scanner] {message % args}", flush=True)


def b64url_decode(value):
    return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))


def check_token(header, method, path, body):
    """Return the reason the token is refused, or None."""
    if not header.startswith("Bearer "):
        return "missing Bearer token"
    try:
        head, payload, _signature = header[len("Bearer ") :].split(".")
        head = json.loads(b64url_decode(head))
        claims = json.loads(b64url_decode(payload))
    except ValueError:
        return "malformed JWT"
    body_hash = (
        base64.urlsafe_b64encode(hashlib.sha256(body).digest()).rstrip(b"=").decode()
    )
    expected = {
        "alg": (head.get("alg"), "EdDSA"),
        "iss": (claims.get("iss"), ISSUER),
        "aud": (claims.get("aud"), AUDIENCE),
        "htm": (claims.get("htm"), method),
        "htu": (claims.get("htu"), path),
        "bh": (claims.get("bh"), body_hash),
    }
    for name, (got, want) in expected.items():
        if got != want:
            return f"claim {name} is {got!r}, expected {want!r}"
    if not isinstance(claims.get("exp"), int) or claims["exp"] < time.time():
        return "token expired"
    return None


def pick_outcome(filename):
    lowered = filename.lower()
    for marker, outcome in VERDICT_MARKERS:
        if marker in lowered:
            return outcome
    return "clean"


def verdict_payload(job, outcome):
    base = {"job_id": job["job_id"], "api_version": API_VERSION}
    if outcome == "file_error":
        return {
            **base,
            "status": "error",
            "error_kind": "file",
            "error": "Decryption failed: authentication tag mismatch.",
        }
    if outcome == "transient_error":
        return {
            **base,
            "status": "error",
            "error_kind": "transient",
            "error": "Download failed: connection refused.",
        }
    verdict = {"kind": outcome}
    if outcome == "malware":
        verdict["reason"] = "Win.Test.EICAR_HDB-1"
    elif outcome == "flagged":
        verdict["reason"] = "Policy.Mock"
    elif outcome == "partial":
        verdict["reason"] = "PASSWORD-PROTECTED"
    elif outcome == "error":
        verdict["reason"] = "Engine timeout."
    return {
        **base,
        "status": "done",
        "verdicts": {"malware": verdict},
        "scanners": [
            {"scanner": name, "category": "malware", **verdict}
            for name in job["scanners"]
        ],
    }


def fetch_size(url):
    with urllib.request.urlopen(url, timeout=60) as response:
        size = 0
        while chunk := response.read(1024 * 1024):
            size += len(chunk)
    return size


def deliver(webhook_url, payload):
    data = json.dumps(payload).encode()
    for attempt in range(1, 4):
        request = urllib.request.Request(
            webhook_url, data=data, headers={"Content-Type": "application/json"}
        )
        try:
            with urllib.request.urlopen(request, timeout=10) as response:
                log("job %s: webhook answered %s", payload["job_id"], response.status)
                return
        except (urllib.error.URLError, OSError) as exc:
            log(
                "job %s: webhook attempt %d failed: %s", payload["job_id"], attempt, exc
            )
            time.sleep(2**attempt)


def run_job(job):
    outcome = pick_outcome(job["filename"])
    delay = DELAY * (SLOW_FACTOR if SLOW_MARKER in job["filename"].lower() else 1)
    time.sleep(delay)
    if outcome == "lost":
        log("job %s: %r dropped, no webhook", job["job_id"], job["filename"])
        return
    try:
        size = fetch_size(job["url"])
    except (urllib.error.URLError, OSError) as exc:
        log("job %s: cannot fetch the file: %s", job["job_id"], exc)
        outcome = "transient_error"
    else:
        log("job %s: fetched %d bytes of %r", job["job_id"], size, job["filename"])
    log("job %s: verdict %s", job["job_id"], outcome)
    deliver(job["webhook_url"], verdict_payload(job, outcome))


class Handler(BaseHTTPRequestHandler):
    def answer(self, status, payload):
        body = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path == "/health":
            self.answer(200, {"status": "ok"})
        else:
            self.answer(404, {"detail": "Not found."})

    def do_POST(self):
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        if self.path != SCAN_PATH:
            self.answer(404, {"detail": "Not found."})
            return
        refusal = check_token(
            self.headers.get("Authorization", ""), "POST", self.path, body
        )
        if refusal:
            log("refused a request: %s", refusal)
            self.answer(401, {"detail": refusal})
            return
        try:
            request = json.loads(body)
            job = {
                "job_id": str(uuid.uuid4()),
                "url": request["url"],
                "webhook_url": request["webhook_url"],
                "filename": request.get("filename", ""),
                "scanners": request.get("scanners") or ["clamav"],
            }
        except (ValueError, KeyError, TypeError) as exc:
            self.answer(400, {"detail": f"Bad request body: {exc!r}"})
            return
        encryption = request.get("encryption")
        missing = {"key", "chunk_size", "file_id", "parts"} - set(encryption or {})
        if encryption is not None and missing:
            self.answer(400, {"detail": f"encryption lacks {sorted(missing)}"})
            return
        log("job %s: queued %r", job["job_id"], job["filename"])
        threading.Thread(target=run_job, args=(job,), daemon=True).start()
        self.answer(202, {"job_id": job["job_id"], "status": "queued"})

    def log_message(self, *args):
        pass


if __name__ == "__main__":
    log("listening on port %d, verdict delay %ss", PORT, DELAY)
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
