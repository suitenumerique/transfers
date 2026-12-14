"""Tests for saving transfer files to the user's Drive."""

import base64
import json
import threading
import time
from datetime import timedelta
from unittest.mock import patch

from django.conf import settings
from django.db import connection
from django.utils import timezone

import pytest
import requests
import responses
from rest_framework.test import APIClient

from core.enums import (
    ActorType,
    DeactivationReason,
    DriveExportStatus,
    ScanStatus,
    TransferEventType,
    TransferStatus,
)
from core.factories import (
    InboundTransferFactory,
    TransferFactory,
    TransferFileFactory,
    UserFactory,
)
from core.models import DriveExport, TransferEvent
from core.services import drive, encryption
from core.tasks import save_file_to_drive_task
from core.tests.conftest import TEST_DRIVE_BASE_URL

DRIVE_API = f"{TEST_DRIVE_BASE_URL}/external_api/v1.0"
UPLOAD_URL = "https://drive-storage.example.com/item/file.pdf?X-Amz-SignedHeaders=host%3Bx-amz-acl"
KEY = bytes(range(32))
KEY_FRAGMENT = base64.urlsafe_b64encode(KEY).decode().rstrip("=")
CHUNK_SIZE = 16
PLAINTEXT = b"The quick brown fox jumps over the lazy dog."


def _waits_for_a_row_lock(timeout=5):
    """Whether a request of another thread waits for a row lock in this database."""
    deadline = time.monotonic() + timeout
    with connection.cursor() as cursor:
        while time.monotonic() < deadline:
            cursor.execute(
                "SELECT count(*) FROM pg_stat_activity"
                " WHERE datname = current_database() AND wait_event_type = 'Lock'"
            )
            if cursor.fetchone()[0]:
                return True
            time.sleep(0.01)
    return False


def _save_url(transfer, transfer_file):
    return (
        f"/api/v1.0/downloads/{transfer.public_token}/files/"
        f"{transfer_file.id}/save-to-drive/"
    )


def _complete_url(export):
    return f"/api/v1.0/drive-exports/{export.id}/complete/"


@pytest.fixture(autouse=True)
def _save_enabled(settings):
    settings.DRIVE_SAVE_ENABLED = True


@pytest.fixture
def access_token():
    with patch(
        "core.services.drive.get_access_token", return_value="user-token"
    ) as mock:
        yield mock


@pytest.fixture
def recipient():
    return UserFactory()


@pytest.fixture
def recipient_client(api_client, recipient):
    api_client.force_authenticate(user=recipient)
    return api_client


def _encrypted_transfer(**kwargs):
    return TransferFactory(
        encryption_chunk_size=CHUNK_SIZE, encryption_key=KEY_FRAGMENT, **kwargs
    )


def _file(transfer, **kwargs):
    defaults = {
        "filename": "file.pdf",
        "size": len(PLAINTEXT) + 3 * encryption.OVERHEAD_PER_CHUNK,
        "plaintext_size": len(PLAINTEXT),
        "mime_type": "application/pdf",
        "upload_completed_at": timezone.now(),
        "scan_status": ScanStatus.CLEAN,
    }
    return TransferFileFactory(transfer=transfer, **{**defaults, **kwargs})


def _drive_creates_item():
    responses.add(
        responses.POST,
        f"{DRIVE_API}/items/",
        json={"id": "drive-item-1", "policy": UPLOAD_URL},
        status=201,
    )


