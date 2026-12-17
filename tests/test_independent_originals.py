from concurrent.futures import ThreadPoolExecutor
from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
from unittest.mock import patch
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connections
from django.test import TransactionTestCase
from django.urls import reverse
from django.utils import timezone

from directories.models import Direction, DocumentType, Operation, Organization, Site
from documents import services
from documents.models import (
    ArchiveOperation,
    ArchiveState,
    Document,
)
from work import services as work_services
from work.models import EventKind, Work, WorkEventDocument, WorkStatus


class IndependentOriginalTests(TransactionTestCase):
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
        self.actor = get_user_model().objects.create_user(username="batch-employee")
        self.direction = Direction.objects.create(code="batch", name="Групповая проверка")
        self.operation = Operation.objects.create(code="batch", name="Получение")
        self.kind = DocumentType.objects.create(code="batch", name="Акт")
        self.organizations = [
            Organization.objects.create(code=f"batch_org_{i}", name=f"Организация {i}")
            for i in (1, 2)
        ]
        self.sites = [
            Site.objects.create(code=f"batch_site_{i}", name=f"Участок {i}") for i in (1, 2)
        ]
        self.key = uuid4()
        self.url = reverse("work:register")
        self.client.force_login(self.actor)

    def form(self, rows=(), *, key=None, completed=False):
        data = {
            "command_key": key or self.key,
            "direction": self.direction.pk,
            "operation": self.operation.pk,
            "assignee": self.actor.pk,
            "priority": 1,
            "subject": "Сверка",
            "organizations": [item.pk for item in self.organizations],
            "sites": [item.pk for item in self.sites],
            "period_start": "2026-01-01",
            "period_end": "2026-01-31",
            "originals-TOTAL_FORMS": len(rows),
            "originals-INITIAL_FORMS": 0,
        }
        if completed:
            data.update(
                already_completed="on", result="Работа выполнена", completed_on=timezone.localdate()
            )
        for index, (row_key, name, content, overrides) in enumerate(rows):
            fields = {
                "command_key": row_key,
                "original": SimpleUploadedFile(name, content),
                "role": "basis",
                "document_type": self.kind.pk,
                **overrides,
            }
            data.update({f"originals-{index}-{name}": value for name, value in fields.items()})
        return data

    def test_work_only_and_blank_optional_row(self):
        data = self.form()
        data["originals-TOTAL_FORMS"] = 1
        data["originals-0-command_key"] = uuid4()
        data["originals-0-role"] = "material"
        response = self.client.post(self.url, data)
        work = Work.objects.get()
        self.assertRedirects(response, reverse("work:detail", args=[work.pk]))
        self.assertFalse(Document.objects.exists())

    def test_management_form_required_and_invalid_counts_do_not_write(self):
        for field in ("originals-TOTAL_FORMS", "originals-INITIAL_FORMS"):
            with self.subTest(field=field):
                data = self.form()
                data.pop(field)
                response = self.client.post(self.url, data)
                self.assertEqual(response.status_code, 400)
                self.assertTrue(response.context["originals"].non_form_errors())
        for counts in (("bad", 0), (-1, 0), (0, 1)):
            data = self.form()
            data["originals-TOTAL_FORMS"], data["originals-INITIAL_FORMS"] = counts
            self.assertEqual(self.client.post(self.url, data).status_code, 400)
        self.assertFalse(Work.objects.exists())
        self.assertFalse(Document.objects.exists())
        self.assertFalse(ArchiveOperation.objects.exists())

    def test_existing_work_validates_management_form_before_state_conflict(self):
        self.assertEqual(self.client.post(self.url, self.form()).status_code, 302)
        opened = Work.objects.get()
        self.assertEqual(
            self.client.post(self.url, self.form(key=uuid4(), completed=True)).status_code, 302
        )
        closed = Work.objects.get(status=WorkStatus.COMPLETED)
        for work in (opened, closed):
            url = reverse("documents:register_originals", args=[work.pk])
            for field in ("originals-TOTAL_FORMS", "originals-INITIAL_FORMS"):
                with self.subTest(work=work.pk, field=field):
                    data = self.form()
                    data.pop(field)
                    response = self.client.post(url, data)
                    self.assertEqual(response.status_code, 400)
                    self.assertTrue(response.context["originals"].non_form_errors())
            self.assertEqual(self.client.post(url, self.form()).status_code, 400)
        url = reverse("documents:register_originals", args=[closed.pk])
        row = (uuid4(), "closed.pdf", b"closed original", {})
        self.assertEqual(self.client.post(url, self.form([row])).status_code, 409)
        self.assertEqual(self.client.get(url).status_code, 409)
        self.assertFalse(Document.objects.exists())
        self.assertFalse(ArchiveOperation.objects.exists())

    def test_existing_work_multiple_originals_preserve_independent_results(self):
        self.assertEqual(self.client.post(self.url, self.form()).status_code, 302)
        work = Work.objects.get()
        url = reverse("documents:register_originals", args=[work.pk])
        first = (uuid4(), "one.pdf", b"existing first", {"role": "basis"})
        second = (uuid4(), "two.pdf", b"existing second", {"role": "result"})
        duplicate = (uuid4(), "copy.pdf", first[2], {"role": "material"})
        response = self.client.post(url, self.form([first, second, duplicate]))
        self.assertEqual(response.status_code, 409)
        self.assertEqual(Document.objects.count(), 2)
        for key, name, content, overrides in (first, second):
            operation = ArchiveOperation.objects.get(pk=key)
            self.assertEqual(operation.state, ArchiveState.PUBLISHED)
            self.assertEqual(operation.document.original_filename, name)
            self.assertEqual(
                (self.archive / operation.document.relative_path).read_bytes(), content
            )
            self.assertEqual(
                work.document_links.get(document=operation.document).role, overrides["role"]
            )
        self.assertFalse(ArchiveOperation.objects.filter(pk=duplicate[0]).exists())
        self.assertEqual(work.document_links.count(), 2)
        work.refresh_from_db()
        self.assertEqual(work.status, WorkStatus.OPEN)
        self.assertEqual(work.revision, 3)

    def test_completed_work_without_files(self):
        response = self.client.post(self.url, self.form(completed=True))
        work = Work.objects.get()
        self.assertRedirects(response, reverse("work:detail", args=[work.pk]))
        self.assertEqual(work.status, WorkStatus.COMPLETED)
        self.assertEqual(work.events.get(kind=EventKind.COMPLETED).text, "Работа выполнена")

    def test_registered_originals_keep_individual_context_and_survive_lost_response(self):
        rows = [
            (uuid4(), "one.pdf", b"first", {}),
            (
                uuid4(),
                "two.pdf",
                b"second",
                {
                    "subject": "Индивидуальный предмет",
                    "number": "002",
                    "role": "result",
                    "own_sites": "on",
                    "sites": [self.sites[0].pk],
                    "own_period": "on",
                },
            ),
        ]
        response = self.client.post(self.url, self.form(rows))
        work = Work.objects.get()
        self.assertRedirects(response, reverse("work:detail", args=[work.pk]))
        retry = self.client.post(self.url, self.form(rows[::-1]))
        self.assertContains(retry, "Работа уже зарегистрирована", status_code=409)
        self.assertEqual(Work.objects.count(), 1)
        self.assertEqual(work.events.filter(kind=EventKind.REGISTERED).count(), 1)
        first, second = [
            Document.objects.get(original_filename=name) for name in ("one.pdf", "two.pdf")
        ]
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
        self.assertEqual(work.status, WorkStatus.OPEN)
        self.assertEqual(work.revision, 3)

    def test_partial_publication_input_error_keeps_confirmed_original(self):
        one = (uuid4(), "one.pdf", b"first valid original", {})
        two = (uuid4(), "two.pdf", b"invalid second original", {})
        register = services.register

        def reject_second(actor, work_id, key, data, upload, **kwargs):
            if key == two[0]:
                raise ValidationError("Недопустимые реквизиты второго оригинала.")
            return register(actor, work_id, key, data, upload, **kwargs)

        with patch.object(services, "register", side_effect=reject_second):
            response = self.client.post(self.url, self.form([one, two]))
        self.assertContains(response, "Недопустимые реквизиты второго оригинала.", status_code=400)
        work = Work.objects.get()
        proof = Document.objects.get()
        self.assertEqual(work.status, WorkStatus.OPEN)
        self.assertEqual(work.document_links.count(), 1)
        self.assertEqual((self.archive / proof.relative_path).read_bytes(), one[2])
        self.assertEqual(ArchiveOperation.objects.get(pk=one[0]).state, ArchiveState.PUBLISHED)
        self.assertFalse(ArchiveOperation.objects.filter(pk=two[0]).exists())

    def test_partial_publication_keeps_work_and_original_and_explicit_completion(self):
        one = (uuid4(), "one.pdf", b"complete", {"role": "result"})
        two = (uuid4(), "two.pdf", b"interrupted", {})
        publish = services.storage.published_original

        def interrupted(archive, staging, operation):
            if operation.pk == two[0]:
                raise OSError("filesystem error")
            return publish(archive, staging, operation)

        with (
            patch("documents.storage.published_original", side_effect=interrupted),
            self.assertLogs("documents.views"),
        ):
            response = self.client.post(self.url, self.form([one, two]))
        self.assertContains(response, "two.pdf", status_code=503)
        self.assertContains(response, "one.pdf", status_code=503)
        work = Work.objects.get()
        proof = Document.objects.get()
        self.assertEqual(work.status, WorkStatus.OPEN)
        self.assertEqual((self.archive / proof.relative_path).read_bytes(), b"complete")
        self.assertEqual(ArchiveOperation.objects.get(pk=two[0]).state, ArchiveState.PENDING)
        with self.assertRaises(ValidationError):
            work_services.act(
                self.actor,
                work.pk,
                uuid4(),
                work.revision,
                EventKind.COMPLETED,
                completed_on=timezone.localdate(),
                document_ids=[proof.pk],
            )
        self.assertFalse(work.events.filter(kind=EventKind.COMPLETED).exists())
        # Independent retry of the missing upload: no group or saved completion.
        url = reverse("documents:register_originals", args=[work.pk])
        self.assertEqual(self.client.post(url, self.form([two])).status_code, 409)
        services.abort_pending(two[0], "Сверка")
        retry = (uuid4(), *two[1:])
        response = self.client.post(url, self.form([retry]))
        self.assertRedirects(response, reverse("work:detail", args=[work.pk]))
        self.assertEqual(self.client.post(url, self.form([retry])).status_code, 409)
        self.assertEqual(Document.objects.count(), 2)
        work.refresh_from_db()
        self.assertEqual(work.status, WorkStatus.OPEN)
        work_services.act(
            self.actor,
            work.pk,
            uuid4(),
            work.revision,
            EventKind.COMPLETED,
            completed_on=timezone.localdate(),
            document_ids=[proof.pk],
        )
        work.refresh_from_db()
        self.assertEqual(work.status, WorkStatus.COMPLETED)
        self.assertEqual(
            work.events.get(kind=EventKind.COMPLETED).document_links.get().document_id, proof.pk
        )

    def test_completion_fields_with_files_are_rejected_without_writes(self):
        row = (uuid4(), "one.pdf", b"proof", {"role": "result"})
        response = self.client.post(self.url, self.form([row], completed=True))
        self.assertContains(response, "Сначала зарегистрируйте оригиналы", status_code=400)
        self.assertFalse(Work.objects.exists())
        self.assertFalse(Document.objects.exists())

    def test_independent_duplicate_decisions_and_explicit_confirmation(self):
        one = (uuid4(), "a.pdf", b"same bytes", {})
        two = (uuid4(), "b.pdf", b"same bytes", {"role": "material"})
        response = self.client.post(self.url, self.form([one, two]))
        work = Work.objects.get()
        doc = Document.objects.get()
        self.assertContains(
            response, reverse("documents:attach", args=[work.pk, doc.pk]), status_code=409
        )
        self.assertEqual(doc.original_filename, "a.pdf")
        url = reverse("documents:register_originals", args=[work.pk])
        confirmed = (two[0], two[1], two[2], {"confirm_duplicate": "on", "role": "material"})
        self.assertEqual(self.client.post(url, self.form([confirmed])).status_code, 302)
        second = Document.objects.exclude(pk=doc.pk).get()
        self.assertEqual(doc.sha256, second.sha256)
        self.assertNotEqual(doc.relative_path, second.relative_path)
        self.assertEqual(work.document_links.count(), 2)

    def test_creator_cannot_close_independently_registered_work_assigned_to_another(self):
        other = get_user_model().objects.create_user(username="current-assignee")
        row = (uuid4(), "proof.pdf", b"proof", {"role": "result"})
        data = self.form([row])
        data["assignee"] = other.pk
        self.assertEqual(self.client.post(self.url, data).status_code, 302)
        work = Work.objects.get()
        proof = Document.objects.get()
        with self.assertRaises(PermissionDenied):
            work_services.act(
                self.actor,
                work.pk,
                uuid4(),
                work.revision,
                EventKind.COMPLETED,
                completed_on=timezone.localdate(),
                document_ids=[proof.pk],
            )
        work_services.act(
            other,
            work.pk,
            uuid4(),
            work.revision,
            EventKind.COMPLETED,
            completed_on=timezone.localdate(),
            document_ids=[proof.pk],
        )
        work.refresh_from_db()
        self.assertEqual(work.status, WorkStatus.COMPLETED)

    def test_limits_and_duplicate_row_keys_fail_before_work_creation(self):
        rows = [(uuid4(), "a.pdf", b"1234", {}), (uuid4(), "b.pdf", b"5678", {})]
        with self.settings(ARCHIVE_BATCH_MAX_BYTES=7):
            self.assertContains(
                self.client.post(self.url, self.form(rows)), "Суммарный размер", status_code=400
            )
        with self.settings(ARCHIVE_MAX_UPLOAD_BYTES=3):
            self.assertContains(
                self.client.post(self.url, self.form(rows)), "Недопустимый размер", status_code=400
            )
        rows[1] = (rows[0][0], *rows[1][1:])
        self.assertContains(
            self.client.post(self.url, self.form(rows)), "Две строки", status_code=400
        )
        self.assertFalse(Work.objects.exists())
        self.assertFalse(Document.objects.exists())

    def test_noop_attachment_and_stale_post_after_link_correction(self):
        row = (uuid4(), "one.pdf", b"proof", {})
        self.assertEqual(self.client.post(self.url, self.form([row])).status_code, 302)
        work = Work.objects.get()
        doc = Document.objects.get()
        revision = work.revision
        url = reverse("documents:attach", args=[work.pk, doc.pk])
        data = {"command_key": uuid4(), "role": "basis", "revision": revision}
        before = work.events.count()
        response = self.client.post(url, data, follow=True)
        self.assertContains(response, "Изменений нет.")
        work.refresh_from_db()
        self.assertEqual(work.revision, revision)
        self.assertEqual(work.events.count(), before)
        link = work.document_links.get()
        from documents import links

        target = Work.objects.create(
            direction=self.direction,
            operation=self.operation,
            created_by=self.actor,
            assignee=self.actor,
        )
        links.correct_link(
            self.actor, work.pk, doc.pk, link.pk, target.pk, "material", uuid4(), "Исправление"
        )
        self.assertEqual(self.client.post(url, data).status_code, 409)
        self.assertFalse(work.document_links.exists())
        self.assertEqual(target.document_links.get().document_id, doc.pk)
        self.assertTrue(WorkEventDocument.objects.filter(document=doc, event__work=work).exists())
        work.refresh_from_db()
        target.refresh_from_db()
        self.assertEqual(work.revision, revision + 1)
        self.assertEqual(target.revision, 2)

    def test_concurrent_attach_and_key_collision_are_atomic(self):
        row = (uuid4(), "one.pdf", b"proof", {})
        self.assertEqual(self.client.post(self.url, self.form([row])).status_code, 302)
        doc = Document.objects.get()
        target = Work.objects.create(
            direction=self.direction,
            operation=self.operation,
            created_by=self.actor,
            assignee=self.actor,
        )
        revision = target.revision
        starting = Barrier(2)

        def attach():
            try:
                starting.wait(timeout=10)
                return services.attach(
                    self.actor, target.pk, doc.pk, uuid4(), "material", revision=revision
                )
            except ValidationError:
                return False
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            jobs = [pool.submit(attach) for _ in range(2)]
            self.assertCountEqual([job.result(timeout=15) for job in jobs], [True, False])
        target.refresh_from_db()
        self.assertEqual(target.revision, revision + 1)
        self.assertEqual(target.document_links.count(), 1)
        self.assertEqual(target.events.filter(kind=EventKind.DOCUMENT_ATTACHED).count(), 1)
        with self.assertRaises(ValidationError):
            services.attach(
                self.actor,
                target.pk,
                doc.pk,
                target.events.get().command_key,
                "result",
                revision=target.revision,
            )
        self.assertEqual(target.document_links.count(), 1)
