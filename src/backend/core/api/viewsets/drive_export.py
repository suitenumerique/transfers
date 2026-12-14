"""API views to save transfer files to the Drive workspace of a signed-in user.

The backend decrypts the file, so only non-confidential transfers qualify.
A save runs in three steps: this API creates the Drive item, a worker
uploads the bytes, then the next ``complete`` call closes the upload on
Drive with the user's OIDC access token.
"""

import logging
from datetime import timedelta

from django.conf import settings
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
    can_retry_drive_save,
    denied_access_response,
    fetch_transfer_by_token,
    get_downloadable_file,
    record_file_download,
)
from core.enums import DriveExportStatus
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
DRIVE_REJECTED_RESPONSE = {
    "detail": "Drive refused this file.",
    "reason": "drive_rejected",
}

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


def _drive_error_response(exc: drive.DriveError, action: str) -> Response:
    if isinstance(exc, drive.DriveAccountRefused):
        logger.warning("%s", exc)
        return Response(DRIVE_ACCOUNT_REFUSED_RESPONSE, status=409)
    if isinstance(exc, drive.DriveAuthError):
        return Response(DRIVE_REAUTH_RESPONSE, status=403)
    logger.exception("Drive refused to %s", action)
    return Response(DRIVE_ERROR_RESPONSE, status=502)


def _save_access(transfer, user, file_id):
    """Return whether the one-shot retry grace applies, and the refusal if any."""
    # A first save can close a one-shot link: its user may try again.
    if can_retry_drive_save(transfer, user, file_id):
        return True, None
    return False, denied_access_response(transfer)


class SaveToDriveView(APIView):
    """Start a copy of one transfer file into the user's Drive."""

    permission_classes = [IsAuthenticated]
    throttle_classes = [DriveSaveThrottle]

    @extend_schema(
        tags=["drive"],
        request=None,
        responses={200: DriveExportSerializer, 202: DriveExportSerializer},
    )
    def post(self, request, public_token, file_id):
        """POST /downloads/{public_token}/files/{file_id}/save-to-drive/"""
        _drive_save_enabled_or_404()
        transfer = fetch_transfer_by_token(public_token, request)
        if transfer is None:
            return Response(TRANSFER_NOT_FOUND_BODY, status=404)
        checked = self._savable_file(request, transfer, file_id)
        if isinstance(checked, Response):
            return checked
        return self._start_export(request, transfer, transfer_file=checked)

    @staticmethod
    def _savable_file(request, transfer, file_id):
        """Return the file to save, or a refusal."""
        _retry_grace, denied = _save_access(transfer, request.user, file_id)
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
        if transfer_file.plaintext_size > settings.DRIVE_SAVE_MAX_FILE_SIZE:
            return Response(
                {
                    "detail": "This file is too large to be saved to Drive.",
                    "reason": "too_large",
                },
                status=409,
            )
        return transfer_file

    @staticmethod
    def _start_export(request, transfer, transfer_file):
        previous = models.DriveExport.objects.filter(
            transfer_file=transfer_file, user=request.user
        ).order_by("-created_at")
        # The file row lock serialises two tabs: the second one waits, then
        # resumes the export of the first instead of a second Drive item.
        with transaction.atomic():
            models.TransferFile.objects.select_for_update().filter(
                pk=transfer_file.pk
            ).first()
            # Checked again: the request that held the lock may have closed
            # a one-shot link, or saved the file.
            transfer.refresh_from_db()
            retry_grace, denied = _save_access(transfer, request.user, transfer_file.id)
            if denied is not None:
                return denied
            ongoing = previous.filter(status__in=IN_PROGRESS).first()
            if ongoing is not None and not _expire_if_stale(ongoing):
                return Response(DriveExportSerializer(ongoing).data, status=202)

            # A file already in the user's Drive is not copied again.
            saved = previous.filter(status=DriveExportStatus.DONE).first()
            try:
                token = drive.get_access_token(request)
                if saved is not None and drive.item_exists(token, saved.drive_item_id):
                    return Response(DriveExportSerializer(saved).data, status=200)
                item = drive.create_file(
                    token, transfer_file.filename, transfer_file.plaintext_size
                )
            except drive.DriveError as exc:
                # Drive answers 400 to a file name or type that it refuses.
                if type(exc) is drive.DriveError and exc.status_code == 400:
                    logger.warning(
                        "Drive refused to create %s: %s", transfer_file.id, exc
                    )
                    return Response(DRIVE_REJECTED_RESPONSE, status=409)
                return _drive_error_response(exc, f"save {transfer_file.id}")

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
        # Holding the row lock during the Drive call serialises two tabs: the
        # second one waits, then reads the outcome of the first.
        with transaction.atomic():
            export = models.DriveExport.objects.select_for_update().get(pk=export.pk)
            if export.status != DriveExportStatus.UPLOADED:
                _expire_if_stale(export)
                return Response(DriveExportSerializer(export).data)
            try:
                token = drive.get_access_token(request)
                drive.upload_ended(token, export.drive_item_id)
            except drive.DriveError as exc:
                # Only a 4xx about the file itself means that Drive refuses it.
                refused = (
                    type(exc) is drive.DriveError
                    and exc.status_code is not None
                    and exc.status_code < 500
                )
                if not refused:
                    return _drive_error_response(exc, f"close export {export.id}")
                # Drive refuses a second call: the answer to an accepted first
                # call can be lost.
                try:
                    accepted = drive.upload_was_ended(token, export.drive_item_id)
                except drive.DriveError as check_exc:
                    return _drive_error_response(check_exc, f"check export {export.id}")
                if accepted:
                    export.status = DriveExportStatus.DONE
                else:
                    logger.exception("Drive refused to close export %s", export.id)
                    export.status = DriveExportStatus.FAILED
                    export.error = "rejected"
            else:
                export.status = DriveExportStatus.DONE
            export.save(update_fields=["status", "error", "updated_at"])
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