@pytest.mark.django_db
class TestSaveToDrive:
    @responses.activate
    def test_creates_the_drive_item_and_starts_the_upload(
        self,
        recipient_client,
        recipient,
        access_token,
        django_capture_on_commit_callbacks,
    ):
        transfer = _encrypted_transfer()
        transfer_file = _file(transfer)
        _drive_creates_item()

        with (
            patch("core.tasks.save_file_to_drive_task.send") as send,
            django_capture_on_commit_callbacks(execute=True),
        ):
            response = recipient_client.post(_save_url(transfer, transfer_file))

        assert response.status_code == 202
        export = DriveExport.objects.get()
        assert response.data["id"] == str(export.id)
        assert response.data["status"] == DriveExportStatus.PENDING
        assert export.user == recipient
        assert export.drive_item_id == "drive-item-1"
        assert export.upload_url == UPLOAD_URL
        send.assert_called_once_with(str(export.id))

        request = responses.calls[0].request
        assert request.headers["Authorization"] == "Bearer user-token"
        assert request.body == (b'{"type": "file", "filename": "file.pdf", "size": 44}')
        event = TransferEvent.objects.get(transfer_id=transfer.id)
        assert event.event_type == TransferEventType.FILE_DOWNLOADED
        assert event.payload["destination"] == "drive"

    @responses.activate
    def test_last_file_deactivates_a_one_shot_transfer(
        self, recipient_client, access_token
    ):
        transfer = _encrypted_transfer(auto_archive_on_download=True)
        transfer_file = _file(transfer)
        _drive_creates_item()

        with patch("core.tasks.save_file_to_drive_task.send"):
            response = recipient_client.post(_save_url(transfer, transfer_file))

        assert response.status_code == 202
        transfer.refresh_from_db()
        assert transfer.status == TransferStatus.PENDING_FILE_DELETION

    @responses.activate
    def test_deposit_save_is_journaled_under_the_agent(self, api_client, access_token):
        deposit = InboundTransferFactory(
            encryption_chunk_size=CHUNK_SIZE, encryption_key=KEY_FRAGMENT
        )
        transfer_file = _file(deposit)
        api_client.force_authenticate(user=deposit.owner)
        _drive_creates_item()

        with patch("core.tasks.save_file_to_drive_task.send"):
            response = api_client.post(_save_url(deposit, transfer_file))

        assert response.status_code == 202
        event = TransferEvent.objects.get(
            transfer_id=deposit.id, event_type=TransferEventType.FILE_DOWNLOADED
        )
        assert event.actor_type == ActorType.AGENT
        assert event.actor_id == deposit.owner.id
        assert event.payload["destination"] == "drive"

    @responses.activate
    def test_resumes_the_open_export(self, recipient_client, recipient, access_token):
        transfer = _encrypted_transfer()
        transfer_file = _file(transfer)
        export = DriveExport.objects.create(
            transfer_file=transfer_file,
            user=recipient,
            drive_item_id="drive-item-1",
            status=DriveExportStatus.UPLOADED,
        )

        response = recipient_client.post(_save_url(transfer, transfer_file))

        assert response.status_code == 202
        assert response.data["id"] == str(export.id)
        assert not responses.calls
        assert DriveExport.objects.count() == 1

    @responses.activate
    def test_keeps_a_saved_file_still_in_drive(
        self, recipient_client, recipient, access_token
    ):
        transfer = _encrypted_transfer()
        transfer_file = _file(transfer)
        export = DriveExport.objects.create(
            transfer_file=transfer_file,
            user=recipient,
            drive_item_id="drive-item-1",
            status=DriveExportStatus.DONE,
        )
        responses.add(
            responses.GET,
            f"{DRIVE_API}/items/drive-item-1/",
            json={"id": "drive-item-1", "deleted_at": None},
        )

        response = recipient_client.post(_save_url(transfer, transfer_file))

        assert response.status_code == 200
        assert response.data["id"] == str(export.id)
        assert response.data["drive_url"]
        assert DriveExport.objects.count() == 1
        assert not TransferEvent.objects.exists()

    @responses.activate
    @pytest.mark.parametrize(
        "drive_answer",
        [
            {"status": 404},
            {"json": {"id": "drive-item-1", "deleted_at": "2026-12-01T00:00:00Z"}},
        ],
    )
    def test_saves_again_a_file_gone_from_drive(
        self, recipient_client, recipient, access_token, drive_answer
    ):
        transfer = _encrypted_transfer()
        transfer_file = _file(transfer)
        DriveExport.objects.create(
            transfer_file=transfer_file,
            user=recipient,
            drive_item_id="drive-item-1",
            status=DriveExportStatus.DONE,
        )
        responses.add(responses.GET, f"{DRIVE_API}/items/drive-item-1/", **drive_answer)
        _drive_creates_item()

        with patch("core.tasks.save_file_to_drive_task.send"):
            response = recipient_client.post(_save_url(transfer, transfer_file))

        assert response.status_code == 202
        assert DriveExport.objects.count() == 2

    def test_closed_one_shot_link_refuses_a_saved_file(
        self, recipient_client, recipient, access_token
    ):
        transfer = _encrypted_transfer()
        transfer_file = _file(transfer)
        DriveExport.objects.create(
            transfer_file=transfer_file,
            user=recipient,
            drive_item_id="x",
            status=DriveExportStatus.DONE,
        )
        transfer.deactivate(DeactivationReason.FIRST_DOWNLOAD)

        response = recipient_client.post(_save_url(transfer, transfer_file))
        assert response.status_code == 403
        assert response.data["reason"] == "deactivated"

        page = recipient_client.get(f"/api/v1.0/downloads/{transfer.public_token}/")
        assert page.status_code == 403

    def test_closed_one_shot_link_refuses_a_file_saved_after_a_failure(
        self, recipient_client, recipient, access_token
    ):
        transfer = _encrypted_transfer()
        transfer_file = _file(transfer)
        for status in (DriveExportStatus.FAILED, DriveExportStatus.DONE):
            DriveExport.objects.create(
                transfer_file=transfer_file,
                user=recipient,
                drive_item_id="x",
                status=status,
            )
        transfer.deactivate(DeactivationReason.FIRST_DOWNLOAD)

        response = recipient_client.post(_save_url(transfer, transfer_file))
        assert response.status_code == 403

        page = recipient_client.get(f"/api/v1.0/downloads/{transfer.public_token}/")
        assert page.status_code == 403

    @responses.activate
    def test_checks_the_retry_grace_again_under_the_lock(
        self, recipient_client, recipient, access_token
    ):
        transfer = _encrypted_transfer()
        transfer_file = _file(transfer)
        DriveExport.objects.create(
            transfer_file=transfer_file,
            user=recipient,
            drive_item_id="x",
            status=DriveExportStatus.FAILED,
        )
        transfer.deactivate(DeactivationReason.FIRST_DOWNLOAD)

        # Another tab saves the file while this request waits for the lock.
        with patch(
            "core.api.viewsets.drive_export.can_retry_drive_save",
            side_effect=[True, False],
        ):
            response = recipient_client.post(_save_url(transfer, transfer_file))

        assert response.status_code == 403
        assert response.data["reason"] == "deactivated"
        assert DriveExport.objects.count() == 1

    @responses.activate
    def test_retries_after_closing_a_one_shot_link(
        self, recipient_client, recipient, access_token
    ):
        transfer = _encrypted_transfer(auto_archive_on_download=True)
        transfer_file = _file(transfer)
        _drive_creates_item()
        with patch("core.tasks.save_file_to_drive_task.send"):
            recipient_client.post(_save_url(transfer, transfer_file))
        DriveExport.objects.update(status=DriveExportStatus.FAILED)
        transfer.refresh_from_db()
        assert transfer.status == TransferStatus.PENDING_FILE_DELETION

        _drive_creates_item()
        with patch("core.tasks.save_file_to_drive_task.send"):
            response = recipient_client.post(_save_url(transfer, transfer_file))

        assert response.status_code == 202
        assert DriveExport.objects.count() == 2
        assert (
            TransferEvent.objects.filter(
                event_type=TransferEventType.FILE_DOWNLOADED
            ).count()
            == 1
        )

    def test_closed_one_shot_link_refuses_another_user(
        self, recipient_client, recipient, access_token
    ):
        transfer = _encrypted_transfer()
        transfer_file = _file(transfer)
        DriveExport.objects.create(
            transfer_file=transfer_file, user=UserFactory(), drive_item_id="x"
        )
        transfer.deactivate(DeactivationReason.FIRST_DOWNLOAD)

        response = recipient_client.post(_save_url(transfer, transfer_file))

        assert response.status_code == 403
        assert response.data["reason"] == "deactivated"
        assert DriveExport.objects.count() == 1

    @responses.activate
    def test_bad_gateway_when_drive_answers_without_upload_url(
        self, recipient_client, access_token
    ):
        transfer = _encrypted_transfer()
        transfer_file = _file(transfer)
        responses.add(
            responses.POST, f"{DRIVE_API}/items/", json={"id": "x"}, status=201
        )

        response = recipient_client.post(_save_url(transfer, transfer_file))

        assert response.status_code == 502
        assert not DriveExport.objects.exists()

    @pytest.mark.django_db(transaction=True)
    def test_concurrent_saves_create_one_drive_item(self, recipient, access_token):
        transfer = _encrypted_transfer()
        transfer_file = _file(transfer)
        in_drive_call = threading.Event()
        release = threading.Event()
        drive_calls = []

        def create_item(_request):
            drive_calls.append(1)
            in_drive_call.set()
            release.wait(5)
            return (
                201,
                {},
                json.dumps(
                    {"id": f"drive-item-{len(drive_calls)}", "policy": UPLOAD_URL}
                ),
            )

        exports = {}

        def save(name):
            client = APIClient()
            client.force_authenticate(user=recipient)
            try:
                exports[name] = client.post(_save_url(transfer, transfer_file)).data[
                    "id"
                ]
            finally:
                connection.close()

        with (
            responses.RequestsMock() as mocked,
            patch("core.tasks.save_file_to_drive_task.send"),
        ):
            mocked.add_callback(
                responses.POST, f"{DRIVE_API}/items/", callback=create_item
            )
            first = threading.Thread(target=save, args=("first",))
            first.start()
            assert in_drive_call.wait(5)
            second = threading.Thread(target=save, args=("second",))
            second.start()
            assert _waits_for_a_row_lock()
            release.set()
            first.join(5)
            second.join(5)

        assert len(drive_calls) == 1
        assert exports["first"] == exports["second"]
        assert DriveExport.objects.count() == 1

    @pytest.mark.django_db(transaction=True)
    def test_a_waiting_save_sees_the_one_shot_link_closed(self, access_token):
        transfer = _encrypted_transfer(auto_archive_on_download=True)
        transfer_file = _file(transfer)
        in_drive_call = threading.Event()
        release = threading.Event()
        drive_calls = []

        def create_item(_request):
            drive_calls.append(1)
            in_drive_call.set()
            release.wait(5)
            return (201, {}, json.dumps({"id": "drive-item-1", "policy": UPLOAD_URL}))

        statuses = {}

        def save(name):
            client = APIClient()
            client.force_authenticate(user=UserFactory())
            try:
                response = client.post(_save_url(transfer, transfer_file))
                statuses[name] = response.status_code
            finally:
                connection.close()

        with (
            responses.RequestsMock() as mocked,
            patch("core.tasks.save_file_to_drive_task.send"),
        ):
            mocked.add_callback(
                responses.POST, f"{DRIVE_API}/items/", callback=create_item
            )
            first = threading.Thread(target=save, args=("first",))
            first.start()
            assert in_drive_call.wait(5)
            second = threading.Thread(target=save, args=("second",))
            second.start()
            assert _waits_for_a_row_lock()
            release.set()
            first.join(5)
            second.join(5)

        assert statuses == {"first": 202, "second": 403}
        assert len(drive_calls) == 1

    def test_page_loads_for_the_export_owner_after_a_one_shot_close(
        self, recipient_client, recipient, api_client
    ):
        transfer = _encrypted_transfer()
        transfer_file = _file(transfer)
        DriveExport.objects.create(
            transfer_file=transfer_file, user=recipient, drive_item_id="x"
        )
        transfer.deactivate(DeactivationReason.FIRST_DOWNLOAD)
        url = f"/api/v1.0/downloads/{transfer.public_token}/"

        assert recipient_client.get(url).status_code == 200

        api_client.force_authenticate(user=UserFactory())
        response = api_client.get(url)
        assert response.status_code == 403
        assert response.data["reason"] == "deactivated"

    def test_refuses_a_file_too_large_for_drive(
        self, recipient_client, access_token, settings
    ):
        settings.DRIVE_SAVE_MAX_FILE_SIZE = len(PLAINTEXT) - 1
        transfer = _encrypted_transfer()
        response = recipient_client.post(_save_url(transfer, _file(transfer)))
        assert response.status_code == 409
        assert response.data["reason"] == "too_large"
        assert not DriveExport.objects.exists()

    @pytest.mark.parametrize(
        "last_status,status",
        [(DriveExportStatus.FAILED, 200), (DriveExportStatus.DONE, 403)],
    )
    def test_download_after_a_failed_save_on_a_closed_one_shot_link(
        self, recipient_client, recipient, api_client, last_status, status
    ):
        transfer = _encrypted_transfer()
        transfer_file = _file(transfer)
        DriveExport.objects.create(
            transfer_file=transfer_file,
            user=recipient,
            drive_item_id="x",
            status=last_status,
        )
        transfer.deactivate(DeactivationReason.FIRST_DOWNLOAD)
        url = (
            f"/api/v1.0/downloads/{transfer.public_token}/files/"
            f"{transfer_file.id}/download/?as=json"
        )

        assert recipient_client.get(url).status_code == status

        api_client.force_authenticate(user=UserFactory())
        assert api_client.get(url).status_code == 403

    def test_not_found_when_disabled(self, recipient_client, settings):
        settings.DRIVE_SAVE_ENABLED = False
        transfer = _encrypted_transfer()
        response = recipient_client.post(_save_url(transfer, _file(transfer)))
        assert response.status_code == 404

    def test_requires_authentication(self, api_client):
        transfer = _encrypted_transfer()
        response = api_client.post(_save_url(transfer, _file(transfer)))
        assert response.status_code == 401

    def test_refuses_confidential_transfer(self, recipient_client, access_token):
        transfer = TransferFactory(encryption_chunk_size=CHUNK_SIZE, confidential=True)
        response = recipient_client.post(_save_url(transfer, _file(transfer)))
        assert response.status_code == 409
        assert response.data["reason"] == "not_supported"
        assert not DriveExport.objects.exists()

    def test_refuses_expired_transfer(self, recipient_client, access_token):
        transfer = _encrypted_transfer(expires_at=timezone.now())
        response = recipient_client.post(_save_url(transfer, _file(transfer)))
        assert response.status_code == 410

    def test_holds_back_a_file_under_scan(self, recipient_client, access_token):
        transfer = _encrypted_transfer()
        transfer_file = _file(transfer, scan_status=ScanStatus.PENDING)
        response = recipient_client.post(_save_url(transfer, transfer_file))
        assert response.status_code == 202
        assert response.data["reason"] == "scan_pending"
        assert not DriveExport.objects.exists()

    def test_asks_to_sign_in_again_without_access_token(self, recipient_client):
        transfer = _encrypted_transfer()
        response = recipient_client.post(_save_url(transfer, _file(transfer)))
        assert response.status_code == 403
        assert response.data["reason"] == "drive_reauth"

    @responses.activate
    @pytest.mark.parametrize(
        "userinfo_status,status,reason",
        [
            (200, 409, "drive_account_refused"),
            (401, 403, "drive_reauth"),
            (503, 502, "drive_error"),
        ],
    )
    def test_asks_the_identity_provider_why_drive_refused_the_token(
        self, recipient_client, access_token, settings, userinfo_status, status, reason
    ):
        settings.OIDC_OP_USER_ENDPOINT = "https://idp.test/userinfo"
        responses.add(responses.POST, f"{DRIVE_API}/items/", status=401)
        responses.add(
            responses.GET, "https://idp.test/userinfo", json={}, status=userinfo_status
        )
        transfer = _encrypted_transfer()
        response = recipient_client.post(_save_url(transfer, _file(transfer)))
        assert response.status_code == status
        assert response.data["reason"] == reason

    @responses.activate
    def test_bad_gateway_when_drive_fails(self, recipient_client, access_token):
        responses.add(responses.POST, f"{DRIVE_API}/items/", status=500)
        transfer = _encrypted_transfer()
        response = recipient_client.post(_save_url(transfer, _file(transfer)))
        assert response.status_code == 502
        assert not DriveExport.objects.exists()
        assert not TransferEvent.objects.exists()

    @responses.activate
    def test_tells_that_drive_refuses_the_file(self, recipient_client, access_token):
        responses.add(
            responses.POST,
            f"{DRIVE_API}/items/",
            status=400,
            json={"filename": ["This file extension is not allowed."]},
        )
        transfer = _encrypted_transfer()
        response = recipient_client.post(_save_url(transfer, _file(transfer)))
        assert response.status_code == 409
        assert response.data["reason"] == "drive_rejected"
        assert not DriveExport.objects.exists()
        assert not TransferEvent.objects.exists()


