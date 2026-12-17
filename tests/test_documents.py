from concurrent.futures import ThreadPoolExecutor
from datetime import date
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier, Event
from unittest.mock import patch
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.db import IntegrityError, OperationalError, connection, connections, transaction
from django.db.models.deletion import ProtectedError
from django.test import TransactionTestCase
from django.urls import NoReverseMatch, reverse
from django.utils import timezone

from directories.models import Direction, DocumentType, Operation, Organization, Site
from documents import corrections, links, services, storage
from documents.forms import CorrectionForm
from documents.models import (
    ArchiveOperation,
    ArchiveState,
    Document,
    DocumentEvent,
    DocumentEventKind,
)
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
        self.enterContext(
            self.settings(ARCHIVE_ROOT=self.archive, ARCHIVE_STAGING_ROOT=self.staging)
        )

        self.actor = get_user_model().objects.create_user(username="employee")
        self.direction = Direction.objects.create(code="archive_test", name="Архив")
        self.operation = Operation.objects.create(code="archive_test", name="Проверка")
        self.document_type = DocumentType.objects.create(code="archive_test", name="Акт")
        self.organizations = [
            Organization.objects.create(code=f"org_{index}", name=f"Организация {index}")
            for index in (1, 2)
        ]
        self.sites = [
            Site.objects.create(code=f"site_{index}", name=f"Участок {index}") for index in (1, 2)
        ]
        self.period_start = date(2026, 11, 1)
        self.period_end = date(2026, 11, 30)
        self.work = self.make_work()
        self.work.organizations.set(self.organizations)
        self.work.sites.set(self.sites)
        self.client.force_login(self.actor)

    def make_work(self):
        return Work.objects.create(
            direction=self.direction,
            operation=self.operation,
            created_by=self.actor,
            assignee=self.actor,
            subject="Проверка оригинала",
            period_start=self.period_start,
            period_end=self.period_end,
        )

    def data(self, **overrides):
        return {
            "direction_id": self.direction.pk,
            "document_type_id": self.document_type.pk,
            "organizations": [item.pk for item in self.organizations],
            "sites": [item.pk for item in self.sites],
            "period_start": self.period_start,
            "period_end": self.period_end,
            "document_date": None,
            "subject": self.work.subject,
            "number": "А-001",
            "role": "basis",
            "identifiers": ["А-001"],
            "confirm_duplicate": False,
            **overrides,
        }

    def upload(self, key=None, *, content=CONTENT, **overrides):
        document = services.register(
            self.actor,
            self.work.pk,
            key or uuid4(),
            self.data(**overrides),
            SimpleUploadedFile("Акт.pdf", content),
        )
        self.work.refresh_from_db()
        return document

    def upload_url(self):
        return reverse("documents:register_originals", args=[self.work.pk])

    def form_data(self, key, **overrides):
        data = self.historical_form_data(key, **overrides)
        context = ("direction", "organizations", "sites", "period_start", "period_end", "subject")
        for field in context:
            if field not in overrides and f"{field}_id" not in overrides:
                data.pop(field)
        return {
            "originals-TOTAL_FORMS": 1,
            "originals-INITIAL_FORMS": 0,
            **{f"originals-0-{name}": value for name, value in data.items()},
        }

    def historical_form_data(self, key, **overrides):
        data = self.data(**overrides)
        data["direction"] = data.pop("direction_id")
        data["document_type"] = data.pop("document_type_id")
        data["identifiers"] = "\n".join(data["identifiers"])
        data.pop("document_date")
        return {
            **data,
            "command_key": str(key),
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
                patch(
                    "documents.storage.clean_staging", side_effect=OSError("cleanup interrupted")
                ),
                self.assertLogs("documents.services", level="ERROR"),
            ):
                self.upload(key)
        return ArchiveOperation.objects.get(pk=key)


