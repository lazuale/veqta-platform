from concurrent.futures import ThreadPoolExecutor
from datetime import date
from threading import Event
from unittest.mock import patch
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.core.exceptions import PermissionDenied
from django.db import IntegrityError, close_old_connections, connections, transaction
from django.test import Client, TestCase, TransactionTestCase
from django.urls import reverse
from django.utils import timezone

from directories.models import Direction, Organization
from documents.models import Document, DocumentEvent, DocumentMovement, DocumentType
from tasks.document_operations import change_task_document
from tasks.models import DocumentRole, Notification, Task, TaskDocument, TaskEvent, TaskStatus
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

    def test_document_notifications_recipient_and_permission(self):
        command = self.command()
        change_task_document(**command)
        change_task_document(**command)
        notice = Notification.objects.get(event__task=self.task)
        self.assertEqual(notice.recipient_id, self.owner.pk)
        self.assertEqual(notice.event.kind, "document_attached")
        self.other.user_permissions.add(Permission.objects.get(content_type__app_label="tasks", codename="change_task"))
        self.task.refresh_from_db()
        change_task_document(**self.command(kind=TaskEvent.Kind.DOCUMENT_DETACHED, text="Не относится"))
        self.assertEqual(Notification.objects.filter(recipient=self.owner, event__task=self.task).count(), 2)
        self.client.force_login(self.owner)
        url = reverse("tasks:notifications")
        self.assertEqual(self.client.get(url).context["page"].paginator.count, 2)
        self.owner.user_permissions.remove(Permission.objects.get(content_type__app_label="documents", codename="view_document"))
        response = self.client.get(url)
        self.assertEqual(response.context["page"].paginator.count, 0)
        self.assertEqual(response.context["unread_notifications"], 0)
        self.assertEqual(self.client.post(reverse("tasks:notification_read", args=[notice.pk])).status_code, 404)
        self.assertNotContains(response, self.document.title)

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

    def test_document_registry_link_filter_history_permissions_and_picker_availability(self):
        change_task_document(**self.command())
        self.task.refresh_from_db()
        change_task_document(**self.command(role=DocumentRole.MATERIAL))
        replacement = Document.objects.create(
            title="Новый оригинал", document_type=self.document.document_type, direction=self.direction,
            organization_scope="common", document_date=date(2026, 12, 14), registered_by=self.owner,
            original_filename="new.txt", relative_path="ГСМ/Общие/2026/new.txt", sha256="b" * 64, size_bytes=8,
        )
        Document.objects.filter(pk=self.document.pk).update(replaced_by=replacement)
        self.client.force_login(self.other)
        url = reverse("documents:index")
        query = {"task_id": self.task.pk}
        self.assertEqual(list(self.client.get(url, query).context["page"]), [self.document])
        self.assertFalse(list(self.client.get(url, {"task_id": self.second.pk}).context["page"]))
        picker = reverse("task_document_pick", args=[self.second.pk])
        self.assertEqual(list(self.client.get(picker, query).context["page"]), [self.document])
        DocumentMovement.objects.create(
            id=uuid4(), document=self.document, actor=self.owner,
            source_path=self.document.relative_path, target_path="ГСМ/Общие/2026/pending.txt", payload={},
        )
        self.assertEqual(list(self.client.get(url, query).context["page"]), [self.document])
        self.assertFalse(list(self.client.get(picker, query).context["page"]))
        Document.objects.filter(pk=self.document.pk).update(is_deleted=True)
        self.assertFalse(list(self.client.get(url, query).context["page"]))
        trash = reverse("documents:trash")
        self.assertEqual(list(self.client.get(trash, query).context["page"]), [self.document])
        # Исторические связи удалённой задачи сохраняются и доступны по праву Tasks.
        Task.objects.filter(pk=self.task.pk).update(deleted_at=timezone.now())
        self.assertEqual(list(self.client.get(trash, query).context["page"]), [self.document])
        for bad in ("0", "abc", "999999999999999999999999999"):
            self.assertFalse(list(self.client.get(trash, {"task_id": bad}).context["page"]))
        self.client.force_login(self.denied)
        self.assertEqual(self.client.get(url, query).status_code, 403)
        reader = get_user_model().objects.create_user(username="documents-only")
        reader.user_permissions.add(Permission.objects.get(
            content_type__app_label="documents", codename="view_document",
        ))
        self.client.force_login(reader)
        response = self.client.get(trash, query)
        self.assertNotIn("task_id", response.context["form"].fields)
        self.assertFalse(list(response.context["page"]))
        self.assertContains(response, "Фильтр по задачам недоступен")
        self.assertEqual(list(self.client.get(trash).context["page"]), [self.document])
        self.assertEqual(self.client.get(picker, query).status_code, 403)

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
        self.task.refresh_from_db()
        apply_command(
            task_id=self.task.pk, actor=self.owner, kind=TaskEvent.Kind.ASSIGNED, version=self.task.version,
            command_key=uuid4(), text="Передача", assignee=self.other,
        )
        self.assertEqual(self.client.get(exclude).status_code, 403)
        self.assertRedirects(self.client.post(exclude, data), detail)
        self.assertEqual(self.task.events.filter(kind=TaskEvent.Kind.DOCUMENT_DETACHED).count(), 1)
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


    def result_fixture(self, count):
        originals = Document.objects.bulk_create([
            Document(
                title=f"Результат {index}", document_type=self.document.document_type,
                direction=self.direction, organization_scope="common", document_date=date(2026, 12, 14),
                registered_by=self.owner, original_filename="source.txt",
                relative_path=f"ГСМ/Общие/2026/result-{index}.txt", sha256="a" * 64, size_bytes=8,
            )
            for index in range(count)
        ])
        TaskDocument.objects.bulk_create([
            TaskDocument(task=self.task, document=document, role=DocumentRole.RESULT)
            for document in originals
        ])
        return originals

    def test_result_selection_across_pages_keeps_exact_ids_text_and_version(self):
        originals = self.result_fixture(52)
        self.client.force_login(self.owner)
        detail = reverse("tasks:detail", args=[self.task.pk])
        url = reverse("tasks:command", args=[self.task.pk, "completed"])
        initial_events = self.task.events.count()
        response = self.client.get(detail)
        self.assertEqual(len(response.context["result_page"]), 25)
        self.assertEqual(response.context["result_page"].paginator.count, 52)
        form = response.context["complete"]["form"]
        data = {"version": form["version"].value(), "command_key": form["command_key"].value(),
                "text": "Результат с двух страниц", "result_document_ids": "", "result_page_number": 1}

        def preview(**changes):
            response = self.client.post(url, data | changes)
            self.assertEqual(response.status_code, 200)
            form = response.context["complete"]["form"]
            self.assertEqual(str(form["command_key"].value()), str(data["command_key"]))
            self.assertEqual(str(form["version"].value()), str(data["version"]))
            self.assertEqual(form["text"].value(), data["text"])
            data["result_document_ids"] = form["result_document_ids"].value()
            data["result_page_number"] = response.context["result_page"].number
            self.assertEqual(self.task.events.count(), initial_events)
            self.task.refresh_from_db()
            self.assertEqual(self.task.version, data["version"])
            return response

        preview(result_pick=originals[0].pk)
        preview(result_pick=originals[1].pk)
        preview(result_pick=originals[0].pk)  # exclude before completion
        response = preview(result_page=3)
        self.assertEqual(len(response.context["result_page"]), 2)
        preview(result_pick=originals[-1].pk)
        selected = [originals[1].pk, originals[-1].pk]
        self.assertEqual(data["result_document_ids"], ", ".join(map(str, selected)))
        self.assertEqual(self.client.get(url).status_code, 405)
        csrf = Client(enforce_csrf_checks=True)
        csrf.force_login(self.owner)
        self.assertEqual(csrf.post(url, data | {"result_page": 2}).status_code, 403)
        invalid = self.client.post(url, data | {"result_document_ids": "bad, " + data["result_document_ids"]})
        self.assertEqual(invalid.status_code, 400)
        self.assertContains(invalid, "bad,", status_code=400)
        self.assertEqual(invalid.context["complete"]["form"]["text"].value(), data["text"])
        self.assertEqual(invalid.context["result_page"].number, 3)
        apply_command(task_id=self.task.pk, actor=self.owner, kind=TaskEvent.Kind.EDITED,
                      version=self.task.version, command_key=uuid4(), changes={"title": "Уточнение"})
        conflict = self.client.post(url, data)
        self.assertEqual(conflict.status_code, 409)
        form = conflict.context["complete"]["form"]
        self.assertEqual(form["result_document_ids"].value(), data["result_document_ids"])
        self.assertEqual(form["text"].value(), data["text"])
        self.assertEqual(conflict.context["result_page"].number, 3)
        data["version"] = form["version"].value()
        data["command_key"] = form["command_key"].value()
        self.assertRedirects(self.client.post(url, data), detail)
        self.assertRedirects(self.client.post(url, data), detail)
        event = self.task.events.get(kind="completed")
        self.assertEqual(event.text, data["text"])
        self.assertEqual(event.details["result_document_ids"], selected)
        self.assertEqual([row["document_id"] for row in event.details["result_documents"]], selected)

    def test_result_selection_filters_and_final_post_authority(self):
        valid, replaced, deleted, pending, material, foreign = self.result_fixture(6)
        TaskDocument.objects.filter(task=self.task, document=material).update(role=DocumentRole.MATERIAL)
        TaskDocument.objects.filter(task=self.task, document=foreign).update(task=self.second)
        Document.objects.filter(pk=replaced.pk).update(replaced_by=valid)
        Document.objects.filter(pk=deleted.pk).update(is_deleted=True)
        DocumentMovement.objects.create(
            id=uuid4(), document=pending, actor=self.owner, source_path=pending.relative_path,
            target_path="ГСМ/Общие/2026/pending-result.txt", payload={},
        )
        self.client.force_login(self.owner)
        detail = reverse("tasks:detail", args=[self.task.pk])
        url = reverse("tasks:command", args=[self.task.pk, "completed"])
        response = self.client.get(detail)
        self.assertEqual([row[0] for row in response.context["result_page"]], [valid.pk, replaced.pk])
        data = {"version": self.task.version, "command_key": uuid4(), "text": "Готово"}
        for original in (deleted, pending, material, foreign):
            with self.subTest(original=original.pk):
                payload = data | {"result_document_ids": str(original.pk)}
                self.assertEqual(self.client.post(url, payload).status_code, 409)
                self.assertEqual(self.client.post(url, data | {"result_pick": original.pk}).status_code, 409)
                self.assertFalse(self.task.events.filter(kind="completed").exists())
        self.client.force_login(self.other)
        self.assertIsNone(self.client.get(detail).context["result_page"])
        self.assertEqual(self.client.post(url, data | {"result_page": 2}).status_code, 403)
        self.assertEqual(self.client.post(url, data | {"result_document_ids": str(valid.pk)}).status_code, 403)
        self.client.force_login(self.owner)
        permission = Permission.objects.get(content_type__app_label="documents", codename="view_document")
        self.owner.user_permissions.remove(permission)
        self.assertIsNone(self.client.get(detail).context["result_page"])
        self.assertEqual(self.client.post(url, data | {"result_page": 2}).status_code, 403)
        self.assertEqual(self.client.post(url, data | {"result_document_ids": str(valid.pk)}).status_code, 403)
        self.owner.user_permissions.add(permission)
        self.assertRedirects(self.client.post(url, data | {"result_document_ids": f"{valid.pk}, {replaced.pk}"}), detail)
        self.assertEqual(self.task.events.get(kind="completed").details["result_document_ids"], [valid.pk, replaced.pk])

    def test_empty_result_page_and_text_only(self):
        self.client.force_login(self.owner)
        detail = reverse("tasks:detail", args=[self.task.pk])
        url = reverse("tasks:command", args=[self.task.pk, "completed"])
        response = self.client.get(detail)
        self.assertEqual(len(response.context["result_page"]), 0)
        self.assertContains(response, "Нет доступных оригиналов результата.")
        self.assertRedirects(self.client.post(url, {
            "version": self.task.version, "command_key": uuid4(), "text": "Текстовый результат",
        }), detail)
        self.assertEqual(self.task.events.get(kind="completed").text, "Текстовый результат")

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
        self.owner.user_permissions.remove(Permission.objects.get(
            content_type__app_label="documents", codename="view_document",
        ))
        self.assertEqual(self.client.post(url, data).status_code, 403)
        self.assertNotContains(self.client.get(detail), self.document.title)

    def test_register_completed_with_archived_results_and_retry(self):
        other = Document.objects.create(
            title="Акт сверки", document_type=self.document.document_type, direction=self.direction,
            organization_scope="common", document_date=self.document.document_date,
            registered_by=self.owner, original_filename="act.txt",
            relative_path="ГСМ/Общие/2026/act.txt", sha256="b" * 64, size_bytes=12,
        )
        self.client.force_login(self.owner)
        url = reverse("tasks:register")
        self.assertContains(self.client.get(url), "Номера документов результата")
        for title, text, originals in (
            ("Выполнено по отчёту", "", [self.document]),
            ("Выполнено по двум документам", "Готово", [self.document, other]),
        ):
            with self.subTest(title=title):
                data = self.registration_form_data(title)
                data.update(result=text, result_document_ids=", ".join(str(doc.pk) for doc in reversed(originals)))
                response = self.client.post(url, data)
                task = Task.objects.get(registration_key=data["registration_key"])
                self.assertRedirects(response, reverse("tasks:detail", args=[task.pk]))
                self.assertEqual((task.status, task.assignee_id, task.version), (TaskStatus.COMPLETED, self.owner.pk, 1))
                self.assertCountEqual(
                    task.document_links.values_list("document_id", "role"),
                    [(doc.pk, DocumentRole.RESULT) for doc in originals],
                )
                self.assertEqual(list(task.events.order_by("pk").values_list("kind", flat=True)), ["registered", "completed"])
                result = task.events.get(kind=TaskEvent.Kind.COMPLETED)
                self.assertEqual(result.text, text)
                self.assertEqual(result.details["result_documents"], [
                    {"document_id": doc.pk, "title": doc.title, "sha256": doc.sha256} for doc in originals
                ])

        snapshot = result.details
        Document.objects.filter(pk=self.document.pk).update(
            is_deleted=True, replaced_by=other, title="Изменённое название",
        )
        add_task = Permission.objects.get(content_type__app_label="tasks", codename="add_task")
        self.owner.user_permissions.remove(add_task)
        replay = data | {"result_document_ids": f"{self.document.pk}, {other.pk}"}
        self.assertRedirects(self.client.post(url, replay), response.url)
        self.assertEqual(self.client.post(url, data | {"registration_key": uuid4()}).status_code, 403)
        self.assertEqual(self.client.post(url, data | {"result_document_ids": str(other.pk)}).status_code, 409)
        self.assertEqual(task.document_links.count(), 2)
        self.assertEqual(task.events.count(), 2)
        result.refresh_from_db()
        self.assertEqual(result.details, snapshot)
        self.assertContains(self.client.get(response.url), f"№ {self.document.pk} — {self.document.title}")
        view_document = Permission.objects.get(content_type__app_label="documents", codename="view_document")
        self.owner.user_permissions.remove(view_document)
        self.assertEqual(self.client.post(url, data).status_code, 403)

    def registration_form_data(self, title):
        return {
            "registration_key": uuid4(), "status": TaskStatus.COMPLETED, "title": title,
            "description": "Фактическое основание", "direction": self.direction.pk, "priority": 1,
        }

    def test_completed_registration_rejects_unavailable_originals(self):
        url = reverse("tasks:register")
        data = self.registration_form_data("Завершённая регистрация")
        self.client.force_login(self.owner)
        self.assertEqual(self.client.post(url, data).status_code, 400)
        self.assertEqual(self.client.post(url, data | {"result_document_ids": [self.document.pk + 100]}).status_code, 409)
        data["result_document_ids"] = [self.document.pk]
        Document.objects.filter(pk=self.document.pk).update(is_deleted=True)
        self.assertEqual(self.client.post(url, data).status_code, 409)
        Document.objects.filter(pk=self.document.pk).update(is_deleted=False)
        change_task_document(**self.command(role=DocumentRole.RESULT))
        DocumentMovement.objects.create(
            id=uuid4(), document=self.document, actor=self.owner,
            source_path=self.document.relative_path, target_path="ГСМ/Общие/2026/checked.txt", payload={},
        )
        self.assertEqual(self.client.post(url, data).status_code, 409)
        card = self.client.get(reverse("tasks:detail", args=[self.task.pk]))
        self.assertEqual(len(card.context["result_page"]), 0)
        self.denied.user_permissions.add(Permission.objects.get(content_type__app_label="tasks", codename="add_task"))
        self.client.force_login(self.denied)
        self.assertNotContains(self.client.get(url), "Номера документов результата")
        self.assertEqual(self.client.post(url, data).status_code, 403)
        self.assertFalse(Task.objects.filter(registration_key=data["registration_key"]).exists())

    def test_completed_registration_rolls_back_result_and_history_together(self):
        fields = {
            "actor": self.owner, "registration_key": uuid4(), "status": TaskStatus.COMPLETED, "result": "",
            "title": "Выполнено", "description": "Основание", "direction": self.direction,
            "organizations": [], "period_start": None, "period_end": None, "due_at": None, "priority": 1,
            "result_document_ids": [self.document.pk],
        }
        insert_links = TaskDocument.objects.bulk_create
        insert_event = TaskEvent.objects.create

        def invalid_link(links):
            links[0].role = "invalid"
            insert_links(links)

        def invalid_completion(**event):
            if event["kind"] == TaskEvent.Kind.COMPLETED:
                event["details"] = {}
            return insert_event(**event)

        for manager, method, failure, constraint in (
            (TaskDocument.objects, "bulk_create", invalid_link, "tasks_document_role_ck"),
            (TaskEvent.objects, "create", invalid_completion, "tasks_event_text_present"),
        ):
            with self.subTest(constraint=constraint), patch.object(manager, method, side_effect=failure):
                with self.assertRaises(IntegrityError) as violation:
                    register_task(**fields)
                error = violation.exception.__cause__
                self.assertEqual((error.sqlstate, error.diag.constraint_name), ("23514", constraint))
                self.assertFalse(Task.objects.filter(registration_key=fields["registration_key"]).exists())
                self.assertFalse(self.document.task_links.exists())
                self.assertFalse(TaskEvent.objects.filter(kind=TaskEvent.Kind.COMPLETED).exists())
        task = register_task(**fields)
        self.assertEqual(register_task(**fields).pk, task.pk)
        self.assertEqual(task.document_links.get().document_id, self.document.pk)
        self.assertEqual(task.events.filter(kind=TaskEvent.Kind.COMPLETED).count(), 1)

    def test_register_from_document_context_and_exact_replay(self):
        organization = Organization.objects.create(name="Организация", external_id="org-source")
        second_org = Organization.objects.create(name="Другая", external_id="org-second")
        self.document.organization_scope = "organizations"
        self.document.period_start = date(2026, 11, 1)
        self.document.period_end = date(2026, 11, 30)
        self.document.save(update_fields=["organization_scope", "period_start", "period_end"])
        self.document.organizations.add(organization, second_org)
        self.client.force_login(self.owner)
        url = reverse("document_task_register", args=[self.document.pk])
        self.assertContains(self.client.get(reverse("documents:detail", args=[self.document.pk])), url)
        form = self.client.get(url).context["form"]
        self.assertEqual(form.initial["direction"], self.direction.pk)
        self.assertCountEqual(form.initial["organizations"], [organization, second_org])
        self.assertEqual(form.initial["period_start"], self.document.period_start)
        self.assertEqual(form.initial["period_end"], self.document.period_end)
        data = self.registration_form_data("Задача из документа") | {
            "status": TaskStatus.NEW, "registration_key": form["registration_key"].value(),
            "basis_revision": form["basis_revision"].value(),
            "organizations": [organization.pk, second_org.pk],
            "period_start": self.document.period_start, "period_end": self.document.period_end,
        }
        csrf = Client(enforce_csrf_checks=True)
        csrf.force_login(self.owner)
        self.assertEqual(csrf.post(url, data).status_code, 403)
        response = self.client.post(url, data)
        task = Task.objects.get(registration_key=data["registration_key"])
        self.assertRedirects(response, reverse("tasks:detail", args=[task.pk]))
        self.assertEqual(task.version, 2)
        self.assertCountEqual(task.organizations.all(), [organization, second_org])
        self.assertEqual(task.document_links.get().document_id, self.document.pk)
        self.assertEqual(task.document_links.get().role, DocumentRole.BASIS)
        event = task.events.get(kind=TaskEvent.Kind.DOCUMENT_ATTACHED)
        self.assertEqual(event.details["document_sha256"], self.document.sha256)
        self.assertEqual(event.details["document_id"], self.document.pk)
        self.assertEqual(Document.objects.count(), 1)
        self.assertEqual(self.client.post(reverse("tasks:register"), data).status_code, 409)
        Document.objects.filter(pk=self.document.pk).update(is_deleted=True)
        self.assertRedirects(self.client.post(url, data), response.url)
        self.assertEqual(self.client.post(url, data | {"registration_key": uuid4()}).status_code, 409)
        self.assertEqual(task.events.count(), 2)
        self.assertEqual(task.document_links.count(), 1)
        self.assertEqual(self.client.get(url).status_code, 409)
        self.owner.user_permissions.remove(Permission.objects.get(
            content_type__app_label="tasks", codename="add_task",
        ))
        self.assertRedirects(self.client.post(url, data), response.url)
        self.owner.user_permissions.remove(Permission.objects.get(
            content_type__app_label="documents", codename="view_document",
        ))
        self.assertEqual(self.client.post(url, data).status_code, 403)

    def test_register_from_document_rejects_stale_and_pending_source(self):
        self.client.force_login(self.owner)
        url = reverse("document_task_register", args=[self.document.pk])
        form = self.client.get(url).context["form"]
        self.assertIsNone(form.initial["period_start"])
        self.assertEqual(form.initial["organizations"], [])
        data = self.registration_form_data("Основание") | {
            "status": TaskStatus.NEW, "basis_revision": form["basis_revision"].value(),
        }
        DocumentEvent.objects.create(
            document=self.document, actor=self.owner, kind=DocumentEvent.Kind.RECLASSIFIED,
            text="Уточнена классификация",
        )
        self.assertEqual(self.client.post(url, data).status_code, 409)
        data["basis_revision"] = self.client.get(url).context["form"]["basis_revision"].value()
        self.assertFalse(Task.objects.filter(registration_key=data["registration_key"]).exists())
        DocumentMovement.objects.create(
            id=uuid4(), document=self.document, actor=self.owner,
            source_path=self.document.relative_path, target_path="ГСМ/Общие/2026/checked.txt", payload={},
        )
        self.assertEqual(self.client.get(url).status_code, 409)
        self.assertEqual(self.client.post(url, data).status_code, 409)
        self.assertFalse(Task.objects.filter(registration_key=data["registration_key"]).exists())
        self.client.force_login(self.denied)
        self.assertEqual(self.client.get(url).status_code, 403)
        self.assertEqual(self.client.post(url, data).status_code, 403)

    def test_register_from_replaced_document_keeps_exact_id(self):
        other = Document.objects.create(
            title="Новый оригинал", document_type=self.document.document_type, direction=self.direction,
            organization_scope="common", document_date=self.document.document_date,
            registered_by=self.owner, original_filename="new.txt",
            relative_path="ГСМ/Общие/2026/new.txt", sha256="b" * 64, size_bytes=8,
        )
        Document.objects.filter(pk=self.document.pk).update(replaced_by=other)
        self.client.force_login(self.owner)
        url = reverse("document_task_register", args=[self.document.pk])
        form = self.client.get(url).context["form"]
        data = self.registration_form_data("Историческое основание") | {
            "status": TaskStatus.NEW, "basis_revision": form["basis_revision"].value(),
        }
        response = self.client.post(url, data)
        task = Task.objects.get(registration_key=data["registration_key"])
        self.assertRedirects(response, reverse("tasks:detail", args=[task.pk]))
        self.assertEqual(task.document_links.get().document_id, self.document.pk)
        self.assertEqual(self.client.post(reverse("document_task_register", args=[other.pk]), data).status_code, 409)

    def test_register_from_document_rolls_back_basis_and_history(self):
        fields = {
            "actor": self.owner, "registration_key": uuid4(), "status": TaskStatus.COMPLETED,
            "result": "", "title": "Выполнено", "description": "Основание",
            "direction": self.direction, "organizations": [], "period_start": None,
            "period_end": None, "due_at": None, "priority": 1,
            "result_document_ids": [self.document.pk], "basis_document_id": self.document.pk,
            "basis_revision": 0,
        }
        insert_event = TaskEvent.objects.create

        def fail_attachment(**event):
            if event["kind"] == TaskEvent.Kind.DOCUMENT_ATTACHED:
                raise IntegrityError("Synthetic attachment history failure")
            return insert_event(**event)

        with patch.object(TaskEvent.objects, "create", side_effect=fail_attachment), self.assertRaises(IntegrityError):
            register_task(**fields)
        self.assertFalse(Task.objects.filter(registration_key=fields["registration_key"]).exists())
        self.assertFalse(self.document.task_links.exists())
        task = register_task(**fields)
        self.assertEqual(register_task(**fields).pk, task.pk)
        self.assertCountEqual(task.document_links.values_list("document_id", "role"), [
            (self.document.pk, DocumentRole.BASIS), (self.document.pk, DocumentRole.RESULT),
        ])
        self.assertEqual(task.events.count(), 3)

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