@pytest.mark.django_db
class TestSaveFileToDriveTask:
    def _export(self, live_s3_bucket, **file_kwargs):
        transfer = _encrypted_transfer()
        transfer_file = _file(transfer, **file_kwargs)
        parts = encryption.total_parts(len(PLAINTEXT), CHUNK_SIZE)
        ciphertext = b"".join(
            encryption.encrypt_chunk(
                KEY,
                PLAINTEXT[i * CHUNK_SIZE : (i + 1) * CHUNK_SIZE],
                str(transfer_file.id),
                i + 1,
                parts,
            )
            for i in range(parts)
        )
        live_s3_bucket.put_object(
            Bucket=settings.AWS_STORAGE_BUCKET_NAME,
            Key=transfer_file.s3_key,
            Body=ciphertext,
        )
        return DriveExport.objects.create(
            transfer_file=transfer_file,
            user=UserFactory(),
            drive_item_id="drive-item-1",
            upload_url=UPLOAD_URL,
        )

    def test_uploads_the_plaintext(self, live_s3_bucket):
        export = self._export(live_s3_bucket)
        with responses.RequestsMock(assert_all_requests_are_fired=True) as mocked:
            mocked.add(responses.PUT, UPLOAD_URL, status=200)
            save_file_to_drive_task(str(export.id))
            put = next(c.request for c in mocked.calls if c.request.method == "PUT")

        body = put.body.read() if hasattr(put.body, "read") else put.body
        assert body == PLAINTEXT
        assert put.headers["Content-Length"] == str(len(PLAINTEXT))
        assert put.headers["Content-Type"] == "application/pdf"
        assert put.headers["x-amz-acl"] == "private"
        export.refresh_from_db()
        assert export.status == DriveExportStatus.UPLOADED
        assert export.upload_url == ""

    def test_marks_the_export_failed(self, live_s3_bucket):
        export = self._export(live_s3_bucket)
        with responses.RequestsMock() as mocked:
            mocked.add(responses.PUT, UPLOAD_URL, status=403)
            save_file_to_drive_task(str(export.id))

        export.refresh_from_db()
        assert export.status == DriveExportStatus.FAILED
        assert export.error == "upload_failed"

    def test_reports_the_failure_without_the_upload_url(self, live_s3_bucket):
        export = self._export(live_s3_bucket)
        with (
            responses.RequestsMock() as mocked,
            patch("core.tasks.sentry_sdk.capture_exception") as capture,
        ):
            mocked.add(responses.PUT, UPLOAD_URL, status=403)
            save_file_to_drive_task(str(export.id))

        reported = str(capture.call_args.args[0])
        assert "403" in reported
        assert "X-Amz-SignedHeaders" not in reported
        assert "<redacted>" in reported

    def test_redacts_the_upload_url_of_a_connection_error(self, live_s3_bucket):
        export = self._export(live_s3_bucket)
        # urllib3 quotes the path and the query, without the scheme and host.
        refused = requests.ConnectionError(
            "Max retries exceeded with url: /item/file.pdf?"
            "X-Amz-SignedHeaders=host%3Bx-amz-acl (Caused by refused)"
        )
        with (
            responses.RequestsMock() as mocked,
            patch("core.tasks.sentry_sdk.capture_exception") as capture,
        ):
            mocked.add(responses.PUT, UPLOAD_URL, body=refused)
            save_file_to_drive_task(str(export.id))

        reported = str(capture.call_args.args[0])
        assert "/item/file.pdf?<redacted>" in reported
        assert "X-Amz-SignedHeaders" not in reported

    def test_runs_once(self, live_s3_bucket):
        export = self._export(live_s3_bucket)
        DriveExport.objects.filter(id=export.id).update(
            status=DriveExportStatus.UPLOADING
        )
        with responses.RequestsMock(assert_all_requests_are_fired=False) as mocked:
            save_file_to_drive_task(str(export.id))
            assert not mocked.calls


