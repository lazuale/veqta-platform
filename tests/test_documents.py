from concurrent.futures import ThreadPoolExecutor
from datetime import date
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.db import IntegrityError, connection, connections, transaction
from django.db.models.deletion import ProtectedError
from django.test import TransactionTestCase
from django.urls import reverse
from django.utils import timezone

from directories.models import Direction, DocumentType, Operation, Organization, Site
from documents import services, storage
from documents.models import ArchiveOperation, ArchiveState, Document
from work import services as work_services
from work.models import EventKind, Work, WorkDocument, WorkEventDocument

CONTENT = b"original document\n"


class ArchiveTests(TransactionTestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.archive = Path(temporary.name) / "archive"
        self.staging = Path(temporary.name) / "staging"
        self.archive.mkdir()
        self.staging.mkdir(mode=0o700)
        self.enterContext(self.settings(ARCHIVE_ROOT=self.archive, ARCHIVE_STAGING_ROOT=self.staging))

        self.actor = get_user_model().objects.create_user(username="employee")
        self.direction = Direction.objects.create(code="archive_test", name="Архив")
        self.operation = Operation.objects.create(code="archive_test", name="Проверка")
        self.document_type = DocumentType.objects.create(code="archive_test", name="Акт")
        self.organizations = [
            Organization.objects.create(code=f"org_{index}", name=f"Организация {index}")
            for index in (1, 2)
        ]
        self.sites = [
            Site.objects.create(code=f"site_{index}", name=f"Участок {index}")
            for index in (1, 2)
        ]
        self.period_start = date(2026, 11, 1)
        self.period_end = date(2026, 11, 30)
        self.work = self.make_work()
        self.work.organizations.set(self.organizations)
        self.work.sites.set(self.sites)
        self.client.force_login(self.actor)

    def make_work(self):
        return Work.objects.create(
            direction=self.direction, operation=self.operation, created_by=self.actor,
            assignee=self.actor, subject="Проверка оригинала",
            period_start=self.period_start, period_end=self.period_end,
        )

    def data(self, **overrides):
        return {
            "direction_id": self.direction.pk,
            "document_type_id": self.document_type.pk,
            "organizations": [item.pk for item in self.organizations],
            "sites": [item.pk for item in self.sites],
            "period_start": self.period_start, "period_end": self.period_end,
            "document_date": None, "subject": self.work.subject, "number": "А-001",
            "role": "basis", "identifiers": ["А-001"], "confirm_duplicate": False,
            **overrides,
        }

    def upload(self, key=None, *, content=CONTENT, **overrides):
        return services.register(
            self.actor, self.work.pk, key or uuid4(), self.data(**overrides),
            SimpleUploadedFile("Акт.pdf", content),
        )

    def upload_url(self):
        return reverse("documents:register", args=[self.work.pk])

    def form_data(self, key, **overrides):
        data = self.data(**overrides)
        data["direction"] = data.pop("direction_id")
        data["document_type"] = data.pop("document_type_id")
        data["identifiers"] = "\n".join(data["identifiers"])
        data.pop("document_date")
        return {
            **data, "command_key": str(key),
            "original": SimpleUploadedFile("Акт.pdf", CONTENT),
        }

    def interrupted(self, key, *, before_commit=True):
        if before_commit:
            with (
                patch("documents.services.record_link", side_effect=RuntimeError("DB rollback")),
                self.assertRaisesMessage(RuntimeError, "DB rollback"),
            ):
                self.upload(key)
        else:
            with (
                patch("documents.storage.clean_staging", side_effect=OSError("cleanup interrupted")),
                self.assertLogs("documents.services", level="ERROR"),
            ):
                self.upload(key)
        return ArchiveOperation.objects.get(pk=key)

    def test_registration_inherits_complete_context_and_keeps_independent_snapshot(self):
        form = self.client.get(self.upload_url()).context["form"]
        for field in ("direction", "organizations", "sites", "period_start", "period_end", "subject"):
            self.assertEqual(form.initial[field], {
                "direction": self.direction.pk,
                "organizations": [item.pk for item in self.organizations],
                "sites": [item.pk for item in self.sites],
                "period_start": self.period_start, "period_end": self.period_end,
                "subject": self.work.subject,
            }[field])
        response = self.client.post(self.upload_url(), self.form_data(uuid4(), subject="Архивное уточнение"))
        self.assertRedirects(response, reverse("work:detail", args=[self.work.pk]))
        document = Document.objects.get()
        self.assertEqual(document.subject, "Архивное уточнение")
        self.assertEqual(document.original_filename, "Акт.pdf")
        self.assertEqual(document.period_start, self.period_start)
        self.assertEqual(document.period_end, self.period_end)
        self.assertEqual(document.direction, self.direction)
        self.assertEqual(list(document.organizations.all()), self.organizations)
        self.assertEqual(list(document.sites.all()), self.sites)
        self.assertEqual(document.identifiers.get().normalized, "а-001")
        self.assertEqual((self.archive / document.relative_path).read_bytes(), CONTENT)
        self.assertTrue(document.relative_path.startswith("archive_test/multi/2026/11/"))
        self.work.organizations.clear()
        self.work.sites.clear()
        self.work.subject = "Новый предмет"
        self.work.save(update_fields=["subject"])
        document.refresh_from_db()
        self.assertEqual(document.subject, "Архивное уточнение")
        self.assertEqual(list(document.organizations.all()), self.organizations)
        self.assertEqual(list(document.sites.all()), self.sites)
        self.assertContains(self.client.get(reverse("documents:detail", args=[document.pk])), "Архивное уточнение")

    def test_identical_key_replays_and_conflicting_parameters_or_bytes_rejected(self):
        key = uuid4()
        first = self.upload(key)
        self.assertEqual(self.upload(key).pk, first.pk)
        for kwargs in ({"number": "A-002"}, {"content": b"changed"}):
            with self.assertRaises(services.ArchiveConflict):
                self.upload(key, **kwargs)
        self.assertEqual(Document.objects.count(), 1)
        self.assertEqual(WorkDocument.objects.count(), 1)
        self.assertEqual(WorkEventDocument.objects.count(), 1)
        self.assertEqual(ArchiveOperation.objects.get(pk=key).state, ArchiveState.DONE)
        self.assertEqual(list(self.staging.iterdir()), [])

    def test_concurrent_retry_respects_per_operation_postgresql_lock(self):
        key = uuid4()

        def competing_request():
            try:
                self.upload(key)
            finally:
                connections.close_all()

        with (
            ThreadPoolExecutor(max_workers=1) as pool,
            services.operation_lock(key),
            self.assertRaises(services.ArchiveConflict),
        ):
            pool.submit(competing_request).result(timeout=10)
        self.assertFalse(ArchiveOperation.objects.exists())
        self.upload(key)
        self.assertEqual(Document.objects.count(), 1)

    def test_same_content_suggests_reuse_and_explicit_confirmation_keeps_identity(self):
        first = self.upload()
        key = uuid4()
        response = self.client.post(self.upload_url(), self.form_data(key))
        self.assertContains(
            response, reverse("documents:attach", args=[self.work.pk, first.pk]), status_code=409,
        )
        self.assertEqual(Document.objects.count(), 1)
        confirmed = self.form_data(key, confirm_duplicate=True)
        self.assertEqual(self.client.post(self.upload_url(), confirmed).status_code, 302)
        second = Document.objects.exclude(pk=first.pk).get()
        self.assertEqual(first.sha256, second.sha256)
        self.assertNotEqual(first.relative_path, second.relative_path)
        self.assertTrue((self.archive / first.relative_path).is_file())

    def test_reuse_keeps_one_original_and_one_link_per_role(self):
        document = self.upload()
        another = self.make_work()
        url = reverse("documents:attach", args=[another.pk, document.pk])
        key = uuid4()
        for attempt in (key, key, uuid4()):
            self.assertRedirects(
                self.client.post(url, {"command_key": attempt, "role": "material"}),
                reverse("work:detail", args=[another.pk]),
            )
        self.assertEqual(self.client.post(url, {"command_key": key, "role": "result"}).status_code, 409)
        self.assertEqual(Document.objects.count(), 1)
        self.assertEqual(WorkDocument.objects.filter(work=another, document=document).count(), 1)
        self.assertEqual(another.events.get().document_links.get().document_id, document.pk)
        with self.assertRaises(IntegrityError), transaction.atomic():
            WorkDocument.objects.create(work=another, document=document, role="material")
        with self.assertRaises(IntegrityError), transaction.atomic():
            WorkDocument.objects.create(work=another, document=document, role="invalid")

    def test_recover_after_rollback_between_file_publication_and_database_commit(self):
        key = uuid4()
        receipt = self.interrupted(key)
        self.assertEqual(receipt.state, ArchiveState.PENDING)
        self.assertFalse(Document.objects.exists())
        self.assertFalse(WorkDocument.objects.exists())
        self.assertTrue((self.archive / receipt.target_path).exists())
        self.assertTrue((self.staging / key.hex).exists())
        with self.assertRaises(services.ArchiveConflict):
            self.upload(confirm_duplicate=True)
        call_command("reconcile_archive", str(key), stdout=StringIO())
        self.assertEqual(services.recover(key), ArchiveState.DONE)
        self.assertEqual(Document.objects.count(), 1)
        self.assertEqual(WorkDocument.objects.count(), 1)
        self.assertFalse((self.staging / key.hex).exists())

    def test_cleanup_resumes_after_commit_with_or_without_staged_file(self):
        key = uuid4()
        receipt = self.interrupted(key, before_commit=False)
        self.assertEqual(receipt.state, ArchiveState.COMMITTED)
        original = self.archive / receipt.target_path
        self.assertEqual(original.read_bytes(), CONTENT)
        with (
            patch("documents.services.ArchiveOperation.objects.filter", side_effect=RuntimeError("DB unavailable")),
            storage.storage_roots() as (archive, staging),
            self.assertRaisesMessage(RuntimeError, "DB unavailable"),
        ):
            services.finish_operation(receipt, archive, staging)
        self.assertFalse((self.staging / key.hex).exists())
        self.assertEqual(services.recover(key), ArchiveState.DONE)
        self.assertEqual(self.upload(key).pk, receipt.document_id)
        self.assertEqual(Document.objects.count(), 1)

    def test_same_digest_foreign_target_is_not_overwritten_claimed_or_removed(self):
        key = uuid4()
        with (
            patch("documents.storage.published_original", side_effect=OSError("before link")),
            self.assertRaisesMessage(OSError, "before link"),
        ):
            self.upload(key)
        receipt = ArchiveOperation.objects.get(pk=key)
        target = self.archive / receipt.target_path
        target.parent.mkdir(parents=True)
        target.write_bytes(CONTENT)
        foreign_inode = target.stat().st_ino
        with self.assertRaises(storage.ArchiveError):
            services.recover(key)
        self.assertEqual(target.stat().st_ino, foreign_inode)
        self.assertEqual(target.read_bytes(), CONTENT)
        self.assertTrue((self.staging / key.hex).exists())
        self.assertFalse(Document.objects.exists())

    def test_invalid_archive_path_and_symlink_are_rejected(self):
        key = uuid4()
        with (
            patch("documents.storage.published_original", side_effect=OSError("before link")),
            self.assertRaises(OSError),
        ):
            self.upload(key)
        outside = self.archive.parent / "outside"
        outside.mkdir()
        for path in ("../outside/original.pdf", "escape/original.pdf", "safe/CON.txt"):
            ArchiveOperation.objects.filter(pk=key).update(target_path=path)
            if path.startswith("escape"):
                (self.archive / "escape").symlink_to(outside, target_is_directory=True)
            with self.assertRaises((storage.ArchiveError, OSError)):
                services.recover(key)
            self.assertEqual(list(outside.iterdir()), [])
        self.assertFalse(Document.objects.exists())

    def test_corrupted_published_file_prevents_commit_and_cleanup(self):
        key = uuid4()
        receipt = self.interrupted(key)
        staged = self.staging / key.hex
        staged.chmod(0o600)
        staged.write_bytes(b"x" * len(CONTENT))
        with self.assertRaises(storage.ArchiveError):
            services.recover(key)
        self.assertFalse(Document.objects.exists())
        self.assertTrue(staged.exists())
        self.assertTrue((self.archive / receipt.target_path).exists())
        receipt.refresh_from_db()
        self.assertEqual(receipt.state, ArchiveState.PENDING)

    def test_closed_work_is_rechecked_after_publication_before_commit(self):
        key = uuid4()
        real_commit = services.commit_document

        def close_then_commit(receipt):
            work_services.act(
                self.actor, self.work.pk, uuid4(), self.work.revision, EventKind.COMPLETED,
                text="Выполнено", completed_on=timezone.localdate(),
            )
            return real_commit(receipt)

        with (
            patch("documents.services.commit_document", side_effect=close_then_commit),
            self.assertRaises(services.ArchiveConflict),
        ):
            self.upload(key)
        self.assertFalse(Document.objects.exists())
        self.assertEqual(ArchiveOperation.objects.get(pk=key).state, ArchiveState.PENDING)
        with self.assertRaises(services.ArchiveConflict):
            services.recover(key)
        self.work.refresh_from_db()
        work_services.act(
            self.actor, self.work.pk, uuid4(), self.work.revision, EventKind.REOPENED, text="Проверка",
        )
        self.assertEqual(services.recover(key), ArchiveState.DONE)

    def test_history_is_independent_of_current_link_and_protected(self):
        document = self.upload()
        historical = WorkEventDocument.objects.select_related("event").get(document=document)
        self.assertEqual(historical.event.details["role"], "basis")
        WorkDocument.objects.get(document=document).delete()
        self.assertEqual(historical.document_id, document.pk)
        with self.assertRaises(ProtectedError):
            historical.event.delete()
        with self.assertRaises(ProtectedError):
            document.delete()
        with self.assertRaises(IntegrityError), transaction.atomic(), connection.cursor() as cursor:
            cursor.execute("DELETE FROM work_workevent WHERE id = %s", [historical.event_id])
            cursor.execute("SET CONSTRAINTS ALL IMMEDIATE")

    def test_authorized_download_registry_filter_and_corruption(self):
        document = self.upload()
        index = reverse("documents:index")
        url = reverse("documents:download", args=[document.pk])
        self.assertContains(self.client.get(index, {"number": "а-001"}), "Акт.pdf")
        self.assertNotContains(self.client.get(index, {"number": "missing"}), "Акт.pdf")
        self.client.logout()
        self.assertEqual(self.client.get(url).status_code, 302)
        self.client.force_login(self.actor)
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertIn("attachment;", response.headers["Content-Disposition"])
        self.assertEqual(response.headers["Content-Type"], "application/octet-stream")
        self.assertEqual(b"".join(response.streaming_content), CONTENT)
        response.close()
        target = self.archive / document.relative_path
        target.chmod(0o600)
        target.write_bytes(b"x" * len(CONTENT))
        with self.assertLogs("documents.views", level="ERROR"):
            self.assertEqual(self.client.get(url).status_code, 503)

    def test_document_constraints_are_enforced_by_postgresql(self):
        document = self.upload()
        for invalid in (
            {"original_filename": "folder/file.pdf"},
            {"size_bytes": 0}, {"sha256": "incorrect"},
            {"period_end": None},
        ):
            with self.assertRaises(IntegrityError), transaction.atomic():
                Document.objects.filter(pk=document.pk).update(**invalid)
        second = self.upload(confirm_duplicate=True)
        with self.assertRaises(IntegrityError), transaction.atomic():
            Document.objects.filter(pk=second.pk).update(relative_path=document.relative_path.upper())
