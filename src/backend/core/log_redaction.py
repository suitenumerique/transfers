"""Remove the bearer tokens that URLs carry before a log line is written.

Download and deposit links hold their token in the path, and the r, token,
resume and secret parameters hold one too: whoever reads the log must not
get them. Same rule as the access log filter in the Caddyfile. Imports
nothing from Django: gunicorn.conf.py loads it before Django starts."""

import logging
import re

_SECRETS = re.compile(
    r"(/t/|/d/|/downloads/|/public-deposit-spaces/)[^/?#\s\"]+"
    r"|((?:^|[?&])(?:r|token|resume|secret)=)[^&#\s\"]*"
)


def redact_secrets(text: str) -> str:
    """Return ``text`` with each URL token replaced by ``REDACTED``."""
    return _SECRETS.sub(lambda m: f"{m.group(1) or m.group(2)}REDACTED", text)


class RedactSecretsFilter(logging.Filter):
    """Applies ``redact_secrets`` to the whole message, which Django's
    request loggers build from the path."""

    def filter(self, record):
        message = record.getMessage()
        redacted = redact_secrets(message)
        if redacted != message:
            record.msg, record.args = redacted, ()
        return True
