"""Django settings for the Transfers project."""

import logging
import os
import re
import tomllib
from socket import gethostbyname, gethostname

from django.core.exceptions import ImproperlyConfigured

import dj_database_url
import sentry_sdk
from configurations import Configuration, values
from corsheaders.defaults import default_headers
from sentry_sdk.integrations.django import DjangoIntegration

from core.utils import ThrottleRateValue

logger = logging.getLogger(__name__)

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def get_release():
    """Get the current release of the application."""
    try:
        with open(os.path.join(BASE_DIR, "pyproject.toml"), "rb") as f:
            pyproject_data = tomllib.load(f)
        return pyproject_data["project"]["version"]
    except (FileNotFoundError, KeyError):
        return "NA"


class Base(Configuration):
    """Base configuration for all environments."""

    DEBUG = False
    USE_SWAGGER = False

    API_VERSION = "v1.0"

    # Admin
    ADMIN_URL = values.Value("admin")

    # Upload limits — files never transit through Django (direct S3 multipart
    # via presigned URLs), so we only need enough headroom for small JSON
    # requests. Django's default (2.5 MiB) is fine.
    DATA_UPLOAD_MAX_MEMORY_SIZE = values.PositiveIntegerValue(
        int(2.5 * 1024 * 1024),  # 2.5 MiB
        environ_name="DATA_UPLOAD_MAX_MEMORY_SIZE",
        environ_prefix=None,
    )

    # Security
    ALLOWED_HOSTS = values.ListValue([])
    SECRET_KEY = values.Value(None)

    USE_X_FORWARDED_FOR = values.BooleanValue(
        default=False, environ_name="USE_X_FORWARDED_FOR", environ_prefix=None
    )

    # Application definition
    ROOT_URLCONF = "transfers.urls"
    WSGI_APPLICATION = "transfers.wsgi.application"

    # Database
    DATABASES = {
        "default": dj_database_url.config()
        if os.environ.get("DATABASE_URL")
        else {
            "ENGINE": values.Value(
                "django.db.backends.postgresql",
                environ_name="DB_ENGINE",
                environ_prefix=None,
            ),
            "NAME": values.Value(
                "transfers", environ_name="DB_NAME", environ_prefix=None
            ),
            "USER": values.Value("dbuser", environ_name="DB_USER", environ_prefix=None),
            "PASSWORD": values.Value(
                "dbpass", environ_name="DB_PASSWORD", environ_prefix=None
            ),
            "HOST": values.Value(
                "localhost", environ_name="DB_HOST", environ_prefix=None
            ),
            "PORT": values.Value(5432, environ_name="DB_PORT", environ_prefix=None),
        },
    }
    DEFAULT_AUTO_FIELD = "django.db.models.AutoField"

    DATA_DIR = values.Value(
        os.path.join(BASE_DIR, "data"),
        environ_name="DJANGO_DATA_DIR",
        environ_prefix=None,
    )

    # Static files
    STATIC_URL = "/static/"
    STATIC_ROOT = os.path.join(DATA_DIR, "static")
    MEDIA_URL = "/media/"
    MEDIA_ROOT = os.path.join(DATA_DIR, "media")

    SITE_ID = 1

    # S3 Storage
    AWS_S3_DOMAIN_REPLACE = values.Value(
        environ_name="AWS_S3_DOMAIN_REPLACE", environ_prefix=None
    )
    AWS_S3_ENDPOINT_URL = values.Value(
        environ_name="AWS_S3_ENDPOINT_URL", environ_prefix=None
    )
    AWS_S3_ACCESS_KEY_ID = values.Value(
        environ_name="AWS_S3_ACCESS_KEY_ID", environ_prefix=None
    )
    AWS_S3_SECRET_ACCESS_KEY = values.Value(
        environ_name="AWS_S3_SECRET_ACCESS_KEY", environ_prefix=None
    )
    AWS_S3_REGION_NAME = values.Value(
        environ_name="AWS_S3_REGION_NAME", environ_prefix=None
    )
    AWS_S3_SIGNATURE_VERSION = values.Value(
        "s3v4", environ_name="AWS_S3_SIGNATURE_VERSION", environ_prefix=None
    )
    # Bucket holding the transferred files. Named with the django-storages
    # convention so the ``default`` S3Storage backend (and thus
    # ``storages["default"].bucket_name``) resolves to the same bucket the
    # hand-rolled boto3 client in ``core/services/s3.py`` uses.
    AWS_STORAGE_BUCKET_NAME = values.Value(
        "transfers", environ_name="AWS_STORAGE_BUCKET_NAME", environ_prefix=None
    )

    # Transfers
    TRANSFER_DEFAULT_EXPIRY_DAYS = values.PositiveIntegerValue(
        1, environ_name="TRANSFER_DEFAULT_EXPIRY_DAYS", environ_prefix=None
    )
    # Comma-separated list of days (e.g. "7,30,90") offered as expiry options
    # in the UI. Must include TRANSFER_DEFAULT_EXPIRY_DAYS.
    TRANSFER_EXPIRY_CHOICES = values.ListValue(
        [1, 7, 30],
        environ_name="TRANSFER_EXPIRY_CHOICES",
        environ_prefix=None,
        converter=int,
    )
    # Whether senders may create confidential transfers (the decryption key
    # never reaches us, so those files skip the antivirus scan). False hides
    # the toggle in the form and makes finalize reject ``confidential``;
    # transfers already created in that mode stay downloadable.
    TRANSFER_CONFIDENTIAL_ENABLED = values.BooleanValue(
        True, environ_name="TRANSFER_CONFIDENTIAL_ENABLED", environ_prefix=None
    )
    # Download receipts (notify_on_download): a recipient who fetched every
    # file triggers the sender's email at once; one who stopped partway gets
    # reported after this delay (seconds), with the files taken so far.
    TRANSFER_DOWNLOAD_RECEIPT_DELAY = values.PositiveIntegerValue(
        3600, environ_name="TRANSFER_DOWNLOAD_RECEIPT_DELAY", environ_prefix=None
    )
    TRANSFER_MAX_FILE_SIZE = values.PositiveIntegerValue(
        20 * 1024 * 1024 * 1024,  # 20 Go — cap on any individual file
        environ_name="TRANSFER_MAX_FILE_SIZE",
        environ_prefix=None,
    )
    TRANSFER_MAX_TOTAL_SIZE = values.PositiveIntegerValue(
        20 * 1024 * 1024 * 1024,  # 20 Go — cap on the sum of all files in a transfer
        environ_name="TRANSFER_MAX_TOTAL_SIZE",
        environ_prefix=None,
    )
    # Throttling - limits invitation recipients per agent per time period,
    # all transfers together, over a sliding window.
    # Format: "count/period" where period is minute, hour, or day. None to disable.
    THROTTLE_USER_OUTBOUND_RECIPIENTS = ThrottleRateValue(
        "200/day",
        environ_name="THROTTLE_USER_OUTBOUND_RECIPIENTS",
        environ_prefix=None,
    )
    TRANSFER_MAX_FILES_PER_TRANSFER = values.PositiveIntegerValue(
        20,
        environ_name="TRANSFER_MAX_FILES_PER_TRANSFER",
        environ_prefix=None,
    )
    TRANSFER_CHUNK_SIZE = values.PositiveIntegerValue(
        # 25 MiB — one S3 multipart part == one AES-GCM chunk. Well above
        # S3's 5 MiB minimum, and inside the file-scanner's 50 MiB default
        # ``ENCRYPTION_MAX_CHUNK_SIZE`` (the scanner buffers a whole chunk
        # in memory to authenticate it, so the ceiling is a shared memory
        # budget across concurrent scans). Bump both this and the scanner
        # cap together if you raise it.
        25 * 1024 * 1024,
        environ_name="TRANSFER_CHUNK_SIZE",
        environ_prefix=None,
    )
    TRANSFER_UPLOAD_PARALLELISM = values.PositiveIntegerValue(
        4,
        environ_name="TRANSFER_UPLOAD_PARALLELISM",
        environ_prefix=None,
    )
    # Lifetime of a presigned part URL. The browser re-signs on every retry,
    # so this only needs to cover one PUT attempt. 10 min leaves plenty of
    # headroom for a 25 MiB chunk even on a poor link (~13 min at 256 Kbps
    # would force a retry, which is free: MultipartUploader re-signs on each
    # attempt).
    TRANSFER_PRESIGNED_URL_EXPIRY = values.PositiveIntegerValue(
        600,  # 10 min
        environ_name="TRANSFER_PRESIGNED_URL_EXPIRY",
        environ_prefix=None,
    )
    # Deposits: files sent to an agent by someone without an account, on a
    # deposit space's link or straight to the agent's email (an inbox send).

    # -- Deposits, both ways --
    # Cap on one deposit, all files together. A space may override it in the
    # Django admin.
    DEPOSIT_MAX_TOTAL_SIZE = values.PositiveIntegerValue(
        10 * 1024 * 1024 * 1024,  # 10 Go
        environ_name="DEPOSIT_MAX_TOTAL_SIZE",
        environ_prefix=None,
    )
    # The depositor's one-time code: lifetime (seconds) and wrong tries.
    DEPOSIT_OTP_TTL_SECONDS = values.PositiveIntegerValue(
        600, environ_name="DEPOSIT_OTP_TTL_SECONDS", environ_prefix=None
    )
    DEPOSIT_OTP_MAX_ATTEMPTS = values.PositiveIntegerValue(
        5, environ_name="DEPOSIT_OTP_MAX_ATTEMPTS", environ_prefix=None
    )
    # Lifetime (seconds) of the upload session a verified code opens. Must
    # cover the slowest upload of a full deposit.
    DEPOSIT_SESSION_MAX_AGE = values.PositiveIntegerValue(
        12 * 3600, environ_name="DEPOSIT_SESSION_MAX_AGE", environ_prefix=None
    )
    # Deposits a space or an agent's email may receive, and one verified
    # depositor may make, over a sliding window ("count/period"; None to
    # disable). Counted from DEPOSIT_RECEIVED events.
    THROTTLE_DEPOSITS_PER_TARGET = ThrottleRateValue(
        "30/day", environ_name="THROTTLE_DEPOSITS_PER_TARGET", environ_prefix=None
    )
    THROTTLE_DEPOSITS_PER_DEPOSITOR = ThrottleRateValue(
        "10/day",
        environ_name="THROTTLE_DEPOSITS_PER_DEPOSITOR",
        environ_prefix=None,
    )
    # Codes one depositor address may be sent, from any IP. Each allows
    # DEPOSIT_OTP_MAX_ATTEMPTS guesses, so this bounds guessing per address.
    # Counted in the database, so it holds over days; the
    # deposit_challenge_email throttle only stops bursts. Counts challenges,
    # which the daily purge keeps past this period.
    THROTTLE_DEPOSIT_CODES_PER_EMAIL = ThrottleRateValue(
        "20/day",
        environ_name="THROTTLE_DEPOSIT_CODES_PER_EMAIL",
        environ_prefix=None,
    )

    # -- Deposit spaces --
    # Days a deposit is kept, chosen per space among these. Comma-separated;
    # must include DEPOSIT_SPACE_DEFAULT_RETENTION_DAYS.
    DEPOSIT_SPACE_RETENTION_CHOICES = values.ListValue(
        [7, 30, 90],
        environ_name="DEPOSIT_SPACE_RETENTION_CHOICES",
        environ_prefix=None,
        converter=int,
    )
    DEPOSIT_SPACE_DEFAULT_RETENTION_DAYS = values.PositiveIntegerValue(
        30, environ_name="DEPOSIT_SPACE_DEFAULT_RETENTION_DAYS", environ_prefix=None
    )

    # -- Inbox sends --
    # An agent's email an anonymous send may target, matched whole and
    # case-insensitively, e.g. ``[^@\s]+@([a-z0-9-]+\.)*gouv\.fr``. Empty
    # turns inbox sends off.
    INBOX_RECIPIENT_EMAIL_REGEX = values.Value(
        "", environ_name="INBOX_RECIPIENT_EMAIL_REGEX", environ_prefix=None
    )
    # An address the regex accepts, shown to visitors as a hint.
    INBOX_RECIPIENT_EMAIL_EXAMPLE = values.Value(
        "", environ_name="INBOX_RECIPIENT_EMAIL_EXAMPLE", environ_prefix=None
    )
    # Days an anonymous send is kept (claimed or not).
    INBOX_RETENTION_DAYS = values.PositiveIntegerValue(
        30, environ_name="INBOX_RETENTION_DAYS", environ_prefix=None
    )

    # Grace period between the moment a transfer becomes terminal (expiry
    # reached, or auto-archive triggered by the last file being downloaded)
    # and the moment the periodic sweep is allowed to purge the S3 objects.
    # Covers in-flight downloads still running on the recipient's side — a
    # 20 GiB file on a slow link can take hours, so the default sits
    # comfortably above that.
    TRANSFER_PURGE_DELAY_HOURS = values.PositiveIntegerValue(
        6,
        environ_name="TRANSFER_PURGE_DELAY_HOURS",
        environ_prefix=None,
    )

    # Antivirus scanning (the file-scanner service)
    # ------------------------------------------------
    # When enabled, every file that completes its upload is submitted to the
    # external file-scanner service for an asynchronous virus scan; the
    # result comes back via the scan-result webhook and gates downloads.
    # Disabled by default so the service runs standalone without the scanner.
    SCAN_ENABLED = values.BooleanValue(
        False, environ_name="SCAN_ENABLED", environ_prefix=None
    )
    # Base URL of the file-scanner REST service, reachable from the backend
    # AND worker containers (e.g. http://file-scanner:8090 on the shared
    # Docker network). No trailing slash.
    SCAN_SERVICE_URL = values.Value(
        "", environ_name="SCAN_SERVICE_URL", environ_prefix=None
    )
    # EdDSA (Ed25519) private key we use to mint request-bound JWTs for the
    # file-scanner, as unpadded URL-safe base64 (43 chars). The scanner
    # accepts calls only from issuers listed in its ``JWT_ISSUER_KEYS``, so
    # its config must hold the matching public key under the ``iss`` value
    # ``SCAN_JWT_ISSUER`` — mint the pair with the scanner's
    # ``deploy/scripts/new-issuer.py``. Empty ⇒ we cannot submit scans.
    SCAN_JWT_PRIVATE_KEY = values.Value(
        "", environ_name="SCAN_JWT_PRIVATE_KEY", environ_prefix=None
    )
    # ``iss`` claim on every scan-submit JWT — identifies this app in the
    # scanner's logs and its ``api_client`` metric. Must match the caller
    # name registered on the scanner side (``JWT_ISSUER_KEYS``).
    SCAN_JWT_ISSUER = values.Value(
        "transfers", environ_name="SCAN_JWT_ISSUER", environ_prefix=None
    )
    # ``aud`` claim on every scan-submit JWT. Must match the scanner's
    # configured ``JWT_AUDIENCE`` (default ``file-scanner``).
    SCAN_JWT_AUDIENCE = values.Value(
        "file-scanner", environ_name="SCAN_JWT_AUDIENCE", environ_prefix=None
    )
    # TTL (seconds) on each scan-submit JWT. Kept short: the token binds a
    # single request (method + URL + body hash), so a 5-min lifetime is
    # already generous. Bumping this weakens the compromise-window guarantee.
    SCAN_JWT_TTL = values.PositiveIntegerValue(
        300,  # 5 min
        environ_name="SCAN_JWT_TTL",
        environ_prefix=None,
    )
    # Engines the scanner runs on our files, comma-separated names known to
    # the file-scanner (``clamav``, ``exav``, ...). Sent as ``scanners`` with
    # every submission; empty ⇒ the scanner's own defaults. Naming several
    # runs them all and a file is clean only if every engine cleared it.
    SCAN_SCANNERS = values.Value("", environ_name="SCAN_SCANNERS", environ_prefix=None)
    # The file-scanner API version we submit to and read callbacks in — its
    # versioning, not ours (``API_VERSION`` routes our own public endpoints).
    # ``v2.0`` reports a verdict per category; ``v1.0`` is the flat tri-state
    # that preceded it, which this service no longer parses.
    SCAN_API_VERSION = values.Value(
        "v2.0", environ_name="SCAN_API_VERSION", environ_prefix=None
    )
    # Files whose content (the plaintext, for an encrypted file) is larger
    # than this are NOT scanned. They get scan_status=TOO_LARGE: still
    # sendable, but flagged "not scanned" rather than claimed clean. It is the
    # scanner's MAX_URL_SIZE, which counts the same bytes (the wire gets the
    # chunking overhead on top): keep the two equal. The default is the most
    # clamav scans in one file (libclamav's INT_MAX - 2); a bigger file that
    # the scanner does accept comes back UNSCANNABLE from clamav, or scanned
    # by exav (SCAN_SCANNERS).
    SCAN_MAX_FILE_SIZE = values.PositiveIntegerValue(
        2**31 - 3,  # 2,147,483,645
        environ_name="SCAN_MAX_FILE_SIZE",
        environ_prefix=None,
    )
    # Public base URL of THIS service as seen by the scanner container, used
    # to build the webhook callback URL (e.g. http://backend-dev:8000 on the
    # shared Docker network). No trailing slash.
    SCAN_WEBHOOK_BASE_URL = values.Value(
        "", environ_name="SCAN_WEBHOOK_BASE_URL", environ_prefix=None
    )
    # Lifetime of the presigned GET URL handed to the scanner. Longer than a
    # browser download's: the scan request may queue on the scanner side
    # before the file is fetched.
    SCAN_PRESIGNED_URL_EXPIRY = values.PositiveIntegerValue(
        3600,  # 1 hour
        environ_name="SCAN_PRESIGNED_URL_EXPIRY",
        environ_prefix=None,
    )
    # Files still PENDING this long after their upload completed are assumed to
    # have lost their scan result (the scanner is stateless / webhook-only) and
    # are re-submitted by ``reap_stale_pending_scans_task``. Floor only: a big
    # file's window is the larger of this and its size-based budget below.
    SCAN_PENDING_REAP_MINUTES = values.PositiveIntegerValue(
        15,
        environ_name="SCAN_PENDING_REAP_MINUTES",
        environ_prefix=None,
    )
    # How long a scan is allowed to run before it is considered lost: BASE +
    # PER_GIB × size. The scanner downloads the file, decrypts it and streams
    # it to clamd, so the time scales with size. Used by the frontend's
    # "taking too long" threshold (via /config/), by /rescan/ (a scan inside
    # its budget is still running — don't queue a duplicate) and by the reaper.
    SCAN_WAIT_BASE_SECONDS = values.PositiveIntegerValue(
        120, environ_name="SCAN_WAIT_BASE_SECONDS", environ_prefix=None
    )
    SCAN_WAIT_SECONDS_PER_GIB = values.PositiveIntegerValue(
        600, environ_name="SCAN_WAIT_SECONDS_PER_GIB", environ_prefix=None
    )

    # End-user help / documentation URL. Surfaced by the frontend on the
    # sidebar's "?" button and on the recipient page as an external link
    # (new tab); the frontend hides the button when this is empty. Empty
    # by default so a self-hosted instance doesn't point its users at the
    # ANCT docs — the La Suite territoriale deployment sets it (st-ansible).
    # ``SUPPORT_URL`` is the support contact linked from the error page
    # (sign-in denied or failed); the link is hidden when this is empty.
    HELP_URL = values.Value("", environ_name="HELP_URL", environ_prefix=None)
    SUPPORT_URL = values.Value("", environ_name="SUPPORT_URL", environ_prefix=None)
    # Terms of use link rendered in the footer of every notification email
    # (omitted when empty).
    TERMS_URL = values.Value("", environ_name="TERMS_URL", environ_prefix=None)

    # Drive integration: when DRIVE_BASE_URL is set, the frontend renders an
    # "Attach from Drive" picker. Picked files are downloaded client-side
    # (with the agent's Drive session cookie) and uploaded through our
    # regular multipart flow — hard copy in our S3, no reference stored.
    # Using os.environ directly: django-configurations' values.Value() isn't
    # resolved when embedded in a dict literal (it only scans top-level
    # class attributes).
    DRIVE_CONFIG = {
        "base_url": os.environ.get("DRIVE_BASE_URL", ""),
        "sdk_url": os.environ.get("DRIVE_SDK_URL", "/sdk"),
        "api_url": os.environ.get("DRIVE_API_URL", "/api/v1.0"),
        "app_name": os.environ.get("DRIVE_APP_NAME", "Fichiers"),
    }

    # Lets a signed-in recipient save transfer files to Drive. Drive must run
    # its resource server and accept our OIDC client as an audience
    # (OIDC_RS_ALLOWED_AUDIENCES), and OIDC_STORE_ACCESS_TOKEN must be on.
    DRIVE_SAVE_ENABLED = values.BooleanValue(
        False, environ_name="DRIVE_SAVE_ENABLED", environ_prefix=None
    )
    # The worker sends a file to Drive in one PUT, and S3 refuses more than
    # 5 GiB in one PUT. Raise it only if Drive's storage accepts more.
    DRIVE_SAVE_MAX_FILE_SIZE = values.PositiveIntegerValue(
        5 * 1024 * 1024 * 1024,
        environ_name="DRIVE_SAVE_MAX_FILE_SIZE",
        environ_prefix=None,
    )
    # Must equal Drive's AWS_S3_UPLOAD_ACL: sent with the upload when Drive
    # signs an ACL in its presigned URL.
    DRIVE_UPLOAD_ACL = values.Value(
        "private", environ_name="DRIVE_UPLOAD_ACL", environ_prefix=None
    )

    # Drive imports are fetched server-side, and every hop (Drive's
    # permalink usually redirects to its object storage) must resolve to a
    # public address. Dev turns this on: Drive and its storage sit on the
    # Docker network there. Never enable it where the worker can reach
    # internal services.
    DRIVE_IMPORT_ALLOW_PRIVATE_NETWORKS = values.BooleanValue(
        False,
        environ_name="DRIVE_IMPORT_ALLOW_PRIVATE_NETWORKS",
        environ_prefix=None,
    )

    # LaGaufre (La Suite's app switcher): rendered only when both URLs are
    # set, so an instance outside a Suite deployment neither pulls a
    # third-party script nor advertises services it has nothing to do with.
    # Using os.environ directly for the same reason as DRIVE_CONFIG above.
    LAGAUFRE_CONFIG = {
        "widget_url": os.environ.get("LAGAUFRE_WIDGET_URL", ""),
        "api_url": os.environ.get("LAGAUFRE_API_URL", ""),
    }

    STORAGES = {
        "default": {
            "BACKEND": "storages.backends.s3.S3Storage",
        },
        "staticfiles": {
            "BACKEND": values.Value(
                "whitenoise.storage.CompressedManifestStaticFilesStorage",
                environ_name="STORAGES_STATICFILES_BACKEND",
            ),
        },
    }

    # Internationalization
    LANGUAGE_CODE = values.Value("fr-fr")
    LANGUAGES = values.SingleNestedTupleValue(
        (
            ("fr-fr", "French"),
            ("en-us", "English"),
        )
    )
    # What users read, not what is stored: USE_TZ keeps the database in UTC
    # and this only decides how a datetime is rendered. UTC was showing in
    # every notification email, where an expiry hour two off is worse than
    # useless. Configurable because the default is only right for metropolitan
    # France — an overseas deployment sets DJANGO_TIME_ZONE to its own. It is
    # also the default of ``User.timezone``, so new accounts inherit something
    # sensible for the day that field is actually read.
    TIME_ZONE = values.Value(
        "Europe/Paris", environ_name="DJANGO_TIME_ZONE", environ_prefix=None
    )
    USE_I18N = False
    USE_TZ = True

    # Templates
    TEMPLATES = [
        {
            "BACKEND": "django.template.backends.django.DjangoTemplates",
            "DIRS": [os.path.join(BASE_DIR, "templates")],
            "OPTIONS": {
                "context_processors": [
                    "django.contrib.auth.context_processors.auth",
                    "django.contrib.messages.context_processors.messages",
                    "django.template.context_processors.csrf",
                    "django.template.context_processors.debug",
                    "django.template.context_processors.media",
                    "django.template.context_processors.request",
                    "django.template.context_processors.tz",
                ],
                "loaders": [
                    "django.template.loaders.filesystem.Loader",
                    "django.template.loaders.app_directories.Loader",
                ],
            },
        },
    ]

    MIDDLEWARE = [
        "django.middleware.security.SecurityMiddleware",
        "whitenoise.middleware.WhiteNoiseMiddleware",
        "django.contrib.sessions.middleware.SessionMiddleware",
        "django.middleware.clickjacking.XFrameOptionsMiddleware",
        "corsheaders.middleware.CorsMiddleware",
        "django.middleware.common.CommonMiddleware",
        "django.middleware.csrf.CsrfViewMiddleware",
        "django.contrib.auth.middleware.AuthenticationMiddleware",
        "django.contrib.messages.middleware.MessageMiddleware",
    ]

    AUTHENTICATION_BACKENDS = [
        "django.contrib.auth.backends.ModelBackend",
        "core.authentication.backends.OIDCAuthenticationBackend",
    ]

    INSTALLED_APPS = [
        "core",
        "drf_spectacular",
        "corsheaders",
        "dramatiq_crontab",
        "django_filters",
        "rest_framework",
        "django.contrib.admin",
        "django.contrib.auth",
        "django.contrib.contenttypes",
        "django.contrib.postgres",
        "django.contrib.sessions",
        "django.contrib.sites",
        "django.contrib.messages",
        "django.contrib.staticfiles",
    ]

    # Cache
    CACHES = {
        "default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"},
    }

    REST_FRAMEWORK = {
        # Session only. mozilla-django-oidc's bearer authentication used to
        # sit here: it accepts any access token the provider's userinfo
        # endpoint honours, without checking it was issued to this client,
        # so a token minted for another ProConnect service would act as the
        # user here. The frontend never sends one.
        "DEFAULT_AUTHENTICATION_CLASSES": (
            "core.authentication.drf.SessionAuthenticationWith401",
        ),
        "DEFAULT_PARSER_CLASSES": [
            "rest_framework.parsers.JSONParser",
            "rest_framework.parsers.MultiPartParser",
        ],
        "EXCEPTION_HANDLER": "core.api.exception_handler",
        "DEFAULT_PAGINATION_CLASS": "rest_framework.pagination.PageNumberPagination",
        "PAGE_SIZE": 20,
        "DEFAULT_VERSIONING_CLASS": "rest_framework.versioning.URLPathVersioning",
        "DEFAULT_SCHEMA_CLASS": "drf_spectacular.openapi.AutoSchema",
        # No global throttle; the scopes below are opted into per endpoint
        # (core.api.throttling).
        "DEFAULT_THROTTLE_CLASSES": [],
        "DEFAULT_THROTTLE_RATES": {
            # Attaching files, browser uploads and Drive imports alike: bounds
            # storage churn and server-side Drive fetches.
            "draft_add_file": values.Value(
                default="300/hour",
                environ_name="API_DRAFT_ADD_FILE_THROTTLE_RATE",
                environ_prefix=None,
            ),
            # Re-sending invitations. Only unsent recipients are emailed again,
            # so this caps retries, not mail volume.
            "transfer_resend": values.Value(
                default="30/hour",
                environ_name="API_TRANSFER_RESEND_THROTTLE_RATE",
                environ_prefix=None,
            ),
            # Saving transfer files to Drive, per user: each save streams the
            # file through a worker.
            "drive_save": values.Value(
                default="100/hour",
                environ_name="API_DRIVE_SAVE_THROTTLE_RATE",
                environ_prefix=None,
            ),
            # Public download page and file URLs, keyed per IP for visitors.
            # Generous: one agency behind a single NAT may fetch many files.
            "public_download": values.Value(
                default="1000/hour",
                environ_name="API_PUBLIC_DOWNLOAD_THROTTLE_RATE",
                environ_prefix=None,
            ),
            # Asking for a depositor's one-time code: per IP, and per
            # depositor email, which bounds mail sent to a third party (see
            # also THROTTLE_DEPOSIT_CODES_PER_EMAIL).
            "deposit_challenge": values.Value(
                default="20/hour",
                environ_name="API_DEPOSIT_CHALLENGE_THROTTLE_RATE",
                environ_prefix=None,
            ),
            "deposit_challenge_email": values.Value(
                default="5/hour",
                environ_name="API_DEPOSIT_CHALLENGE_EMAIL_THROTTLE_RATE",
                environ_prefix=None,
            ),
            # Code guesses, per IP. Each code also allows only a few.
            "deposit_verify": values.Value(
                default="30/hour",
                environ_name="API_DEPOSIT_VERIFY_THROTTLE_RATE",
                environ_prefix=None,
            ),
            # The public page of a deposit space, per IP.
            "deposit_public": values.Value(
                default="300/hour",
                environ_name="API_DEPOSIT_PUBLIC_THROTTLE_RATE",
                environ_prefix=None,
            ),
        },
        # Anonymous throttling keys on REMOTE_ADDR: the rightmost
        # X-Forwarded-For entry when USE_X_FORWARDED_FOR is on (set by
        # XForwardedForMiddleware), the TCP peer otherwise. Left unset, DRF
        # keys on the whole header, which a client can vary to dodge the limit.
        "NUM_PROXIES": 0,
    }

    SPECTACULAR_SETTINGS = {
        "TITLE": "Transfers API",
        "DESCRIPTION": "API for the Transfers file sharing service.",
        "VERSION": "1.0.0",
        "SERVE_INCLUDE_SCHEMA": False,
        "COMPONENT_SPLIT_REQUEST": True,
    }

    AUTH_USER_MODEL = "core.User"

    # CORS
    CORS_ALLOW_CREDENTIALS = True
    CORS_ALLOW_ALL_ORIGINS = values.BooleanValue(False)
    CORS_ALLOWED_ORIGINS = values.ListValue([])
    CORS_ALLOWED_ORIGIN_REGEXES = values.ListValue([])
    # A depositor's upload session rides in this header (deposit drafts).
    CORS_ALLOW_HEADERS = (*default_headers, "x-deposit-token")

    # Sentry
    SENTRY_DSN = values.Value(None, environ_name="SENTRY_DSN", environ_prefix=None)

    # Frontend
    FRONTEND_THEME = values.Value(
        None, environ_name="FRONTEND_THEME", environ_prefix=None
    )

    # Background tasks: dramatiq on a Redis Streams broker. Point
    # WORKER_BROKER_URL at a Redis >= 7 with no eviction (noeviction + AOF):
    # sharing a database with an evicting cache can silently drop tasks.
    WORKER_BROKER_URL = values.Value(
        "redis://redis:6379/0",
        environ_name="WORKER_BROKER_URL",
        environ_prefix=None,
    )
    WORKER_QUEUE_NAMESPACE = values.Value(
        "tasks", environ_name="WORKER_QUEUE_NAMESPACE", environ_prefix=None
    )
    # Run tasks synchronously in-process, with no Redis and no worker: tests
    # and the minimal dev config.
    WORKER_EAGER = False
    # The periodic scheduler's Redis lock: one worker schedules at a time
    # (transfers/scheduler.py). Defaults to the broker's Redis.
    DRAMATIQ_CRONTAB_REDIS_URL = values.Value(
        None, environ_name="DRAMATIQ_CRONTAB_REDIS_URL", environ_prefix=None
    )

    # Session
    SESSION_ENGINE = "django.contrib.sessions.backends.cache"
    SESSION_CACHE_ALIAS = "default"
    SESSION_COOKIE_AGE = 60 * 60 * 12

    # Email
    EMAIL_HOST = values.Value(
        "mailcatcher", environ_name="DJANGO_EMAIL_HOST", environ_prefix=None
    )
    EMAIL_PORT = values.PositiveIntegerValue(
        1025, environ_name="DJANGO_EMAIL_PORT", environ_prefix=None
    )
    EMAIL_HOST_USER = values.Value(
        "", environ_name="DJANGO_EMAIL_HOST_USER", environ_prefix=None
    )
    EMAIL_HOST_PASSWORD = values.Value(
        "", environ_name="DJANGO_EMAIL_HOST_PASSWORD", environ_prefix=None
    )
    EMAIL_USE_TLS = values.BooleanValue(
        False, environ_name="DJANGO_EMAIL_USE_TLS", environ_prefix=None
    )
    EMAIL_USE_SSL = values.BooleanValue(
        False, environ_name="DJANGO_EMAIL_USE_SSL", environ_prefix=None
    )
    # Seconds before an SMTP call gives up. Django waits forever by default,
    # and the deposit code is sent within the request: a stuck server would
    # hold a gunicorn worker until it is killed.
    EMAIL_TIMEOUT = values.PositiveIntegerValue(
        10, environ_name="DJANGO_EMAIL_TIMEOUT", environ_prefix=None
    )
    # Branding of the notification emails. None of the institutional
    # identity (République Française block, La Suite territoriale, sender
    # domain, brand name) ships with the code: those marks are restricted
    # to the state and its operators, and this project is open source. A
    # self-hosted instance gets the neutral defaults below; the La Suite
    # territoriale deployment injects its own values via st-ansible. Same
    # convention as docs and drive (``EMAIL_LOGO_IMG`` / ``EMAIL_FROM``).
    #
    # Header logo URL. Empty ⇒ falls back to the Transfers wordmark shipped
    # in the frontend's ``public/images`` (the product's own mark, fine to
    # distribute). A custom logo is rendered at 40px high with its natural
    # width; supply a 1x asset if Outlook desktop sizing matters to you.
    EMAIL_LOGO_IMG = values.Value(
        "", environ_name="DJANGO_EMAIL_LOGO_IMG", environ_prefix=None
    )
    # Institutional logos for the email footer, as a JSON list of
    # ``{"url": …, "alt": …, "width": …, "height": …}`` (width/height in CSS
    # px, optional). Empty ⇒ the footer renders no logo at all — never a
    # broken image. Mail clients don't render SVG; point this at PNGs.
    EMAIL_FOOTER_LOGOS = values.Value(
        "[]", environ_name="DJANGO_EMAIL_FOOTER_LOGOS", environ_prefix=None
    )
    # Not consumed by any template yet; kept for parity with docs / drive so
    # the same st-ansible env block applies. Neutral default.
    EMAIL_BRAND_NAME = values.Value(
        "", environ_name="DJANGO_EMAIL_BRAND_NAME", environ_prefix=None
    )
    # st-ansible emits this as DJANGO_EMAIL_FROM (base.django.env.j2), the same
    # key drive and docs read. The Django setting keeps its standard name since
    # EmailMultiAlternatives resolves the sender from DEFAULT_FROM_EMAIL.
    DEFAULT_FROM_EMAIL = values.Value(
        "transfers@example.com",
        environ_name="DJANGO_EMAIL_FROM",
        environ_prefix=None,
    )

    # OIDC - Authorization Code Flow
    OIDC_CREATE_USER = values.BooleanValue(
        default=False, environ_name="OIDC_CREATE_USER", environ_prefix=None
    )
    OIDC_RP_SIGN_ALGO = values.Value(
        "RS256", environ_name="OIDC_RP_SIGN_ALGO", environ_prefix=None
    )
    OIDC_RP_CLIENT_ID = values.Value(
        "transfers", environ_name="OIDC_RP_CLIENT_ID", environ_prefix=None
    )
    OIDC_RP_CLIENT_SECRET = values.Value(
        None, environ_name="OIDC_RP_CLIENT_SECRET", environ_prefix=None
    )
    OIDC_OP_JWKS_ENDPOINT = values.Value(
        environ_name="OIDC_OP_JWKS_ENDPOINT", environ_prefix=None
    )
    OIDC_OP_AUTHORIZATION_ENDPOINT = values.Value(
        environ_name="OIDC_OP_AUTHORIZATION_ENDPOINT", environ_prefix=None
    )
    OIDC_OP_TOKEN_ENDPOINT = values.Value(
        None, environ_name="OIDC_OP_TOKEN_ENDPOINT", environ_prefix=None
    )
    OIDC_OP_USER_ENDPOINT = values.Value(
        None, environ_name="OIDC_OP_USER_ENDPOINT", environ_prefix=None
    )
    OIDC_OP_LOGOUT_ENDPOINT = values.Value(
        None, environ_name="OIDC_OP_LOGOUT_ENDPOINT", environ_prefix=None
    )
    OIDC_AUTH_REQUEST_EXTRA_PARAMS = values.DictValue(
        {}, environ_name="OIDC_AUTH_REQUEST_EXTRA_PARAMS", environ_prefix=None
    )
    OIDC_RP_SCOPES = values.Value(
        "openid email", environ_name="OIDC_RP_SCOPES", environ_prefix=None
    )
    # Seconds for the provider calls a login makes (token, JWKS, userinfo),
    # read as OIDC_TIMEOUT. Without them a provider that stops answering
    # holds a gunicorn worker until it is killed.
    OIDC_CONNECT_TIMEOUT = values.FloatValue(
        3, environ_name="OIDC_CONNECT_TIMEOUT", environ_prefix=None
    )
    OIDC_READ_TIMEOUT = values.FloatValue(
        10, environ_name="OIDC_READ_TIMEOUT", environ_prefix=None
    )
    OIDC_AUTHENTICATE_CLASS = "lasuite.oidc_login.views.OIDCAuthenticationRequestView"
    OIDC_CALLBACK_CLASS = "core.authentication.views.OIDCAuthenticationCallbackView"
    LOGIN_REDIRECT_URL = values.Value(
        None, environ_name="LOGIN_REDIRECT_URL", environ_prefix=None
    )
    LOGIN_REDIRECT_URL_FAILURE = values.Value(
        None, environ_name="LOGIN_REDIRECT_URL_FAILURE", environ_prefix=None
    )
    LOGOUT_REDIRECT_URL = values.Value(
        None, environ_name="LOGOUT_REDIRECT_URL", environ_prefix=None
    )
    OIDC_USE_NONCE = values.BooleanValue(
        default=True, environ_name="OIDC_USE_NONCE", environ_prefix=None
    )
    OIDC_REDIRECT_REQUIRE_HTTPS = values.BooleanValue(
        default=False, environ_name="OIDC_REDIRECT_REQUIRE_HTTPS", environ_prefix=None
    )
    OIDC_REDIRECT_ALLOWED_HOSTS = values.ListValue(
        default=[], environ_name="OIDC_REDIRECT_ALLOWED_HOSTS", environ_prefix=None
    )
    # Drive saves call Drive with the user's access token (DRIVE_SAVE_ENABLED).
    OIDC_STORE_ACCESS_TOKEN = values.BooleanValue(
        default=False, environ_name="OIDC_STORE_ACCESS_TOKEN", environ_prefix=None
    )
    OIDC_STORE_ID_TOKEN = values.BooleanValue(
        default=True, environ_name="OIDC_STORE_ID_TOKEN", environ_prefix=None
    )
    # Off by default: a login whose ``sub`` is unknown would otherwise be
    # attached to whichever account holds the same email, so any identity
    # provider in the federation asserting that address takes the account
    # over. Turn on only for a one-off migration of accounts without a sub.
    OIDC_FALLBACK_TO_EMAIL_FOR_IDENTIFICATION = values.BooleanValue(
        default=False,
        environ_name="OIDC_FALLBACK_TO_EMAIL_FOR_IDENTIFICATION",
        environ_prefix=None,
    )
    # Declared rather than inherited. django-lasuite derives this from the
    # setting above (``not OIDC_FALLBACK_TO_EMAIL_FOR_IDENTIFICATION``), which
    # couples two separate decisions: turning the email fallback on for a
    # migration would also start letting a login rewrite the ``sub`` of an
    # account that already has one — the overwrite that makes a takeover
    # stick, during exactly the window when the fallback is what exposes us.
    # Pinned True so the fallback can be flipped without that side effect. A
    # first ``sub`` still lands on an account that has none (the library only
    # guards a field already set), so a migration keeps working.
    OIDC_USER_SUB_FIELD_IMMUTABLE = values.BooleanValue(
        default=True,
        environ_name="OIDC_USER_SUB_FIELD_IMMUTABLE",
        environ_prefix=None,
    )
    OIDC_ALLOW_DUPLICATE_EMAILS = values.BooleanValue(
        default=False,
        environ_name="OIDC_ALLOW_DUPLICATE_EMAILS",
        environ_prefix=None,
    )
    OIDC_USERINFO_ESSENTIAL_CLAIMS = values.ListValue(
        default=[], environ_name="OIDC_USERINFO_ESSENTIAL_CLAIMS", environ_prefix=None
    )
    OIDC_USERINFO_FULLNAME_FIELDS = values.ListValue(
        default=["first_name", "last_name"],
        environ_name="OIDC_USERINFO_FULLNAME_FIELDS",
        environ_prefix=None,
    )
    OIDC_STORE_CLAIMS = values.ListValue(
        default=[],
        environ_name="OIDC_STORE_CLAIMS",
        environ_prefix=None,
    )
    ALLOW_LOGOUT_GET_METHOD = values.BooleanValue(
        default=True, environ_name="ALLOW_LOGOUT_GET_METHOD", environ_prefix=None
    )

    # Logging
    LOGGING = {
        "version": 1,
        "disable_existing_loggers": False,
        "formatters": {
            "simple": {
                "format": "{asctime} {name} {levelname} {message}",
                "style": "{",
            },
        },
        "handlers": {
            "console": {
                "class": "logging.StreamHandler",
                "formatter": "simple",
            },
        },
        "root": {
            "handlers": ["console"],
            "level": values.Value(
                "INFO", environ_name="LOGGING_LEVEL_LOGGERS_ROOT", environ_prefix=None
            ),
        },
        "loggers": {
            "core": {
                "handlers": ["console"],
                "level": values.Value(
                    "INFO",
                    environ_name="LOGGING_LEVEL_LOGGERS_APP",
                    environ_prefix=None,
                ),
                "propagate": False,
            },
            "botocore": {
                "handlers": ["console"],
                "level": "WARNING",
                "propagate": False,
            },
            "urllib3": {
                "handlers": ["console"],
                "level": "WARNING",
                "propagate": False,
            },
        },
    }

    # Entitlements
    ENTITLEMENTS_BACKEND = values.Value(
        "core.entitlements.backends.static.StaticEntitlementsBackend",
        environ_name="ENTITLEMENTS_BACKEND",
        environ_prefix=None,
    )

    ENTITLEMENTS_BACKEND_PARAMETERS = values.DictValue(
        {},
        environ_name="ENTITLEMENTS_BACKEND_PARAMETERS",
        environ_prefix=None,
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)

        if self.USE_X_FORWARDED_FOR:
            self.MIDDLEWARE.insert(0, "core.middlewares.XForwardedForMiddleware")

    @property
    def ENVIRONMENT(self):
        return self.__class__.__name__.lower()

    @property
    def RELEASE(self):
        return get_release()

    @property
    def OIDC_TIMEOUT(self):
        # mozilla-django-oidc hands it to requests as-is.
        return (self.OIDC_CONNECT_TIMEOUT, self.OIDC_READ_TIMEOUT)

    @property
    def DRAMATIQ_CRONTAB(self):
        # The package requires this setting name.
        return {"REDIS_URL": self.DRAMATIQ_CRONTAB_REDIS_URL or self.WORKER_BROKER_URL}

    @classmethod
    def post_setup(cls):
        super().post_setup()

        if cls.SENTRY_DSN is not None:
            sentry_sdk.init(
                dsn=cls.SENTRY_DSN,
                environment=cls.__name__.lower(),
                release=get_release(),
                integrations=[DjangoIntegration()],
            )
            sentry_sdk.set_tag("application", "backend")

        if (
            cls.OIDC_FALLBACK_TO_EMAIL_FOR_IDENTIFICATION
            and cls.OIDC_ALLOW_DUPLICATE_EMAILS
        ):
            raise ValueError(
                "Both OIDC_FALLBACK_TO_EMAIL_FOR_IDENTIFICATION and "
                "OIDC_ALLOW_DUPLICATE_EMAILS cannot be set to True simultaneously."
            )

        if cls.TRANSFER_DEFAULT_EXPIRY_DAYS not in cls.TRANSFER_EXPIRY_CHOICES:
            raise ValueError(
                f"TRANSFER_DEFAULT_EXPIRY_DAYS ({cls.TRANSFER_DEFAULT_EXPIRY_DAYS}) "
                f"must be one of TRANSFER_EXPIRY_CHOICES ({cls.TRANSFER_EXPIRY_CHOICES})."
            )

        if (
            cls.DEPOSIT_SPACE_DEFAULT_RETENTION_DAYS
            not in cls.DEPOSIT_SPACE_RETENTION_CHOICES
        ):
            raise ValueError(
                "DEPOSIT_SPACE_DEFAULT_RETENTION_DAYS "
                f"({cls.DEPOSIT_SPACE_DEFAULT_RETENTION_DAYS}) must be one of "
                f"DEPOSIT_SPACE_RETENTION_CHOICES ({cls.DEPOSIT_SPACE_RETENTION_CHOICES})."
            )
        try:
            re.compile(cls.INBOX_RECIPIENT_EMAIL_REGEX)
        except re.error as err:
            raise ValueError(
                f"INBOX_RECIPIENT_EMAIL_REGEX is not a valid pattern: {err}"
            ) from err

        if cls.DRIVE_SAVE_ENABLED and not cls.OIDC_STORE_ACCESS_TOKEN:
            raise ImproperlyConfigured(
                "DRIVE_SAVE_ENABLED requires OIDC_STORE_ACCESS_TOKEN: Drive "
                "accepts the user's access token only."
            )

        # Fail fast: scanning enabled but its endpoints/credentials unset would
        # otherwise surface only later, as silently-skipped scans in the worker.
        if cls.SCAN_ENABLED:
            missing = [
                name
                for name in (
                    "SCAN_SERVICE_URL",
                    "SCAN_JWT_PRIVATE_KEY",
                    "SCAN_WEBHOOK_BASE_URL",
                )
                if not getattr(cls, name)
            ]
            if missing:
                raise ImproperlyConfigured(
                    "SCAN_ENABLED is set but these required settings are "
                    f"empty: {', '.join(missing)}."
                )


