"""API views to save transfer files to the Drive workspace of a signed-in user.

The backend decrypts the file, so only non-confidential transfers qualify.
A save runs in three steps: this API creates the Drive item, a worker
uploads the bytes, then the next ``complete`` call closes the upload on
Drive with the user's OIDC access token.
"""

import logging

from django.db import transaction
from django.http import Http404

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
from core.enums import DriveExportStatus
from core.services import drive

logger = logging.getLogger(__name__)

DRIVE_REAUTH_RESPONSE = {
    "detail": "Sign in again to save files to Drive.",
    "reason": "drive_reauth",
}
DRIVE_ERROR_RESPONSE = {"detail": "Drive did not answer.", "reason": "drive_error"}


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

        try:
            token = drive.get_access_token(request)
            item = drive.create_file(
                token, transfer_file.filename, transfer_file.plaintext_size
            )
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
            record_file_download(
                transfer, transfer_file, request, extra_payload={"destination": "drive"}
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
            return Response(DriveExportSerializer(export).data)
        try:
            drive.upload_ended(drive.get_access_token(request), export.drive_item_id)
        except drive.DriveAuthError:
            return Response(DRIVE_REAUTH_RESPONSE, status=403)
        except drive.DriveError as exc:
            logger.exception("Drive refused to close export %s", export.id)
            if exc.status_code is None or exc.status_code >= 500:
                return Response(DRIVE_ERROR_RESPONSE, status=502)
            export.status = DriveExportStatus.FAILED
            export.error = "rejected"
        else:
            export.status = DriveExportStatus.DONE
        export.save(update_fields=["status", "error", "updated_at"])
        return Response(DriveExportSerializer(export).data)
