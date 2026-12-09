"""Core application enums."""

from django.db import models


class UserAbilities(models.TextChoices):
    """Defines the abilities a user can have."""

    CAN_CREATE_TRANSFER = "can_create_transfer", "Can create a transfer"


class TransferStatus(models.TextChoices):
    """Status of a transfer.

    Only three states: ACTIVE (link live), PENDING_FILE_DELETION (link
    closed, S3 purge scheduled) and DEACTIVATED (terminal — link closed,
    bytes gone). The *why* of the deactivation is carried by
    ``DeactivationReason`` on the Transfer row, independent of the state
    machine.
    """

    ACTIVE = "active", "Active"
    PENDING_FILE_DELETION = "pending_file_deletion", "Pending file deletion"
    DEACTIVATED = "deactivated", "Deactivated"


class DeactivationReason(models.TextChoices):
    """Why a transfer was deactivated.

    Populated at the ACTIVE → PENDING_FILE_DELETION transition and carried
    through to DEACTIVATED. Null while the transfer is still ACTIVE.
    """

    MANUAL = "manual", "Manually deactivated"
    EXPIRED = "expired", "Expired"
    FIRST_DOWNLOAD = "first_download", "Deactivated after first full download"


class TransferEventType(models.TextChoices):
    """Types of events tracked on a transfer."""

    TRANSFER_CREATED = "transfer_created"
    EMAIL_SENT = "email_sent"
    LINK_OPENED = "link_opened"
    FILE_DOWNLOADED = "file_downloaded"
    # Deactivation events mirror the three DeactivationReason values.
    TRANSFER_DEACTIVATED_MANUALLY = "transfer_deactivated_manually"
    TRANSFER_DEACTIVATED_AFTER_FIRST_DOWNLOAD = (
        "transfer_deactivated_after_first_download"
    )
    TRANSFER_DEACTIVATED_AFTER_EXPIRY = "transfer_deactivated_after_expiry"
    FILE_DELETED = "file_deleted"
    # The agent re-triggered the invitation emails (``resend``).
    INVITATIONS_RESENT = "invitations_resent"
    # The agent hard-deleted the transfer. Outlives the row like every
    # event, so "who deleted it, when, from where" stays answerable.
    TRANSFER_DELETED = "transfer_deleted"
    # Someone without an account deposited files (an inbound transfer). The
    # deposit caps count these, so deleting a deposit gives nothing back.
    DEPOSIT_RECEIVED = "deposit_received"
    # An agent attached an anonymous send addressed to their email.
    INBOUND_CLAIMED = "inbound_claimed"
    # The agent renamed the transfer; the payload keeps both titles.
    TRANSFER_RENAMED = "transfer_renamed"


class ScanStatus(models.TextChoices):
    """Antivirus scan state of a file.

    A file is born ``PENDING`` and is only downloadable once it reaches
    ``CLEAN`` or a scan-exempt status (``SKIPPED``, ``TOO_LARGE``,
    ``UNSCANNABLE``): never scanned, so no "clean" claim, but downloadable
    with a "not scanned" notice. ``INFECTED`` and ``ERROR`` are terminal
    blocks — the download path fails closed on anything else. Transitions
    are driven by the file-scanner webhook, never the user.
    """

    PENDING = "pending", "Pending"
    CLEAN = "clean", "Clean"
    INFECTED = "infected", "Infected"
    ERROR = "error", "Error"
    SKIPPED = "skipped", "Skipped"
    # File exceeds the antivirus size limit (clamd caps ~4 GB; the service is
    # tighter). Not scanned, but still downloadable — like SKIPPED, with an
    # honest "too large to scan" label instead of a clean claim.
    TOO_LARGE = "too_large", "Too large to scan"
    # The scanner ran and could not examine the file: an encrypted or
    # unreadable container. A property of the file, so no retry; not a
    # detection either. Downloadable like TOO_LARGE, with a warning.
    UNSCANNABLE = "unscannable", "Could not be scanned"


class SharingMode(models.TextChoices):
    """How the transfer link is shared."""

    EMAIL = "email", "Email"
    LINK = "link", "Link"


class TransferDirection(models.TextChoices):
    """Who sent the files: an agent (outbound), or someone without an account
    depositing them for an agent (inbound)."""

    OUTBOUND = "outbound", "Outbound"
    INBOUND = "inbound", "Inbound"


class ActorType(models.TextChoices):
    """Who performed the action."""

    AGENT = "agent", "Agent"
    EXTERNAL = "external", "External"


class DriveExportStatus(models.TextChoices):
    """Progress of a file copy from a transfer into the user's Drive.

    ``UPLOADED`` waits for the user's next request: only a request carries
    the OIDC access token that Drive needs to close the upload.
    """

    PENDING = "pending", "Pending"
    UPLOADING = "uploading", "Uploading"
    UPLOADED = "uploaded", "Uploaded"
    DONE = "done", "Done"
    FAILED = "failed", "Failed"