class ArchiveTests(ArchiveFixture, TransactionTestCase):
    def test_removed_registration_route_has_no_alias(self):
        with self.assertRaises(NoReverseMatch):
            reverse("documents:register", args=[self.work.pk])
        old_url = f"/archive/work/{self.work.pk}/register/"
        self.assertEqual(self.client.get(old_url).status_code, 404)
        self.assertEqual(self.client.post(old_url, self.form_data(uuid4())).status_code, 404)
        self.assertFalse(Document.objects.exists())
        self.assertFalse(ArchiveOperation.objects.exists())

    def test_registration_inherits_complete_context_and_keeps_independent_snapshot(self):
        response = self.client.get(self.upload_url())
        self.assertEqual(response.status_code, 200)
        formset = response.context["originals"]
        self.assertEqual(formset.total_form_count(), 1)
        self.assertIsNone(formset.forms[0]["direction"].value())
        self.assertContains(response, "Архивные реквизиты наследуются из работы.")
        response = self.client.post(
            self.upload_url(), self.form_data(uuid4(), subject="Архивное уточнение")
        )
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
        self.assertContains(
            self.client.get(reverse("documents:detail", args=[document.pk])), "Архивное уточнение"
        )

    def test_used_key_rejects_identical_and_changed_parameters_or_bytes(self):
        key = uuid4()
        self.upload(key)
        with self.assertRaises(services.ArchiveConflict):
            self.upload(key)
        for kwargs in ({"number": "A-002"}, {"content": b"changed"}):
            with self.assertRaises(services.ArchiveConflict):
                self.upload(key, **kwargs)
        self.assertEqual(Document.objects.count(), 1)
        self.assertEqual(WorkDocument.objects.count(), 1)
        self.assertEqual(WorkEventDocument.objects.count(), 1)
        self.assertEqual(ArchiveOperation.objects.get(pk=key).state, ArchiveState.PUBLISHED)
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

    def test_operator_cannot_mutate_an_active_attempt(self):
        key = uuid4()
        operation = self.interrupted(key)

        def abort():
            try:
                services.abort_pending(key, "Сверка")
            finally:
                connections.close_all()

        with (
            ThreadPoolExecutor(max_workers=1) as pool,
            services.operation_lock(key),
            self.assertRaises(services.ArchiveConflict),
        ):
            pool.submit(abort).result(timeout=10)
        operation.refresh_from_db()
        self.assertEqual(operation.state, ArchiveState.PENDING)
        self.assertTrue((self.archive / operation.target_path).exists())
        self.assertEqual((self.staging / key.hex).read_bytes(), CONTENT)
        services.abort_pending(key, "Сверка")

    def test_concurrent_equal_content_requires_explicit_confirmation(self):
        other = get_user_model().objects.create_user(username="duplicate-race")
        work = self.make_work()
        keys = [uuid4(), uuid4()]
        ready = Barrier(2)
        stage = storage.stage_upload

        def synchronize(*args, **kwargs):
            stage(*args, **kwargs)
            ready.wait(timeout=10)

        def attempt(actor, item, key):
            try:
                services.register(
                    actor, item.pk, key, self.data(), SimpleUploadedFile("race.pdf", CONTENT)
                )
                return True
            except services.ArchiveConflict:
                return False
            finally:
                connections.close_all()

        with (
            patch.object(storage, "stage_upload", side_effect=synchronize),
            ThreadPoolExecutor(max_workers=2) as pool,
        ):
            jobs = [
                pool.submit(attempt, actor, item, key)
                for (actor, item), key in zip(
                    ((self.actor, self.work), (other, work)), keys, strict=True
                )
            ]
            self.assertCountEqual([job.result(timeout=15) for job in jobs], [True, False])
        self.assertEqual(Document.objects.count(), 1)
        self.assertEqual(ArchiveOperation.objects.get().state, ArchiveState.PUBLISHED)
        self.assertEqual(list(self.staging.iterdir()), [])

    def test_used_publication_key_is_not_authority(self):
        key = uuid4()
        document = self.upload(key)
        other = get_user_model().objects.create_user(username="other-publisher")
        with self.assertRaisesMessage(services.ArchiveConflict, "другого запроса"):
            services.register(
                other, self.work.pk, key, self.data(), SimpleUploadedFile("other.pdf", CONTENT)
            )
        with self.assertRaisesMessage(services.ArchiveConflict, "другого запроса"):
            services.register(
                self.actor,
                self.make_work().pk,
                key,
                self.data(),
                SimpleUploadedFile("other.pdf", CONTENT),
            )
        self.assertEqual(Document.objects.get(), document)

    def test_known_subject_refusal_aborts_and_keeps_staged_bytes(self):
        key = uuid4()
        with (
            patch(
                "documents.services.commit_document",
                side_effect=ValidationError("Предметный отказ"),
            ),
            self.assertRaisesMessage(ValidationError, "Предметный отказ"),
        ):
            self.upload(key)
        operation = ArchiveOperation.objects.get(pk=key)
        self.assertEqual(operation.state, ArchiveState.ABORTED)
        self.assertFalse((self.archive / operation.target_path).exists())
        self.assertEqual((self.staging / key.hex).read_bytes(), CONTENT)
        self.assertFalse(Document.objects.exists())

    def test_same_content_suggests_reuse_and_explicit_confirmation_keeps_identity(self):
        first = self.upload()
        key = uuid4()
        response = self.client.post(self.upload_url(), self.form_data(key))
        self.assertContains(
            response,
            reverse("documents:attach", args=[self.work.pk, first.pk]),
            status_code=409,
        )
        self.assertEqual(Document.objects.count(), 1)
        confirmed = self.form_data(key, confirm_duplicate=True)
        self.assertEqual(self.client.post(self.upload_url(), confirmed).status_code, 302)
        second = Document.objects.exclude(pk=first.pk).get()
        self.assertEqual(first.sha256, second.sha256)
        self.assertNotEqual(first.relative_path, second.relative_path)
        self.assertTrue((self.archive / first.relative_path).is_file())

    def test_document_lock_does_not_lock_related_document_type(self):
        document = self.upload()
        another = self.make_work()

        def attach():
            try:
                return services.attach(
                    self.actor,
                    another.pk,
                    document.pk,
                    uuid4(),
                    "material",
                    revision=another.revision,
                )
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=1) as pool, transaction.atomic():
            DocumentType.objects.select_for_update().get(pk=document.document_type_id)
            self.assertTrue(pool.submit(attach).result(timeout=10))
        self.assertTrue(another.document_links.filter(document=document, role="material").exists())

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
        self.assertEqual(
            self.client.post(
                url, {"command_key": key, "role": "material", "revision": revision}
            ).status_code,
            409,
        )
        another.refresh_from_db()
        self.assertRedirects(
            self.client.post(
                url, {"command_key": uuid4(), "role": "material", "revision": another.revision}
            ),
            reverse("work:detail", args=[another.pk]),
        )
        self.assertEqual(
            self.client.post(
                url, {"command_key": key, "role": "result", "revision": another.revision}
            ).status_code,
            409,
        )
        self.assertEqual(Document.objects.count(), 1)
        self.assertEqual(WorkDocument.objects.filter(work=another, document=document).count(), 1)
        self.assertEqual(another.events.get().document_links.get().document_id, document.pk)
        with self.assertRaises(IntegrityError), transaction.atomic():
            WorkDocument.objects.create(work=another, document=document, role="material")
        with self.assertRaises(IntegrityError), transaction.atomic():
            WorkDocument.objects.create(work=another, document=document, role="invalid")

    def test_rollback_after_link_requires_explicit_abort_and_new_upload(self):
        key = uuid4()
        receipt = self.interrupted(key)
        self.assertEqual(receipt.state, ArchiveState.PENDING)
        self.assertFalse(Document.objects.exists())
        self.assertFalse(WorkDocument.objects.exists())
        self.assertTrue((self.archive / receipt.target_path).exists())
        self.assertTrue((self.staging / key.hex).exists())
        with self.assertRaises(services.ArchiveConflict):
            self.upload(confirm_duplicate=True)
        for args in ((), (str(key),)):
            call_command("reconcile_archive", *args, stdout=StringIO())
        self.assertFalse(Document.objects.exists())
        receipt.refresh_from_db()
        self.assertEqual(receipt.state, ArchiveState.PENDING)
        with self.assertRaises(services.ArchiveConflict):
            self.upload(key)
        services.abort_pending(key, "DB rollback")
        self.assertFalse((self.archive / receipt.target_path).exists())
        self.assertEqual((self.staging / key.hex).read_bytes(), CONTENT)
        with self.assertRaises(services.ArchiveConflict):
            self.upload(key)
        self.upload()
        self.assertEqual(Document.objects.count(), 1)
        self.assertEqual(WorkDocument.objects.count(), 1)

    def test_published_cleanup_is_independent_and_does_not_block_completion(self):
        key = uuid4()
        receipt = self.interrupted(key, before_commit=False)
        self.assertEqual(receipt.state, ArchiveState.PUBLISHED)
        original = self.archive / receipt.target_path
        self.assertEqual(original.read_bytes(), CONTENT)
        work_services.act(
            self.actor,
            self.work.pk,
            uuid4(),
            self.work.revision,
            EventKind.COMPLETED,
            text="Готово",
            completed_on=timezone.localdate(),
        )
        self.assertTrue((self.staging / key.hex).exists())
        call_command("reconcile_archive", str(key), stdout=StringIO())
        self.assertTrue((self.staging / key.hex).exists())
        for _ in range(2):
            call_command("reconcile_archive", str(key), cleanup=True, stdout=StringIO())
        self.assertFalse((self.staging / key.hex).exists())
        self.assertEqual(original.read_bytes(), CONTENT)
        with self.assertRaises(services.ArchiveConflict):
            self.upload(key)
        self.assertEqual(Document.objects.count(), 1)

    def test_lost_commit_confirmation_preserves_published_original(self):
        key = uuid4()
        commit = services.commit_document

        def lose_confirmation(*args, **kwargs):
            commit(*args, **kwargs)
            raise OperationalError("synthetic lost COMMIT confirmation")

        with (
            patch.object(services, "commit_document", side_effect=lose_confirmation),
            self.assertRaises(OperationalError),
        ):
            self.upload(key)
        operation = ArchiveOperation.objects.get(pk=key)
        self.assertEqual(operation.state, ArchiveState.PUBLISHED)
        self.assertEqual((self.archive / operation.target_path).read_bytes(), CONTENT)
        self.assertEqual((self.staging / key.hex).read_bytes(), CONTENT)
        with self.assertRaises(services.ArchiveConflict):
            services.abort_pending(key, "Неизвестный COMMIT")
        services.cleanup_published(key)
        self.assertEqual(Document.objects.count(), 1)
        self.assertEqual((self.archive / operation.target_path).read_bytes(), CONTENT)

    def test_unknown_staging_with_same_bytes_is_not_claimed_or_deleted(self):
        key = uuid4()
        staged = self.staging / key.hex
        staged.write_bytes(CONTENT)
        identity = staged.stat().st_ino
        with self.assertRaises(storage.ArchiveError):
            self.upload(key)
        self.assertFalse(ArchiveOperation.objects.exists())
        self.assertEqual(staged.stat().st_ino, identity)
        self.assertEqual(staged.read_bytes(), CONTENT)
        output = StringIO()
        call_command("reconcile_archive", staging=True, stdout=output)
        self.assertIn("unknown", output.getvalue())

    def test_same_digest_foreign_target_is_not_overwritten_claimed_or_removed(self):
        key = uuid4()
        publish = storage.published_original

        def foreign_target(archive, staging, operation):
            target = self.archive / operation.target_path
            target.parent.mkdir(parents=True)
            target.write_bytes(CONTENT)
            return publish(archive, staging, operation)

        with (
            patch.object(storage, "published_original", side_effect=foreign_target),
            self.assertRaises(
                storage.ArchiveCollision,
            ),
        ):
            self.upload(key)
        receipt = ArchiveOperation.objects.get(pk=key)
        target = self.archive / receipt.target_path
        foreign_inode = target.stat().st_ino
        self.assertNotEqual(foreign_inode, (self.staging / key.hex).stat().st_ino)
        with self.assertRaises(storage.ArchiveError):
            services.abort_pending(key, "Сверка")
        self.assertEqual(target.stat().st_ino, foreign_inode)
        self.assertEqual(target.read_bytes(), CONTENT)
        self.assertTrue((self.staging / key.hex).exists())
        self.assertFalse(Document.objects.exists())

    def test_cleanup_refuses_independent_staging_file_with_same_bytes(self):
        key = uuid4()
        operation = self.interrupted(key, before_commit=False)
        staged = self.staging / key.hex
        staged.unlink()
        staged.write_bytes(CONTENT)
        identity = staged.stat().st_ino
        with self.assertRaises(storage.ArchiveError):
            services.cleanup_published(key)
        self.assertEqual(staged.stat().st_ino, identity)
        self.assertEqual(staged.read_bytes(), CONTENT)
        self.assertEqual((self.archive / operation.target_path).read_bytes(), CONTENT)
        operation.refresh_from_db()
        self.assertEqual(operation.state, ArchiveState.PUBLISHED)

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
                services.abort_pending(key, "Сверка")
            self.assertEqual(list(outside.iterdir()), [])
        self.assertFalse(Document.objects.exists())

    def test_corrupted_published_file_prevents_commit_and_cleanup(self):
        key = uuid4()
        receipt = self.interrupted(key)
        staged = self.staging / key.hex
        staged.chmod(0o600)
        staged.write_bytes(b"x" * len(CONTENT))
        with self.assertRaises(storage.ArchiveError):
            services.abort_pending(key, "Сверка")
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
                    self.actor,
                    self.work.pk,
                    uuid4(),
                    self.work.revision,
                    EventKind.COMPLETED,
                    text="Выполнено",
                    completed_on=timezone.localdate(),
                )
            finally:
                connections.close_all()

        def close_then_commit(receipt, data, *, note=None):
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
        self.assertEqual(services.abort_pending(key, "Сверка"), ArchiveState.ABORTED)
        self.upload()
        self.work.refresh_from_db()
        work_services.act(
            self.actor,
            self.work.pk,
            uuid4(),
            self.work.revision,
            EventKind.COMPLETED,
            text="Выполнено",
            completed_on=timezone.localdate(),
        )
        with self.assertRaises(services.ArchiveConflict):
            self.upload(key)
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
            {"size_bytes": 0},
            {"sha256": "incorrect"},
            {"period_end": None},
        ):
            with self.assertRaises(IntegrityError), transaction.atomic():
                Document.objects.filter(pk=document.pk).update(**invalid)
        second = self.upload(confirm_duplicate=True)
        with self.assertRaises(IntegrityError), transaction.atomic():
            Document.objects.filter(pk=second.pk).update(
                relative_path=document.relative_path.upper()
            )


