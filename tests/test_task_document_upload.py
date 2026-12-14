from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.test import TransactionTestCase, override_settings
from django.urls import reverse

from directories.models import Direction, Organization
from documents.models import ArchivePolicy, Document, DocumentEvent, DocumentRegistration, DocumentType
from documents.registration import finish_registration
from tasks.models import TaskDocumentRegistration, TaskEvent, TaskStatus
from tasks.services import TaskConflict, apply_command, register_task


@override_settings(DOCUMENTS_UNC_ROOT=r"\\server\share\archive")
class TaskDocumentUploadTests(TransactionTestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name).resolve()
        self.archive = root / "archive"
        self.staging = root / "staging"
        self.archive.mkdir()
        self.staging.mkdir()
        (root / "trash").mkdir()
        for module in ("config.task_documents", "documents.views", "documents.registration",
                       "documents.management.commands.document_reconcile"):
            guard = patch(f"{module}.storage_roots", return_value=(self.archive, self.staging))
            guard.start()
            self.addCleanup(guard.stop)
        self.actor = get_user_model().objects.create_user(username="employee")
        self.actor.user_permissions.add(*Permission.objects.filter(
            content_type__app_label="documents", codename__in=("view_document", "add_document"),
        ), *Permission.objects.filter(
            content_type__app_label="tasks", codename__in=("view_task", "add_task"),
        ))
        self.kind = DocumentType.objects.create(code="report", name="Отчёт")
        self.direction = Direction.objects.create(code="fuel", name="ГСМ")
        ArchivePolicy.objects.create(direction=self.direction, folder="02. ГСМ", monthly=True)
        self.organization = Organization.objects.create(name="Организация", external_id="org-a")
        self.task = register_task(
            actor=self.actor, registration_key=uuid4(), status=TaskStatus.IN_PROGRESS,
            result="", organizations=[self.organization], title="Проверка", description="Поручение",
            direction=self.direction, period_start=date(2026, 12, 1),
            period_end=date(2026, 12, 31), due_at=None, priority=1,
        )
        self.client.force_login(self.actor)
        self.url = reverse("task_document_register", args=[self.task.pk])

    def ticket(self):
        form = self.client.get(self.url).context["form"]
        self.assertEqual(form["direction"].value(), self.direction.pk)
        self.assertEqual(form["period_start"].value(), self.task.period_start)
        self.assertEqual(form["organization_scope"].value(), "organizations")
        return form["registration_key"].value()

    def post(self, ticket, *, content=b"original", **overrides):
        return self.client.post(self.url, {
            "registration_key": ticket, "document_type": self.kind.pk,
            "title": "Отчёт ГСМ", "direction": self.direction.pk,
            "organization_scope": "organizations", "organizations": [self.organization.pk],
            "period_start": "2026-12-01", "period_end": "2026-12-31", "role": "basis",
            "original": SimpleUploadedFile("source.txt", content), **overrides,
        })

    def test_context_registration_and_retry(self):
        ticket = self.ticket()
        result = self.post(ticket)
        self.assertRedirects(result, reverse("tasks:detail", args=[self.task.pk]))
        document = Document.objects.get()
        self.assertEqual(self.task.document_links.get().document_id, document.pk)
        self.assertEqual(self.task.document_links.get().role, "basis")
        self.assertEqual((self.archive / document.relative_path).read_bytes(), b"original")
        self.assertEqual(self.post(ticket).status_code, 302)
        self.assertEqual(self.post(ticket, role="result").status_code, 409)
        self.assertEqual(Document.objects.count(), 1)
        self.assertEqual(self.task.events.filter(kind="document_attached").count(), 1)
        self.assertFalse(list(self.staging.iterdir()))
        self.task.refresh_from_db()
        self.assertEqual(self.task.version, 2)

    def test_duplicate_confirmation_and_stale_task(self):
        self.assertEqual(self.post(self.ticket()).status_code, 302)
        ticket = self.ticket()
        conflict = self.post(ticket)
        self.assertEqual(conflict.status_code, 409)
        confirmation = conflict.context["confirmation"]
        self.assertEqual(self.post(ticket, role="result", confirmation=confirmation).status_code, 400)
        self.assertEqual(self.post(ticket, confirmation=confirmation).status_code, 302)
        ticket = self.ticket()
        self.task.refresh_from_db()
        apply_command(
            task_id=self.task.pk, actor=self.actor, kind=TaskEvent.Kind.COMMENT,
            version=self.task.version, command_key=uuid4(), text="Уточнение",
        )
        self.assertEqual(self.post(ticket, content=b"changed").status_code, 409)
        self.assertFalse(list(self.staging.iterdir()))
        self.assertEqual(Document.objects.count(), 2)

    def test_atomic_recovery_and_guard_against_closing(self):
        ticket = self.ticket()
        with patch.object(TaskEvent.objects, "create", side_effect=OSError("interrupted")):
            self.assertEqual(self.post(ticket).status_code, 503)
        intent = TaskDocumentRegistration.objects.get()
        registration = DocumentRegistration.objects.get(pk=intent.pk)
        self.assertIsNone(registration.document_id)
        self.assertEqual(Document.objects.count(), 0)
        self.assertEqual(DocumentEvent.objects.count(), 0)
        self.assertFalse(self.task.document_links.exists())
        self.assertTrue((self.staging / f"{intent.pk.hex}.part").samefile(
            self.archive / registration.relative_path
        ))
        with self.assertRaises(ValidationError):
            finish_registration(intent.pk, archive_root=self.archive, staging_root=self.staging)
        for kind in (TaskEvent.Kind.COMPLETED, TaskEvent.Kind.CANCELLED, TaskEvent.Kind.DELETED):
            with self.assertRaises(TaskConflict):
                apply_command(
                    task_id=self.task.pk, actor=self.actor, kind=kind,
                    version=1, command_key=uuid4(), text="Закрытие",
                )
        apply_command(
            task_id=self.task.pk, actor=self.actor, kind=TaskEvent.Kind.COMMENT,
            version=1, command_key=uuid4(), text="Уточнение",
        )
        call_command("task_document_registrations", "--resume", str(intent.pk))
        call_command("task_document_registrations", "--resume", str(intent.pk))
        self.assertEqual(self.post(ticket).status_code, 302)
        self.assertEqual(self.task.document_links.count(), 1)
        self.assertEqual(self.task.events.filter(kind="document_attached").count(), 1)
        self.assertFalse(list(self.staging.iterdir()))
        call_command("document_reconcile", hash=True)
        self.task.refresh_from_db()
        apply_command(
            task_id=self.task.pk, actor=self.actor, kind=TaskEvent.Kind.COMPLETED,
            version=self.task.version, command_key=uuid4(), text="Готово",
        )
