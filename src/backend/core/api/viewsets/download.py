"""API views for the download page.

Permission is ``AllowAny`` (visitors don't need an account) but the global
authentication classes still run so that an authenticated agent visiting
their own transfer is recognised — those self-views are skipped from the
recipient activity log.
"""

from datetime import timedelta

from django.conf import settings
from django.core import signing
from django.db import transaction
from django.http import HttpResponseRedirect
from django.utils import timezone

from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.views import APIView

from core import models
from core.api.serializers import DownloadTransferSerializer
from core.api.throttling import PublicDownloadThrottle
from core.api.utils import log_agent_event
from core.enums import (
    ActorType,
    DeactivationReason,
    DriveExportStatus,
    ScanStatus,
    TransferEventType,
    TransferStatus,
)
from core.services import deposits
from core.services.recipient_activity import files_downloaded_by
from core.services.s3 import sign_download_url

TRANSFER_NOT_FOUND_BODY = {"detail": "Transfer not found.", "reason": "not_found"}

# Per-purpose namespace for the signature (Django's ``salt``, not a secret:
# the secret is SECRET_KEY). Keeps a token signed for another use from
# being accepted here.
RESUME_SIGNATURE_NAMESPACE = "transfer-download-resume"


def _resume_token(transfer, file_id) -> str:
    """Capability handed out with a download URL: proves its holder already
    obtained this file, so it may fetch it again to finish an interrupted
    download — including on a one-shot transfer, during the grace window
    that keeps the bytes on S3 after the first download. Signed and bound
    to the transfer and file; it ages out with the grace window."""
    return signing.TimestampSigner(salt=RESUME_SIGNATURE_NAMESPACE).sign(
        f"{transfer.id}:{file_id}"
    )


def _resume_token_valid(token, transfer, file_id) -> bool:
    if not token:
        return False
    try:
        value = signing.TimestampSigner(salt=RESUME_SIGNATURE_NAMESPACE).unsign(
            token, max_age=timedelta(hours=settings.TRANSFER_PURGE_DELAY_HOURS)
        )
    except signing.BadSignature:
        return False
    return value == f"{transfer.id}:{file_id}"


def fetch_transfer_by_token(public_token: str, request) -> models.Transfer | None:
    """The transfer behind a public token, as this visitor may see it. An
    inbound transfer (a deposit) is for its owner and the members of its
    space alone: for anyone else the token is no capability, and the
    transfer reads as unknown."""
    try:
        transfer = models.Transfer.objects.prefetch_related("files").get(
            public_token=public_token
        )
    except models.Transfer.DoesNotExist:
        return None
    if transfer.is_inbound and not deposits.can_read_deposit(request.user, transfer):
        return None
    return transfer


def denied_access_response(transfer: models.Transfer) -> Response | None:
    """Return an error Response if the public visitor cannot access the transfer,
    or None if access is allowed.
    """
    if transfer.status == TransferStatus.ACTIVE:
        # Edge case: deadline just passed but
        # ``deactivate_expired_transfers_task`` hasn't flipped the row
        # yet. Still surface "expired" so the recipient gets an accurate
        # error.
        if transfer.is_expired:
            return Response(
                {"detail": "This transfer has expired.", "reason": "expired"},
                status=410,
            )
        return None

    # Terminal or transitional state — what the visitor sees depends on
    # why we deactivated the transfer, not on whether the S3 purge has
    # run.
    if transfer.deactivation_reason == DeactivationReason.EXPIRED:
        return Response(
            {"detail": "This transfer has expired.", "reason": "expired"},
            status=410,
        )
    return Response(
        {
            "detail": "This transfer has been deactivated.",
            "reason": "deactivated",
        },
        status=403,
    )


def _resolve_recipient(transfer, request):
    """The recipient behind this visit, from the ``?r=<token>`` the emailed
    link carries. None for a bare link (copied from the sender's page,
    forwarded by hand, or emailed before tokens existed) and for a token
    that doesn't belong to this transfer — attribution is best-effort, a
    stale or foreign token must never turn into an error for the visitor."""
    token = request.query_params.get("r")
    if not token:
        return None
    return transfer.recipients.filter(token=token).first()


