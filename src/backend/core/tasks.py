"""Background tasks for the transfers core app."""

import json
import logging
import re
import secrets
from datetime import timedelta
from urllib.parse import parse_qs, urlsplit

from django.conf import settings
from django.core.mail import get_connection
from django.db import transaction
from django.utils import timezone

import botocore
import dramatiq
import requests
import sentry_sdk
from dramatiq_crontab import cron

from core.enums import (
    ActorType,
    DeactivationReason,
    DriveExportStatus,
    ScanStatus,
    TransferEventType,
    TransferStatus,
)
from core.models import (
    DepositChallenge,
    DepositSpace,
    DriveExport,
    Transfer,
    TransferDraft,
    TransferEvent,
    TransferFile,
    TransferRecipient,
)
from core.services import deposits, encryption, s3, safe_http
from core.services.email import (
    send_deposit_notification,
    send_deposit_receipt,
    send_deposit_space_shared,
    send_download_receipt,
    send_recipient_invitation,
)
from core.services.s3_sweep import run_orphan_sweep
from core.services.scan_auth import mint_request_token
from core.services.scan_budget import scan_wait_seconds

# Installs the broker, so the actors below bind to it.
import transfers.broker  # noqa: F401  # pylint: disable=unused-import

logger = logging.getLogger(__name__)

# Chunk size used when streaming from a remote source (Drive) into S3's
# multipart upload. 16 MiB sits above S3's 5 MiB minimum part size by a
# comfortable margin, keeps memory usage bounded (~16 MiB per concurrent
# task), and keeps part count low even for multi-GiB files (a 50 GiB file
# = ~3200 parts, well under S3's 10k limit).
_DRIVE_IMPORT_CHUNK_SIZE = 16 * 1024 * 1024


# The periodic tasks fire at staggered minutes, so they never all start at once.
@cron("0 * * * *")  # every hour, at :00
@dramatiq.actor
def deactivate_expired_transfers_task():
    """Deactivate transfers whose expiry date has passed.

    One of three deactivation feeds (alongside manual deactivation and
    first-download auto-archive). All three go through
    ``Transfer.deactivate`` and differ only by the ``deactivation_reason``
    they record — the grace window + actual S3 purge is owned by
    ``delete_pending_transfer_files_task``.
    """
    now = timezone.now()
    transfers_to_deactivate = Transfer.objects.filter(
        status=TransferStatus.ACTIVE,
        expires_at__lte=now,
    )

    count = 0
    for transfer in transfers_to_deactivate:
        # deactivate() returns False when another feed (manual / first
        # download) already moved the row out of ACTIVE between the query
        # above and now. Only record the expiry audit event when the transfer gets
        # deactivated HERE, otherwise the log would claim an expiry that never
        # happened.
        if not transfer.deactivate(DeactivationReason.EXPIRED):
            continue

        TransferEvent.objects.create(
            transfer_id=transfer.id,
            event_type=TransferEventType.TRANSFER_DEACTIVATED_AFTER_EXPIRY,
            actor_type=ActorType.AGENT,
        )
        count += 1

    if count:
        logger.info("Deactivated %d expired transfer(s).", count)


@cron("45 0 * * *")  # every day at 00:45
@dramatiq.actor
def sweep_orphan_s3_storage_task():
    """Daily safety net for S3 leaks not caught by the per-row cleanup paths.

    Should report zero in steady state — non-zero counts are the signal
    that one of the per-row paths is leaking.
    """
    result = run_orphan_sweep(
        apply=True,
        min_age_hours=24,
        write=lambda msg: logger.info("orphan-sweep: %s", msg),
        write_error=lambda msg: logger.error("orphan-sweep: %s", msg),
    )
    if result["objects_deleted"] or result["mpus_aborted"]:
        logger.warning(
            "orphan-sweep cleaned %d object(s) and %d MPU(s) — investigate "
            "which per-row path leaked",
            result["objects_deleted"],
            result["mpus_aborted"],
        )


