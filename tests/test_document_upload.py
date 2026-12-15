import hashlib
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile, TemporaryUploadedFile
from django.db import close_old_connections, connections
from django.test import Client, TransactionTestCase, override_settings
from django.urls import reverse

from directories.models import Direction
from documents.forms import DEV_MAX_ORIGINAL_BYTES
from documents.models import (
    ArchivePolicy,
    Document,
    DocumentEvent,
    DocumentRegistration,
    DocumentType,
)
from documents.storage import stage_upload


@override_settings(DOCUMENTS_UNC_ROOT=r"\\server\share\archive")
class DocumentUploadTests(TransactionTestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name).resolve()
        self.archive = root / "archive"
        self.staging = root / "staging"
        self.archive.mkdir()
        self.staging.mkdir()
        for module in ("views", "registration"):
            guard = patch(
                f"documents.{module}.storage_roots", return_value=(self.archive, self.staging)
            )
            guard.start()
            self.addCleanup(guard.stop)
        self.actor = get_user_model().objects.create_user(username="employee")
        self.actor.user_permissions.add(*Permission.objects.filter(
            content_type__app_label="documents", codename__in=("view_document", "add_document")
        ))
        self.other = get_user_model().objects.create_user(username="other")
        self.kind = DocumentType.objects.create(code="report", name="Отчёт")
        self.direction = Direction.objects.create(code="fuel", name="ГСМ")
        ArchivePolicy.objects.create(direction=self.direction, folder="02. ГСМ", monthly=True)
        self.url = reverse("documents:register")
        self.client.force_login(self.actor)

    def ticket(self):
        return self.client.get(self.url).context["form"]["registration_key"].value()

    def post(self, ticket, *, content=b"original", client=None, **overrides):
        return (client if client is not None else self.client).post(self.url, {
            "registration_key": ticket, "document_type": self.kind.pk,
            "title": "Расход ГСМ", "direction": self.direction.pk,
            "organization_scope": "common", "document_date": "2026-12-14",
            "original": SimpleUploadedFile("source.xlsx", content),
            **overrides,
        })

    def test_registration_retry_and_permissions(self):
        ticket = self.ticket()
        first = self.post(ticket)
        self.assertEqual(first.status_code, 302)
        document = Document.objects.get()
        self.assertEqual(first.url, reverse("documents:detail", args=[document.pk]))
        self.assertEqual(document.registered_by, self.actor)
        self.assertEqual((self.archive / document.relative_path).read_bytes(), b"original")
        self.assertEqual(self.post(ticket).url, first.url)
        self.assertEqual(self.post(ticket, title="Другой документ").status_code, 409)
        self.assertEqual(DocumentEvent.objects.count(), 1)
        self.assertFalse(list(self.staging.iterdir()))
        self.client.force_login(self.other)
        self.assertEqual(self.client.get(self.url).status_code, 403)
        self.assertEqual(self.post(ticket).status_code, 403)

    def test_validation_failure_after_intent_requires_recovery_on_submit_and_retry(self):
        ticket = self.ticket()
        with patch(
            "documents.registration.publish_staged_file",
            side_effect=ValidationError("Путь публикации не прошёл проверку."),
        ):
            first = self.post(ticket)
            operation = DocumentRegistration.objects.get()
            for response in (first, self.post(ticket)):
                self.assertContains(
                    response, f"Намерение {operation.pk} принято", status_code=503,
                )
        staged = self.staging / f"{operation.pk.hex}.part"
        self.assertEqual(staged.read_bytes(), b"original")
        self.assertFalse(Document.objects.exists())
        self.assertEqual(self.post(ticket).status_code, 302)
        operation.refresh_from_db()
        self.assertIsNotNone(operation.document_id)
        self.assertEqual(DocumentRegistration.objects.count(), 1)
        self.assertEqual(DocumentEvent.objects.count(), 1)
        self.assertFalse(staged.exists())

    @override_settings(FILE_UPLOAD_MAX_MEMORY_SIZE=0)
    def test_disk_backed_upload_uses_bounded_reads_and_preserves_original(self):
        ticket = self.ticket()
        content = b"0123456789abcdef" * 32768

        def bounded_read(upload, size=-1):
            self.assertGreater(size, 0)
            self.assertLessEqual(size, 64 * 1024)
            return upload.file.read(size)

        with patch.object(TemporaryUploadedFile, "read", bounded_read):
            first = self.post(ticket, content=content)
            self.assertEqual(first.status_code, 302)
            self.assertEqual(self.post(ticket, content=content).url, first.url)
            self.assertEqual(self.post(ticket, content=b"changed").status_code, 409)
        document = Document.objects.get()
        self.assertEqual(document.size_bytes, len(content))
        self.assertEqual(document.sha256, hashlib.sha256(content).hexdigest())
        self.assertEqual((self.archive / document.relative_path).read_bytes(), content)
        self.assertEqual(DocumentEvent.objects.count(), 1)
        self.assertFalse(list(self.staging.iterdir()))

    def test_duplicate_confirmation_is_bound_to_original_and_metadata(self):
        self.assertEqual(self.post(self.ticket()).status_code, 302)
        original = Document.objects.get()
        ticket = self.ticket()
        conflict = self.post(ticket)
        self.assertEqual(conflict.status_code, 409)
        self.assertEqual(list(conflict.context["duplicates"]), [original])
        confirmation = conflict.context["confirmation"]
        self.assertTrue(confirmation)
        self.assertEqual(DocumentRegistration.objects.count(), 1)
        self.assertFalse(list(self.staging.iterdir()))
        self.assertEqual(self.post(ticket, confirmation=confirmation, content=b"other").status_code, 400)
        self.assertEqual(self.post(ticket, confirmation=confirmation, title="Иное").status_code, 400)
        self.assertEqual(self.post(self.ticket(), confirmation=confirmation).status_code, 400)
        self.assertEqual(Document.objects.count(), 1)
        accepted = self.post(ticket, confirmation=confirmation)
        self.assertEqual(accepted.status_code, 302)
        self.assertEqual(self.post(ticket, confirmation=confirmation).url, accepted.url)
        self.assertEqual(Document.objects.count(), 2)
        self.assertFalse(list(self.staging.iterdir()))

    def test_size_csrf_and_invalid_ticket(self):
        ticket = self.ticket()
        self.assertEqual(self.post(ticket, content=b"x" * (DEV_MAX_ORIGINAL_BYTES + 1)).status_code, 400)
        self.assertEqual(self.post("invalid").status_code, 400)
        self.assertEqual(self.post(ticket, document_date="").status_code, 400)
        csrf_client = Client(enforce_csrf_checks=True)
        csrf_client.force_login(self.actor)
        self.assertEqual(csrf_client.post(self.url, {"registration_key": ticket}).status_code, 403)
        self.assertFalse(DocumentRegistration.objects.exists())
        self.assertFalse(list(self.staging.iterdir()))


    def test_completed_operation_between_lookup_and_staging_creation(self):
        ticket = self.ticket()
        waiting, resume = Event(), Event()
        worker_client = Client()
        worker_client.force_login(self.actor)

        def synchronized_stage(*args, **kwargs):
            if not waiting.is_set():
                waiting.set()
                if not resume.wait(timeout=15):
                    raise AssertionError("Первый запрос не завершился")
            return stage_upload(*args, **kwargs)

        def upload():
            close_old_connections()
            try:
                return self.post(ticket, client=worker_client)
            finally:
                connections.close_all()

        with (
            patch("documents.views.stage_upload", side_effect=synchronized_stage),
            ThreadPoolExecutor(max_workers=1) as pool,
        ):
            future = pool.submit(upload)
            try:
                self.assertTrue(waiting.wait(timeout=10))
                self.assertFalse(DocumentRegistration.objects.exists())
                first = self.post(ticket)
                self.assertEqual(first.status_code, 302)
                self.assertFalse(list(self.staging.iterdir()))
            finally:
                resume.set()
            repeated = future.result(timeout=30)
        self.assertEqual(repeated.status_code, 302)
        self.assertEqual(repeated.url, first.url)
        document = Document.objects.get()
        self.assertEqual(DocumentRegistration.objects.get().document_id, document.pk)
        self.assertEqual(DocumentEvent.objects.count(), 1)
        original = self.archive / document.relative_path
        self.assertEqual(original.read_bytes(), b"original")
        self.assertEqual([path for path in self.archive.rglob("*") if path.is_file()], [original])
        self.assertFalse(list(self.staging.iterdir()))

    def test_correctable_rejection_does_not_block_same_ticket(self):
        ticket = self.ticket()
        with override_settings(DOCUMENTS_UNC_ROOT=""):
            rejected = self.post(ticket)
        self.assertEqual(rejected.status_code, 400)
        self.assertFalse(DocumentRegistration.objects.exists())
        self.assertFalse(list(self.staging.iterdir()))
        self.assertEqual(self.post(ticket).status_code, 302)


    def batch_ticket(self):
        return self.client.get(reverse("documents:register_batch")).context["ticket"]

    def batch_post(self, ticket, **overrides):
        return self.client.post(reverse("documents:register_batch"), {
            "batch_ticket": ticket, "document_type": self.kind.pk,
            "title": "Общий отчёт", "direction": self.direction.pk,
            "organization_scope": "common", "document_date": "2026-12-14",
            "form-TOTAL_FORMS": "3", "form-INITIAL_FORMS": "0",
            **overrides,
        })

    def test_batch_inherits_metadata_and_retries_individual_positions(self):
        ticket = self.batch_ticket()
        response = self.batch_post(ticket, **{
            "form-0-original": SimpleUploadedFile("first.txt", b"first"),
            "form-1-original": SimpleUploadedFile("second.txt", b"second"),
            "form-1-title": "Уточнение",
        })
        self.assertEqual(response.status_code, 200)
        first = Document.objects.get(original_filename="first.txt")
        second = Document.objects.get(original_filename="second.txt")
        self.assertEqual(first.title, "Общий отчёт")
        self.assertEqual(second.title, "Уточнение")
        self.assertEqual(first.document_type, second.document_type)
        self.assertEqual((self.archive / first.relative_path).read_bytes(), b"first")
        self.assertEqual((self.archive / second.relative_path).read_bytes(), b"second")
        retry = self.batch_post(ticket, **{
            "form-1-original": SimpleUploadedFile("second.txt", b"second"),
            "form-1-title": "Уточнение",
        })
        self.assertEqual(retry.status_code, 200)
        self.assertEqual(retry.context["originals"].forms[0].result["document_id"], first.pk)
        self.assertEqual(Document.objects.count(), 2)
        self.assertEqual(DocumentEvent.objects.count(), 2)
        self.assertFalse(list(self.staging.iterdir()))

    def test_batch_partial_duplicate_and_confirmation(self):
        ticket = self.batch_ticket()
        response = self.batch_post(ticket, **{
            "form-0-original": SimpleUploadedFile("first.txt", b"same"),
            "form-1-original": SimpleUploadedFile("second.txt", b"same"),
            "form-2-original": SimpleUploadedFile("third.txt", b"distinct"),
        })
        self.assertEqual(response.status_code, 409)
        rows = response.context["originals"].forms
        self.assertEqual(rows[0].result["status"], 302)
        self.assertEqual(rows[2].result["status"], 302)
        confirmation = rows[1].result["confirmation"]
        self.assertEqual(Document.objects.count(), 2)
        accepted = self.batch_post(ticket, **{
            "form-1-original": SimpleUploadedFile("second.txt", b"same"),
            "form-1-confirmation": confirmation,
        })
        self.assertEqual(accepted.status_code, 200)
        self.assertEqual(Document.objects.count(), 3)
        self.assertEqual(DocumentRegistration.objects.count(), 3)
        self.assertFalse(list(self.staging.iterdir()))

    def test_batch_validates_context_before_any_registration(self):
        ticket = self.batch_ticket()
        response = self.batch_post(ticket, **{
            "form-0-original": SimpleUploadedFile("first.txt", b"first"),
            "form-1-original": SimpleUploadedFile("second.txt", b"second"),
            "form-1-separate_context": "on",
        })
        self.assertEqual(response.status_code, 400)
        self.assertFalse(Document.objects.exists())
        self.assertFalse(list(self.staging.iterdir()))
        self.client.force_login(self.other)
        self.assertEqual(self.batch_post(ticket).status_code, 403)

    def test_batch_total_limit(self):
        response = self.batch_post(self.batch_ticket(), **{
            "form-0-original": SimpleUploadedFile("first.txt", b"x" * DEV_MAX_ORIGINAL_BYTES),
            "form-1-original": SimpleUploadedFile("second.txt", b"y"),
        })
        self.assertEqual(response.status_code, 400)
        self.assertFalse(DocumentRegistration.objects.exists())
        self.assertFalse(list(self.staging.iterdir()))
