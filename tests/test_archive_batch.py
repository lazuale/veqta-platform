from concurrent.futures import ThreadPoolExecutor
from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from unittest.mock import patch
from uuid import uuid4

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import IntegrityError, connections, transaction
from django.test import TransactionTestCase
from django.urls import reverse
from django.utils import timezone

from directories.models import Direction, DocumentType, Operation, Organization, Site
from documents import batch, services
from documents.models import (
    ArchiveBatch,
    ArchiveOperation,
    ArchiveState,
    AttachmentReceipt,
    Document,
)
from work import services as work_services
from work.models import EventKind, Work, WorkDocument, WorkStatus


class ArchiveBatchTests(TransactionTestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.archive = Path(temporary.name) / "archive"
        self.staging = Path(temporary.name) / "staging"
        self.archive.mkdir()
        self.staging.mkdir(mode=0o700)
        self.enterContext(self.settings(ARCHIVE_ROOT=self.archive, ARCHIVE_STAGING_ROOT=self.staging))
        self.actor = get_user_model().objects.create_user(username="batch-employee")
        self.direction = Direction.objects.create(code="batch", name="Групповая проверка")
        self.operation = Operation.objects.create(code="batch", name="Получение")
        self.kind = DocumentType.objects.create(code="batch", name="Акт")
        self.organizations = [
            Organization.objects.create(code=f"batch_org_{i}", name=f"Организация {i}") for i in (1, 2)
        ]
        self.sites = [Site.objects.create(code=f"batch_site_{i}", name=f"Участок {i}") for i in (1, 2)]
        self.key = uuid4()
        self.url = reverse("work:register")
        self.client.force_login(self.actor)

    def form(self, rows=(), *, key=None, completed=False):
        data = {
            "command_key": key or self.key,
            "direction": self.direction.pk, "operation": self.operation.pk,
            "assignee": self.actor.pk, "priority": 1, "subject": "Сверка",
            "organizations": [item.pk for item in self.organizations],
            "sites": [item.pk for item in self.sites],
            "period_start": "2026-01-01", "period_end": "2026-01-31",
            "originals-TOTAL_FORMS": len(rows), "originals-INITIAL_FORMS": 0,
        }
        if completed:
            data.update(already_completed="on", result="Работа выполнена", completed_on=timezone.localdate())
        for index, (row_key, name, content, overrides) in enumerate(rows):
            fields = {
                "command_key": row_key, "original": SimpleUploadedFile(name, content),
                "role": "basis", "document_type": self.kind.pk, **overrides,
            }
            data.update({f"originals-{index}-{name}": value for name, value in fields.items()})
        return data

    def result_url(self, key=None):
        return reverse("documents:batch", args=[key or self.key])

    def item_action(self, row, action, **data):
        return self.client.post(self.result_url(), {"item": row[0], "action": action, **data})

    def test_work_only_and_blank_optional_row(self):
        data = self.form()
        data["originals-TOTAL_FORMS"] = 1
        data["originals-0-command_key"] = uuid4()
        data["originals-0-role"] = "material"
        response = self.client.post(self.url, data)
        work = Work.objects.get()
        self.assertRedirects(response, reverse("work:detail", args=[work.pk]))
        self.assertFalse(ArchiveBatch.objects.exists())
        self.assertFalse(Document.objects.exists())

    def test_registered_originals_keep_individual_context_and_survive_lost_response(self):
        registration = [
            (uuid4(), "one.pdf", b"first", {}),
            (uuid4(), "two.pdf", b"second", {
                "subject": "Индивидуальный предмет", "number": "002", "role": "result",
                "own_sites": "on", "sites": [self.sites[0].pk], "own_period": "on",
            }),
        ]
        self.assertEqual(self.client.post(self.url, self.form(registration)).status_code, 302)
        # Re-submit original request after the first response is lost, in a different order.
        response = self.client.post(self.url, self.form(registration[::-1]))
        self.assertRedirects(response, self.result_url())
        work = Work.objects.get()
        first, second = [Document.objects.get(original_filename=name) for name in ("one.pdf", "two.pdf")]
        self.assertEqual(list(first.organizations.all()), self.organizations)
        self.assertEqual(list(first.sites.all()), self.sites)
        self.assertEqual(first.period_start, date(2026, 1, 1))
        self.assertEqual((self.archive / first.relative_path).read_bytes(), b"first")
        self.assertEqual(second.subject, "Индивидуальный предмет")
        self.assertEqual(second.number, "002")
        self.assertEqual(list(second.organizations.all()), self.organizations)
        self.assertEqual(list(second.sites.all()), self.sites[:1])
        self.assertIsNone(second.period_start)
        self.assertEqual(work.document_links.get(document=second).role, "result")
        self.assertEqual(work.document_links.count(), 2)
        self.assertEqual(ArchiveOperation.objects.count(), 2)
        self.assertEqual(ArchiveBatch.objects.filter(work=work).count(), 1)
        self.assertFalse(ArchiveBatch.objects.get(work=work).active)
        changed = [(registration[0][0], "one.pdf", b"changed", {}), registration[1]]
        response = self.client.post(self.url, self.form(changed))
        self.assertContains(response, "Ключ регистрации уже использован")
        self.assertEqual(Document.objects.count(), 2)

    def test_duplicate_decisions_are_individual_across_existing_and_in_batch_originals(self):
        existing_row = (uuid4(), "existing.pdf", b"already stored", {})
        other_key = uuid4()
        self.assertEqual(self.client.post(self.url, self.form([existing_row], key=other_key)).status_code, 302)
        a = (uuid4(), "a.pdf", b"new common bytes", {})
        b = (uuid4(), "b.pdf", b"new common bytes", {})
        c = (uuid4(), "c.pdf", b"already stored", {"role": "material"})
        self.assertRedirects(self.client.post(self.url, self.form([a, b, c])), self.result_url())
        result = self.client.get(self.result_url())
        self.assertContains(result, "Оригинал с тем же содержимым", count=2)
        self.assertEqual(Document.objects.count(), 2)
        original = Document.objects.get(original_filename="existing.pdf")
        self.assertRedirects(self.item_action(c, "reuse", reuse=original.pk), self.result_url())
        self.assertRedirects(self.item_action(
            b, "retry", original=SimpleUploadedFile("b.pdf", b"new common bytes"), confirm="on",
        ), self.result_url())
        work = ArchiveBatch.objects.get(pk=self.key).work
        self.assertEqual(Work.objects.count(), 2)
        self.assertEqual(Document.objects.count(), 3)
        self.assertEqual(work.document_links.get(document=original).role, "material")
        a_file, b_file = [Document.objects.get(original_filename=name) for name in ("a.pdf", "b.pdf")]
        self.assertEqual(a_file.sha256, b_file.sha256)
        self.assertNotEqual(a_file.relative_path, b_file.relative_path)
        self.assertEqual(self.client.get(self.result_url()).status_code, 200)

    def test_partial_publication_retries_missing_item_without_reuploading_confirmed_original(self):
        one = (uuid4(), "one.pdf", b"complete", {})
        two = (uuid4(), "two.pdf", b"interrupted", {})
        publish = services.storage.published_original

        def interrupted(archive, staging, operation):
            if operation.payload["data"]["original_filename"] == "two.pdf":
                raise OSError("filesystem error")
            return publish(archive, staging, operation)

        with (
            patch("documents.storage.published_original", side_effect=interrupted),
            self.assertLogs("documents.batch", level="ERROR"),
        ):
            self.assertRedirects(self.client.post(self.url, self.form([one, two], completed=True)), self.result_url())
        registration = ArchiveBatch.objects.get(pk=self.key)
        work = registration.work
        self.assertEqual(work.status, WorkStatus.OPEN)
        self.assertEqual(Document.objects.count(), 1)
        self.assertEqual(ArchiveOperation.objects.get(state=ArchiveState.PENDING).work_id, work.pk)
        with self.assertRaises(ValidationError):
            work_services.act(
                self.actor, work.pk, uuid4(), work.revision, EventKind.COMPLETED,
                text="Конкурирующий результат", completed_on=timezone.localdate(),
            )
        # The pending original already has a verified staged file. No multipart upload is needed.
        self.assertRedirects(self.item_action(two, "retry"), self.result_url())
        work.refresh_from_db()
        self.assertEqual(work.status, WorkStatus.COMPLETED)
        self.assertEqual(work.events.get(kind=EventKind.COMPLETED).text, "Работа выполнена")
        self.assertEqual(Work.objects.count(), 1)
        self.assertEqual(WorkDocument.objects.count(), 2)
        self.assertEqual(Document.objects.count(), 2)
        self.assertRedirects(self.item_action(two, "retry"), self.result_url())
        changed_retry = self.item_action(
            two, "retry", original=SimpleUploadedFile("two.pdf", b"different"),
        )
        self.assertContains(changed_retry, "Выберите исходный файл", status_code=409)
        self.assertEqual(Document.objects.count(), 2)

    def test_existing_work_group_and_explicit_exclusion_preserve_confirmed_original(self):
        work = Work.objects.create(
            direction=self.direction, operation=self.operation, created_by=self.actor,
            assignee=self.actor, subject="Существующая работа",
        )
        one = (uuid4(), "one.pdf", b"identical", {})
        two = (uuid4(), "two.pdf", b"identical", {})
        url = reverse("documents:register_batch", args=[work.pk])
        self.assertRedirects(self.client.post(url, self.form([one, two])), self.result_url())
        self.assertEqual(work.archive_batches.get().pk, self.key)
        self.assertRedirects(self.item_action(two, "discard"), self.result_url())
        self.assertEqual(Work.objects.count(), 1)
        self.assertEqual(work.document_links.count(), 1)
        self.assertEqual(Document.objects.get().original_filename, "one.pdf")
        self.assertFalse(work.archive_batches.get().active)
        work.refresh_from_db()
        self.assertEqual(work.status, WorkStatus.OPEN)

    def test_limits_reject_entire_request_before_registration(self):
        self.assertEqual(settings.ARCHIVE_BATCH_MAX_FILES, 20)
        self.assertEqual(settings.ARCHIVE_BATCH_MAX_BYTES, 250 * 1024 * 1024)
        self.assertEqual(settings.ARCHIVE_MAX_UPLOAD_BYTES, 100 * 1024 * 1024)
        rows = [(uuid4(), f"{i}.pdf", b"payload", {}) for i in range(21)]
        self.assertEqual(self.client.post(self.url, self.form(rows)).status_code, 400)
        with self.settings(ARCHIVE_BATCH_MAX_BYTES=13):
            response = self.client.post(self.url, self.form(rows[:2]))
            self.assertContains(response, "Суммарный размер оригиналов")
        with self.settings(ARCHIVE_MAX_UPLOAD_BYTES=6):
            response = self.client.post(self.url, self.form(rows[:1]))
            self.assertContains(response, "Файл превышает максимальный размер")
        self.assertFalse(Work.objects.exists())
        self.assertFalse(ArchiveOperation.objects.exists())

    def test_closure_attempt_on_another_connection_during_publication(self):
        item = (uuid4(), "one.pdf", b"original", {})
        started, release = Event(), Event()
        publish = services.storage.published_original

        def pause(archive, staging, operation):
            started.set()
            if not release.wait(10):
                raise TimeoutError("test closure attempt did not finish")
            return publish(archive, staging, operation)

        def create():
            try:
                return batch.submit(
                    self.actor, self.key,
                    [(item[0], {"document_type_id": self.kind.pk, "role": "result", "number": "",
                                "identifiers": []}, SimpleUploadedFile(item[1], item[2]))],
                    work_id=work.pk,
                )
            finally:
                connections.close_all()

        work = Work.objects.create(
            direction=self.direction, operation=self.operation, created_by=self.actor,
            assignee=self.actor,
        )
        with ThreadPoolExecutor(max_workers=1) as pool, patch("documents.storage.published_original", side_effect=pause):
            future = pool.submit(create)
            try:
                self.assertTrue(started.wait(10))
                with self.assertRaises(ValidationError):
                    work_services.act(
                        self.actor, work.pk, uuid4(), work.revision, EventKind.COMPLETED,
                        text="Параллельное завершение", completed_on=timezone.localdate(),
                    )
            finally:
                release.set()
            future.result(timeout=10)
        self.assertEqual(WorkDocument.objects.count(), 1)
        self.assertFalse(ArchiveBatch.objects.get().active)

    def test_duplicate_attachment_consumes_key_without_duplicate_history(self):
        row = (uuid4(), "one.pdf", b"original", {})
        self.assertEqual(self.client.post(self.url, self.form([row])).status_code, 302)
        work, document = Work.objects.get(), Document.objects.get()
        key = uuid4()
        for _ in range(2):
            services.attach(self.actor, work.pk, document.pk, key, "basis")
        self.assertEqual(AttachmentReceipt.objects.get(pk=key).role, "basis")
        with self.assertRaises(services.ArchiveConflict):
            services.attach(self.actor, work.pk, document.pk, key, "result")
        self.assertEqual(work.events.filter(kind=EventKind.DOCUMENT_ATTACHED).count(), 1)
        with self.assertRaises(IntegrityError), transaction.atomic():
            ArchiveBatch.objects.filter(work=work).update(active=True)
            ArchiveBatch.objects.create(id=uuid4(), work=work, actor=self.actor, payload={})