@cron("30 */6 * * *")  # every 6 hours, at :30
@dramatiq.actor
def cleanup_abandoned_drafts_task():
    """Clean up drafts whose user never pressed "Create link".

    A draft is "abandoned" if it's still in ``TransferDraft`` more than 24
    hours after its creation — finalized transfers are never in this table.
    We best-effort abort every in-progress S3 multipart upload, delete every
    object already landed, then cascade-delete the draft (which takes its
    files with it).
    """
    cutoff = timezone.now() - timedelta(hours=24)
    # Snapshot the ids first; we re-fetch each draft under SELECT FOR UPDATE
    # so a concurrent finalize / abort / add_file blocks instead of racing
    # us into deleting bytes that just got reparented.
    abandoned_ids = list(
        TransferDraft.objects.filter(created_at__lte=cutoff).values_list(
            "id", flat=True
        )
    )

    count = 0
    for draft_id in abandoned_ids:
        with transaction.atomic():
            try:
                draft = TransferDraft.objects.select_for_update().get(
                    id=draft_id, created_at__lte=cutoff
                )
            except TransferDraft.DoesNotExist:
                # Finalized or aborted between the snapshot and now.
                continue
            files = list(draft.files.all())
            s3.best_effort_abort_multipart_uploads_from_files(files)
            s3.best_effort_delete_objects_from_files(files)
            draft.delete()
            count += 1

    if count:
        logger.info("Cleaned up %d abandoned draft(s).", count)


