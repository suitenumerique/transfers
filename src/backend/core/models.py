"""Models for the transfers core application."""

import logging
import secrets
import uuid
from datetime import timedelta

from django.conf import settings
from django.contrib.auth import models as auth_models
from django.contrib.auth.base_user import AbstractBaseUser
from django.core import validators
from django.db import models
from django.db.models import CheckConstraint, Q
from django.utils import timezone

from timezone_field import TimeZoneField

from core.enums import (
    ActorType,
    DeactivationReason,
    DriveExportStatus,
    ScanStatus,
    SharingMode,
    TransferDirection,
    TransferEventType,
    TransferStatus,
    UserAbilities,
)

logger = logging.getLogger(__name__)


class DuplicateEmailError(Exception):
    """Raised when an email is already associated with a pre-existing user."""

    def __init__(self, message=None, email=None):
        self.message = message
        self.email = email
        super().__init__(self.message)


class BaseModel(models.Model):
    """Abstract base model with UUID primary key and timestamps."""

    id = models.UUIDField(
        verbose_name="id",
        help_text="primary key for the record as UUID",
        primary_key=True,
        default=uuid.uuid4,
        editable=False,
    )
    created_at = models.DateTimeField(
        verbose_name="created on",
        help_text="date and time at which a record was created",
        auto_now_add=True,
        editable=False,
    )
    updated_at = models.DateTimeField(
        verbose_name="updated on",
        help_text="date and time at which a record was last updated",
        auto_now=True,
        editable=False,
    )

    class Meta:
        abstract = True

    def save(self, *args, **kwargs):
        """Call ``full_clean`` before saving."""
        self.full_clean()
        super().save(*args, **kwargs)


class UserManager(auth_models.UserManager):
    """Custom manager for User model."""

    def get_user_by_sub_or_email(self, sub, email):
        """Fetch existing user by sub or email."""
        try:
            return self.get(sub=sub)
        except self.model.DoesNotExist as err:
            if not email:
                return None

            if settings.OIDC_FALLBACK_TO_EMAIL_FOR_IDENTIFICATION:
                try:
                    # Match case-insensitively: an OIDC provider may echo the
                    # same address with different casing across logins, and a
                    # case-sensitive lookup would mint a duplicate account.
                    return self.get(email__iexact=email)
                except self.model.DoesNotExist:
                    pass
                except self.model.MultipleObjectsReturned:
                    # Pre-existing duplicates differing only by case — pick a
                    # stable one rather than 500, but surface it: it's a
                    # data-quality issue an admin should reconcile. We log the
                    # user ids (not the email) to keep PII out of the logs.
                    duplicates = list(
                        self.filter(email__iexact=email).order_by("created_at")
                    )
                    logger.warning(
                        "Duplicate accounts share one email (case-insensitive); "
                        "selected the oldest. Reconcile these user ids: %s",
                        ", ".join(str(user.pk) for user in duplicates),
                    )
                    return duplicates[0]
            elif (
                self.filter(email__iexact=email).exists()
                and not settings.OIDC_ALLOW_DUPLICATE_EMAILS
            ):
                raise DuplicateEmailError(
                    "We couldn't find a user with this sub but the email is already "
                    "associated with a registered user."
                ) from err
        return None


def default_timezone():
    """``TIME_ZONE`` read per row, not at import: a value frozen into a
    migration would differ per deployment, since the setting is configurable."""
    return settings.TIME_ZONE


