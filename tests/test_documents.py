from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import date
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from unittest.mock import patch
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.db import IntegrityError, connection, connections, transaction
from django.db.models.deletion import ProtectedError
from django.test import TransactionTestCase
from django.urls import reverse
from django.utils import timezone

from directories.models import Direction, DocumentType, Operation, Organization, Site
from documents import corrections, links, services, storage
from documents.models import ArchiveKind, ArchiveOperation, ArchiveState, Document
from work import services as work_services
from work.models import EventKind, Work, WorkDocument, WorkEventDocument, WorkStatus

CONTENT = b"original document\n"


class ArchiveFixture:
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
        document = services.register(
            self.actor, self.work.pk, key or uuid4(), self.data(**overrides),
            SimpleUploadedFile("Акт.pdf", content),
        )
        self.work.refresh_from_db()
        return document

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


class ArchiveTests(ArchiveFixture, TransactionTestCase):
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
        revision = another.revision
        self.assertRedirects(
            self.client.post(url, {"command_key": key, "role": "material", "revision": revision}),
            reverse("work:detail", args=[another.pk]),
        )
        self.assertEqual(self.client.post(url, {"command_key": key, "role": "material", "revision": revision}).status_code, 409)
        another.refresh_from_db()
        self.assertRedirects(
            self.client.post(url, {"command_key": uuid4(), "role": "material", "revision": another.revision}),
            reverse("work:detail", args=[another.pk]),
        )
        self.assertEqual(self.client.post(url, {"command_key": key, "role": "result", "revision": another.revision}).status_code, 409)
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

        def try_close():
            try:
                work_services.act(
                    self.actor, self.work.pk, uuid4(), self.work.revision, EventKind.COMPLETED,
                    text="Выполнено", completed_on=timezone.localdate(),
                )
            finally:
                connections.close_all()

        def close_then_commit(receipt):
            with ThreadPoolExecutor(max_workers=1) as pool, self.assertRaises(ValidationError):
                pool.submit(try_close).result(timeout=10)
            raise RuntimeError("interruption before commit")

        with (
            patch("documents.services.commit_document", side_effect=close_then_commit),
            self.assertRaisesMessage(RuntimeError, "interruption before commit"),
        ):
            self.upload(key)
        self.work.refresh_from_db()
        self.assertEqual(self.work.status, WorkStatus.OPEN)
        self.assertFalse(Document.objects.exists())
        self.assertEqual(ArchiveOperation.objects.get(pk=key).state, ArchiveState.PENDING)
        self.assertEqual(services.recover(key), ArchiveState.DONE)
        self.work.refresh_from_db()
        work_services.act(
            self.actor, self.work.pk, uuid4(), self.work.revision, EventKind.COMPLETED,
            text="Выполнено", completed_on=timezone.localdate(),
        )
        self.assertEqual(self.upload(key).pk, Document.objects.get().pk)
        with self.assertRaises(services.ArchiveConflict):
            self.upload(content=b"new ordinary file")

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