# A 20 GB file can take over an hour from Drive; dramatiq's default limit
# is 10 minutes.
@dramatiq.actor(time_limit=2 * 60 * 60 * 1000)
def import_drive_file_task(transfer_file_id):
    """Stream a public Drive permalink into our S3 multipart, encrypting it.

    Runs during finalize (non-confidential transfers only, so we hold the
    key). The bytes are fetched server-to-server, re-chunked into the
    transfer's crypto chunk size, and each chunk is AES-GCM encrypted with
    the key parked on the draft before enqueueing — so a Drive file is
    indistinguishable from a browser-encrypted upload and the recipient SW
    decrypts it the same way. The key is read from ``tf.draft.encryption_key``
    rather than passed as a task argument, keeping it out of the broker
    payload.

    The message is acknowledged only once the task returns; if the worker
    dies mid-execution (OOM kill, container restart), the broker hands it to
    another worker once its time limit has passed. The idempotency check at
    the top handles the redelivery cleanly.

    On success ``upload_completed_at`` is set and the row stays PENDING, so the
    finalize gate submits its scan. On failure ``import_failed_at`` is set and
    the row is kept, so the finalize poll can surface it to the user. In
    the (rare) case where the broker itself loses a message with no visible
    failure, the draft stays "importing" until the user closes the tab, and
    ``cleanup_abandoned_drafts_task`` reaps the orphan 24 h later.

    Progress is published to ``bytes_imported`` after each S3 part upload
    so the finalize poll can surface a per-file %.
    """
    try:
        tf = TransferFile.objects.get(id=transfer_file_id)
    except TransferFile.DoesNotExist:
        return

    if tf.upload_completed_at is not None:
        # Idempotency: a re-enqueued task for a row that already landed is
        # a no-op rather than a duplicate import.
        return

    # Redelivery cleanup: a previous invocation of this task may have
    # created an MPU then died mid-upload (OOM, container restart), before
    # its ``except`` cleanup could run. Its ``upload_id`` is still parked
    # on the row — abort it before starting fresh, or the parts it uploaded
    # would sit as an orphan MPU past ``cleanup_abandoned_drafts_task``'s
    # reach (that task aborts ``tf.upload_id``, which we're about to
    # overwrite with our new one) and only reach S3's multipart lifecycle
    # cleanup days later.
    if tf.upload_id:
        try:
            s3.abort_multipart_upload(key=tf.s3_key, upload_id=tf.upload_id)
        except botocore.exceptions.ClientError:
            logger.warning(
                "Failed to abort stale MPU %s for TransferFile %s "
                "(likely already gone or forgotten by S3); continuing.",
                tf.upload_id,
                tf.id,
            )
        TransferFile.objects.filter(id=tf.id).update(upload_id="")
        tf.upload_id = ""

    # The import runs at finalize while the file is still on the draft (the
    # Transfer is created only once every Drive import has completed). The
    # draft's chunk size is the value the client used to declare the
    # ciphertext ``size``, so encrypting with it is what makes the produced
    # object match; the settings fallback is a safety net.
    chunk_size = (
        tf.draft.encryption_chunk_size
        if tf.draft and tf.draft.encryption_chunk_size
        else settings.TRANSFER_CHUNK_SIZE
    )
    encryption_key = tf.draft.encryption_key if tf.draft else ""
    key = tf.s3_key
    upload_id = ""
    try:
        aes_key = encryption.decode_key(encryption_key)

        # Re-checked here, not just at add-file: the Drive base URL may have
        # changed since, and this is the line that actually fetches.
        if not safe_http.is_drive_url(tf.source_url):
            raise safe_http.UnsafeURLError("source_url is not on the Drive host.")

        with safe_http.get_public(tf.source_url, timeout=60) as response:
            response.raise_for_status()

            # Reject up front on the declared size, then cap what we actually
            # read (the header may be missing or lying). Otherwise we'd encrypt
            # and ship an unbounded body to S3 before the final check caught it.
            declared = response.headers.get("Content-Length")
            try:
                declared = int(declared) if declared else None
            except ValueError:
                declared = None
            if declared is not None and declared > tf.plaintext_size:
                raise ValueError(
                    f"Drive declared {declared} plaintext bytes but file "
                    f"declared plaintext_size={tf.plaintext_size}."
                )

            upload_id = s3.create_multipart_upload(
                key=key, content_type=tf.mime_type or ""
            )
            # Persist the in-flight upload id so an admin / the cleanup cron
            # can abort it if this worker crashes mid-stream.
            tf.s3_key = key
            tf.upload_id = upload_id
            tf.save(update_fields=["s3_key", "upload_id", "updated_at"])

            parts = []
            part_number = 1
            total_plaintext = 0
            total_ciphertext = 0
            buffer = bytearray()
            # Total chunk count, bound into every chunk's AAD so trailing
            # truncation is detectable. Computed up front from the declared
            # plaintext_size; the ``total_plaintext == tf.plaintext_size``
            # check at the end guarantees we ship exactly this many parts.
            expected_parts = encryption.total_parts(tf.plaintext_size, chunk_size)

            def _encrypt_and_upload(plaintext: bytes) -> None:
                nonlocal part_number, total_plaintext, total_ciphertext
                body = encryption.encrypt_chunk(
                    aes_key, plaintext, str(tf.id), part_number, expected_parts
                )
                etag = s3.upload_part_bytes(
                    key=key,
                    upload_id=upload_id,
                    part_number=part_number,
                    body=body,
                )
                parts.append({"PartNumber": part_number, "ETag": etag})
                part_number += 1
                total_plaintext += len(plaintext)
                total_ciphertext += len(body)
                # Publish progress so the finalize poll can surface a %.
                # Direct UPDATE (no full-row save + auto_now churn) — cheap
                # even for a 20 GiB / 800-chunk import.
                TransferFile.objects.filter(id=tf.id).update(
                    bytes_imported=total_plaintext
                )

            downloaded = 0
            for chunk in response.iter_content(chunk_size=_DRIVE_IMPORT_CHUNK_SIZE):
                if not chunk:
                    continue
                downloaded += len(chunk)
                if downloaded > tf.plaintext_size:
                    raise ValueError(
                        f"Drive stream exceeded the declared "
                        f"plaintext_size={tf.plaintext_size} (Content-Length "
                        f"missing or understated)."
                    )
                buffer.extend(chunk)
                # One crypto chunk = one S3 part. Coalesce Drive's arbitrary
                # read sizes into full ``chunk_size`` plaintext blocks so the
                # ciphertext layout matches what the browser produces (and
                # every part but the last clears S3's 5 MiB minimum).
                while len(buffer) >= chunk_size:
                    _encrypt_and_upload(bytes(buffer[:chunk_size]))
                    del buffer[:chunk_size]

            # Flush the tail (the shorter last chunk). For an exact
            # non-zero multiple of chunk_size the buffer is already empty —
            # the last full chunk shipped inside the loop, matching the
            # browser which emits no empty trailing chunk. Zero-byte
            # plaintext is the special case: the browser still ships one
            # chunk (just IV + tag, ``CRYPTO_OVERHEAD_PER_CHUNK`` bytes)
            # so ``tf.size == 28``; ship the same here or the ciphertext
            # size check below would fail with a 0-vs-28 mismatch.
            if buffer or tf.plaintext_size == 0:
                _encrypt_and_upload(bytes(buffer))

        if total_plaintext != tf.plaintext_size:
            raise ValueError(
                f"Drive returned {total_plaintext} plaintext bytes but file "
                f"declared plaintext_size={tf.plaintext_size}."
            )
        if total_ciphertext != tf.size:
            raise ValueError(
                f"Encrypted to {total_ciphertext} bytes but file declared "
                f"size={tf.size}."
            )

        s3.complete_multipart_upload(key=key, upload_id=upload_id, parts=parts)

        tf.upload_id = ""
        tf.upload_completed_at = timezone.now()
        # Drive implies non-confidential, so we hold the key and this object
        # is scannable. The row stays PENDING (the model default) so the
        # finalize scan-submission loop picks it up on the next poll — same
        # code path as browser uploads. The scan-exempt statuses are set
        # here for the shortcuts (scan disabled instance-wide, file over
        # the scanner cap) so the finalize gate lets the transfer through.
        update_fields = ["upload_id", "upload_completed_at", "updated_at"]
        if not settings.SCAN_ENABLED:
            tf.scan_status = ScanStatus.SKIPPED
            update_fields.append("scan_status")
        elif tf.scannable_size > settings.SCAN_MAX_FILE_SIZE:
            tf.scan_status = ScanStatus.TOO_LARGE
            update_fields.append("scan_status")
        tf.save(update_fields=update_fields)
    except Exception:
        # Catch broadly: any failure between create_multipart_upload and the
        # final save (DB hiccup, S3 error, size mismatch, bad key…) needs the
        # same cleanup, otherwise the MPU and partial object leak. Report the
        # original exception to Sentry before the cleanup runs — abort /
        # delete calls can raise their own ClientError and would otherwise
        # take over the active exception context here.
        sentry_sdk.capture_exception()
        logger.exception("Drive import failed for TransferFile %s", transfer_file_id)
        if upload_id:
            try:
                s3.abort_multipart_upload(key=key, upload_id=upload_id)
            except botocore.exceptions.ClientError:
                logger.exception("Failed to abort MPU %s for key %s", upload_id, key)
        # delete_object is idempotent on missing keys (S3 returns 204).
        if tf.s3_key:
            try:
                s3.delete_object(tf.s3_key)
            except botocore.exceptions.ClientError:
                logger.exception("Failed to delete object %s", tf.s3_key)
        # Keep the row and mark it failed so the finalize poll can surface
        # the failure; the user removes the file (or re-picks to retry).
        tf.upload_id = ""
        tf.import_failed_at = timezone.now()
        tf.save(update_fields=["upload_id", "import_failed_at", "updated_at"])


