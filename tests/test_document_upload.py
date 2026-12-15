import hashlib
import resource
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory, TemporaryFile
from threading import Event
from time import perf_counter
from unittest.mock import patch
from uuid import uuid4, uuid5

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile, TemporaryUploadedFile
from django.core.handlers.wsgi import WSGIRequest
from django.db import close_old_connections, connections
from django.test import Client, RequestFactory, TransactionTestCase, override_settings
from django.urls import reverse

from directories.models import Direction
from documents.models import (
    ArchivePolicy,
    Document,
    DocumentEvent,
    DocumentRegistration,
    DocumentType,
)
from documents.registration import batch_registration_keys
from documents.storage import stage_upload
from documents.views import register, register_batch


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

    def test_disk_backed_upload_uses_bounded_reads_and_preserves_original(self):
        ticket = self.ticket()
        content = b"0123456789abcdef" * (3 * 1024**2 // 16)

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

    @override_settings(DOCUMENTS_MAX_ORIGINAL_BYTES=1024**2)
    def test_size_csrf_and_invalid_ticket(self):
        ticket = self.ticket()
        self.assertEqual(self.post(ticket, content=b"x" * (settings.DOCUMENTS_MAX_ORIGINAL_BYTES + 1)).status_code, 400)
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

    @override_settings(DOCUMENTS_MAX_BATCH_BYTES=1024**2)
    def test_batch_total_limit(self):
        response = self.batch_post(self.batch_ticket(), **{
            "form-0-original": SimpleUploadedFile("first.txt", b"x" * settings.DOCUMENTS_MAX_BATCH_BYTES),
            "form-1-original": SimpleUploadedFile("second.txt", b"y"),
        })
        self.assertEqual(response.status_code, 400)
        self.assertFalse(DocumentRegistration.objects.exists())
        self.assertFalse(list(self.staging.iterdir()))

    @override_settings(DOCUMENTS_MAX_ORIGINAL_BYTES=1024**2, DOCUMENTS_MAX_BATCH_BYTES=2 * 1024**2)
    def test_batch_exact_limit_and_unexpected_file_fields(self):
        ticket = self.batch_ticket()
        for files in (
            {"form-3-original": SimpleUploadedFile("outside.txt", b"outside")},
            {"other": SimpleUploadedFile("extra.txt", b"extra")},
            {"form-1-original": SimpleUploadedFile("too-big.txt", b"x" * (1024**2 + 1))},
        ):
            response = self.batch_post(ticket, **{
                "form-0-original": SimpleUploadedFile("first.txt", b"a" * 1024**2), **files,
            })
            self.assertEqual(response.status_code, 400)
            self.assertFalse(DocumentRegistration.objects.exists())
        response = self.batch_post(ticket, **{
            "form-0-original": SimpleUploadedFile("first.txt", b"a" * 1024**2),
            "form-1-original": SimpleUploadedFile("second.txt", b"b" * 1024**2),
        })
        self.assertEqual(response.status_code, 200)
        self.assertEqual(Document.objects.count(), 2)
        self.assertFalse(list(self.staging.iterdir()))

    def test_batch_count_and_single_unexpected_file(self):
        ticket = self.batch_ticket()
        response = self.batch_post(ticket, **{"form-TOTAL_FORMS": str(settings.DOCUMENTS_MAX_BATCH_FILES + 1)})
        self.assertEqual(response.status_code, 400)
        response = self.batch_post(ticket, **{
            "form-TOTAL_FORMS": str(settings.DOCUMENTS_MAX_BATCH_FILES),
            **{f"form-{i}-original": SimpleUploadedFile(f"{i}.txt", b"x")
               for i in range(settings.DOCUMENTS_MAX_BATCH_FILES + 1)},
        })
        self.assertEqual(response.status_code, 400)
        self.assertEqual(self.post(self.ticket(), other=SimpleUploadedFile("other.txt", b"x")).status_code, 400)
        self.assertFalse(DocumentRegistration.objects.exists())
        self.assertFalse(list(self.staging.iterdir()))

    def test_upload_profile_matches_proxy_and_preserves_old_batch_keys(self):
        nginx = (settings.BASE_DIR / "deploy/nginx/veqta.conf").read_text()
        self.assertIn(f"client_max_body_size {settings.DOCUMENTS_MAX_REQUEST_BYTES // 1024**2}m;", nginx)
        self.assertIn("proxy_request_buffering on;", nginx)
        self.assertGreater(settings.DOCUMENTS_MAX_REQUEST_BYTES, settings.DOCUMENTS_MAX_BATCH_BYTES)
        self.assertEqual(settings.DATA_UPLOAD_MAX_NUMBER_FILES, settings.DOCUMENTS_MAX_BATCH_FILES)
        key = uuid4()
        keys = batch_registration_keys(key)
        self.assertEqual(len(keys), settings.DOCUMENTS_MAX_BATCH_FILES)
        self.assertEqual(keys[:3], tuple(uuid5(key, str(index)) for index in range(3)))

    def stream_multipart(self, endpoint, fields, files, view, expected_status):
        # WSGIRequest с реальным multipart на диске, не encode_multipart Client.
        boundary = "VEQTA-synthetic-upload-boundary"
        started = perf_counter()
        with TemporaryFile() as body, TemporaryDirectory() as upload_dir:
            for key, value in fields.items():
                body.write(
                    f'--{boundary}\r\nContent-Disposition: form-data; name="{key}"\r\n\r\n{value}\r\n'.encode()
                )
            for field, size, byte in files:
                body.write(
                    (f'--{boundary}\r\nContent-Disposition: form-data; name="{field}"; '
                     f'filename="{field}.bin"\r\nContent-Type: application/octet-stream\r\n\r\n').encode()
                )
                chunk = byte * 1024**2
                full, rest = divmod(size, len(chunk))
                for _ in range(full):
                    body.write(chunk)
                body.write(chunk[:rest])
                body.write(b"\r\n")
            body.write(f"--{boundary}--\r\n".encode())
            length = body.tell()
            body.seek(0)
            environ = RequestFactory().post(endpoint).environ
            environ.update(
                CONTENT_TYPE=f"multipart/form-data; boundary={boundary}",
                CONTENT_LENGTH=str(length), **{"wsgi.input": body},
            )
            request = WSGIRequest(environ)
            request.user = self.actor
            with override_settings(FILE_UPLOAD_TEMP_DIR=upload_dir):
                try:
                    parsed = [upload for _, values in request.FILES.lists() for upload in values]
                    self.assertTrue(all(isinstance(upload, TemporaryUploadedFile) for upload in parsed))
                    self.assertEqual([upload.size for upload in parsed], [size for _, size, _ in files])
                    self.assertEqual(sum(path.stat().st_size for path in Path(upload_dir).iterdir()),
                                     sum(size for _, size, _ in files))
                    parsed_at = perf_counter()
                    response = view(request)
                    self.assertEqual(response.status_code, expected_status)
                    finished = perf_counter()
                    print(
                        f"UPLOAD PROFILE: originals={sum(size for _, size, _ in files)} "
                        f"multipart={length} status={response.status_code} "
                        f"parse_with_fixture_s={parsed_at - started:.3f} "
                        f"registration_s={finished - parsed_at:.3f} "
                        f"process_peak_rss_kib={resource.getrusage(resource.RUSAGE_SELF).ru_maxrss}",
                        flush=True,
                    )
                finally:
                    request.close()
                self.assertFalse(list(Path(upload_dir).iterdir()))
        self.assertFalse(list(self.staging.iterdir()))

    def test_real_working_profile_boundaries_and_temporary_cleanup(self):
        mib = 1024**2
        fields = {
            "document_type": self.kind.pk, "title": "Синтетическая граница",
            "direction": self.direction.pk, "organization_scope": "common",
            "document_date": "2026-12-14", "registration_key": self.ticket(),
        }
        limit = settings.DOCUMENTS_MAX_ORIGINAL_BYTES
        self.stream_multipart(self.url, fields, [("original", limit + 1, b"a")], register, 400)
        self.assertFalse(DocumentRegistration.objects.exists())
        self.stream_multipart(self.url, fields, [("original", limit, b"a")], register, 302)
        self.assertEqual(Document.objects.get().size_bytes, limit)
        batch_url = reverse("documents:register_batch")
        fields.update({"batch_ticket": self.batch_ticket(), "form-TOTAL_FORMS": 3, "form-INITIAL_FORMS": 0})
        group = [("form-0-original", 100 * mib, b"b"), ("form-1-original", 100 * mib, b"c"),
                 ("form-2-original", 50 * mib, b"d")]
        self.assertEqual(sum(size for _, size, _ in group), settings.DOCUMENTS_MAX_BATCH_BYTES)
        self.stream_multipart(batch_url, fields, [*group[:2], ("form-2-original", 50 * mib + 1, b"d")],
                              register_batch, 400)
        self.assertEqual(DocumentRegistration.objects.count(), 1)
        self.stream_multipart(batch_url, fields, group, register_batch, 200)
        self.assertEqual(DocumentRegistration.objects.count(), 4)
        self.assertEqual(DocumentEvent.objects.count(), 4)
        for document in Document.objects.all():
            with (self.archive / document.relative_path).open("rb") as handle:
                self.assertEqual(hashlib.file_digest(handle, "sha256").hexdigest(), document.sha256)