class User(AbstractBaseUser, BaseModel, auth_models.PermissionsMixin):
    """User model to work with OIDC only authentication."""

    sub_validator = validators.RegexValidator(
        regex=r"^[\w.@+\-:]+\Z",
        message=(
            "Enter a valid sub. This value may contain only letters, "
            "numbers, and @/./+/-/_/: characters."
        ),
    )

    sub = models.CharField(
        "sub",
        help_text=(
            "Required. 255 characters or fewer. "
            "Letters, numbers, and @/./+/-/_/: characters only."
        ),
        max_length=255,
        unique=True,
        validators=[sub_validator],
        blank=True,
        null=True,
    )

    full_name = models.CharField("full name", max_length=255, null=True, blank=True)
    email = models.EmailField("identity email address", blank=True, null=True)
    admin_email = models.EmailField(
        "admin email address", unique=True, blank=True, null=True
    )

    language = models.CharField(
        max_length=10,
        choices=settings.LANGUAGES,
        default=settings.LANGUAGE_CODE,
        verbose_name="language",
        help_text="The language in which the user wants to see the interface.",
    )
    timezone = TimeZoneField(
        choices_display="WITH_GMT_OFFSET",
        use_pytz=False,
        default=default_timezone,
        help_text="The timezone in which the user wants to see times.",
    )
    is_staff = models.BooleanField(
        "staff status",
        default=False,
        help_text="Whether the user can log into this admin site.",
    )
    is_active = models.BooleanField(
        "active",
        default=True,
        help_text=(
            "Whether this user should be treated as active. "
            "Unselect this instead of deleting accounts."
        ),
    )

    claims = models.JSONField(
        blank=True,
        default=dict,
        help_text=(
            "Subset of OIDC userinfo kept for integrations "
            "(e.g. DeployCenter entitlements). Keys come from OIDC_STORE_CLAIMS."
        ),
    )

    objects = UserManager()

    USERNAME_FIELD = "admin_email"
    REQUIRED_FIELDS = []

    class Meta:
        db_table = "core_user"
        verbose_name = "user"
        verbose_name_plural = "users"

    def __str__(self):
        return self.email or self.admin_email or str(self.id)

    def get_abilities(self):
        """Return abilities of the logged-in user."""
        return {
            UserAbilities.CAN_CREATE_TRANSFER: self.is_active,
        }


def _generate_public_token() -> str:
    return secrets.token_urlsafe(32)


def _generate_recipient_token() -> str:
    return secrets.token_urlsafe(24)


class DepositSpace(BaseModel):
    """A link an agent hands out so people without an account can deposit
    files for them. Each deposit becomes an inbound ``Transfer``. The space
    lives until deleted, its optional expiry, or its first deposit when
    single use; deposits expire after ``retention_days``."""

    owner = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        related_name="deposit_spaces",
    )
    name = models.CharField(max_length=80)
    link_token = models.CharField(
        max_length=64,
        unique=True,
        default=_generate_public_token,
    )
    # Checked against DEPOSIT_SPACE_RETENTION_CHOICES by the API, not here, so
    # changing the setting needs no migration.
    retention_days = models.PositiveSmallIntegerField()
    max_deposit_size = models.PositiveBigIntegerField(
        null=True,
        blank=True,
        validators=[validators.MinValueValidator(1)],
        help_text="Bytes one deposit may hold. Empty means "
        "DEPOSIT_MAX_TOTAL_SIZE. Only set from this admin.",
    )
    expires_at = models.DateTimeField(null=True, blank=True)
    single_use = models.BooleanField(default=False)
    # Stamped by the first deposit of a single-use space, which closes it.
    used_at = models.DateTimeField(null=True, blank=True)
    # Off: depositors give their email without proving it.
    verify_email = models.BooleanField(default=True)
    # End-to-end: depositors encrypt with a key the agent's browser made,
    # carried in the link's fragment. Only its SHA-256 reaches us, so the
    # deposit page can tell a mangled link. Set at creation only.
    confidential = models.BooleanField(default=False)
    key_check = models.CharField(max_length=64, blank=True, default="")

    class Meta:
        db_table = "core_deposit_space"
        ordering = ["-created_at"]
        constraints = [
            CheckConstraint(
                condition=Q(confidential=False, key_check="")
                | (Q(confidential=True) & ~Q(key_check="")),
                name="depositspace_confidential_has_key_check",
            ),
        ]

    def __str__(self):
        return self.name

    @property
    def effective_max_deposit_size(self) -> int:
        return self.max_deposit_size or settings.DEPOSIT_MAX_TOTAL_SIZE

    @property
    def is_expired(self) -> bool:
        return self.expires_at is not None and self.expires_at <= timezone.now()

    @property
    def is_open(self) -> bool:
        return (
            self.used_at is None
            and not self.is_expired
            and self.owner.is_active
            # End-to-end spaces close while the instance turns that mode off.
            and (not self.confidential or settings.TRANSFER_CONFIDENTIAL_ENABLED)
        )