class ArchiveCorrectionTests(ArchiveFixture, TransactionTestCase):
    def correction_data(self, document, **changes):
        return {**corrections.current_values(document), **changes}

    def form_correction(self, key, document, **changes):
        data = self.correction_data(document, **changes)
        direction = data.pop("direction_id")
        document_type = data.pop("document_type_id")
        return {
            **{name: value if value is not None else "" for name, value in data.items()},
            "direction": direction, "document_type": document_type,
            "identifiers": "\n".join(data["identifiers"]), "command_key": key,
            "revision": document.revision, "reason": "Сверено с исходником",
        }

    def move(self, document, key, data, target=None):
        target = target or corrections.proposed_path(document, key, data, corrections.classifiers(data))
        corrections.correct(
            self.actor, document.pk, key, document.revision, data, "Уточнён архивный период",
            target=target,
        )
        return target

    def close(self, *, cancel=False):
        kind = EventKind.CANCELLED if cancel else EventKind.COMPLETED
        work_services.act(
            self.actor, self.work.pk, uuid4(), self.work.revision, kind,
            text="Исходный результат", completed_on=None if cancel else timezone.localdate(),
            cancellation_kind="unnecessary" if cancel else "",
        )
        self.work.refresh_from_db()
        return self.work.events.get(kind=kind)

    def test_metadata_history_immutable_fields_and_independent_work(self):
        document = self.upload()
        old_direction = document.direction
        changed_direction = Direction.objects.create(code="different", name="Новое направление")
        url = reverse("documents:correct", args=[document.pk])
        key = uuid4()
        form = self.form_correction(
            key, document, direction_id=changed_direction.pk, number="А-002",
            identifiers=["А-002"], organizations=[self.organizations[0].pk], sites=[],
        )
        self.assertEqual(self.client.post(url, form).status_code, 302)
        self.assertEqual(self.client.post(url, form).status_code, 302)
        corrected = Document.objects.get(pk=document.pk)
        for field in ("registered_by_id", "registered_at", "original_filename", "size_bytes", "sha256", "relative_path"):
            self.assertEqual(getattr(corrected, field), getattr(document, field))
        self.assertEqual((self.archive / corrected.relative_path).read_bytes(), CONTENT)
        event = corrected.events.get()
        self.assertEqual(event.details["changes"]["direction"], {
            "old": {"id": old_direction.pk, "name": old_direction.name},
            "new": {"id": changed_direction.pk, "name": changed_direction.name},
        })
        self.assertEqual(event.details["changes"]["identifiers"], {"old": ["А-001"], "new": ["А-002"]})
        changed_direction.name = "Переименовано после исправления"
        changed_direction.save(update_fields=["name"])
        self.assertContains(self.client.get(reverse("documents:detail", args=[document.pk])), "Новое направление")
        self.work.refresh_from_db()
        self.assertEqual(self.work.direction_id, old_direction.pk)
        self.assertEqual(self.work.organizations.count(), 2)
        self.assertEqual(self.work.events.count(), 1)
        self.assertEqual(self.client.post(url, {**form, "command_key": uuid4()}).status_code, 409)
        self.assertEqual(self.client.post(url, {**form, "number": "другой запрос"}).status_code, 409)

    def test_noop_replay_remains_idempotent_after_subsequent_correction(self):
        document = self.upload()
        data = self.correction_data(document)
        key = uuid4()
        corrections.correct(self.actor, document.pk, key, 1, data, "Проверка")
        self.assertFalse(document.events.exists())
        corrections.correct(self.actor, document.pk, uuid4(), 1, {**data, "number": "2"}, "Исправление")
        corrections.correct(self.actor, document.pk, key, 1, data, "Проверка")
        with self.assertRaises(services.ArchiveConflict):
            corrections.correct(self.actor, document.pk, key, 1, {**data, "number": "3"}, "Проверка")
        document.refresh_from_db()
        self.assertEqual((document.revision, document.number), (2, "2"))
        self.assertEqual(document.events.count(), 1)

    def test_permissions_and_retaining_inactive_classifiers(self):
        document = self.upload()
        employee = get_user_model().objects.create_user(username="other-employee")
        self.direction.is_active = False
        self.direction.save(update_fields=["is_active"])
        inactive = Direction.objects.create(code="inactive", name="Неактивно", is_active=False)
        url = reverse("documents:correct", args=[document.pk])
        self.client.force_login(employee)
        values = self.form_correction(uuid4(), document, number="Новый номер")
        self.assertEqual(self.client.post(url, values).status_code, 403)
        employee.user_permissions.add(Permission.objects.get(codename="correct_document"))
        self.assertEqual(self.client.post(url, values).status_code, 302)
        document.refresh_from_db()
        with self.assertRaises(ValidationError):
            corrections.correct(
                employee, document.pk, uuid4(), document.revision,
                self.correction_data(document, direction_id=inactive.pk), "Проверка",
            )
        self.assertEqual(document.revision, 2)

    def test_preview_move_replay_and_second_move_across_year(self):
        document = self.upload(
            period_start=date(2025, 12, 27), period_end=date(2026, 1, 5),
        )
        self.assertIn("/2026/", document.relative_path)
        self.assertNotIn("/2026/01/", document.relative_path)
        url = reverse("documents:correct", args=[document.pk])
        old_path = self.archive / document.relative_path
        inode = old_path.stat().st_ino
        key = uuid4()
        data = self.form_correction(
            key, document, period_start=date(2026, 12, 30), period_end=date(2027, 1, 5),
        )
        preview = self.client.post(url, {**data, "action": "preview"})
        target = preview.context["target"]
        self.assertContains(preview, target)
        self.assertIn("/2027/", target)
        self.assertFalse(ArchiveOperation.objects.filter(pk=key).exists())
        self.assertEqual(self.client.post(url, {**data, "action": "move", "target_path": "wrong.pdf"}).status_code, 409)
        for _ in range(2):
            self.assertEqual(self.client.post(url, {**data, "action": "move", "target_path": target}).status_code, 302)
        self.assertFalse(old_path.exists())
        self.assertEqual((self.archive / target).stat().st_ino, inode)
        document.refresh_from_db()
        self.assertEqual((document.relative_path, document.revision), (target, 2))
        second = self.move(document, uuid4(), self.correction_data(
            document, period_start=date(2027, 2, 1), period_end=date(2027, 2, 3),
        ))
        self.assertIn("/2027/02/", second)
        self.assertEqual(document.events.count(), 2)
        self.assertEqual(document.archive_operations.filter(kind=ArchiveKind.MOVE, state=ArchiveState.DONE).count(), 2)

    def test_recover_move_after_intent_and_after_physical_publication(self):
        document = self.upload()
        old = self.archive / document.relative_path
        key = uuid4()
        data = self.correction_data(document, organizations=[])
        with patch("documents.storage.moved_original", side_effect=OSError("before link")), self.assertRaises(OSError):
            self.move(document, key, data)
        operation = ArchiveOperation.objects.get(pk=key)
        target = self.archive / operation.target_path
        self.assertTrue(old.exists())
        self.assertFalse(target.exists())
        with patch("documents.corrections.commit_move", side_effect=RuntimeError("DB rollback")), self.assertRaises(RuntimeError):
            services.recover(key)
        document.refresh_from_db()
        self.assertEqual(document.relative_path, operation.source_path)
        self.assertTrue(old.samefile(target))
        self.assertFalse(document.events.exists())
        call_command("reconcile_archive", str(key), stdout=StringIO())
        self.assertFalse(old.exists())
        self.assertEqual(target.read_bytes(), CONTENT)
        self.assertEqual(services.recover(key), ArchiveState.DONE)
        self.assertEqual(document.events.count(), 1)

    def test_recover_move_after_commit_and_after_previous_unlink(self):
        document = self.upload()
        key = uuid4()
        with (
            patch("documents.storage.clean_previous_path", side_effect=OSError("cleanup interrupted")),
            self.assertLogs("documents.corrections", level="ERROR"),
        ):
            self.move(document, key, self.correction_data(document, organizations=[]))
        operation = ArchiveOperation.objects.get(pk=key)
        old, target = self.archive / operation.source_path, self.archive / operation.target_path
        document.refresh_from_db()
        self.assertEqual(document.relative_path, operation.target_path)
        self.assertTrue(old.samefile(target))
        with (
            patch("documents.corrections.ArchiveOperation.objects.filter", side_effect=RuntimeError("DB unavailable")),
            storage.archive_directory() as archive, self.assertRaises(RuntimeError),
        ):
            corrections.finish_move(operation, archive)
        self.assertFalse(old.exists())
        replacement = target.with_name("same-content.pdf")
        replacement.write_bytes(CONTENT)
        replacement.replace(target)
        with self.assertRaises(storage.ArchiveError):
            services.recover(key)
        self.assertEqual(target.read_bytes(), CONTENT)
        operation.refresh_from_db()
        self.assertEqual(operation.state, ArchiveState.COMMITTED)

    def test_move_recovery_finishes_when_cleanup_already_unlinked_previous_path(self):
        document = self.upload()
        key = uuid4()
        with (
            patch("documents.storage.clean_previous_path", side_effect=OSError("cleanup interrupted")),
            self.assertLogs("documents.corrections", level="ERROR"),
        ):
            self.move(document, key, self.correction_data(document, organizations=[]))
        operation = ArchiveOperation.objects.get(pk=key)
        with storage.archive_directory() as archive:
            storage.clean_previous_path(archive, operation)
        self.assertEqual(services.recover(key), ArchiveState.DONE)
        self.assertEqual((self.archive / operation.target_path).read_bytes(), CONTENT)

    def test_foreign_target_and_damaged_source_are_preserved(self):
        document = self.upload()
        key = uuid4()
        source = self.archive / document.relative_path
        data = self.correction_data(document, organizations=[])
        with patch("documents.storage.moved_original", side_effect=OSError("before link")), self.assertRaises(OSError):
            self.move(document, key, data)
        target = self.archive / ArchiveOperation.objects.get(pk=key).target_path
        target.parent.mkdir(parents=True)
        target.write_bytes(CONTENT)
        foreign_inode = target.stat().st_ino
        with self.assertRaises(storage.ArchiveError):
            services.recover(key)
        self.assertEqual(target.stat().st_ino, foreign_inode)
        self.assertFalse(source.samefile(target))
        target.unlink()
        source.chmod(0o600)
        source.write_bytes(b"x" * len(CONTENT))
        with self.assertRaises(storage.ArchiveError):
            services.recover(key)
        self.assertTrue(source.exists())
        self.assertFalse(target.exists())
        self.assertFalse(document.events.exists())

    def test_concurrent_move_reservation_excludes_second_move_and_metadata_correction(self):
        document = self.upload()
        key = uuid4()
        held, continue_move = Event(), Event()
        real_move = storage.moved_original
        data = self.correction_data(document, organizations=[])

        @contextmanager
        def held_move(archive, operation, *, source_ready):
            held.set()
            if not continue_move.wait(10):
                raise TimeoutError("Concurrent correction did not finish")
            with real_move(archive, operation, source_ready=source_ready) as identity:
                yield identity

        def worker():
            try:
                self.move(document, key, data)
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=1) as pool, patch("documents.storage.moved_original", side_effect=held_move):
            task = pool.submit(worker)
            try:
                self.assertTrue(held.wait(10))
                with self.assertRaises(services.ArchiveConflict):
                    self.move(document, uuid4(), data)
                with self.assertRaises(services.ArchiveConflict):
                    corrections.correct(self.actor, document.pk, uuid4(), 1, {**data, "number": "2"}, "Проверка")
                self.assertEqual(Document.objects.get(pk=document.pk).relative_path, document.relative_path)
            finally:
                continue_move.set()
            task.result(timeout=10)
        self.assertEqual(document.events.count(), 1)

    def test_download_retries_current_path_when_move_finishes_before_open(self):
        document = self.upload()
        old = document.relative_path
        data = self.correction_data(document, organizations=[])
        open_file = storage.registered_file

        def move_then_open(current):
            if current.relative_path == old:
                self.move(document, uuid4(), data)
            return open_file(current)

        with patch("documents.storage.registered_file", side_effect=move_then_open):
            response = self.client.get(reverse("documents:download", args=[document.pk]))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(b"".join(response.streaming_content), CONTENT)
        response.close()

    def test_link_correction_keeps_history_and_always_leaves_a_live_link(self):
        document = self.upload()
        current = document.work_links.get()
        target = self.make_work()
        services.attach(self.actor, target.pk, document.pk, uuid4(), "material", revision=target.revision)
        url = reverse("documents:correct_link", args=[self.work.pk, current.pk, document.pk])
        data = {"target": target.pk, "role": "material", "command_key": uuid4(), "reason": "Неверная работа"}
        for _ in range(2):
            self.assertEqual(self.client.post(url, data).status_code, 302)
        self.assertEqual(document.work_links.get().work_id, target.pk)
        before = self.work.events.get(kind=EventKind.DOCUMENT_ATTACHED)
        self.assertEqual(before.document_links.get().document_id, document.pk)
        corrected = self.work.events.get(kind=EventKind.DOCUMENT_DETACHED)
        self.assertEqual(corrected.details["link_change"]["old"]["role"], "basis")
        self.assertEqual(corrected.details["link_change"]["new"]["work"], target.pk)
        live = document.work_links.get()
        links.correct_link(self.actor, target.pk, document.pk, live.pk, target.pk, "basis", uuid4(), "Уточнена роль")
        self.assertEqual(document.work_links.get().role, "basis")
        self.assertEqual(WorkEventDocument.objects.filter(document=document).count(), 4)

    def test_historical_material_preserves_completed_result_and_is_available_to_employee(self):
        original = self.upload()
        closed = self.close()
        fields = ("status", "completed_on", "closed_at", "closed_by_id")
        revision = self.work.revision
        snapshot = [getattr(self.work, field) for field in fields]
        self.client.force_login(get_user_model().objects.create_user(username="ordinary-employee"))
        url = reverse("documents:historical_register", args=[self.work.pk])
        data = self.form_data(uuid4(), role="material")
        data.update(note="Получен после закрытия", original=SimpleUploadedFile("Дополнение.pdf", b"new"))
        self.assertEqual(self.client.post(url, data).status_code, 302)
        url = reverse("documents:historical_attach", args=[self.work.pk, original.pk])
        form = {"command_key": uuid4(), "note": "Связанный оригинал из архива"}
        for _ in range(2):
            self.assertEqual(self.client.post(url, form).status_code, 302)
        self.work.refresh_from_db()
        self.assertEqual([getattr(self.work, field) for field in fields], snapshot)
        self.assertEqual(self.work.revision, revision + 2)
        closed.refresh_from_db()
        self.assertEqual(closed.text, "Исходный результат")
        self.assertFalse(closed.document_links.exists())
        historical = self.work.events.filter(kind=EventKind.DOCUMENT_HISTORICAL)
        self.assertEqual(historical.count(), 2)
        self.assertEqual(set(historical.values_list("details__role", flat=True)), {"material"})

    def test_historical_intent_recovers_on_cancelled_work_and_prevents_reopening_mid_publication(self):
        self.close(cancel=True)
        key = uuid4()
        with patch("documents.services.record_link", side_effect=RuntimeError("DB rollback")), self.assertRaises(RuntimeError):
            services.register(
                self.actor, self.work.pk, key, self.data(role="material"),
                SimpleUploadedFile("Дополнение.pdf", CONTENT), note="Дополнение к отменённой работе",
            )
        with self.assertRaises(ValidationError):
            work_services.act(
                self.actor, self.work.pk, uuid4(), self.work.revision, EventKind.REOPENED, text="Проверка",
            )
        self.assertEqual(services.recover(key), ArchiveState.DONE)
        self.assertEqual(self.work.events.get(kind=EventKind.DOCUMENT_HISTORICAL).text, "Дополнение к отменённой работе")
        historical = self.work.document_links.get()
        with self.assertRaises(services.ArchiveConflict):
            links.correct_link(
                self.actor, self.work.pk, historical.document_id, historical.pk,
                self.make_work().pk, "material", uuid4(), "Проверка истории",
            )
        self.work.refresh_from_db()
        self.assertEqual(self.work.status, WorkStatus.CANCELLED)

    def test_staging_diagnostics_and_safe_recovery_for_legacy_closed_publication(self):
        key = uuid4()
        operation = self.interrupted(key)
        self.work.status = WorkStatus.COMPLETED
        self.work.closed_at = timezone.now()
        self.work.closed_by = self.actor
        self.work.completed_on = timezone.localdate()
        self.work.save()
        self.assertEqual(services.recover(key), ArchiveState.ABORTED)
        self.assertFalse((self.archive / operation.target_path).exists())
        self.assertEqual((self.staging / key.hex).read_bytes(), CONTENT)
        output = StringIO()
        call_command("reconcile_archive", staging=True, stdout=output)
        self.assertIn(key.hex, output.getvalue())
        self.assertTrue((self.staging / key.hex).exists())

    def test_move_recovery_rejects_replaced_source_and_target_with_identical_bytes(self):
        document = self.upload()
        key = uuid4()
        with (
            patch("documents.corrections.commit_move", side_effect=RuntimeError("DB rollback")),
            self.assertRaises(RuntimeError),
        ):
            self.move(document, key, self.correction_data(document, organizations=[]))
        operation = ArchiveOperation.objects.get(pk=key)
        source = self.archive / operation.source_path
        target = self.archive / operation.target_path
        self.assertTrue(source.samefile(target))
        witness = source.with_name("previous-inode.pdf")
        source.rename(witness)
        target.unlink()
        source.write_bytes(CONTENT)
        target.hardlink_to(source)
        with self.assertRaises(storage.ArchiveError):
            services.recover(key)
        self.assertTrue(source.samefile(target))
        self.assertEqual(witness.read_bytes(), CONTENT)
        self.assertFalse(document.events.exists())

    def test_publication_and_correction_form_replay_survive_inactive_reclassified_direction(self):
        publication_key = uuid4()
        self.assertEqual(self.client.post(self.upload_url(), self.form_data(publication_key)).status_code, 302)
        document = Document.objects.get()
        url = reverse("documents:correct", args=[document.pk])
        noop = self.form_correction(uuid4(), document)
        self.assertEqual(self.client.post(url, noop).status_code, 302)
        new_direction = Direction.objects.create(code="reclassified", name="Уточнённое направление")
        self.assertEqual(self.client.post(
            url, self.form_correction(uuid4(), document, direction_id=new_direction.pk),
        ).status_code, 302)
        self.direction.is_active = False
        self.direction.save(update_fields=["is_active"])
        self.assertEqual(self.client.post(url, noop).status_code, 302)
        self.assertEqual(self.client.post(self.upload_url(), self.form_data(publication_key)).status_code, 302)
        self.assertEqual(Document.objects.count(), 1)
        self.assertEqual(document.events.count(), 1)
