"""Gunicorn-django settings"""
# pylint: disable=invalid-name,wrong-import-position

import os
import sys

from gunicorn.glogging import Logger

# Gunicorn reads this file before it loads the app: core is not importable yet.
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from core.log_redaction import redact_secrets

bind = ["0.0.0.0:8000"]
name = "transfers"
python_path = "/app"

# Run
graceful_timeout = 90
timeout = 90
workers = 3

# Logging
# Using '-' for the access log file makes gunicorn log accesses to stdout
accesslog = "-"
# Using '-' for the error log file makes gunicorn log errors to stderr
errorlog = "-"
loglevel = "info"


class RedactingLogger(Logger):
    """Access log without the tokens that URLs carry (core.log_redaction)."""

    def atoms(self, resp, req, environ, request_time):
        return {
            key: redact_secrets(value) if isinstance(value, str) else value
            for key, value in super().atoms(resp, req, environ, request_time).items()
        }


logger_class = RedactingLogger
