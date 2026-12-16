"""Tokens that URLs carry never reach a log line."""

import logging
import runpy
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from gunicorn.config import Config

from core.log_redaction import RedactSecretsFilter, redact_secrets

GUNICORN_CONF = Path(__file__).resolve().parents[2] / "gunicorn.conf.py"


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("/t/PUB?r=REC", "/t/REDACTED?r=REDACTED"),
        (
            "/api/v1.0/downloads/PUB/files/f1/download/?resume=RES&preview=1",
            "/api/v1.0/downloads/REDACTED/files/f1/download/?resume=REDACTED&preview=1",
        ),
        (
            "/api/v1.0/webhooks/scan-result/?file_id=f1&secret=HOOK",
            "/api/v1.0/webhooks/scan-result/?file_id=f1&secret=REDACTED",
        ),
        ("/inbox/claim?token=CLAIM", "/inbox/claim?token=REDACTED"),
        ("/d/LINK", "/d/REDACTED"),
        (
            "/api/v1.0/public-deposit-spaces/LINK/",
            "/api/v1.0/public-deposit-spaces/REDACTED/",
        ),
        ('"GET /t/PUB HTTP/1.1"', '"GET /t/REDACTED HTTP/1.1"'),
        # A bare query string, as Gunicorn's %(q)s atom holds it.
        ("r=REC&preview=1", "r=REDACTED&preview=1"),
        # Routes and parameters without a token stay readable.
        ("/transfers/42?search=report", "/transfers/42?search=report"),
        ("/api/v1.0/transfers/?deactivated=1", "/api/v1.0/transfers/?deactivated=1"),
    ],
)
def test_redact_secrets(raw, expected):
    assert redact_secrets(raw) == expected


def test_django_request_log_drops_the_token():
    record = logging.LogRecord(
        "django.request",
        logging.WARNING,
        __file__,
        1,
        "Not Found: %s",
        ("/api/v1.0/downloads/PUB/",),
        None,
    )
    assert RedactSecretsFilter().filter(record)
    assert record.getMessage() == "Not Found: /api/v1.0/downloads/REDACTED/"


def test_gunicorn_access_log_drops_the_tokens():
    logger_class = runpy.run_path(str(GUNICORN_CONF))["RedactingLogger"]
    logger = logger_class(Config())
    resp = SimpleNamespace(status="200 OK", response_length=10, sent=10, headers=[])
    req = SimpleNamespace(headers=[("REFERER", "https://x/t/REF?r=REC2")])
    environ = {
        "REQUEST_METHOD": "GET",
        "RAW_URI": "/api/v1.0/downloads/PUB/?r=REC",
        "PATH_INFO": "/api/v1.0/downloads/PUB/",
        "QUERY_STRING": "r=REC",
        "SERVER_PROTOCOL": "HTTP/1.1",
        "REMOTE_ADDR": "127.0.0.1",
        "HTTP_REFERER": "https://x/t/REF?r=REC2",
    }

    atoms = logger.atoms(resp, req, environ, timedelta(seconds=1))

    line = " ".join(str(value) for value in atoms.values())
    for secret in ("PUB", "REC", "REF"):
        assert secret not in line
    assert atoms["r"] == "GET /api/v1.0/downloads/REDACTED/?r=REDACTED HTTP/1.1"
