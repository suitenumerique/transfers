"""Authentication Backends for the transfers core app."""

import logging

from django.conf import settings
from django.contrib import auth
from django.core.exceptions import SuspiciousOperation

import requests
from lasuite.oidc_login.backends import (
    OIDCAuthenticationBackend as LaSuiteOIDCAuthenticationBackend,
)

from core.authentication import (
    LOGIN_ERROR_ACCESS_DENIED,
    LOGIN_ERROR_NOT_PROVISIONED,
    LOGIN_ERROR_UNAVAILABLE,
    OIDC_ACCESS_DENIED_SESSION_KEY,
    UserCannotAccessApp,
    UserNotProvisioned,
)
from core.entitlements import EntitlementsUnavailableError, get_entitlements_backend
from core.models import DuplicateEmailError, User

logger = logging.getLogger(__name__)


class OIDCAuthenticationBackend(LaSuiteOIDCAuthenticationBackend):
    """Custom OIDC Authentication Backend.

    Handles user creation/update from OIDC claims (ProConnect).
    """

    def authenticate(self, request, **kwargs):
        """Authenticate via OIDC and map refused logins to a failure reason.

        A denial, an unknown account with creation disabled, and an unreachable
        entitlements service all fail the login, but carry different reasons
        so the callback can tell the user which happened.
        """
        try:
            return super().authenticate(request, **kwargs)
        except UserCannotAccessApp:
            logger.info("User denied app access by entitlements")
            return self._refuse_login(request, LOGIN_ERROR_ACCESS_DENIED)
        except UserNotProvisioned:
            logger.warning(
                "Login refused: no account matches and OIDC_CREATE_USER is off"
            )
            return self._refuse_login(request, LOGIN_ERROR_NOT_PROVISIONED)
        except EntitlementsUnavailableError:
            logger.warning("Entitlements service unavailable during login")
            return self._fail_login(request, LOGIN_ERROR_UNAVAILABLE)
        except requests.RequestException as exc:
            # The provider timed out or refused: a failed login, not a 500.
            logger.warning(
                "OIDC provider unreachable during login: %s", type(exc).__name__
            )
            return None

    @classmethod
    def _refuse_login(cls, request, reason):
        """Sign out any previous session, then fail the login with ``reason``."""
        # The callback only logs out on ``?error=``: a refused re-login would
        # otherwise leave the previous session signed in.
        user = getattr(request, "user", None)
        if user is not None and user.is_authenticated:
            # logout() flushes the session: keep the flag that sends a failed
            # silent login home instead of to /errors.
            silent = request.session.get("silent")
            auth.logout(request)
            if silent:
                request.session["silent"] = silent
        return cls._fail_login(request, reason)

    @staticmethod
    def _fail_login(request, reason):
        """Record why the login failed and signal failure (None) to the OIDC flow."""
        request.session[OIDC_ACCESS_DENIED_SESSION_KEY] = reason
        request.session.modified = True

    def get_or_create_user(self, access_token, id_token, payload):
        """Resolve the user from userinfo, then gate on app entitlements.

        Identity handling (match, create, disabled-account and claims checks)
        stays in the base backend; this override only adds the entitlements
        gate. The base returns ``None`` when no account matches and
        ``OIDC_CREATE_USER`` is off: that becomes ``UserNotProvisioned``, so
        the login fails with a reason instead of silently.
        """
        user = super().get_or_create_user(access_token, id_token, payload)
        if user is None:
            raise UserNotProvisioned("No account matches and creation is disabled")

        result = get_entitlements_backend().can_access(user)
        if not result["result"]:
            raise UserCannotAccessApp(
                result.get("reason") or "User does not have access to the app"
            )
        return user

    def get_extra_claims(self, user_info):
        """Get extra claims from user info."""
        claims_to_store = {
            claim: value
            for claim in getattr(settings, "OIDC_STORE_CLAIMS", [])
            if (value := user_info.get(claim)) is not None
        }
        return {
            "full_name": self.compute_full_name(user_info),
            "claims": claims_to_store,
        }

    def update_user_if_needed(self, user, claims):
        """Update the user, persisting ``claims`` outside the base method.

        The base logs old and new values (siret included) and skips falsy ones,
        so a claim the IdP stopped sending would stay on ``User.claims``.
        """
        claims = dict(claims)
        stored_claims = claims.pop("claims", None)
        super().update_user_if_needed(user, claims)
        if stored_claims is not None and stored_claims != user.claims:
            logger.info("Update 'claims' field")
            user.claims = stored_claims
            user.save(update_fields=("claims",))

    def get_existing_user(self, sub, email):
        """Get an existing user by sub or email."""
        try:
            return User.objects.get_user_by_sub_or_email(sub, email)
        except DuplicateEmailError as err:
            raise SuspiciousOperation(err.message) from err