class ConcurrentSourceRegistrationTests(TransactionTestCase):
    def test_source_change_serializes_with_registration(self):
        actor = get_user_model().objects.create_user(username="source-concurrent")
        actor.user_permissions.add(*Permission.objects.filter(
            content_type__app_label="tasks", codename__in=("view_task", "add_task"),
        ), Permission.objects.get(content_type__app_label="documents", codename="view_document"))
        direction = Direction.objects.create(code="fuel", name="ГСМ")
        kind = DocumentType.objects.create(code="report", name="Отчёт")
        document = Document.objects.create(
            title="Оригинал", document_type=kind, direction=direction, organization_scope="common",
            document_date=date(2026, 12, 14), registered_by=actor, original_filename="source.txt",
            relative_path="ГСМ/Общие/2026/source.txt", sha256="a" * 64, size_bytes=8,
        )
        key = uuid4()
        attempted = Event()

        def register():
            close_old_connections()
            try:
                attempted.set()
                return register_task(
                    actor=actor, registration_key=key, status=TaskStatus.NEW, result="",
                    organizations=[], title="Задача", description="Основание", direction=direction,
                    period_start=None, period_end=None, due_at=None, priority=1,
                    basis_document_id=document.pk, basis_revision=0,
                )
            except TaskConflict:
                return "conflict"
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=1) as pool:
            with transaction.atomic():
                locked = Document.objects.select_for_update().get(pk=document.pk)
                future = pool.submit(register)
                self.assertTrue(attempted.wait(timeout=10))
                locked.is_deleted = True
                locked.save(update_fields=["is_deleted"])
            self.assertEqual(future.result(timeout=10), "conflict")
        self.assertFalse(Task.objects.filter(registration_key=key).exists())
        self.assertFalse(document.task_links.exists())