def _record_visitor_event(
    transfer, event_type, request, payload=None, recipient=None
) -> bool:
    """Journal a visitor action. Returns False when nothing was recorded:
    an authenticated agent visiting/downloading their own transfer —
    recipient activity is the audit signal here, owner self-checks aren't.
    A deposit is only ever read by its owner and their colleagues."""
    if request.user.is_authenticated and (
        request.user.id == transfer.owner_id or transfer.is_inbound
    ):
        return False
    models.TransferEvent.objects.create(
        transfer_id=transfer.id,
        recipient_id=recipient.id if recipient is not None else None,
        event_type=event_type,
        actor_type=ActorType.EXTERNAL,
        ip=request.META.get("REMOTE_ADDR"),
        user_agent=request.META.get("HTTP_USER_AGENT", ""),
        payload=payload or {},
    )
    return True


def _maybe_send_download_receipt(transfer, recipient):
    """Queue the download receipt for the sender (opt-in per transfer, one
    email per recipient).

    * Every file fetched → enqueue now.
    * Otherwise → enqueue with a TRANSFER_DOWNLOAD_RECEIPT_DELAY countdown,
      at most once per recipient: the conditional UPDATE on
      ``delayed_receipt_armed_at`` succeeds for a single request, however
      many run concurrently. The email reports the files taken at send
      time.

    The task claims ``download_notified_at`` before sending, so only one
    of the queued tasks emails."""
    if not transfer.notify_on_download or recipient.download_notified_at:
        return
    file_count = transfer.files.count()
    if not file_count:
        return
    downloaded = files_downloaded_by(transfer.id, recipient.id)
    from core.tasks import send_download_receipt_task

    args = (str(transfer.id), str(recipient.id))
    if len(downloaded) >= file_count:
        transaction.on_commit(lambda: send_download_receipt_task.send(*args))
        return
    armed = models.TransferRecipient.objects.filter(
        id=recipient.id, delayed_receipt_armed_at__isnull=True
    ).update(delayed_receipt_armed_at=timezone.now())
    if armed:
        transaction.on_commit(
            lambda: send_download_receipt_task.send_with_options(
                args=args, delay=settings.TRANSFER_DOWNLOAD_RECEIPT_DELAY * 1000
            )
        )


def _all_files_downloaded_once(transfer) -> bool:
    """True iff every file on this transfer has at least one FILE_DOWNLOADED event."""
    file_count = transfer.files.count()
    if not file_count:
        return False
    downloaded_count = (
        models.TransferEvent.objects.filter(
            transfer_id=transfer.id,
            event_type=TransferEventType.FILE_DOWNLOADED,
            # We count distinct file_ids and compare that to the number of
            # files. Events whose payload has no file_id (legacy rows from
            # before we stored it) all collapse to a single NULL, which COUNT
            # DISTINCT treats as one more "file" — pushing the total over the
            # threshold and deactivating the link before every file has
            # actually been downloaded. Excluding them keeps the count honest.
            payload__file_id__isnull=False,
        )
        .values("payload__file_id")
        .distinct()
        .count()
    )
    return downloaded_count >= file_count


def get_downloadable_file(transfer, file_id):
    """Return ``(transfer_file, None)``, or ``(None, response)`` when the file
    is unknown or the antivirus gate holds it back."""
    try:
        transfer_file = transfer.files.get(
            id=file_id, upload_completed_at__isnull=False
        )
    except models.TransferFile.DoesNotExist:
        return None, Response(TRANSFER_NOT_FOUND_BODY, status=404)

    # Antivirus gate — fail closed. The file is only released once the
    # scanner has reported it CLEAN; anything else (still scanning,
    # infected, scan errored) blocks the download.
    if transfer_file.scan_status == ScanStatus.PENDING:
        return None, Response(
            {
                "detail": "This file is still being scanned for viruses.",
                "reason": "scan_pending",
            },
            status=202,
        )
    if transfer_file.scan_status not in (
        ScanStatus.CLEAN,
        ScanStatus.SKIPPED,
        ScanStatus.TOO_LARGE,
        ScanStatus.UNSCANNABLE,
    ):
        return None, Response(
            {
                "detail": "This file was blocked by the antivirus scan.",
                "reason": "scan_blocked",
            },
            status=403,
        )
    return transfer_file, None