class DepositSpaceMember(BaseModel):
    """Someone the owner shares a space with: they see its deposits as the
    owner does, but cannot change the space. Matched on the identity
    email, so it works before that person ever signed in."""

    space = models.ForeignKey(
        DepositSpace, on_delete=models.CASCADE, related_name="members"
    )
    # Indexed: access checks look members up by email, across spaces.
    email = models.EmailField(db_index=True)

    class Meta:
        db_table = "core_deposit_space_member"
        ordering = ["created_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["space", "email"], name="depositspacemember_unique_email"
            ),
        ]

    def __str__(self):
        return self.email


class DepositChallenge(BaseModel):
    """A depositor proving their email with a one-time code, then holding
    the upload session it unlocks. Targets a deposit space, or an agent's
    email for an inbox send. One challenge yields one deposit."""

    deposit_space = models.ForeignKey(
        DepositSpace,
        on_delete=models.CASCADE,
        related_name="challenges",
        null=True,
        blank=True,
    )
    inbox_email = models.EmailField(blank=True, default="")
    depositor_email = models.EmailField()
    depositor_name = models.CharField(max_length=100)
    # HMAC-SHA256 of the code, hex (see services.deposits._code_hash); empty
    # when no code was sent.
    code_hash = models.CharField(max_length=64, blank=True, default="")
    attempts = models.PositiveSmallIntegerField(default=0)
    expires_at = models.DateTimeField()
    verified_at = models.DateTimeField(null=True, blank=True)
    # Stamped at finalize, so a session cannot produce a second deposit.
    consumed_at = models.DateTimeField(null=True, blank=True)
    # False when the space let the depositor skip the code.
    email_verified = models.BooleanField(default=True)
    ip = models.GenericIPAddressField(null=True, blank=True)

    class Meta:
        db_table = "core_deposit_challenge"
        ordering = ["-created_at"]
        constraints = [
            CheckConstraint(
                condition=(
                    Q(deposit_space__isnull=False, inbox_email="")
                    | (Q(deposit_space__isnull=True) & ~Q(inbox_email=""))
                ),
                name="depositchallenge_exactly_one_target",
            ),
        ]

    def __str__(self):
        return f"Challenge {self.id}"