class ConcurrentResultSelectionTests(TransactionTestCase):
    def test_detach_serializes_with_completion(self):
        actor = get_user_model().objects.create_user(username="result-concurrent")
        actor.user_permissions.add(*Permission.objects.filter(
            content_type__app_label="tasks", codename__in=("view_task", "add_task"),
        ), Permission.objects.get(content_type__app_label="documents", codename="view_document"))
        direction = Direction.objects.create(code="fuel", name="ГСМ")
        kind = DocumentType.objects.create(code="report", name="Отчёт")
        document = Document.objects.create(
            title="Оригинал", document_type=kind, direction=direction, organization_scope="common",
            document_date=date(2026, 12, 14), registered_by=actor, original_filename="source.txt",
            relative_path="ГСМ/Общие/2026/result.txt", sha256="a" * 64, size_bytes=8,
        )
        task = register_task(
            actor=actor, registration_key=uuid4(), status=TaskStatus.IN_PROGRESS, result="",
            organizations=[], title="Задача", description="Основание", direction=direction,
            period_start=None, period_end=None, due_at=None, priority=1,
        )
        TaskDocument.objects.create(task=task, document=document, role=DocumentRole.RESULT)
        data = {"task_id": task.pk, "actor": actor, "kind": TaskEvent.Kind.COMPLETED,
                "version": task.version, "command_key": uuid4(), "result_document_ids": [document.pk]}
        attempted = Event()

        def complete():
            close_old_connections()
            try:
                attempted.set()
                apply_command(**data)
                return "completed"
            except TaskConflict:
                return "conflict"
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=1) as pool:
            with transaction.atomic():
                Task.objects.select_for_update().get(pk=task.pk)
                future = pool.submit(complete)
                self.assertTrue(attempted.wait(timeout=10))
                change_task_document(
                    task_id=task.pk, actor=actor, kind=TaskEvent.Kind.DOCUMENT_DETACHED,
                    version=task.version, command_key=uuid4(), document_id=document.pk,
                    role=DocumentRole.RESULT, text="Ошибочная связь",
                )
            self.assertEqual(future.result(timeout=10), "conflict")
        task.refresh_from_db()
        self.assertEqual(task.status, TaskStatus.IN_PROGRESS)
        self.assertFalse(task.document_links.exists())
        self.assertFalse(task.events.filter(kind=TaskEvent.Kind.COMPLETED).exists())
        with self.assertRaises(TaskConflict):
            apply_command(**(data | {"version": task.version}))
        self.assertFalse(task.events.filter(kind=TaskEvent.Kind.COMPLETED).exists())
