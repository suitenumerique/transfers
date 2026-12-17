"""Development stand-in for the DeployCenter entitlements API.

It answers ``GET <any path>?service_id=&siret=&account_email=...`` with
``{"entitlements": {"can_access": ..., "can_access_reason": ...}}``, as
``core.entitlements.backends.deploycenter`` expects.

Standard library only. Configuration (environment variables):
MOCK_PORT, MOCK_DEPLOYCENTER_API_KEY, MOCK_DEPLOYCENTER_DENIED_EMAILS and
MOCK_DEPLOYCENTER_DENIED_SIRETS (comma-separated lists),
MOCK_DEPLOYCENTER_DOWN_EMAILS (these users get a 503, to test the outage path).
"""

# A dev-only server: it logs to stdout, listens on all interfaces of its
# container.
# ruff: noqa: T201, S104

import json
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

PORT = int(os.environ.get("MOCK_PORT", "8000"))
API_KEY = os.environ.get("MOCK_DEPLOYCENTER_API_KEY", "deploycenter-dev-key")
REQUIRED_PARAMS = ("service_id", "account_type", "account_id", "account_email", "siret")


def env_set(name):
    return {
        item.strip().lower()
        for item in os.environ.get(name, "").split(",")
        if item.strip()
    }


DENIED_EMAILS = env_set("MOCK_DEPLOYCENTER_DENIED_EMAILS")
DENIED_SIRETS = env_set("MOCK_DEPLOYCENTER_DENIED_SIRETS")
DOWN_EMAILS = env_set("MOCK_DEPLOYCENTER_DOWN_EMAILS")


def log(message, *args):
    print(f"[deploycenter] {message % args}", flush=True)


def decide(params):
    """Return (HTTP status, body) for one entitlements query."""
    missing = [name for name in REQUIRED_PARAMS if not params.get(name)]
    if missing:
        return 400, {name: ["This field is required."] for name in missing}
    email = params["account_email"].lower()
    if email in DOWN_EMAILS:
        return 503, {"detail": "Service unavailable (mock outage)."}
    if email in DENIED_EMAILS:
        reason = "not_activated"
    elif params["siret"].lower() in DENIED_SIRETS:
        reason = "organization_not_activated"
    else:
        reason = None
    return 200, {
        "entitlements": {"can_access": reason is None, "can_access_reason": reason}
    }


class Handler(BaseHTTPRequestHandler):
    def answer(self, status, payload):
        body = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        url = urlsplit(self.path)
        if url.path == "/health":
            self.answer(200, {"status": "ok"})
            return
        if self.headers.get("X-Service-Auth") != f"Bearer {API_KEY}":
            log("refused a request with a wrong X-Service-Auth header")
            self.answer(401, {"detail": "Invalid service credentials."})
            return
        params = {key: values[0] for key, values in parse_qs(url.query).items()}
        status, payload = decide(params)
        log(
            "%s siret=%s -> %s %s",
            params.get("account_email"),
            params.get("siret"),
            status,
            json.dumps(payload),
        )
        self.answer(status, payload)

    def log_message(self, *args):
        pass


if __name__ == "__main__":
    log("listening on port %d, denied emails: %s", PORT, sorted(DENIED_EMAILS) or "-")
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