class ScanNotPossible(Exception):
    """This file cannot be meaningfully scanned, so it must not be submitted."""


def _scan_encryption_params(tf):
    """What the scanner needs to decrypt ``tf``.

    Fail closed: scanning an encrypted object without these doesn't error out —
    clamd reports the opaque bytes CLEAN. Everything we store is encrypted, so
    anything we can't assemble decryption material for is a bug, not a plaintext
    file, and must not be scanned. Read the state from the row's actual parent,
    not the draft alone, so a reparented file can't pass as plaintext.
    """
    parent = tf.draft or tf.transfer
    if parent is None:
        raise ScanNotPossible("row has neither draft nor transfer")

    if parent.encryption_chunk_size is None:
        raise ScanNotPossible("no chunk size — cannot decrypt")

    if not parent.encryption_key:
        # No key yet (finalize supplies it), or confidential — never any key.
        raise ScanNotPossible("encrypted, no key available")

    return {
        "key": parent.encryption_key,
        "chunk_size": parent.encryption_chunk_size,
        # AAD prefix — must match what the browser bound each chunk to.
        "file_id": str(tf.id),
        # Total chunks. Also bound into every AAD (as the ``:parts`` suffix)
        # so the scanner detects trailing truncation: without it, dropping
        # whole end chunks lands on a chunk boundary and the surviving
        # chunks still authenticate.
        "parts": encryption.total_parts(
            tf.plaintext_size, parent.encryption_chunk_size
        ),
    }


