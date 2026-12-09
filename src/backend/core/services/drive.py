"""Calls to the Drive external API on behalf of the signed-in user.

Drive accepts the user's OIDC access token when its resource server is
enabled and ``OIDC_RS_ALLOWED_AUDIENCES`` lists our client id. See
https://github.com/suitenumerique/drive/blob/main/docs/resource_server.md
"""

import logging

from django.conf import settings

import requests
from lasuite.oidc_login.middleware import RefreshOIDCAccessToken

logger = logging.getLogger(__name__)

API_TIMEOUT = 10
ERROR_BODY_MAX_LENGTH = 500


class DriveError(Exception):
    """Drive refused a call (``status_code`` set), or could not be reached."""

    def __init__(self, message: str, status_code: int | None = None):
        super().__init__(message)
        self.status_code = status_code


class DriveAuthError(DriveError):
    """The user must sign in again: no access token, or Drive refused it."""


def save_enabled() -> bool:
    """Whether recipients may save transfer files to Drive."""
    return bool(settings.DRIVE_SAVE_ENABLED and settings.DRIVE_CONFIG.get("base_url"))


def item_url(item_id: str) -> str:
    """Where the user opens a Drive file in the Drive interface."""
    base = settings.DRIVE_CONFIG["base_url"].rstrip("/")
    return f"{base}/explorer/items/files/{item_id}/"


def get_access_token(request) -> str:
    """Return the session's OIDC access token, refreshed if needed.

    The refresh middleware answers 401 itself when it cannot refresh. We
    raise instead: the frontend reads a 401 as the end of its own session.
    """
    expired = RefreshOIDCAccessToken(lambda _request: None).process_request(request)
    token = request.session.get("oidc_access_token")
    if expired is not None or not token:
        raise DriveAuthError("No valid OIDC access token in the session.")
    return token


def _call(method: str, path: str, token: str, **kwargs) -> dict:
    base = settings.DRIVE_CONFIG["base_url"].rstrip("/")
    try:
        response = requests.request(
            method,
            f"{base}/external_api/v1.0/{path}",
            headers={"Authorization": f"Bearer {token}"},
            timeout=API_TIMEOUT,
            **kwargs,
        )
    except requests.RequestException as exc:
        raise DriveError(f"Drive call {method} {path} failed: {exc}") from exc
    if response.status_code == 401:
        raise DriveAuthError("Drive refused the access token.")
    if not response.ok:
        raise DriveError(
            f"Drive call {method} {path} returned {response.status_code}: "
            f"{response.text[:ERROR_BODY_MAX_LENGTH]}",
            status_code=response.status_code,
        )
    return response.json()


def create_file(token: str, filename: str, size: int) -> dict:
    """Create a pending file at the root of the user's workspace.

    The answer carries ``policy``, a presigned PUT URL that expires after
    ``AWS_S3_UPLOAD_POLICY_EXPIRATION`` on Drive (60 s by default). Drive
    signs ``size`` as the Content-Length of that PUT.
    """
    return _call(
        "POST",
        "items/",
        token,
        json={"type": "file", "filename": filename, "size": size},
    )


def upload_ended(token: str, item_id: str) -> dict:
    """Tell Drive that the bytes are in place, so it checks and publishes the file."""
    return _call("POST", f"items/{item_id}/upload-ended/", token)