class Transfer(BaseModel):
    """A file transfer created by an agent, or deposited for one (inbound)."""

    # Empty once its agent is deleted, and on an anonymous send nobody has
    # claimed yet.
    owner = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="transfers",
    )
    title = models.CharField(max_length=80, blank=True, default="")
    expires_at = models.DateTimeField()
    deactivated_at = models.DateTimeField(null=True, blank=True)
    status = models.CharField(
        max_length=24,
        choices=TransferStatus.choices,
        default=TransferStatus.ACTIVE,
    )
    # Why the transfer was deactivated. Populated at the ACTIVE →
    # PENDING_FILE_DELETION transition (one of manual / expired /
    # first_download) and carried through to DEACTIVATED. Null while ACTIVE.
    deactivation_reason = models.CharField(
        max_length=16,
        choices=DeactivationReason.choices,
        null=True,
        blank=True,
    )
    public_token = models.CharField(
        max_length=64,
        unique=True,
        db_index=True,
        default=_generate_public_token,
        help_text="Opaque token used in public download URLs. Populated at "
        "finalize time (= when the Transfer row is created).",
    )
    sharing_mode = models.CharField(
        max_length=5,
        choices=SharingMode.choices,
        default=SharingMode.LINK,
    )
    # Opt-in one-shot link: when true, the link is deactivated (status
    # flipped to PENDING_FILE_DELETION) the moment every file has been
    # downloaded at least once, and S3 objects are purged later by
    # ``delete_pending_transfer_files_task``. Defaults to false so the
    # behaviour stays opt-in.
    auto_archive_on_download = models.BooleanField(default=False)
    # Opt-in: email the sender about each recipient's downloads — at once
    # when that recipient has fetched every file, or after
    # TRANSFER_DOWNLOAD_RECEIPT_DELAY following their first download if they
    # stopped partway (the email then says which files they took). One
    # email per recipient. Only meaningful in email mode — attribution rides
    # on the per-recipient token in the emailed link, a bare link can't say
    # who downloaded.
    notify_on_download = models.BooleanField(default=False)
    # Deadline after which the periodic sweep may delete this transfer's S3
    # objects. Populated at the ACTIVE → PENDING_FILE_DELETION transition,
    # null otherwise. The gap between the transition and this deadline lets
    # recipients' in-flight downloads finish before the bytes disappear.
    pending_deletion_at = models.DateTimeField(null=True, blank=True)
    notifications_completed_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="Set when ``send_recipient_invitations_task`` has run "
        "through every recipient (whether their delivery succeeded or not). "
        "The frontend polls this to know when to leave the 'sending…' state.",
    )
    # Every finalized transfer is AES-GCM encrypted client-side; the bytes
    # in S3 are always ciphertext. ``encryption_chunk_size`` being set is
    # what marks a row as encrypted — legacy rows created before the
    # encrypt-everything refactor keep it null and are served as plaintext.
    encryption_chunk_size = models.PositiveIntegerField(
        null=True,
        blank=True,
        help_text="Plaintext bytes per crypto chunk; ciphertext part on S3 "
        "is this + 28 bytes (12-byte IV + 16-byte GCM tag). Null only for "
        "legacy transfers created before encryption was mandatory.",
    )
    # Confidential transfers keep the decryption key out of our infra
    # entirely: ``encryption_key`` stays empty and the recipient supplies
    # the key from the URL fragment (link) or by pasting it (email / bare
    # link). Non-confidential transfers store the key here so the download
    # API can serve it and the recipient decrypts transparently.
    confidential = models.BooleanField(default=False)
    encryption_key = models.CharField(
        max_length=64,
        blank=True,
        default="",
        help_text="URL-safe base64 of the AES-256 key (the same 43-char "
        "string used as the URL fragment). Populated only for "
        "non-confidential encrypted transfers; empty for confidential ones "
        "(key never reaches us) and legacy plaintext transfers.",
    )
    # Inbound transfers are deposits: files sent *to* the owner by someone
    # without an account. Only the owner may open them, the public token is
    # no capability (see the download views).
    direction = models.CharField(
        max_length=8,
        choices=TransferDirection.choices,
        default=TransferDirection.OUTBOUND,
    )
    # Deleting a space deletes its deposits: the API purges their files
    # first, the orphan sweep catches any other path.
    deposit_space = models.ForeignKey(
        DepositSpace,
        on_delete=models.CASCADE,
        related_name="deposits",
        null=True,
        blank=True,
    )
    # Anonymous send: the agent's address it was sent to. ``owner`` stays
    # empty until that agent claims it.
    inbox_email = models.EmailField(blank=True, default="")
    # Copied from the verified challenge, never from the request.
    depositor_name = models.CharField(max_length=100, blank=True, default="")
    depositor_email = models.EmailField(blank=True, default="")
    # False when the space let the depositor skip the email check.
    depositor_verified = models.BooleanField(default=True)

    class Meta:
        db_table = "core_transfer"
        ordering = ["-created_at"]
        constraints = [
            CheckConstraint(
                # A confidential transfer's key never reaches us, so the column
                # must stay empty. The finalize serializer already rejects a
                # posted key; this makes it a database-level invariant too.
                condition=Q(confidential=False) | Q(encryption_key=""),
                name="transfer_confidential_has_no_key",
            ),
            CheckConstraint(
                # The owner of a deposit reads it with the stored key, unless
                # it went to an end-to-end space, whose key the agent holds.
                condition=Q(direction=TransferDirection.OUTBOUND)
                | Q(confidential=True)
                | ~Q(encryption_key=""),
                name="transfer_inbound_has_key",
            ),
        ]
        indexes = [
            # Claiming looks up unclaimed sends by address.
            models.Index(
                fields=["inbox_email"],
                condition=Q(owner__isnull=True, direction=TransferDirection.INBOUND),
                name="transfer_unclaimed_inbox_idx",
            ),
        ]

    def __str__(self):
        return self.title or f"Transfer {self.id}"

    @property
    def is_expired(self) -> bool:
        """True iff the transfer's deadline has passed.

        Timing-only check — independent of status. A transfer whose sweep
        hasn't fired yet is still ``ACTIVE`` with a past ``expires_at``,
        and should be treated as expired by public-access gates.
        """
        return self.expires_at <= timezone.now()

    @property
    def is_deactivated(self) -> bool:
        return self.status in (
            TransferStatus.DEACTIVATED,
            TransferStatus.PENDING_FILE_DELETION,
        )

    @property
    def is_accessible(self) -> bool:
        # A Transfer row exists iff it was finalized — drafts live in
        # ``TransferDraft`` and never promote to Transfer until finalize.
        # So accessibility only depends on status + expiry.
        return self.status == TransferStatus.ACTIVE and not self.is_expired

    @property
    def is_inbound(self) -> bool:
        return self.direction == TransferDirection.INBOUND

    @property
    def is_encrypted(self) -> bool:
        # Client-side encryption is mandatory for every transfer created
        # since the encrypt-everything refactor. Legacy rows predate it and
        # carry a null chunk size — those are plaintext.
        return self.encryption_chunk_size is not None

    def deactivate(self, reason: DeactivationReason) -> bool:
        """Transition ``ACTIVE → PENDING_FILE_DELETION`` with the given reason.

        Single entry point for the three deactivation flows (manual,
        expiry sweep, first-full-download auto-archive). Sets
        ``pending_deletion_at`` to ``now + TRANSFER_PURGE_DELAY_HOURS`` —
        the periodic sweep then wipes S3 and flips to DEACTIVATED once
        that deadline has passed. Audit events
        (``TRANSFER_DEACTIVATED_*``) are the caller's responsibility:
        they depend on *who* triggered the deactivation, which the model
        doesn't know.

        Returns True iff the transition was applied. A False return means
        another caller already moved the row out of ACTIVE — the caller
        should skip any follow-up audit event.
        """
        now = timezone.now()
        updated = Transfer.objects.filter(
            pk=self.pk,
            status=TransferStatus.ACTIVE,
        ).update(
            status=TransferStatus.PENDING_FILE_DELETION,
            deactivation_reason=reason,
            pending_deletion_at=now
            + timedelta(hours=settings.TRANSFER_PURGE_DELAY_HOURS),
            updated_at=now,
        )
        if updated:
            self.status = TransferStatus.PENDING_FILE_DELETION
            self.deactivation_reason = reason
            self.pending_deletion_at = now + timedelta(
                hours=settings.TRANSFER_PURGE_DELAY_HOURS
            )
        return bool(updated)

    def delete_s3_objects(self) -> bool:
        """Delete every S3 object attached to this transfer.

        Best-effort: failures on an individual file are logged by the S3
        wrapper and swallowed. Used when tearing down a transfer whose
        bytes are no longer needed (deactivation cleanup).

        Returns ``True`` iff every object was deleted without error, so the
        purge task can keep a transfer PENDING_FILE_DELETION for retry when
        S3 hiccups instead of declaring the bytes gone.
        """
        from core.services import s3

        return s3.best_effort_delete_objects_from_files(self.files.all())