@dramatiq.actor(max_retries=3, min_backoff=30_000, max_backoff=30_000)
def submit_scan_task(transfer_file_id):
    """Submit a completed file to the file-scanner service for a virus scan.

    Fire-and-forget from the caller's view: we hand the scanner a presigned
    GET URL for the file plus a callback URL carrying a per-file secret, and
    the result lands later on the scan-result webhook (which flips
    ``scan_status``). The file stays ``PENDING`` — and thus undownloadable —
    until then.

    No-ops cleanly when scanning is disabled, when the file row has vanished
    (uploaded then removed before the task ran), or when the upload never
    actually completed. Only the HTTP submit is retried; once the scanner has
    accepted the job, delivery of the result is the webhook's problem.
    """
    if not settings.SCAN_ENABLED:
        return
    if not settings.SCAN_SERVICE_URL or not settings.SCAN_WEBHOOK_BASE_URL:
        logger.error(
            "Scan enabled but SCAN_SERVICE_URL / SCAN_WEBHOOK_BASE_URL unset; "
            "skipping scan for %s",
            transfer_file_id,
        )
        return

    try:
        tf = TransferFile.objects.get(id=transfer_file_id)
    except TransferFile.DoesNotExist:
        # Uploaded then deleted before the scan was submitted — nothing to do.
        return

    if tf.upload_completed_at is None:
        # Upload not finished (or was rolled back) — don't scan a partial object.
        return

    if tf.scan_status != ScanStatus.PENDING:
        # Already resolved (or a retry/rescan racing a verdict that just landed)
        # — don't launch a redundant scan. Correctness is enforced by the
        # PENDING-guarded webhook; this just avoids the wasted scanner work.
        return

    # Mint the per-file callback secret on first submit; reuse it on retries so
    # the webhook URL stays stable across attempts. The conditional update only
    # matches while the secret is still empty, so concurrent submissions (e.g. a
    # reaper re-submit racing the initial one) converge on a single value instead
    # of each minting its own.
    if not tf.webhook_secret:
        TransferFile.objects.filter(id=tf.id, webhook_secret="").update(
            webhook_secret=secrets.token_urlsafe(32), updated_at=timezone.now()
        )
        tf.refresh_from_db(fields=["webhook_secret"])

    try:
        encryption_params = _scan_encryption_params(tf)
    except ScanNotPossible as exc:
        logger.info("Not scanning TransferFile %s: %s", transfer_file_id, exc)
        return

    scan_url = s3.sign_scan_url(tf.s3_key)
    webhook_url = (
        f"{settings.SCAN_WEBHOOK_BASE_URL}/api/{settings.API_VERSION}"
        f"/webhooks/scan-result/?file_id={tf.id}&secret={tf.webhook_secret}"
    )

    payload = {
        "url": scan_url,
        "filename": tf.filename,
        "webhook_url": webhook_url,
    }
    if encryption_params:
        payload["encryption"] = encryption_params
    scanners = [s.strip() for s in settings.SCAN_SCANNERS.split(",") if s.strip()]
    if scanners:
        payload["scanners"] = scanners

    # Serialise once: the JWT ``bh`` claim binds the SHA-256 of the exact
    # bytes we POST, so `requests` must ship the same bytes (``data=``, not
    # ``json=``, so it doesn't re-serialise and drift the hash).
    body = json.dumps(payload, separators=(",", ":")).encode()
    scan_path = f"/api/{settings.SCAN_API_VERSION}/scan-async"
    token = mint_request_token("POST", scan_path, body)
    try:
        response = requests.post(
            f"{settings.SCAN_SERVICE_URL}{scan_path}",
            data=body,
            headers={
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json",
            },
            timeout=10,
            allow_redirects=False,
        )
        response.raise_for_status()
    except requests.RequestException as exc:
        logger.warning(
            "Scan submission failed for TransferFile %s: %s", transfer_file_id, exc
        )
        raise

    job_id = ""
    try:
        job_id = response.json().get("job_id", "")
    except ValueError:
        logger.warning("Scanner returned a non-JSON body for %s", transfer_file_id)

    # Targeted update: the row may have been concurrently mutated and we only
    # own the scan_job_id column here.
    TransferFile.objects.filter(id=tf.id).update(scan_job_id=job_id)
    logger.info("Submitted scan for TransferFile %s (job %s)", transfer_file_id, job_id)


@cron("2-59/5 * * * *")  # every 5 minutes, at :02, :07…
@dramatiq.actor
def reap_stale_pending_scans_task():
    """Re-submit scans that never came back (lost webhook, dead worker),
    otherwise the file stays PENDING — and undownloadable — forever.

    Clocked on ``scan_submitted_at``, not the upload: a scan only starts at
    finalize, which can be long after the bytes landed.
    """
    if not settings.SCAN_ENABLED:
        return

    now = timezone.now()
    cutoff = now - timedelta(minutes=settings.SCAN_PENDING_REAP_MINUTES)
    candidates = TransferFile.objects.filter(
        scan_status=ScanStatus.PENDING,
        scan_submitted_at__isnull=False,
        scan_submitted_at__lte=cutoff,
    ).values_list("id", "size", "scan_submitted_at")
    # The reap window is a floor; a big file's scan legitimately runs longer
    # (download + decrypt + clamd stream all scale with size), so it only
    # counts as lost past its size-based budget.
    stale = [
        (file_id, submitted_at)
        for file_id, size, submitted_at in candidates
        if (now - submitted_at).total_seconds() >= scan_wait_seconds(size)
    ]

    count = 0
    for file_id, submitted_at in stale:
        # Claim before enqueueing, with a conditional UPDATE on the marker
        # we read: /rescan/ may re-arm the same file concurrently and only
        # one of the two must enqueue. The new stamp also keeps the row out
        # of the next ticks while the re-submitted scan runs.
        claimed = TransferFile.objects.filter(
            id=file_id,
            scan_status=ScanStatus.PENDING,
            scan_submitted_at=submitted_at,
        ).update(scan_submitted_at=now, updated_at=now)
        if not claimed:
            continue
        try:
            submit_scan_task.send(str(file_id))
        except Exception:
            # Broker rejected us: give the stamp back so the next tick sees
            # the row again instead of waiting a full budget.
            TransferFile.objects.filter(id=file_id, scan_submitted_at=now).update(
                scan_submitted_at=submitted_at
            )
            raise
        count += 1

    if count:
        logger.info("Re-submitted %d stale pending scan(s).", count)