class ArchiveCorrectionTests(ArchiveFixture, TransactionTestCase):
    def correction_data(self, document, **changes):
        return {**corrections.current_values(document), **changes}

    def form_correction(self, key, document, **changes):
        data = self.correction_data(document, **changes)
        direction = data.pop("direction_id")
        document_type = data.pop("document_type_id")
        return {
            **{name: value if value is not None else "" for name, value in data.items()},
            "direction": direction,
            "document_type": document_type,
            "identifiers": "\n".join(data["identifiers"]),
            "command_key": key,
            "revision": document.revision,
            "reason": "Сверено с исходником",
        }

    def close(self, *, cancel=False):
        kind = EventKind.CANCELLED if cancel else EventKind.COMPLETED
        work_services.act(
            self.actor,
            self.work.pk,
            uuid4(),
            self.work.revision,
            kind,
            text="Исходный результат",
            completed_on=None if cancel else timezone.localdate(),
            cancellation_kind="unnecessary" if cancel else "",
        )
        self.work.refresh_from_db()
        return self.work.events.get(kind=kind)

    def test_correction_form_preserves_registered_instance_and_inactive_choices(self):
        document = self.upload()
        self.document_type.is_active = False
        self.document_type.save(update_fields=["is_active"])
        self.direction.is_active = False
        self.direction.save(update_fields=["is_active"])
        before = self.correction_data(document)
        form = CorrectionForm(
            self.form_correction(uuid4(), document, number="Новый номер"),
            document=document,
        )
        self.assertIsNot(form.instance, document)
        self.assertEqual(form.initial["document_type"], self.document_type.pk)
        self.assertEqual(form.initial["direction"], self.direction.pk)
        self.assertEqual(form.initial["organizations"], before["organizations"])
        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(form.payload()["number"], "Новый номер")
        self.assertEqual(self.correction_data(document), before)
        self.assertEqual(document.revision, 1)
        self.assertFalse(document.events.exists())
        document.refresh_from_db()
        self.assertEqual(self.correction_data(document), before)

    def test_revision_is_validated_before_conflict_and_noop(self):
        document = self.upload()
        url = reverse("documents:correct", args=[document.pk])
        data = self.form_correction(uuid4(), document)
        for revision in ("", "bad", 0, -1):
            with self.subTest(revision=revision):
                self.assertEqual(
                    self.client.post(url, {**data, "revision": revision}).status_code, 400
                )
        self.assertEqual(self.client.post(url, {**data, "revision": 2}).status_code, 409)
        self.assertEqual(self.client.post(url, {**data, "revision": "01"}).status_code, 302)
        document.refresh_from_db()
        self.assertEqual(document.revision, 1)
        self.assertFalse(document.events.exists())
        response = self.client.get(reverse("documents:index"), {"direction": "bad"})
        self.assertEqual(response.status_code, 400)
        self.assertTrue(response.context["form"].errors)
        self.assertEqual(response.context["page"].paginator.count, 0)

    def test_metadata_history_immutable_fields_and_independent_work(self):
        document = self.upload()
        old_direction = document.direction
        changed_direction = Direction.objects.create(code="different", name="Новое направление")
        url = reverse("documents:correct", args=[document.pk])
        key = uuid4()
        form = self.form_correction(
            key,
            document,
            direction_id=changed_direction.pk,
            number="А-002",
            identifiers=["А-002"],
            organizations=[self.organizations[0].pk],
            sites=[],
        )
        self.assertEqual(self.client.post(url, form).status_code, 302)
        self.assertEqual(self.client.post(url, form).status_code, 409)
        corrected = Document.objects.get(pk=document.pk)
        for field in (
            "registered_by_id",
            "registered_at",
            "original_filename",
            "size_bytes",
            "sha256",
            "relative_path",
        ):
            self.assertEqual(getattr(corrected, field), getattr(document, field))
        self.assertEqual((self.archive / corrected.relative_path).read_bytes(), CONTENT)
        event = corrected.events.get()
        self.assertEqual(
            event.details["changes"]["direction"],
            {
                "old": {"id": old_direction.pk, "name": old_direction.name},
                "new": {"id": changed_direction.pk, "name": changed_direction.name},
            },
        )
        self.assertEqual(
            event.details["changes"]["identifiers"], {"old": ["А-001"], "new": ["А-002"]}
        )
        changed_direction.name = "Переименовано после исправления"
        changed_direction.save(update_fields=["name"])
        self.assertContains(
            self.client.get(reverse("documents:detail", args=[document.pk])), "Новое направление"
        )
        self.work.refresh_from_db()
        self.assertEqual(self.work.direction_id, old_direction.pk)
        self.assertEqual(self.work.organizations.count(), 2)
        self.assertEqual(self.work.events.count(), 1)
        self.assertEqual(self.client.post(url, {**form, "command_key": uuid4()}).status_code, 409)
        self.assertEqual(
            self.client.post(url, {**form, "number": "другой запрос"}).status_code, 409
        )

    def test_noop_has_no_event_or_revision_and_stale_form_is_rejected(self):
        document = self.upload()
        data = self.correction_data(document)
        key = uuid4()
        before = ArchiveOperation.objects.count()
        with patch("documents.storage.archive_directory", side_effect=OSError("archive offline")):
            self.assertFalse(corrections.correct(self.actor, document.pk, key, 1, data, "Проверка"))
            response = self.client.post(
                reverse("documents:correct", args=[document.pk]),
                self.form_correction(key, document),
                follow=True,
            )
            self.assertContains(response, "Изменений нет.")
            self.assertTrue(
                corrections.correct(
                    self.actor, document.pk, key, 1, {**data, "number": "2"}, "Исправление"
                )
            )
            with self.assertRaises(services.ArchiveConflict):
                corrections.correct(self.actor, document.pk, key, 1, data, "Проверка")
        document.refresh_from_db()
        self.assertEqual((document.revision, document.number), (2, "2"))
        self.assertEqual(document.events.count(), 1)
        self.assertEqual(ArchiveOperation.objects.count(), before)
        with self.assertRaises(services.ArchiveConflict):
            corrections.correct(
                self.actor, document.pk, key, 2, {**data, "number": "3"}, "Повтор ключа"
            )
        self.assertEqual(document.events.get().command_key, key)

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
                employee,
                document.pk,
                uuid4(),
                document.revision,
                self.correction_data(document, direction_id=inactive.pk),
                "Проверка",
            )
        self.assertEqual(document.revision, 2)

    def test_metadata_correction_does_not_open_archive_and_download_keeps_bytes(self):
        document = self.upload()
        original_path = document.relative_path
        original = self.archive / original_path
        before = original.stat()
        data = self.correction_data(
            document,
            organizations=[],
            sites=[],
            period_start=date(2025, 12, 31),
            period_end=date(2026, 1, 2),
            number="Новый номер",
            identifiers=["Новый ID"],
        )
        with (
            patch(
                "documents.storage.archive_directory", side_effect=OSError("Samba unavailable")
            ) as archive,
            patch(
                "documents.storage.storage_roots", side_effect=OSError("Samba unavailable")
            ) as staging,
            patch(
                "documents.storage.open_regular", side_effect=OSError("Samba unavailable")
            ) as open_file,
        ):
            self.assertTrue(
                corrections.correct(self.actor, document.pk, uuid4(), 1, data, "Сверка")
            )
            archive.assert_not_called()
            staging.assert_not_called()
            open_file.assert_not_called()
        document.refresh_from_db()
        self.assertEqual(document.relative_path, original_path)
        self.assertEqual(document.revision, 2)
        self.assertEqual(original.stat().st_ino, before.st_ino)
        self.assertEqual(original.read_bytes(), CONTENT)
        self.assertEqual(document.events.get().kind, DocumentEventKind.METADATA_CHANGED)
        self.assertNotIn("relative_path", document.events.get().details["changes"])
        response = self.client.get(reverse("documents:download", args=[document.pk]))
        self.assertEqual(b"".join(response.streaming_content), CONTENT)
        response.close()

    def test_concurrent_corrections_with_same_revision_do_not_lose_update(self):
        document = self.upload()
        other = get_user_model().objects.create_user(username="other-corrector")
        other.user_permissions.add(Permission.objects.get(codename="correct_document"))
        barrier = Barrier(2)

        def attempt(actor, number):
            try:
                barrier.wait(timeout=10)
                corrections.correct(
                    actor,
                    document.pk,
                    uuid4(),
                    1,
                    self.correction_data(document, number=number),
                    "Сверка",
                )
                return True
            except services.ArchiveConflict:
                return False
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            jobs = [
                pool.submit(attempt, actor, number)
                for actor, number in ((self.actor, "1"), (other, "2"))
            ]
            self.assertCountEqual([job.result(timeout=15) for job in jobs], [True, False])
        document.refresh_from_db()
        self.assertIn(document.number, ["1", "2"])
        self.assertEqual(document.revision, 2)
        self.assertEqual(document.events.count(), 1)

    def test_independent_publication_and_correction_uuid_spaces(self):
        document = self.upload()
        key = uuid4()
        data = self.correction_data(document, number="Новый номер")

        def attempt():
            try:
                return corrections.correct(self.actor, document.pk, key, 1, data, "Сверка")
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=1) as pool, services.operation_lock(key):
            self.assertTrue(pool.submit(attempt).result(timeout=10))
        self.assertTrue(document.events.filter(command_key=key).exists())
        second = self.upload(key, content=b"another upload")
        self.assertEqual(ArchiveOperation.objects.get(pk=key).document_id, second.pk)
        with self.assertRaises(services.ArchiveConflict):
            self.upload(key, content=b"another upload")
        with self.assertRaises(services.ArchiveConflict):
            corrections.correct(self.actor, document.pk, key, 2, data, "Сверка")

    def test_event_uuid_collision_rolls_back_metadata_and_relations(self):
        document = self.upload()
        another = self.upload(content=b"another original")
        other = get_user_model().objects.create_user(username="event-winner")
        key = uuid4()
        insert = DocumentEvent.objects.create
        loser_ready, winner_committed = Event(), Event()

        def create(**kwargs):
            if kwargs.get("document") == document:
                loser_ready.set()
                self.assertTrue(winner_committed.wait(timeout=10))
            return insert(**kwargs)

        def winner():
            try:
                self.assertTrue(loser_ready.wait(timeout=10))
                # Simulate another writer of the existing unique event key.
                # Bypass the application advisory lock to exercise the DB constraint itself.
                insert(
                    document=another,
                    actor=other,
                    command_key=key,
                    kind=DocumentEventKind.METADATA_CHANGED,
                    text="Победитель",
                    details={"changes": {}},
                )
            finally:
                winner_committed.set()
                connections.close_all()

        before = corrections.current_values(document)
        with (
            ThreadPoolExecutor(max_workers=1) as pool,
            patch("documents.corrections.DocumentEvent.objects.create", side_effect=create),
        ):
            future = pool.submit(winner)
            with self.assertRaisesMessage(
                services.ArchiveConflict, "Ключ исправления уже использован"
            ):
                corrections.correct(
                    self.actor,
                    document.pk,
                    key,
                    1,
                    {**before, "number": "lost", "organizations": [], "identifiers": ["lost"]},
                    "Сверка",
                )
            future.result(timeout=15)
        document.refresh_from_db()
        self.assertEqual(corrections.current_values(document), before)
        self.assertEqual(document.revision, 1)
        self.assertFalse(document.events.exists())
        self.assertEqual(DocumentEvent.objects.get(command_key=key).document_id, another.pk)

    def test_unrelated_integrity_error_rolls_back_without_masking(self):
        document = self.upload()
        before = corrections.current_values(document)
        insert = DocumentEvent.objects.create

        def invalid(**kwargs):
            return insert(**{**kwargs, "text": ""})

        with (
            patch("documents.corrections.DocumentEvent.objects.create", side_effect=invalid),
            self.assertRaises(IntegrityError),
        ):
            corrections.correct(
                self.actor,
                document.pk,
                uuid4(),
                1,
                {**before, "number": "invalid", "sites": [], "identifiers": []},
                "Сверка",
            )
        document.refresh_from_db()
        self.assertEqual(corrections.current_values(document), before)
        self.assertEqual(document.revision, 1)
        self.assertFalse(document.events.exists())

    def test_historical_path_event_remains_readable(self):
        document = self.upload()
        DocumentEvent.objects.create(
            document=document,
            actor=self.actor,
            command_key=uuid4(),
            kind=DocumentEventKind.PATH_CHANGED,
            text="Историческое размещение",
            details={
                "changes": {"relative_path": {"old": "old.pdf", "new": document.relative_path}}
            },
        )
        self.assertContains(
            self.client.get(reverse("documents:detail", args=[document.pk])), "old.pdf"
        )
        self.assertContains(
            self.client.get(reverse("documents:detail", args=[document.pk])),
            "Исправлено размещение",
        )

    def test_link_correction_keeps_history_and_always_leaves_a_live_link(self):
        document = self.upload()
        current = document.work_links.get()
        target = self.make_work()
        services.attach(
            self.actor, target.pk, document.pk, uuid4(), "material", revision=target.revision
        )
        url = reverse("documents:correct_link", args=[self.work.pk, current.pk, document.pk])
        data = {
            "target": target.pk,
            "role": "material",
            "command_key": uuid4(),
            "reason": "Неверная работа",
        }
        self.assertEqual(self.client.post(url, data).status_code, 302)
        self.assertEqual(self.client.post(url, data).status_code, 409)
        self.assertEqual(document.work_links.get().work_id, target.pk)
        before = self.work.events.get(kind=EventKind.DOCUMENT_ATTACHED)
        self.assertEqual(before.document_links.get().document_id, document.pk)
        corrected = self.work.events.get(kind=EventKind.DOCUMENT_DETACHED)
        self.assertEqual(corrected.details["link_change"]["old"]["role"], "basis")
        self.assertEqual(corrected.details["link_change"]["new"]["work"], target.pk)
        live = document.work_links.get()
        links.correct_link(
            self.actor,
            target.pk,
            document.pk,
            live.pk,
            target.pk,
            "basis",
            uuid4(),
            "Уточнена роль",
        )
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
        data = self.historical_form_data(uuid4(), role="material")
        data.update(
            note="Получен после закрытия", original=SimpleUploadedFile("Дополнение.pdf", b"new")
        )
        self.assertEqual(self.client.post(url, data).status_code, 302)
        url = reverse("documents:historical_attach", args=[self.work.pk, original.pk])
        form = {"command_key": uuid4(), "note": "Связанный оригинал из архива"}
        self.assertEqual(self.client.post(url, form).status_code, 302)
        self.assertEqual(self.client.post(url, form).status_code, 409)
        self.work.refresh_from_db()
        self.assertEqual([getattr(self.work, field) for field in fields], snapshot)
        self.assertEqual(self.work.revision, revision + 2)
        closed.refresh_from_db()
        self.assertEqual(closed.text, "Исходный результат")
        self.assertFalse(closed.document_links.exists())
        historical = self.work.events.filter(kind=EventKind.DOCUMENT_HISTORICAL)
        self.assertEqual(historical.count(), 2)
        self.assertEqual(set(historical.values_list("details__role", flat=True)), {"material"})

    def test_historical_intent_aborts_then_new_publication_preserves_history(self):
        self.close(cancel=True)
        key = uuid4()
        with (
            patch("documents.services.record_link", side_effect=RuntimeError("DB rollback")),
            self.assertRaises(RuntimeError),
        ):
            services.register(
                self.actor,
                self.work.pk,
                key,
                self.data(role="material"),
                SimpleUploadedFile("Дополнение.pdf", CONTENT),
                note="Дополнение к отменённой работе",
            )
        with self.assertRaises(ValidationError):
            work_services.act(
                self.actor,
                self.work.pk,
                uuid4(),
                self.work.revision,
                EventKind.REOPENED,
                text="Проверка",
            )
        self.assertEqual(services.abort_pending(key, "Сверка"), ArchiveState.ABORTED)
        services.register(
            self.actor,
            self.work.pk,
            uuid4(),
            self.data(role="material"),
            SimpleUploadedFile("Дополнение.pdf", CONTENT),
            note="Дополнение к отменённой работе",
        )
        self.assertEqual(
            self.work.events.get(kind=EventKind.DOCUMENT_HISTORICAL).text,
            "Дополнение к отменённой работе",
        )
        historical = self.work.document_links.get()
        with self.assertRaises(services.ArchiveConflict):
            links.correct_link(
                self.actor,
                self.work.pk,
                historical.document_id,
                historical.pk,
                self.make_work().pk,
                "material",
                uuid4(),
                "Проверка истории",
            )
        self.work.refresh_from_db()
        self.assertEqual(self.work.status, WorkStatus.CANCELLED)

    def test_staging_diagnostics_and_explicit_abort_for_legacy_closed_publication(self):
        key = uuid4()
        operation = self.interrupted(key)
        self.work.status = WorkStatus.COMPLETED
        self.work.closed_at = timezone.now()
        self.work.closed_by = self.actor
        self.work.completed_on = timezone.localdate()
        self.work.save()
        self.assertEqual(services.abort_pending(key, "Сверка"), ArchiveState.ABORTED)
        self.assertFalse((self.archive / operation.target_path).exists())
        self.assertEqual((self.staging / key.hex).read_bytes(), CONTENT)
        output = StringIO()
        call_command("reconcile_archive", staging=True, stdout=output)
        self.assertIn(key.hex, output.getvalue())
        self.assertTrue((self.staging / key.hex).exists())

    def test_publication_repeat_rejected_after_reclassification_and_stale_correction_fails(self):
        publication_key = uuid4()
        self.assertEqual(
            self.client.post(self.upload_url(), self.form_data(publication_key)).status_code, 302
        )
        document = Document.objects.get()
        url = reverse("documents:correct", args=[document.pk])
        noop = self.form_correction(uuid4(), document)
        self.assertEqual(self.client.post(url, noop).status_code, 302)
        new_direction = Direction.objects.create(code="reclassified", name="Уточнённое направление")
        self.assertEqual(
            self.client.post(
                url,
                self.form_correction(uuid4(), document, direction_id=new_direction.pk),
            ).status_code,
            302,
        )
        self.direction.is_active = False
        self.direction.save(update_fields=["is_active"])
        self.assertEqual(self.client.post(url, noop).status_code, 400)
        self.assertEqual(
            self.client.post(self.upload_url(), self.form_data(publication_key)).status_code, 409
        )
        self.assertEqual(Document.objects.count(), 1)
        self.assertEqual(document.events.count(), 1)