class TransferRecipient(BaseModel):
    """A recipient of a transfer (email mode only)."""

    transfer = models.ForeignKey(
        Transfer,
        on_delete=models.CASCADE,
        related_name="recipients",
    )
    email = models.EmailField()
    email_sent_at = models.DateTimeField(null=True, blank=True)
    # Rides in the emailed link as ``?r=<token>`` so the download page can
    # attribute LINK_OPENED / FILE_DOWNLOADED events to this recipient.
    # Every recipient of a transfer shares the same public_token; this is
    # the only thing telling them apart. Opaque, not a secret on its own:
    # it grants nothing the public token doesn't already grant.
    token = models.CharField(
        max_length=64,
        unique=True,
        db_index=True,
        default=_generate_recipient_token,
    )
    # Stamped when the "X downloaded your files" receipt was sent to the
    # sender (notify_on_download). One receipt per recipient, ever.
    download_notified_at = models.DateTimeField(null=True, blank=True)
    # Stamped when the delayed (partial-download) receipt task was queued
    # for this recipient. Claimed with a conditional UPDATE so concurrent
    # downloads arm exactly one timer; cleared with the stamp above when a
    # send fails, so a later download can arm a replacement.
    delayed_receipt_armed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = "core_transfer_recipient"
        unique_together = [("transfer", "email")]

    def __str__(self):
        return self.email