@pytest.mark.django_db
class TestCompleteDriveExport:
    def _export(self, user, status=DriveExportStatus.UPLOADED):
        transfer = _encrypted_transfer()
        return DriveExport.objects.create(
            transfer_file=_file(transfer),
            user=user,
            drive_item_id="drive-item-1",
            status=status,
        )

    @responses.activate
    def test_closes_the_upload_on_drive(
        self, recipient_client, recipient, access_token
    ):
        export = self._export(recipient)
        responses.add(
            responses.POST,
            f"{DRIVE_API}/items/drive-item-1/upload-ended/",
            json={"id": "drive-item-1"},
        )

        response = recipient_client.post(_complete_url(export))

        assert response.status_code == 200
        assert response.data["status"] == DriveExportStatus.DONE
        assert response.data["drive_url"] == drive.item_url("drive-item-1")
        assert (
            responses.calls[0].request.headers["Authorization"] == "Bearer user-token"
        )

    def test_waits_while_the_worker_uploads(self, recipient_client, recipient):
        export = self._export(recipient, status=DriveExportStatus.UPLOADING)
        response = recipient_client.post(_complete_url(export))
        assert response.status_code == 200
        assert response.data["status"] == DriveExportStatus.UPLOADING
        assert response.data["drive_url"] is None

    @responses.activate
    @pytest.mark.parametrize(
        "item",
        [{"status": 404}, {"json": {"id": "drive-item-1", "upload_state": "pending"}}],
    )
    def test_drive_rejects_the_file(
        self, recipient_client, recipient, access_token, item
    ):
        export = self._export(recipient)
        responses.add(
            responses.POST, f"{DRIVE_API}/items/drive-item-1/upload-ended/", status=400
        )
        responses.add(responses.GET, f"{DRIVE_API}/items/drive-item-1/", **item)
        response = recipient_client.post(_complete_url(export))
        assert response.data["status"] == DriveExportStatus.FAILED
        assert response.data["error"] == "rejected"

    @responses.activate
    def test_a_lost_answer_of_drive_still_saves_the_file(
        self, recipient_client, recipient, access_token
    ):
        export = self._export(recipient)
        responses.add(
            responses.POST, f"{DRIVE_API}/items/drive-item-1/upload-ended/", status=400
        )
        responses.add(
            responses.GET,
            f"{DRIVE_API}/items/drive-item-1/",
            json={"id": "drive-item-1", "upload_state": "analyzing"},
        )
        response = recipient_client.post(_complete_url(export))
        assert response.status_code == 200
        assert response.data["status"] == DriveExportStatus.DONE

    @responses.activate
    def test_an_unreachable_drive_keeps_the_upload_to_close(
        self, recipient_client, recipient, access_token
    ):
        export = self._export(recipient)
        responses.add(
            responses.POST, f"{DRIVE_API}/items/drive-item-1/upload-ended/", status=400
        )
        responses.add(responses.GET, f"{DRIVE_API}/items/drive-item-1/", status=503)
        response = recipient_client.post(_complete_url(export))
        assert response.status_code == 502
        export.refresh_from_db()
        assert export.status == DriveExportStatus.UPLOADED

    @pytest.mark.django_db(transaction=True)
    def test_concurrent_completions_close_once(self, recipient, access_token):
        export = self._export(recipient)
        in_drive_call = threading.Event()
        release = threading.Event()
        drive_calls = []

        def upload_ended(_request):
            drive_calls.append(1)
            if len(drive_calls) == 1:
                in_drive_call.set()
                release.wait(5)
                return (200, {}, json.dumps({"id": "drive-item-1"}))
            # Drive refuses to close an upload twice.
            return (400, {}, "")

        statuses = {}

        def complete(name):
            client = APIClient()
            client.force_authenticate(user=recipient)
            try:
                statuses[name] = client.post(_complete_url(export)).data["status"]
            finally:
                connection.close()

        with responses.RequestsMock() as mocked:
            mocked.add_callback(
                responses.POST,
                f"{DRIVE_API}/items/drive-item-1/upload-ended/",
                callback=upload_ended,
            )
            first = threading.Thread(target=complete, args=("first",))
            first.start()
            assert in_drive_call.wait(5)
            second = threading.Thread(target=complete, args=("second",))
            second.start()
            assert _waits_for_a_row_lock()
            release.set()
            first.join(5)
            second.join(5)

        assert len(drive_calls) == 1
        assert statuses == {
            "first": DriveExportStatus.DONE,
            "second": DriveExportStatus.DONE,
        }

    @pytest.mark.parametrize(
        "status,age",
        [
            (DriveExportStatus.PENDING, timedelta(minutes=6)),
            (DriveExportStatus.UPLOADING, timedelta(hours=3)),
        ],
    )
    def test_fails_an_export_whose_worker_is_gone(
        self, recipient_client, recipient, status, age
    ):
        export = self._export(recipient, status=status)
        DriveExport.objects.filter(id=export.id).update(updated_at=timezone.now() - age)

        response = recipient_client.post(_complete_url(export))

        assert response.data["status"] == DriveExportStatus.FAILED
        assert response.data["error"] == "upload_failed"

    @responses.activate
    def test_drive_down_keeps_the_export_open(
        self, recipient_client, recipient, access_token
    ):
        export = self._export(recipient)
        responses.add(
            responses.POST, f"{DRIVE_API}/items/drive-item-1/upload-ended/", status=503
        )
        response = recipient_client.post(_complete_url(export))
        assert response.status_code == 502
        export.refresh_from_db()
        assert export.status == DriveExportStatus.UPLOADED

    def test_asks_to_sign_in_again(self, recipient_client, recipient):
        export = self._export(recipient)
        response = recipient_client.post(_complete_url(export))
        assert response.status_code == 403
        assert response.data["reason"] == "drive_reauth"

    def test_other_users_exports_are_hidden(self, recipient_client):
        export = self._export(UserFactory())
        assert (
            recipient_client.get(f"/api/v1.0/drive-exports/{export.id}/").status_code
            == 404
        )
        assert recipient_client.post(_complete_url(export)).status_code == 404

    def test_retrieve(self, recipient_client, recipient):
        export = self._export(recipient, status=DriveExportStatus.PENDING)
        response = recipient_client.get(f"/api/v1.0/drive-exports/{export.id}/")
        assert response.status_code == 200
        assert response.data["file_id"] == str(export.transfer_file_id)