class Build(Base):
    """Settings for building the application (not for running)."""

    SECRET_KEY = values.Value("DummyKey")
    STORAGES = {
        "default": {
            "BACKEND": "django.core.files.storage.FileSystemStorage",
        },
        "staticfiles": {
            "BACKEND": values.Value(
                "whitenoise.storage.CompressedManifestStaticFilesStorage",
                environ_name="STORAGES_STATICFILES_BACKEND",
            ),
        },
    }


class Development(Base):
    """Development environment settings."""

    ALLOWED_HOSTS = ["*"]
    CORS_ALLOW_ALL_ORIGINS = True
    CSRF_TRUSTED_ORIGINS = values.ListValue(
        default=[
            "http://localhost:8980",
            "http://localhost:8981",
        ],
        environ_name="DJANGO_CSRF_TRUSTED_ORIGINS",
        environ_prefix=None,
    )
    DEBUG = True
    DRIVE_IMPORT_ALLOW_PRIVATE_NETWORKS = values.BooleanValue(
        True,
        environ_name="DRIVE_IMPORT_ALLOW_PRIVATE_NETWORKS",
        environ_prefix=None,
    )

    # The dev Redis container has no volume, so a restart drops every session
    # (including the OIDC ``state`` mid-login). DB sessions survive it.
    SESSION_ENGINE = "django.contrib.sessions.backends.db"

    SESSION_COOKIE_NAME = "transfers_sessionid"

    USE_SWAGGER = True
    SESSION_CACHE_ALIAS = "session"

    CACHES = {
        "default": {
            "BACKEND": "django_redis.cache.RedisCache",
            "LOCATION": values.Value(
                "redis://redis:6379",
                environ_name="REDIS_URL",
                environ_prefix=None,
            ),
            "TIMEOUT": values.IntegerValue(
                30,
                environ_name="CACHES_DEFAULT_TIMEOUT",
                environ_prefix=None,
            ),
            "OPTIONS": {
                "CLIENT_CLASS": "django_redis.client.DefaultClient",
            },
        },
        "session": {
            "BACKEND": "django_redis.cache.RedisCache",
            "LOCATION": values.Value(
                "redis://redis:6379",
                environ_name="REDIS_URL",
                environ_prefix=None,
            ),
            "TIMEOUT": values.IntegerValue(
                30,
                environ_name="CACHES_DEFAULT_TIMEOUT",
                environ_prefix=None,
            ),
            "OPTIONS": {
                "CLIENT_CLASS": "django_redis.client.DefaultClient",
            },
        },
    }

    def __init__(self):
        super().__init__()
        self.INSTALLED_APPS += ["django_extensions", "drf_spectacular_sidecar"]