def record_file_download(transfer, transfer_file, request, extra_payload=None):
    """Journal a file handed out to a visitor (browser download or Drive
    save), send the download receipt, and deactivate a one-shot transfer
    once every file went out."""
    payload = {
        "file_id": str(transfer_file.id),
        "filename": transfer_file.filename,
        **(extra_payload or {}),
    }
    if transfer.is_inbound:
        # A deposit is read by its owner and their space's members only:
        # which agent took which file is worth keeping.
        log_agent_event(
            transfer, TransferEventType.FILE_DOWNLOADED, request, payload=payload
        )
    else:
        recipient = _resolve_recipient(transfer, request)
        recorded = _record_visitor_event(
            transfer,
            TransferEventType.FILE_DOWNLOADED,
            request,
            payload=payload,
            recipient=recipient,
        )
        if recorded and recipient is not None:
            _maybe_send_download_receipt(transfer, recipient)

    # One-shot link: deactivate once every file went out. The purge task
    # deletes the bytes later, so the download in flight can finish.
    # This counts started downloads and Drive saves, not completed ones:
    # a link prefetcher can trip it. Accepted, as the option is opt-in.
    # The row lock lets a single concurrent caller deactivate and log it.
    if transfer.auto_archive_on_download and transfer.status == TransferStatus.ACTIVE:
        with transaction.atomic():
            locked = models.Transfer.objects.select_for_update().get(pk=transfer.pk)
            if locked.status == TransferStatus.ACTIVE and _all_files_downloaded_once(
                locked
            ):
                if locked.deactivate(DeactivationReason.FIRST_DOWNLOAD):
                    models.TransferEvent.objects.create(
                        transfer_id=transfer.id,
                        event_type=TransferEventType.TRANSFER_DEACTIVATED_AFTER_FIRST_DOWNLOAD,
                        actor_type=ActorType.AGENT,
                    )


def in_first_download_grace(transfer) -> bool:
    """Whether a first download closed the link and its bytes are still on S3."""
    return (
        transfer.status == TransferStatus.PENDING_FILE_DELETION
        and transfer.deactivation_reason == DeactivationReason.FIRST_DOWNLOAD
        and transfer.pending_deletion_at is not None
        and transfer.pending_deletion_at > timezone.now()
    )


def can_retry_drive_save(transfer, user, file_id=None) -> bool:
    """Whether ``user`` may still reach a one-shot transfer closed by a first
    download, to retry a Drive save they started on it.

    A Drive export of the user proves they started that save, like the resume
    token of a download.
    """
    if not user.is_authenticated or not in_first_download_grace(transfer):
        return False
    # Only the last export of each file counts: once a file is saved, saving
    # it again would hand it out again.
    latest = (
        models.DriveExport.objects.filter(transfer_file__transfer=transfer, user=user)
        .order_by("transfer_file_id", "-created_at")
        .distinct("transfer_file_id")
    )
    unsaved = {
        export.transfer_file_id
        for export in latest
        if export.status != DriveExportStatus.DONE
    }
    return file_id in unsaved if file_id is not None else bool(unsaved)


def drive_save_failed(transfer, user, file_id) -> bool:
    """Whether ``user`` may still download a file of a one-shot transfer closed
    by a first download, because their last Drive save of that file failed.
    """
    if not user.is_authenticated or not in_first_download_grace(transfer):
        return False
    last = (
        models.DriveExport.objects.filter(
            transfer_file__transfer=transfer, transfer_file_id=file_id, user=user
        )
        .order_by("-created_at")
        .first()
    )
    return last is not None and last.status == DriveExportStatus.FAILED