class TransferDraft(BaseModel):
    """Ephemeral container for files being uploaded, before a Transfer exists.

    A draft is born on the first ``add-file`` call, accumulates files, and
    dies either at ``abort`` or at ``finalize`` — in the latter case a fresh
    ``Transfer`` is created and the draft's ``TransferFile`` rows are
    reparented to it (see ``TransferDraftViewSet.finalize``). Drafts are
    never surfaced publicly and hold no transfer-level metadata: title,
    sharing_mode, recipients and expiry all come from the finalize
    request body.

    A deposit's draft has no owner: it belongs to the depositor's challenge
    instead, so the agent cannot drive it through ``/drafts/``.
    """

    owner = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        related_name="drafts",
        null=True,
        blank=True,
    )
    # Deleting a challenge (with its space or user) drops the draft without
    # its S3 objects; the orphan sweep reclaims them. The purge task only
    # removes challenges that no longer hold a draft.
    deposit_challenge = models.ForeignKey(
        DepositChallenge,
        on_delete=models.CASCADE,
        related_name="drafts",
        null=True,
        blank=True,
    )
    # Set on the first add-file call and copied to the Transfer at finalize.
    # Every draft is encrypted (the client encrypts before upload), so this
    # is always populated for new drafts. Whether the transfer ends up
    # confidential is decided only at finalize, so the draft holds no
    # ``confidential`` flag: the same ciphertext serves either outcome.
    encryption_chunk_size = models.PositiveIntegerField(null=True, blank=True)
    encryption_key = models.CharField(
        max_length=64,
        blank=True,
        default="",
        help_text="URL-safe base64 of the AES-256 key, mirrored here at "
        "finalize so the Drive-import worker can encrypt server-fetched "
        "bytes without receiving the key through Celery kwargs. Populated "
        "only for non-confidential transfers; empty for confidential ones "
        "(key never reaches us). Dropped with the draft.",
    )

    class Meta:
        db_table = "core_transfer_draft"
        ordering = ["-created_at"]
        constraints = [
            CheckConstraint(
                condition=(
                    Q(owner__isnull=False, deposit_challenge__isnull=True)
                    | Q(owner__isnull=True, deposit_challenge__isnull=False)
                ),
                name="transferdraft_owner_xor_challenge",
            ),
            # One challenge, one upload.
            models.UniqueConstraint(
                fields=["deposit_challenge"],
                condition=Q(deposit_challenge__isnull=False),
                name="transferdraft_one_per_challenge",
            ),
        ]

    def __str__(self):
        return f"Draft {self.id}"