@cron("15 * * * *")  # every hour, at :15
@dramatiq.actor
def delete_pending_transfer_files_task():
    """Wipe S3 objects for transfers whose grace period has elapsed.

    Single feed: every row flagged ``PENDING_FILE_DELETION`` with a past
    ``pending_deletion_at`` — regardless of *why* it got deactivated
    (manual, expiry, first-download; carried by ``deactivation_reason``).
    The grace window between "link closed" and "bytes gone" lets
    recipients' in-flight downloads finish before the bytes disappear.
    After the wipe the row transitions ``PENDING_FILE_DELETION →
    DEACTIVATED`` and ``pending_deletion_at`` is null-ified so the sweep
    is idempotent.
    """
    now = timezone.now()
    to_purge = Transfer.objects.filter(
        status=TransferStatus.PENDING_FILE_DELETION,
        pending_deletion_at__lte=now,
    ).prefetch_related("files")

    count = 0
    for transfer in to_purge:
        # Isolate each transfer: a DB failure on save / bulk_create must not
        # abort the whole batch. The row stays PENDING_FILE_DELETION and is
        # retried on the next run (delete_s3_objects is idempotent). count is
        # only bumped once the status flip + events commit successfully.
        try:
            deleted_files = list(transfer.files.all())

            if not transfer.delete_s3_objects():
                # At least one object failed to delete. Flipping to
                # DEACTIVATED here would strand those bytes forever: the
                # orphan sweep can't reclaim them while the TransferFile
                # rows still list the keys as known. Leave the row
                # PENDING_FILE_DELETION so the next run retries the wipe.
                logger.warning(
                    "Transfer %s: some S3 objects failed to delete; "
                    "leaving it PENDING_FILE_DELETION for the next run",
                    transfer.id,
                )
                continue

            with transaction.atomic():
                transfer.status = TransferStatus.DEACTIVATED
                transfer.deactivated_at = now
                transfer.pending_deletion_at = None
                transfer.save(
                    update_fields=[
                        "status",
                        "deactivated_at",
                        "pending_deletion_at",
                        "updated_at",
                    ]
                )

                TransferEvent.objects.bulk_create(
                    TransferEvent(
                        transfer_id=transfer.id,
                        event_type=TransferEventType.FILE_DELETED,
                        actor_type=ActorType.AGENT,
                        payload={"file_id": str(f.id), "filename": f.filename},
                    )
                    for f in deleted_files
                )
            count += 1
        except Exception:
            logger.exception(
                "Failed to purge transfer %s; leaving it for the next run",
                transfer.id,
            )
            continue

    if count:
        logger.info("Deleted files of %d transfer(s).", count)


