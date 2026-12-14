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
    """The user must sign in again: the session has no valid access token."""


class DriveAccountRefused(DriveError):
    """Drive refused an access token that the identity provider accepts.

    Usually the user never opened Drive: its resource server does not create
    accounts. Signing in again does not help, so the user must open Drive.
    """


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


def _token_is_active(token: str) -> bool:
    """Ask the identity provider whether it still accepts ``token``.

    A sign-out elsewhere revokes the token before its local expiry. Drive then
    answers 401, like it does for a user it does not know.
    """
    try:
        response = requests.get(
            settings.OIDC_OP_USER_ENDPOINT,
            headers={"Authorization": f"Bearer {token}"},
            timeout=API_TIMEOUT,
        )
    except requests.RequestException as exc:
        raise DriveError(f"The identity provider could not be reached: {exc}") from exc
    if response.status_code in (401, 403):
        return False
    if not response.ok:
        raise DriveError(f"The identity provider returned {response.status_code}.")
    return True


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
        if not _token_is_active(token):
            raise DriveAuthError("The identity provider revoked the access token.")
        raise DriveAccountRefused(
            f"Drive refused the access token: {response.text[:ERROR_BODY_MAX_LENGTH]}",
            status_code=401,
        )
    if not response.ok:
        raise DriveError(
            f"Drive call {method} {path} returned {response.status_code}: "
            f"{response.text[:ERROR_BODY_MAX_LENGTH]}",
            status_code=response.status_code,
        )
    try:
        return response.json()
    except ValueError as exc:
        raise DriveError(f"Drive call {method} {path} returned no JSON.") from exc


def create_file(token: str, filename: str, size: int) -> dict:
    """Create a pending file at the root of the user's workspace.

    The answer carries ``policy``, a presigned PUT URL that expires after
    ``AWS_S3_UPLOAD_POLICY_EXPIRATION`` on Drive (60 s by default). Drive
    signs ``size`` as the Content-Length of that PUT.
    """
    item = _call(
        "POST",
        "items/",
        token,
        json={"type": "file", "filename": filename, "size": size},
    )
    if not isinstance(item, dict) or not item.get("id") or not item.get("policy"):
        raise DriveError("Drive created an item without an id or an upload URL.")
    return item


def item_exists(token: str, item_id: str) -> bool:
    """Whether the item is still in the user's Drive, out of the trash.

    Drive answers 404 once it purged the item, and fills ``deleted_at``
    while the item is in the trash.
    """
    item = _get_item(token, item_id)
    return item is not None and item.get("deleted_at") is None


def upload_was_ended(token: str, item_id: str) -> bool:
    """Whether Drive already accepted the end of this upload.

    Drive deletes an upload that it refuses, and answers 400 to a second
    ``upload-ended``: a kept item out of ``pending`` was accepted.
    """
    item = _get_item(token, item_id)
    return item is not None and item.get("upload_state") not in (None, "pending")


def _get_item(token: str, item_id: str) -> dict | None:
    try:
        item = _call("GET", f"items/{item_id}/", token)
    except DriveError as exc:
        if exc.status_code == 404:
            return None
        raise
    return item if isinstance(item, dict) else None


def upload_ended(token: str, item_id: str) -> dict:
    """Tell Drive that the bytes are in place, so it checks and publishes the file."""
    return _call("POST", f"items/{item_id}/upload-ended/", token)