class DownloadTransferView(APIView):
    """Get transfer info for the download page."""

    permission_classes = [AllowAny]
    throttle_classes = [PublicDownloadThrottle]

    def get(self, request, public_token):
        transfer = fetch_transfer_by_token(public_token, request)
        if transfer is None:
            return Response(TRANSFER_NOT_FOUND_BODY, status=404)

        # The page must load for the user to retry a failed Drive save.
        if not can_retry_drive_save(transfer, request.user):
            denied = denied_access_response(transfer)
            if denied is not None:
                return denied

        _record_visitor_event(
            transfer,
            TransferEventType.LINK_OPENED,
            request,
            recipient=_resolve_recipient(transfer, request),
        )
        serializer = DownloadTransferSerializer(transfer, context={"request": request})
        return Response(serializer.data)


class DownloadFileView(APIView):
    """Download a single file from a transfer."""

    permission_classes = [AllowAny]
    throttle_classes = [PublicDownloadThrottle]

    def get(self, request, public_token, file_id):
        transfer = fetch_transfer_by_token(public_token, request)
        if transfer is None:
            return Response(TRANSFER_NOT_FOUND_BODY, status=404)

        # Resuming an interrupted download needs no special case on an
        # active transfer. The one place the access check would wrongly
        # refuse it is a one-shot transfer: its first full download flipped
        # the row to PENDING_FILE_DELETION, but the bytes stay on S3 until
        # ``pending_deletion_at`` precisely so in-flight downloads can
        # finish. A request carrying the resume capability issued with an
        # earlier download URL (``?resume=<token>``, sent by the decryption
        # Service Worker when it re-fetches) is let through during that
        # grace window; anyone else holding the link is still refused.
        resuming = _resume_token_valid(
            request.query_params.get("resume"), transfer, file_id
        )
        # A recipient whose Drive save failed falls back on a browser download.
        in_grace = (
            resuming and in_first_download_grace(transfer)
        ) or drive_save_failed(transfer, request.user, file_id)
        if not in_grace:
            denied = denied_access_response(transfer)
            if denied is not None:
                return denied

        transfer_file, refused = get_downloadable_file(transfer, file_id)
        if refused is not None:
            return refused

        url = sign_download_url(
            transfer_file.s3_key,
            transfer_file.filename,
            transfer_file.mime_type,
        )

        # Journaled like any other access (the event marks the moment a
        # presigned URL is handed out); a resume is flagged so the history
        # can show it as the continuation it is rather than a new download.
        # ``preview`` is the client's word, so it only changes the label: a
        # preview counts as a download everywhere else (receipt, one-shot).
        record_file_download(
            transfer,
            transfer_file,
            request,
            extra_payload={
                **({"resume": True} if resuming else {}),
                **(
                    {"preview": True}
                    if request.query_params.get("preview") == "1"
                    else {}
                ),
            },
        )

        # encryption callers (the decryption Service Worker) need the URL as data,
        # not a 302 — a cross-origin redirect from fetch() strips
        # credentials and trips CORS preflight quirks on Firefox. Opt into
        # JSON with ``?as=json`` so the SW can do a fresh anonymous GET to
        # the presigned URL on its own. The body carries a short-lived but
        # download-credential-equivalent URL, so forbid every cache layer
        # (browser, CDN, intermediate proxy) from retaining it.
        if request.query_params.get("as") == "json":
            response = Response(
                {"url": url, "resume": _resume_token(transfer, transfer_file.id)}
            )
            response["Cache-Control"] = "no-store"
            return response

        # Redirect the browser straight to S3 so the download bytes never
        # transit through a Django worker. The presigned URL's short expiry
        # limits the shelf life of the URL if it leaks (browser history,
        # logs, copy-paste).
        return HttpResponseRedirect(url)
