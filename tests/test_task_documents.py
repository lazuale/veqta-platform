from datetime import date
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.core.exceptions import PermissionDenied
from django.db import IntegrityError, transaction
from django.test import TestCase

from directories.models import Direction
from documents.models import Document, DocumentType
from tasks.models import DocumentRole, TaskDocument, TaskEvent, TaskStatus
from tasks.services import TaskConflict, apply_command, change_task_document, register_task


class TaskDocumentTests(TestCase):
    def setUp(self):
        User = get_user_model()
        self.owner = User.objects.create_user(username="owner")
        self.other = User.objects.create_user(username="other")
        self.denied = User.objects.create_user(username="denied")
        self.denied.user_permissions.add(Permission.objects.get(
            content_type__app_label="tasks", codename="view_task",
        ))
        for user in (self.owner, self.other):
            user.user_permissions.add(*Permission.objects.filter(
                content_type__app_label="tasks", codename__in=("view_task", "add_task"),
            ), Permission.objects.get(content_type__app_label="documents", codename="view_document"))
        self.direction = Direction.objects.create(code="fuel", name="ГСМ")
        kind = DocumentType.objects.create(code="report", name="Отчёт")
        self.document = Document.objects.create(
            title="Архивный отчёт", document_type=kind, direction=self.direction,
            organization_scope="common", document_date=date(2026, 12, 14),
            registered_by=self.owner, original_filename="source.txt",
            relative_path="ГСМ/Общие/2026/source.txt", sha256="a" * 64, size_bytes=8,
        )
        self.task = self.make_task()
        self.second = self.make_task()

    def make_task(self):
        return register_task(
            actor=self.owner, registration_key=uuid4(), status=TaskStatus.IN_PROGRESS,
            result="", organizations=[], title="Проверка", description="Устное поручение",
            direction=self.direction, period_start=None, period_end=None, due_at=None, priority=1,
        )

    def command(self, **overrides):
        return {
            "task_id": self.task.pk, "actor": self.other,
            "kind": TaskEvent.Kind.DOCUMENT_ATTACHED, "version": self.task.version,
            "command_key": uuid4(), "document_id": self.document.pk, "role": DocumentRole.BASIS,
            **overrides,
        }

    def test_one_original_multiple_tasks_and_roles(self):
        command = self.command()
        change_task_document(**command)
        change_task_document(**command)
        self.task.refresh_from_db()
        self.assertEqual(self.task.version, 2)
        self.assertEqual(self.task.events.filter(kind="document_attached").count(), 1)
        with self.assertRaises(TaskConflict):
            change_task_document(**(command | {"role": DocumentRole.MATERIAL}))
        change_task_document(**self.command(role=DocumentRole.MATERIAL))
        change_task_document(**self.command(task_id=self.second.pk, version=1, role=DocumentRole.RESULT))
        self.assertEqual(self.document.task_links.count(), 3)
        self.assertEqual(Document.objects.count(), 1)
        self.document.refresh_from_db()
        self.assertEqual(self.document.relative_path, "ГСМ/Общие/2026/source.txt")
        self.assertEqual(self.document.sha256, "a" * 64)
        with self.assertRaises(IntegrityError), transaction.atomic():
            TaskDocument.objects.create(task=self.task, document=self.document, role=DocumentRole.BASIS)

    def test_detach_keeps_original_and_append_only_history(self):
        change_task_document(**self.command())
        self.task.refresh_from_db()
        detach = self.command(kind=TaskEvent.Kind.DOCUMENT_DETACHED, text="Ошибочная связь")
        with self.assertRaises(PermissionDenied):
            change_task_document(**detach)
        with self.assertRaises(TaskConflict):
            change_task_document(**(detach | {"actor": self.owner, "text": " "}))
        detach["actor"] = self.owner
        change_task_document(**detach)
        change_task_document(**detach)
        self.assertFalse(self.task.document_links.exists())
        self.assertEqual(Document.objects.count(), 1)
        events = self.task.events.filter(kind__in=["document_attached", "document_detached"])
        self.assertEqual(events.count(), 2)
        for event in events:
            self.assertEqual(event.details["document_id"], self.document.pk)
            self.assertEqual(event.details["document_sha256"], self.document.sha256)
        self.assertEqual(events.get(kind="document_detached").text, "Ошибочная связь")

    def test_stale_and_deleted_tasks_and_documents(self):
        with self.assertRaises(PermissionDenied):
            change_task_document(**self.command(actor=self.denied))
        with self.assertRaises(TaskConflict):
            change_task_document(**self.command(version=2))
        change_task_document(**self.command())
        self.task.refresh_from_db()
        apply_command(
            task_id=self.task.pk, actor=self.owner, kind=TaskEvent.Kind.DELETED,
            version=self.task.version, command_key=uuid4(), text="Ошибка",
        )
        self.task.refresh_from_db()
        self.assertTrue(self.task.document_links.exists())
        with self.assertRaises(TaskConflict):
            change_task_document(**self.command(role=DocumentRole.MATERIAL))
        apply_command(
            task_id=self.task.pk, actor=self.owner, kind=TaskEvent.Kind.RESTORED,
            version=self.task.version, command_key=uuid4(), text="Вернуть",
        )
        self.assertTrue(self.task.document_links.exists())
        # Состояние удалённого оригинала: существующая связь остаётся,
        # но новая связь с таким документом не создаётся.
        Document.objects.filter(pk=self.document.pk).update(is_deleted=True)
        self.assertTrue(self.task.document_links.exists())
        with self.assertRaises(TaskConflict):
            change_task_document(**self.command(task_id=self.second.pk, version=1))
        self.assertFalse(self.second.document_links.exists())

    def test_completed_task_preserves_links(self):
        change_task_document(**self.command(role=DocumentRole.RESULT))
        self.task.refresh_from_db()
        apply_command(
            task_id=self.task.pk, actor=self.owner, kind=TaskEvent.Kind.COMPLETED,
            version=self.task.version, command_key=uuid4(), text="Отчёт готов",
        )
        self.task.refresh_from_db()
        with self.assertRaises(TaskConflict):
            change_task_document(**self.command(
                actor=self.owner, kind=TaskEvent.Kind.DOCUMENT_DETACHED,
                role=DocumentRole.RESULT, text="Изменить результат",
            ))
        self.assertEqual(self.task.document_links.count(), 1)