@dramatiq.actor
def send_recipient_invitations_task(transfer_id):
    """Send invitation emails to every recipient of ``transfer_id`` that
    doesn't have an ``email_sent_at`` yet.

    The email carries only the download link, never the decryption key.
    A non-confidential transfer's key is served by the backend at
    download time; a confidential transfer's key never reaches us (the
    sender delivers it out of band). Either way no decryption material
    reaches this task or the outbound email body.
    """
    try:
        transfer = Transfer.objects.select_related("owner").get(id=transfer_id)
    except Transfer.DoesNotExist:
        return

    # An expired transfer's link is already dead, so an invitation for it
    # would promise a download that cannot happen. The window is real: the
    # expiry sweep is periodic, so a transfer sits expired-but-ACTIVE until
    # it fires, and ``/resend/`` only gates on the status. ``is_expired``
    # is the timing-only check the model documents for exactly this.
    #
    # The completion stamp is repeated rather than skipped: the sender's
    # screen polls on it to leave its "sending…" state, and would wait
    # forever otherwise.
    if transfer.is_expired:
        logger.info("Skipped invitations for expired transfer %s", transfer_id)
        transfer.notifications_completed_at = timezone.now()
        transfer.save(update_fields=["notifications_completed_at", "updated_at"])
        return

    # One SMTP session for the whole batch. ``EmailMessage.send()`` with no
    # connection opens a fresh one per message — TCP + TLS + AUTH against
    # the relay, several hundred ms each — which is what made a transfer
    # with many recipients feel slow: the sender's screen waits on this
    # task's completion stamp. Opening up front is best-effort: if the
    # relay is down we still walk every recipient so each failure is
    # logged and left retryable (``email_sent_at`` stays NULL), and the
    # completion stamp below still lands so the frontend stops polling.
    connection = get_connection()
    try:
        connection.open()
    except Exception:
        logger.exception(
            "Could not open the mail connection for transfer %s; "
            "sending will be retried per recipient",
            transfer_id,
        )
    try:
        # Ordered: TransferRecipient has no Meta.ordering, so the database
        # is free to return rows however it likes. Invitations then go out
        # in an order that changes between runs — harmless in production,
        # but it makes any test that pins which recipient failed flaky, and
        # it denies the sender the order they typed.
        for recipient in transfer.recipients.filter(
            email_sent_at__isnull=True
        ).order_by("created_at"):
            # Rechecked per recipient: a long batch can cross the deadline
            # mid-loop, and the mail floors its countdown at "1 jour" — so a
            # late send would promise a day the link no longer has.
            if transfer.is_expired:
                logger.info(
                    "Transfer %s expired mid-batch; stopped before recipient %s",
                    transfer_id,
                    recipient.id,
                )
                break
            try:
                send_recipient_invitation(transfer, recipient, connection=connection)
                recipient.email_sent_at = timezone.now()
                recipient.save(update_fields=["email_sent_at", "updated_at"])
                TransferEvent.objects.create(
                    transfer_id=transfer.id,
                    recipient_id=recipient.id,
                    event_type=TransferEventType.EMAIL_SENT,
                    actor_type=ActorType.AGENT,
                    actor_id=transfer.owner_id,
                    payload={"email": recipient.email},
                )
            except Exception:
                logger.exception(
                    "Failed to send invitation to recipient %s for transfer %s",
                    recipient.id,
                    transfer_id,
                )
                # A relay that dropped mid-batch leaves the session in an
                # unusable state; close it so the next recipient's send
                # reopens instead of failing on a dead socket.
                connection.close()
    finally:
        connection.close()

    # Stamp completion regardless of per-recipient outcome — the frontend
    # uses this to leave its "sending…" polling state, and a partial failure
    # is signalled by recipients with email_sent_at IS NULL after the stamp.
    transfer.notifications_completed_at = timezone.now()
    transfer.save(update_fields=["notifications_completed_at", "updated_at"])


# Backoff doubles from about a minute: roughly 1, 2 then 4 min.
@dramatiq.actor(max_retries=3, min_backoff=30_000, max_backoff=480_000)
def send_download_receipt_task(transfer_id, recipient_id):
    """Email the sender about ``recipient_id``'s downloads.

    Enqueued by the download view in two situations (see
    ``_maybe_send_download_receipt``): right away when the recipient has
    fetched every file, and with a one-hour countdown after their first
    download. The email describes the state at send time — "every file"
    or "n of N".

    One email per recipient: the same recipient can be enqueued several
    times (countdown task plus immediate one, parallel last-file
    downloads), so the task first claims ``download_notified_at`` with a
    conditional UPDATE; only the run that gets the row sends, the others
    stop.

    On a send failure both stamps (this one and ``delayed_receipt_armed_at``)
    are released and the task retries with a bounded backoff (1, 2, 4 min).
    A later download by this recipient can also re-queue it.
    """
    claimed = TransferRecipient.objects.filter(
        id=recipient_id,
        transfer_id=transfer_id,
        download_notified_at__isnull=True,
    ).update(download_notified_at=timezone.now())
    if not claimed:
        return
    recipient = TransferRecipient.objects.select_related("transfer__owner").get(
        id=recipient_id
    )
    try:
        send_download_receipt(recipient.transfer, recipient)
    except Exception:
        logger.exception(
            "Failed to send download receipt for transfer %s (recipient %s)",
            transfer_id,
            recipient_id,
        )
        TransferRecipient.objects.filter(id=recipient_id).update(
            download_notified_at=None, delayed_receipt_armed_at=None
        )
        raise


@dramatiq.actor(max_retries=3, min_backoff=30_000, max_backoff=480_000)
def send_deposit_notification_task(transfer_id):
    """Email the agent about a new deposit, once.

    ``notifications_completed_at`` is the claim: only the run that stamps it
    sends, and a failed send clears it again before retrying. An anonymous
    send nobody has claimed carries the claim link.
    """
    claimed = Transfer.objects.filter(
        id=transfer_id, notifications_completed_at__isnull=True
    ).update(notifications_completed_at=timezone.now())
    if not claimed:
        return
    try:
        transfer = (
            Transfer.objects.select_related("owner", "deposit_space")
            .prefetch_related("deposit_space__members")
            .filter(id=transfer_id)
            .first()
        )
        if transfer is None:
            return
        claim_token = deposits.sign_claim(transfer) if transfer.owner_id is None else ""
        send_deposit_notification(transfer, claim_token=claim_token)
    except Exception:
        logger.exception("Failed to send deposit notification for %s", transfer_id)
        Transfer.objects.filter(id=transfer_id).update(notifications_completed_at=None)
        raise