class TransferFile(BaseModel):
    """A file attached to a transfer or, during upload, to a draft.

    Exactly one of ``transfer`` / ``draft`` is set at any point in time —
    enforced by ``transferfile_exactly_one_parent`` at the DB level. At
    finalize the rows get reparented from the draft to the newly-created
    transfer in a single ``UPDATE``.
    """

    transfer = models.ForeignKey(
        Transfer,
        on_delete=models.CASCADE,
        related_name="files",
        null=True,
        blank=True,
    )
    draft = models.ForeignKey(
        TransferDraft,
        on_delete=models.CASCADE,
        related_name="files",
        null=True,
        blank=True,
    )
    filename = models.CharField(max_length=255)
    # Size of the bytes that land in S3. For encryption transfers this is the
    # ciphertext size (plaintext + chunk_count * 28-byte GCM overhead); the
    # plaintext size for UI display lives in ``plaintext_size``.
    size = models.PositiveBigIntegerField()
    plaintext_size = models.PositiveBigIntegerField(
        null=True,
        blank=True,
        help_text="Decoded file size before encryption. Null when the parent "
        "transfer is not encrypted — UIs should fall back to ``size``.",
    )
    mime_type = models.CharField(max_length=255, blank=True, default="")

    s3_key = models.CharField(max_length=512)

    upload_id = models.CharField(
        max_length=256,
        blank=True,
        default="",
        help_text="S3 multipart upload id while the upload is in progress.",
    )
    upload_completed_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="Set once all parts have been uploaded and the multipart "
        "upload has been completed on S3.",
    )
    source_url = models.URLField(
        max_length=2048,
        blank=True,
        default="",
        help_text="Public Drive permalink when the file was imported "
        "server-side rather than uploaded by the browser. Preserved after "
        "import completes for audit — the bytes live in our S3 like any "
        "other file once ``upload_completed_at`` is set.",
    )
    import_started_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="Set the moment finalize enqueues a server-side Drive "
        "import, before the task creates the S3 multipart upload. Gates the "
        "finalize poll so a concurrent re-post can't enqueue the import "
        "twice.",
    )
    import_failed_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="Set when a server-side Drive import fails. The finalize "
        "poll surfaces this to the user (who removes the file and retries) "
        "instead of the import silently dropping the row.",
    )
    bytes_imported = models.PositiveBigIntegerField(
        default=0,
        help_text="Plaintext bytes streamed into S3 so far by "
        "``import_drive_file_task``. Bumped after each S3 part upload; the "
        "finalize 202 poll exposes it so the frontend can render a "
        "progress bar rather than an opaque spinner. Stays 0 for browser "
        "uploads (client-side already knows its own progress).",
    )

    scan_status = models.CharField(
        max_length=16,
        choices=ScanStatus.choices,
        default=ScanStatus.PENDING,
        help_text="Antivirus scan state. A file is downloadable when CLEAN or "
        "scan-exempt (SKIPPED / TOO_LARGE / UNSCANNABLE); the download path fails closed on "
        "anything else. Driven by the clamav file-scanner service's webhook "
        "callback.",
    )
    scan_error_kind = models.CharField(
        max_length=10,
        blank=True,
        default="",
        help_text="Set only when scan_status is ERROR. 'transient' = an "
        "infrastructure failure that a retry may clear; 'file' = the file "
        "itself can't be scanned, so the user must remove it.",
    )
    scan_submitted_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="Set when the file was handed to the scanner. Distinguishes "
        "'PENDING, scan running' from 'PENDING, key not yet supplied', and keeps "
        "the finalize poll loop from re-submitting a scan already in flight.",
    )
    scan_job_id = models.CharField(
        max_length=64,
        blank=True,
        default="",
        help_text="Job id returned by the file-scanner service when the scan "
        "was submitted. Kept for traceability / debugging.",
    )
    scan_report = models.JSONField(
        default=dict,
        blank=True,
        help_text="What the scanner answered, as it answered it: the "
        "per-category verdicts and each engine's own result. scan_status is "
        "the decision taken from it; this is why. Replaced on a rescan.",
    )
    webhook_secret = models.CharField(
        max_length=64,
        blank=True,
        default="",
        help_text="Per-file opaque token embedded in the scan callback URL. "
        "The scanner echoes it back; the webhook compares it (constant-time) "
        "before trusting the result. Generated when the scan is submitted.",
    )

    class Meta:
        db_table = "core_transfer_file"
        constraints = [
            CheckConstraint(
                # Exactly one of transfer / draft must be set. This keeps the
                # file-to-parent relation single-valued regardless of which
                # entity owns the row at a given moment.
                check=(
                    Q(transfer__isnull=False, draft__isnull=True)
                    | Q(transfer__isnull=True, draft__isnull=False)
                ),
                name="transferfile_exactly_one_parent",
            ),
        ]
        indexes = [
            # Feeds reap_stale_pending_scans_task's periodic sweep for
            # scans whose webhook never came back. PENDING is the only
            # status the reaper considers, so a partial index keeps it
            # small (drops as files clear) and avoids scanning the full
            # table on every tick.
            models.Index(
                fields=["scan_submitted_at"],
                condition=Q(scan_status=ScanStatus.PENDING),
                name="transferfile_pending_scan_idx",
            ),
        ]

    def __str__(self):
        return self.filename

    @property
    def scannable_size(self) -> int:
        """Bytes the scanner examines: the plaintext of an encrypted file
        (decrypted before scanning), the object itself otherwise."""
        return self.plaintext_size if self.plaintext_size is not None else self.size

    @property
    def is_upload_complete(self) -> bool:
        return self.upload_completed_at is not None