class DevelopmentMinimal(Development):
    """Development with minimal dependencies (no Redis / task worker)."""

    WORKER_EAGER = True
    CACHES = {
        "default": {"BACKEND": "django.core.cache.backends.dummy.DummyCache"},
        "session": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"},
    }


class Test(Base):
    """Test environment settings."""

    PASSWORD_HASHERS = [
        "django.contrib.auth.hashers.MD5PasswordHasher",
        "django.contrib.auth.hashers.Argon2PasswordHasher",
    ]
    USE_SWAGGER = True
    WORKER_EAGER = True
    AWS_S3_DOMAIN_REPLACE = None

    def __init__(self):
        super().__init__()
        self.INSTALLED_APPS += ["drf_spectacular_sidecar"]


class ContinuousIntegration(Test):
    """CI environment settings."""


class Production(Base):
    """Production environment settings."""

    ALLOWED_HOSTS = [
        *values.ListValue([], environ_name="ALLOWED_HOSTS"),
        gethostbyname(gethostname()),
    ]
    CSRF_TRUSTED_ORIGINS = values.ListValue([])
    SECURE_BROWSER_XSS_FILTER = True
    SECURE_CONTENT_TYPE_NOSNIFF = True
    SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
    # 1 year — the minimum the HSTS preload list accepts.
    SECURE_HSTS_SECONDS = 31_536_000
    SECURE_HSTS_PRELOAD = True
    SECURE_HSTS_INCLUDE_SUBDOMAINS = True
    SECURE_SSL_REDIRECT = True
    SECURE_REDIRECT_EXEMPT = [
        "^__lbheartbeat__",
        "^__heartbeat__",
    ]
    CSRF_COOKIE_SECURE = True
    SESSION_COOKIE_SECURE = True
    SECURE_REFERRER_POLICY = "same-origin"

    CACHES = {
        "default": {
            "BACKEND": "django_redis.cache.RedisCache",
            "LOCATION": values.Value(
                "redis://redis:6379",
                environ_name="REDIS_URL",
                environ_prefix=None,
            ),
            "TIMEOUT": values.IntegerValue(
                30,
                environ_name="CACHES_DEFAULT_TIMEOUT",
                environ_prefix=None,
            ),
            "OPTIONS": {
                "CLIENT_CLASS": "django_redis.client.DefaultClient",
            },
        },
    }


class Staging(Production):
    """Staging environment settings."""


class PreProduction(Production):
    """Pre-production environment settings."""