@dramatiq.actor(max_retries=3, min_backoff=30_000, max_backoff=480_000)
def send_deposit_receipt_task(transfer_id):
    """Confirm the deposit to the depositor. Best effort: a retry after a
    partial failure may send it twice, which is harmless."""
    transfer = (
        Transfer.objects.select_related("deposit_space__owner")
        .filter(id=transfer_id)
        .first()
    )
    if transfer is None:
        return
    send_deposit_receipt(transfer)


@dramatiq.actor(max_retries=3, min_backoff=30_000, max_backoff=480_000)
def send_deposit_space_shared_task(space_id, email):
    """Tell a new member of a space about it, if they are still one."""
    space = DepositSpace.objects.select_related("owner").filter(id=space_id).first()
    if space is None or not space.members.filter(email=email).exists():
        return
    send_deposit_space_shared(space, email)


@cron("50 0 * * *")  # every day at 00:50
@dramatiq.actor
def purge_deposit_challenges_task():
    """Delete depositor challenges past ``deposits.challenge_retention()``.
    One still holding a draft is skipped: deleting it would cascade to the
    draft, whose S3 objects only the abandoned-draft sweep removes."""
    cutoff = timezone.now() - deposits.challenge_retention()
    deleted, _ = DepositChallenge.objects.filter(
        created_at__lte=cutoff, drafts__isnull=True
    ).delete()
    if deleted:
        logger.info("Purged %d deposit challenge(s).", deleted)


class DriveUploadError(Exception):
    """A failed PUT to Drive, with the presigned query strings removed."""


_URL_QUERY = re.compile(r"(https?://[^\s?'\"]+)\?[^\s'\"]*")


def _drive_upload_error(exc: Exception, upload_url: str) -> DriveUploadError:
    message = f"{type(exc).__name__}: {exc}"
    # A connection error quotes the URL without its scheme and host.
    query = urlsplit(upload_url).query
    if query:
        message = message.replace(query, "<redacted>")
    return DriveUploadError(_URL_QUERY.sub(r"\1?<redacted>", message))


def _drive_upload_headers(upload_url: str, mime_type: str) -> dict:
    headers = {"Content-Type": mime_type or "application/octet-stream"}
    signed = parse_qs(urlsplit(upload_url).query).get("X-Amz-SignedHeaders", [""])[0]
    if "x-amz-acl" in signed.split(";"):
        headers["x-amz-acl"] = settings.DRIVE_UPLOAD_ACL
    return headers


# Same budget as a Drive import: a 20 GB file can take over an hour. No
# retry: the presigned URL expires about a minute after its creation.
@dramatiq.actor(time_limit=2 * 60 * 60 * 1000, max_retries=0)
def save_file_to_drive_task(export_id):
    """Decrypt a transfer file and PUT it on the presigned URL Drive gave.

    Leaves the export UPLOADED: the user's next request closes the upload
    on Drive, because only a request carries their OIDC access token.
    """
    claimed = DriveExport.objects.filter(
        id=export_id, status=DriveExportStatus.PENDING
    ).update(status=DriveExportStatus.UPLOADING, updated_at=timezone.now())
    if not claimed:
        return
    export = DriveExport.objects.select_related("transfer_file__transfer").get(
        id=export_id
    )
    upload_url = export.upload_url
    DriveExport.objects.filter(id=export_id).update(upload_url="")
    transfer_file = export.transfer_file
    transfer = transfer_file.transfer

    body = None
    try:
        body = s3.open_object(transfer_file.s3_key)
        reader = encryption.DecryptingReader(
            body,
            encryption.decode_key(transfer.encryption_key),
            transfer_file.id,
            transfer.encryption_chunk_size,
            transfer_file.plaintext_size,
        )
        response = requests.put(
            upload_url,
            data=reader,
            headers=_drive_upload_headers(upload_url, transfer_file.mime_type),
            timeout=(10, 300),
        )
        response.raise_for_status()
    except Exception as exc:
        # A new exception without a traceback: the original one and its
        # frame locals hold the presigned URL, a short-lived credential.
        error = _drive_upload_error(exc, upload_url)
        sentry_sdk.capture_exception(error)
        logger.error("Drive export %s failed: %s", export_id, error)
        DriveExport.objects.filter(id=export_id).update(
            status=DriveExportStatus.FAILED,
            error="upload_failed",
            updated_at=timezone.now(),
        )
        return
    finally:
        if body is not None:
            body.close()

    DriveExport.objects.filter(id=export_id).update(
        status=DriveExportStatus.UPLOADED, updated_at=timezone.now()
    )