class TransferEvent(BaseModel):
    """An auditable event on a transfer. Not FK-constrained to survive deletion."""

    transfer_id = models.UUIDField(db_index=True)
    recipient_id = models.UUIDField(null=True, blank=True, db_index=True)
    event_type = models.CharField(
        max_length=64,
        choices=TransferEventType.choices,
    )
    actor_type = models.CharField(
        max_length=10,
        choices=ActorType.choices,
    )
    actor_id = models.UUIDField(null=True, blank=True)
    ip = models.GenericIPAddressField(null=True, blank=True)
    user_agent = models.TextField(blank=True, default="")
    payload = models.JSONField(default=dict, blank=True)

    class Meta:
        db_table = "core_transfer_event"
        ordering = ["-created_at"]
        indexes = [
            # The outbound recipient quota reads an agent's recent creations.
            models.Index(fields=["actor_id", "event_type", "created_at"]),
            # The deposit caps read recent deposits.
            models.Index(
                fields=["created_at"],
                condition=Q(event_type=TransferEventType.DEPOSIT_RECEIVED),
                name="transferevent_deposit_idx",
            ),
        ]

    def __str__(self):
        return f"{self.event_type} on {self.transfer_id}"


class DriveExport(BaseModel):
    """A copy of one transfer file into the Drive workspace of a signed-in user."""

    transfer_file = models.ForeignKey(
        TransferFile,
        on_delete=models.CASCADE,
        related_name="drive_exports",
    )
    user = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        related_name="drive_exports",
    )
    status = models.CharField(
        max_length=16,
        choices=DriveExportStatus.choices,
        default=DriveExportStatus.PENDING,
    )
    drive_item_id = models.CharField(max_length=64)
    upload_url = models.TextField(
        blank=True,
        default="",
        help_text="Presigned PUT URL that Drive returned. Kept out of the "
        "broker message, and cleared once the worker reads it.",
    )
    error = models.CharField(max_length=64, blank=True, default="")

    class Meta:
        db_table = "core_drive_export"

    def __str__(self):
        return f"Drive export {self.id} ({self.status})"
