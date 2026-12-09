"""API views to save transfer files to the Drive workspace of a signed-in user.

The backend decrypts the file, so only non-confidential transfers qualify.
A save runs in three steps: this API creates the Drive item, a worker
uploads the bytes, then the next ``complete`` call closes the upload on
Drive with the user's OIDC access token.
"""

import logging
from datetime import timedelta

from django.db import transaction
from django.http import Http404
from django.utils import timezone

from drf_spectacular.utils import extend_schema
from rest_framework import mixins, viewsets
from rest_framework.decorators import action
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from core import models
from core.api.serializers import DriveExportSerializer
from core.api.throttling import DriveSaveThrottle
from core.api.viewsets.download import (
    TRANSFER_NOT_FOUND_BODY,
    denied_access_response,
    fetch_transfer_by_token,
    get_downloadable_file,
    record_file_download,
)
from core.enums import DeactivationReason, DriveExportStatus, TransferStatus
from core.services import drive

logger = logging.getLogger(__name__)

DRIVE_REAUTH_RESPONSE = {
    "detail": "Sign in again to save files to Drive.",
    "reason": "drive_reauth",
}
DRIVE_ACCOUNT_REFUSED_RESPONSE = {
    "detail": "Drive did not accept your account. Open Drive once, then try again.",
    "reason": "drive_account_refused",
}
DRIVE_ERROR_RESPONSE = {"detail": "Drive did not answer.", "reason": "drive_error"}

IN_PROGRESS = (
    DriveExportStatus.PENDING,
    DriveExportStatus.UPLOADING,
    DriveExportStatus.UPLOADED,
)
# Past these, the worker is gone: the upload URL of Drive expires after about
# a minute, and the worker task stops after two hours.
STALE_AFTER = {
    DriveExportStatus.PENDING: timedelta(minutes=5),
    DriveExportStatus.UPLOADING: timedelta(hours=2, minutes=5),
}


def _drive_save_enabled_or_404():
    if not drive.save_enabled():
        raise Http404


class SaveToDriveView(APIView):
    """Start a copy of one transfer file into the user's Drive."""

    permission_classes = [IsAuthenticated]
    throttle_classes = [DriveSaveThrottle]

    @extend_schema(tags=["drive"], request=None, responses={202: DriveExportSerializer})
    def post(self, request, public_token, file_id):
        """POST /downloads/{public_token}/files/{file_id}/save-to-drive/"""
        _drive_save_enabled_or_404()
        transfer = fetch_transfer_by_token(public_token, request)
        if transfer is None:
            return Response(TRANSFER_NOT_FOUND_BODY, status=404)
        previous = models.DriveExport.objects.filter(
            transfer_file__transfer=transfer,
            transfer_file_id=file_id,
            user=request.user,
        ).order_by("-created_at")
        # A first save can close a one-shot link. Its bytes stay on S3 until
        # ``pending_deletion_at``, so the user who started it may try again.
        retry_grace = (
            transfer.status == TransferStatus.PENDING_FILE_DELETION
            and transfer.deactivation_reason == DeactivationReason.FIRST_DOWNLOAD
            and transfer.pending_deletion_at is not None
            and transfer.pending_deletion_at > timezone.now()
            and previous.exists()
        )
        if not retry_grace:
            denied = denied_access_response(transfer)
            if denied is not None:
                return denied
        if transfer.confidential or not transfer.encryption_key:
            return Response(
                {
                    "detail": "Confidential transfers cannot be saved to Drive.",
                    "reason": "not_supported",
                },
                status=409,
            )
        transfer_file, refused = get_downloadable_file(transfer, file_id)
        if refused is not None:
            return refused

        # After a new sign-in, the page asks again: resume the open export
        # instead of a second Drive item.
        ongoing = previous.filter(status__in=IN_PROGRESS).first()
        if ongoing is not None and not _expire_if_stale(ongoing):
            return Response(DriveExportSerializer(ongoing).data, status=202)

        try:
            token = drive.get_access_token(request)
            item = drive.create_file(
                token, transfer_file.filename, transfer_file.plaintext_size
            )
        except drive.DriveAccountRefused as exc:
            logger.warning("%s", exc)
            return Response(DRIVE_ACCOUNT_REFUSED_RESPONSE, status=409)
        except drive.DriveAuthError:
            return Response(DRIVE_REAUTH_RESPONSE, status=403)
        except drive.DriveError:
            logger.exception("Drive refused to create %s", transfer_file.id)
            return Response(DRIVE_ERROR_RESPONSE, status=502)

        with transaction.atomic():
            export = models.DriveExport.objects.create(
                transfer_file=transfer_file,
                user=request.user,
                drive_item_id=item["id"],
                upload_url=item["policy"],
            )
            if not retry_grace:
                record_file_download(
                    transfer,
                    transfer_file,
                    request,
                    extra_payload={"destination": "drive"},
                )
            from core.tasks import save_file_to_drive_task

            transaction.on_commit(lambda: save_file_to_drive_task.send(str(export.id)))
        return Response(DriveExportSerializer(export).data, status=202)


class DriveExportViewSet(mixins.RetrieveModelMixin, viewsets.GenericViewSet):
    """The user's own Drive copies: progress, and the closing step."""

    permission_classes = [IsAuthenticated]
    serializer_class = DriveExportSerializer

    def get_queryset(self):
        _drive_save_enabled_or_404()
        return models.DriveExport.objects.filter(user=self.request.user)

    @extend_schema(tags=["drive"], request=None, responses={200: DriveExportSerializer})
    @action(detail=True, methods=["post"])
    def complete(self, request, pk=None):
        """Close the upload on Drive once the worker has uploaded the bytes."""
        export = self.get_object()
        if export.status != DriveExportStatus.UPLOADED:
            _expire_if_stale(export)
            return Response(DriveExportSerializer(export).data)
        try:
            drive.upload_ended(drive.get_access_token(request), export.drive_item_id)
        except drive.DriveAccountRefused as exc:
            logger.warning("%s", exc)
            return Response(DRIVE_ACCOUNT_REFUSED_RESPONSE, status=409)
        except drive.DriveAuthError:
            return Response(DRIVE_REAUTH_RESPONSE, status=403)
        except drive.DriveError as exc:
            logger.exception("Drive refused to close export %s", export.id)
            if exc.status_code is None or exc.status_code >= 500:
                return Response(DRIVE_ERROR_RESPONSE, status=502)
            changes = {"status": DriveExportStatus.FAILED, "error": "rejected"}
        else:
            changes = {"status": DriveExportStatus.DONE}
        # Another tab may have closed this export meanwhile: keep its outcome.
        models.DriveExport.objects.filter(
            id=export.id, status=DriveExportStatus.UPLOADED
        ).update(**changes, updated_at=timezone.now())
        export.refresh_from_db()
        return Response(DriveExportSerializer(export).data)


def _expire_if_stale(export) -> bool:
    """Fail an export whose worker is gone, so the user can try again."""
    stale_after = STALE_AFTER.get(export.status)
    if stale_after is None or export.updated_at > timezone.now() - stale_after:
        return False
    models.DriveExport.objects.filter(id=export.id, status=export.status).update(
        status=DriveExportStatus.FAILED,
        error="upload_failed",
        updated_at=timezone.now(),
    )
    export.refresh_from_db()
    return export.status == DriveExportStatus.FAILED
