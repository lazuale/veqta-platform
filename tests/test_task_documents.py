from datetime import date
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.core.exceptions import PermissionDenied
from django.db import IntegrityError, transaction
from django.test import Client, TestCase
from django.urls import reverse

from directories.models import Direction
from documents.models import Document, DocumentType
from tasks.document_operations import change_task_document
from tasks.models import DocumentRole, TaskDocument, TaskEvent, TaskStatus
from tasks.services import TaskConflict, apply_command, register_task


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
        with self.assertRaises(IntegrityError) as violation, transaction.atomic():
            TaskDocument.objects.create(task=self.task, document=self.document, role=DocumentRole.BASIS)
        error = violation.exception.__cause__
        self.assertEqual((error.sqlstate, error.diag.constraint_name), ("23505", "tasks_document_role_uq"))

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


    def test_http_picker_and_both_cards(self):
        self.client.force_login(self.other)
        url = reverse("task_document_pick", args=[self.task.pk])
        response = self.client.get(url)
        self.assertContains(response, self.document.title)
        self.assertNotContains(self.client.get(url, {"q": "Нет совпадения"}), self.document.title)
        form = response.context["form"]
        data = {
            "version": form["version"].value(), "command_key": form["command_key"].value(),
            "document_id": self.document.pk, "role": "basis",
        }
        csrf = Client(enforce_csrf_checks=True)
        csrf.force_login(self.other)
        self.assertEqual(csrf.post(url, data).status_code, 403)
        detail = reverse("tasks:detail", args=[self.task.pk])
        self.assertRedirects(self.client.post(url, data), detail)
        self.assertRedirects(self.client.post(url, data), detail)
        self.assertContains(self.client.get(detail), self.document.title)
        self.assertNotContains(self.client.get(detail), "Исключить связь")
        document_detail = reverse("documents:detail", args=[self.document.pk])
        self.assertContains(self.client.get(document_detail), f"З-{self.task.pk}")
        exclude = reverse("task_document_detach", args=[self.task.pk, self.document.pk, "basis"])
        self.assertEqual(self.client.get(exclude).status_code, 403)
        self.client.force_login(self.owner)
        form = self.client.get(exclude).context["form"]
        data = {"version": form["version"].value(), "command_key": form["command_key"].value()}
        self.assertEqual(self.client.post(exclude, data).status_code, 400)
        data["text"] = "Ошибочно прикрепили"
        self.assertRedirects(self.client.post(exclude, data), detail)
        self.assertRedirects(self.client.post(exclude, data), detail)
        self.assertFalse(self.task.document_links.exists())
        self.assertContains(self.client.get(detail), "Ошибочно прикрепили")
        self.assertContains(self.client.get(detail), self.document.title)
        self.assertNotContains(self.client.get(document_detail), f"З-{self.task.pk}")
        self.client.force_login(self.denied)
        self.assertEqual(self.client.get(url).status_code, 403)
        self.assertNotContains(self.client.get(detail), self.document.title)


    def test_related_cards_paginate_without_limiting_result_selection(self):
        originals = Document.objects.bulk_create([
            Document(
                title=f"Материал {index}", document_type=self.document.document_type,
                direction=self.direction, organization_scope="common", document_date=date(2026, 12, 14),
                registered_by=self.owner, original_filename="source.txt",
                relative_path=f"ГСМ/Общие/2026/material-{index}.txt", sha256="a" * 64, size_bytes=8,
            )
            for index in range(25)
        ])
        result = originals[-1]
        other_tasks = [self.second, *(self.make_task() for _ in range(24))]
        TaskDocument.objects.bulk_create([
            TaskDocument(task=task, document=self.document, role=DocumentRole.BASIS)
            for task in [self.task, *other_tasks]
        ] + [
            TaskDocument(task=self.task, document=document, role=DocumentRole.MATERIAL)
            for document in originals[:-1]
        ] + [TaskDocument(task=self.task, document=result, role=DocumentRole.RESULT)])
        self.client.force_login(self.owner)
        task_url = reverse("tasks:detail", args=[self.task.pk])
        first = self.client.get(task_url)
        self.assertEqual(len(first.context["document_links"]), 25)
        self.assertEqual(first.context["document_links"].paginator.count, 26)
        self.assertContains(first, "?documents=2#task-documents")
        second = self.client.get(task_url, {"documents": 2})
        self.assertEqual([link.document_id for link in second.context["document_links"]], [result.pk])
        document_url = reverse("documents:detail", args=[self.document.pk])
        first = self.client.get(document_url)
        self.assertEqual(len(first.context["related_tasks"]), 25)
        self.assertEqual(first.context["related_tasks"].paginator.count, 26)
        self.assertContains(first, "?tasks=2#document-tasks")
        second = self.client.get(document_url, {"tasks": 2})
        self.assertEqual([link.task_id for link in second.context["related_tasks"]], [other_tasks[-1].pk])
        complete_url = reverse("tasks:command", args=[self.task.pk, "completed"])
        self.assertRedirects(self.client.post(complete_url, {
            "version": self.task.version, "command_key": uuid4(), "result_document_ids": [result.pk],
        }), task_url)
        self.assertEqual(self.task.events.get(kind="completed").details["result_document_ids"], [result.pk])

    def test_picker_preserves_default_context_between_pages(self):
        # Более одной страницы подходящих оригиналов плюс два чужих
        # по направлению и периоду. Проверяем фактическую выборку.
        self.task.period_start = date(2026, 12, 1)
        self.task.period_end = date(2026, 12, 31)
        self.task.save(update_fields=["period_start", "period_end"])
        foreign = Direction.objects.create(code="other", name="Другое направление")
        defaults = {
            "document_type": self.document.document_type,
            "direction": self.direction,
            "organization_scope": "common",
            "document_date": date(2026, 12, 14),
            "registered_by": self.owner,
            "original_filename": "source.txt",
            "sha256": "a" * 64, "size_bytes": 8,
        }
        Document.objects.bulk_create([
            Document(**(defaults | {
                "title": f"Документ {index}", "relative_path": f"ГСМ/Общие/2026/{index}.txt",
            }))
            for index in range(25)
        ])
        for name, changes in (
            ("other-direction", {"direction": foreign}),
            ("other-period", {"document_date": date(2026, 11, 14)}),
        ):
            Document.objects.create(**(defaults | changes | {
                "title": name, "relative_path": f"ГСМ/Общие/2026/{name}.txt",
            }))
        self.client.force_login(self.other)
        url = reverse("task_document_pick", args=[self.task.pk])
        first = self.client.get(url)
        self.assertEqual(first.status_code, 200)
        self.assertEqual(first.context["page"].paginator.count, 26)
        query = first.context["picker_query"].copy()
        query["page"] = "2"
        self.assertContains(first, f'href="?{query.urlencode().replace("&", "&amp;")}"')
        second = self.client.get(url, query)
        self.assertEqual(second.context["page"].paginator.count, 26)
        self.assertEqual(list(second.context["page"].object_list), [self.document])
        self.assertEqual(self.client.get(url, {"q": ""}).context["page"].paginator.count, 28)


    def test_complete_document_only_and_preserve_exact_history(self):
        change_task_document(**self.command(role=DocumentRole.RESULT))
        self.task.refresh_from_db()
        self.client.force_login(self.owner)
        url = reverse("tasks:command", args=[self.task.pk, "completed"])
        detail = reverse("tasks:detail", args=[self.task.pk])
        self.assertContains(self.client.get(detail), "Документы результата")
        data = {"version": self.task.version, "command_key": uuid4()}
        self.assertEqual(self.client.post(url, data).status_code, 400)
        data["result_document_ids"] = [self.document.pk]
        self.assertRedirects(self.client.post(url, data), detail)
        self.assertRedirects(self.client.post(url, data), detail)
        self.task.refresh_from_db()
        self.assertEqual(self.task.status, TaskStatus.COMPLETED)
        event = self.task.events.get(kind="completed")
        self.assertEqual(event.text, "")
        self.assertEqual(event.details["result_documents"], [{
            "document_id": self.document.pk, "title": self.document.title, "sha256": self.document.sha256,
        }])
        self.owner.user_permissions.add(Permission.objects.get(
            content_type__app_label="tasks", codename="change_task",
        ))
        apply_command(
            task_id=self.task.pk, actor=self.owner, kind=TaskEvent.Kind.REOPENED,
            version=self.task.version, command_key=uuid4(), text="Уточнить",
        )
        self.task.refresh_from_db()
        change_task_document(**self.command(
            actor=self.owner, kind=TaskEvent.Kind.DOCUMENT_DETACHED,
            role=DocumentRole.RESULT, text="Другой результат",
        ))
        self.task.refresh_from_db()
        self.assertRedirects(self.client.post(url, data), detail)
        self.assertEqual(self.task.events.filter(kind="completed").count(), 1)
        apply_command(
            task_id=self.task.pk, actor=self.owner, kind=TaskEvent.Kind.COMPLETED,
            version=self.task.version, command_key=uuid4(), text="Новый текстовый результат",
        )
        self.assertContains(self.client.get(detail), "Новый текстовый результат")
        self.assertContains(self.client.get(detail), self.document.title)
        self.assertEqual(self.task.events.filter(kind="completed").count(), 2)
        event.refresh_from_db()
        self.assertEqual(event.details["result_documents"][0]["sha256"], self.document.sha256)

    def test_document_completion_rejects_nonresult_deleted_and_empty(self):
        change_task_document(**self.command())
        self.task.refresh_from_db()
        complete = {
            "task_id": self.task.pk, "actor": self.owner, "kind": TaskEvent.Kind.COMPLETED,
            "version": self.task.version, "command_key": uuid4(),
        }
        with self.assertRaises(TaskConflict):
            apply_command(**complete)
        with self.assertRaises(TaskConflict):
            apply_command(**complete, result_document_ids=[self.document.pk])
        change_task_document(**self.command(role=DocumentRole.RESULT))
        self.task.refresh_from_db()
        complete["version"] = self.task.version
        Document.objects.filter(pk=self.document.pk).update(is_deleted=True)
        with self.assertRaises(TaskConflict):
            apply_command(**complete, result_document_ids=[self.document.pk])
        self.task.refresh_from_db()
        self.assertEqual(self.task.status, TaskStatus.IN_PROGRESS)
        Document.objects.filter(pk=self.document.pk).update(is_deleted=False)
        apply_command(**complete, text="Готово", result_document_ids=[self.document.pk])
        event = self.task.events.get(kind="completed")
        self.assertEqual(event.text, "Готово")
        self.assertEqual(event.details["result_document_ids"], [self.document.pk])
        with self.assertRaises(TaskConflict):
            apply_command(**complete, text="Готово")
        # PostgreSQL CHECK must reject UNKNOWN as well as a false snapshot.
        snapshot = {
            "document_id": self.document.pk, "title": self.document.title,
            "sha256": self.document.sha256,
        }
        malformed = (
            {}, {"result_documents": []},
            {"result_documents": [{key: value for key, value in snapshot.items() if key != "sha256"}]},
            {"result_documents": [snapshot | {"sha256": None}]},
            {"result_documents": [snapshot | {"sha256": "bad"}]},
            {"result_documents": [snapshot | {"document_id": None}]},
            {"result_documents": [snapshot | {"document_id": 0}]},
            {"result_documents": [snapshot | {"title": " "}]},
        )
        for details in malformed:
            with self.subTest(details=details):
                with self.assertRaises(IntegrityError) as violation, transaction.atomic():
                    TaskEvent.objects.create(
                        task=self.task, actor=self.owner, kind="completed", text="", details=details,
                    )
                error = violation.exception.__cause__
                self.assertEqual((error.sqlstate, error.diag.constraint_name), ("23514", "tasks_event_text_present"))
