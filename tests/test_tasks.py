from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from threading import Barrier
from unittest.mock import patch
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.core.exceptions import PermissionDenied
from django.db import IntegrityError, close_old_connections, connection, connections, transaction
from django.test import TestCase, TransactionTestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from directories.models import Department, Direction, Organization
from tasks.models import Task, TaskEvent, TaskPriority, TaskStatus
from tasks.queries import registry_tasks, workspace_counts
from tasks.services import TaskConflict, apply_command, register_task

User = get_user_model()


def worker(username):
    actor = User.objects.create_user(username=username)
    actor.user_permissions.add(*Permission.objects.filter(
        content_type__app_label="tasks", codename__in=("view_task", "add_task")
    ))
    return actor


def registration(actor, direction, **overrides):
    return {
        "actor": actor,
        "registration_key": uuid4(),
        "status": TaskStatus.NEW,
        "result": "",
        "organizations": [],
        "title": "Проверка путевого листа",
        "description": "Устное поручение",
        "direction": direction,
        "period_start": None,
        "period_end": None,
        "due_at": None,
        "priority": TaskPriority.NORMAL,
        **overrides,
    }


class TaskTests(TestCase):
    def setUp(self):
        self.actor = worker("analyst")
        self.other = worker("other")
        self.direction = Direction.objects.create(code="waybills", name="Путевые листы")
        self.organization = Organization.objects.create(name="Организация", external_id="org-a")

    def test_workspace_metrics_match_registry(self):
        now = timezone.now()
        own = register_task(**registration(
            self.actor, self.direction, status=TaskStatus.WAITING,
            wait_reason="Ответ", wait_until=now + timedelta(hours=1),
            due_at=now - timedelta(hours=1), title="Моя открытая",
        ))
        Task.objects.filter(pk=own.pk).update(wait_until=now - timedelta(minutes=1))
        register_task(**registration(self.other, self.direction, title="Свободная"))
        register_task(**registration(
            self.other, self.direction, status=TaskStatus.IN_PROGRESS, title="Чужая открытая",
        ))
        register_task(**registration(
            self.actor, self.direction, status=TaskStatus.COMPLETED,
            result="Готово", title="Завершённая",
        ))
        deleted = register_task(**registration(self.actor, self.direction, title="Удалённая"))
        Task.objects.filter(pk=deleted.pk).update(deleted_at=now)
        with self.assertNumQueries(4):
            individual = {
                scope: registry_tasks({"scope": scope}, self.actor, now=now).count()
                for scope in ("attention", "check", "overdue", "unassigned")
            }
        with self.assertNumQueries(1):
            combined = workspace_counts(self.actor, now)
        self.assertEqual(combined, individual)
        self.assertEqual(combined, {"attention": 1, "check": 1, "overdue": 1, "unassigned": 1})
        self.client.force_login(self.actor)
        response = self.client.get(reverse("home"))
        self.assertContains(response, "Рабочий центр")
        self.assertContains(response, '<span class="visually-hidden">0</span>', html=True)
        self.assertContains(response, '<span class="visually-hidden">непрочитанных</span>', html=True)
        self.assertContains(response, 'data-vq-icon="bell"')
        self.assertContains(response, "Срок контроля истёк")
        self.assertContains(response, f'href="{reverse("tasks:register")}"')
        self.assertNotContains(response, f'href="{reverse("tasks:summary")}"')
        self.assertContains(response, own.title)
        self.assertNotContains(response, "Чужая открытая")
        self.assertNotContains(response, "Завершённая")
        self.assertNotContains(response, "Удалённая")
        self.assertEqual({item["scope"]: item["count"] for item in response.context["metrics"]}, {
            "attention": 1, "check": 1, "overdue": 1, "unassigned": 1,
        })
        for metric in response.context["metrics"]:
            url = reverse("tasks:index") + "?scope=" + metric["scope"]
            self.assertContains(response, f'href="{url}"')
            registry = self.client.get(reverse("tasks:index"), {"scope": metric["scope"]})
            self.assertEqual(registry.context["page"].paginator.count, metric["count"])
        with patch("tasks.views.timezone") as clock:
            clock.now.return_value = now
            self.assertContains(self.client.get(reverse("tasks:index"), {"scope": "check"}), own.title)
            clock.now.assert_called_once_with()
            clock.now.reset_mock()
            card = self.client.get(reverse("tasks:detail", args=[own.pk]))
            self.assertTrue(card.context["overdue"])
            self.assertTrue(card.context["wait_due"])
            clock.now.assert_called_once_with()
        flow = self.client.get(reverse("home"), {"scope": "flow"})
        self.assertContains(flow, "Чужая открытая")
        self.assertContains(flow, f'href="{reverse("tasks:detail", args=[own.pk])}?scope=flow"')
        denied = User.objects.create_user(username="without-tasks")
        self.client.force_login(denied)
        fallback = self.client.get(reverse("home"))
        self.assertNotContains(fallback, own.title)
        self.assertNotContains(fallback, 'data-vq-icon="bell"')
        self.assertNotContains(fallback, f'href="{reverse("tasks:register")}"')

    def test_workspace_empty_and_read_only(self):
        self.actor.user_permissions.remove(Permission.objects.get(
            content_type__app_label="tasks", codename="add_task",
        ))
        self.client.force_login(self.actor)
        response = self.client.get(reverse("home"))
        self.assertEqual(response.status_code, 200)
        self.assertTrue(all(metric["count"] == 0 for metric in response.context["metrics"]))
        self.assertContains(response, "В этой выборке нет открытых задач.")
        self.assertContains(response, "Ожиданий пока нет.")
        self.assertNotContains(response, "Можно принять")
        self.assertNotContains(response, f'href="{reverse("tasks:register")}"')

    def test_registry_filters_historical_classifiers_and_period(self):
        additional = Direction.objects.create(code="timesheet", name="Табель")
        second_org = Organization.objects.create(name="Другая", external_id="org-b")
        task = register_task(**registration(
            self.actor, self.direction, title="Основная", description="Уникальное основание",
            status=TaskStatus.IN_PROGRESS, additional_direction=additional,
            organizations=[self.organization, second_org], priority=TaskPriority.HIGH,
            period_start=date(2026, 11, 1), period_end=date(2026, 11, 30),
        ))
        register_task(**registration(self.other, self.direction, title="Другая"))
        Direction.objects.filter(pk__in=[self.direction.pk, additional.pk]).update(is_active=False)
        Organization.objects.filter(pk=self.organization.pk).update(is_active=False)
        User.objects.filter(pk=self.actor.pk).update(is_active=False)
        self.client.force_login(self.other)
        url = reverse("tasks:index")
        for direction in (self.direction, additional):
            response = self.client.get(url, {
                "q": "уникальное основание", "direction": direction.pk,
                "organization": self.organization.pk, "assignee": self.actor.pk,
                "priority": 2, "state": "in_progress", "date_from": "2026-11-30", "date_to": "2026-12-01",
            })
            self.assertEqual(list(response.context["page"]), [task])
            self.assertEqual(response.context["page"].paginator.count, 1)
        for filters in (
            {"date_from": "2026-12-01"}, {"date_to": "2026-10-31"}, {"priority": "3"},
            {"assignee": self.other.pk}, {"date_from": "invalid"},
            {"date_from": "2026-12-01", "date_to": "2026-11-01"},
            {"overdue": "bad"}, {"scope": "bad"}, {"direction": "bad"},
        ):
            with self.subTest(filters=filters):
                self.assertFalse(list(self.client.get(url, filters).context["page"]))

    def test_work_order_and_computed_flags_at_exact_boundary(self):
        now = timezone.now()
        def create(title, **fields):
            return register_task(**registration(self.actor, self.direction, title=title, **fields))
        assigned = create("Назначена", due_at=now + timedelta(days=1))
        Task.objects.filter(pk=assigned.pk).update(assignee=self.actor)
        free = create("Свободна")
        overdue = create("Срок", status=TaskStatus.IN_PROGRESS, due_at=now)
        waiting = create("Контроль", status=TaskStatus.WAITING, wait_reason="Ответ",
                         wait_until=now + timedelta(hours=1), priority=TaskPriority.HIGH)
        Task.objects.filter(pk=waiting.pk).update(wait_until=now)
        future = create("Будущее", status=TaskStatus.IN_PROGRESS, due_at=now + timedelta(seconds=1),
                        priority=TaskPriority.CRITICAL)
        completed = create("Завершена", status=TaskStatus.COMPLETED, result="Готово",
                           due_at=now - timedelta(days=1), priority=TaskPriority.CRITICAL)
        cancelled = create("Отменена", due_at=now - timedelta(days=1), priority=TaskPriority.CRITICAL)
        Task.objects.filter(pk=cancelled.pk).update(status=TaskStatus.CANCELLED)
        deleted = create("Удалена", due_at=now - timedelta(days=1))
        Task.objects.filter(pk=deleted.pk).update(deleted_at=now, assignee=self.actor)
        def ids(**filters):
            return list(registry_tasks(filters, self.actor, now=now).values_list("pk", flat=True))
        self.assertEqual(ids(), [waiting.pk, overdue.pk, future.pk, assigned.pk, free.pk,
                                 cancelled.pk, completed.pk])
        self.assertCountEqual(ids(scope="attention"), [assigned.pk, overdue.pk, waiting.pk])
        self.assertEqual(ids(overdue=1), [overdue.pk])
        self.assertEqual(ids(wait_due=1), [waiting.pk])
        self.assertEqual(ids(scope="unassigned"), [free.pk])
        self.assertCountEqual(ids(unassigned=1), [free.pk, cancelled.pk])
        self.assertEqual(ids(scope="deleted"), [deleted.pk])
        self.assertNotIn(deleted.pk, ids(overdue=1))
        self.assertCountEqual(ids(overdue=0), [waiting.pk, future.pk, assigned.pk, free.pk,
                                               cancelled.pk, completed.pk])
        self.assertFalse(registry_tasks({"overdue": 1}, self.actor, now=now - timedelta(microseconds=1)).exists())
        self.assertFalse(registry_tasks({"wait_due": 1}, self.actor, now=now - timedelta(microseconds=1)).exists())
        self.client.force_login(self.actor)
        with patch("config.workspace.timezone") as clock:
            clock.now.return_value = now
            clock.localdate.return_value = now.date()
            home = self.client.get(reverse("home"))
            clock.now.assert_called_once_with()
        with patch("tasks.views.timezone") as clock:
            clock.now.return_value = now
            for metric in home.context["metrics"]:
                page = self.client.get(reverse("tasks:index"), {"scope": metric["scope"]}).context["page"]
                self.assertEqual(page.paginator.count, metric["count"])
        self.assertEqual([row["task"].pk for row in home.context["rows"]], ids(scope="mine_open"))

    def test_registry_pagination_ties_and_query_count(self):
        task = register_task(**registration(self.actor, self.direction))
        self.client.force_login(self.actor)
        url = reverse("tasks:index")
        with CaptureQueriesContext(connection) as one:
            self.client.get(url)
        Task.objects.bulk_create([
            Task(title=f"Задача {index}", description="Основание", direction=self.direction,
                 created_by=self.actor, registration_key=uuid4(), created_at=task.created_at)
            for index in range(26)
        ])
        with CaptureQueriesContext(connection) as many:
            first = self.client.get(url)
        self.assertEqual(len(one), len(many))
        second = self.client.get(url, {"page": 2})
        expected = list(Task.objects.order_by("-pk").values_list("pk", flat=True))
        self.assertEqual([item.pk for item in first.context["page"]] +
                         [item.pk for item in second.context["page"]], expected)

    def test_registration_retry_and_relationships(self):
        fields = registration(self.actor, self.direction, organizations=[self.organization])
        task = register_task(**fields)
        self.assertEqual(register_task(**fields).pk, task.pk)
        self.assertEqual(task.events.count(), 1)
        self.assertEqual(task.organizations.get(), self.organization)
        with self.assertRaises(TaskConflict):
            register_task(**(fields | {"title": "Другой запрос"}))
        self.assertEqual(Task.objects.count(), 1)
        self.assertEqual(task.events.get().details["organization_ids"], [self.organization.pk])
        with self.assertRaises(IntegrityError), transaction.atomic():
            task.organizations.through.objects.create(task=task, organization=self.organization)

    def test_mixed_directions_one_task_and_historical_edit(self):
        additional = Direction.objects.create(code="timesheet", name="Табель")
        fields = registration(
            self.actor, self.direction, status=TaskStatus.IN_PROGRESS,
            additional_direction=additional,
        )
        task = register_task(**fields)
        self.assertEqual(register_task(**fields).pk, task.pk)
        self.assertEqual(task.events.get(kind="registered").details["additional_direction_id"], additional.pk)
        with self.assertRaises(TaskConflict):
            register_task(**(fields | {"additional_direction": None}))
        self.client.force_login(self.actor)
        for direction in (self.direction, additional):
            response = self.client.get(reverse("tasks:index"), {"direction": direction.pk})
            self.assertEqual([item.pk for item in response.context["page"]], [task.pk])
        self.assertEqual(registry_tasks({}, self.actor).count(), 1)
        self.assertContains(self.client.get(reverse("tasks:detail", args=[task.pk])), additional.name)
        with self.assertRaises(TaskConflict):
            register_task(**registration(self.actor, self.direction, additional_direction=self.direction))
        with self.assertRaises(IntegrityError), transaction.atomic():
            Task.objects.filter(pk=task.pk).update(additional_direction=self.direction)
        additional.is_active = False
        additional.save(update_fields=["is_active"])
        with self.assertRaises(TaskConflict):
            register_task(**registration(self.actor, self.direction, additional_direction=additional))
        command = {
            "task_id": task.pk, "actor": self.actor, "kind": TaskEvent.Kind.EDITED,
            "version": 1, "command_key": uuid4(), "changes": {"additional_direction": None},
        }
        apply_command(**command)
        apply_command(**command)
        task.refresh_from_db()
        self.assertIsNone(task.additional_direction_id)
        self.assertEqual(task.version, 2)
        event = task.events.get(kind="edited")
        self.assertEqual(event.details["differences"]["additional_direction"], {
            "before": {"id": additional.pk, "name": additional.name}, "after": None,
        })
        self.assertEqual(registry_tasks({"direction": additional}, self.actor).count(), 0)
        self.assertEqual(Task.objects.count(), 1)

    def test_mixed_work_primary_result_then_personal_handoff(self):
        additional = Direction.objects.create(code="timesheet", name="Табель")
        department = Department.objects.create(code="timesheet", name="Отдел табеля")
        self.other.department = department
        self.other.save(update_fields=["department"])
        task = register_task(**registration(
            self.actor, self.direction, status=TaskStatus.IN_PROGRESS, additional_direction=additional,
        ))
        command = {
            "task_id": task.pk, "actor": self.actor, "version": 1,
            "command_key": uuid4(), "kind": TaskEvent.Kind.PRIMARY_COMPLETED,
            "text": "ПЛ исправлены, требуется исправить табель", "continuation_department": department,
        }
        with self.assertRaises(PermissionDenied):
            apply_command(**(command | {"actor": self.other}))
        self.client.force_login(self.actor)
        url = reverse("tasks:command", args=[task.pk, "primary_completed"])
        data = {"version": 1, "command_key": command["command_key"], "text": command["text"],
                "continuation_department": department.pk}
        self.assertEqual(self.client.post(url, data).status_code, 302)
        self.assertEqual(self.client.post(url, data).status_code, 302)
        with self.assertRaises(TaskConflict):
            apply_command(**(command | {"text": "Другой результат"}))
        task.refresh_from_db()
        self.assertEqual(task.assignee_id, self.actor.pk)
        self.assertEqual(task.status, TaskStatus.IN_PROGRESS)
        self.assertEqual(task.version, 2)
        first = task.events.get(kind="primary_completed")
        self.assertEqual(first.details["continuation_department_id"], department.pk)
        self.assertEqual(first.details["direction_id"], self.direction.pk)
        self.assertEqual(first.details["additional_direction_id"], additional.pk)
        apply_command(
            task_id=task.pk, actor=self.other, version=2, command_key=uuid4(),
            kind=TaskEvent.Kind.CLAIMED, text="Принимаю исправление табеля",
        )
        apply_command(
            task_id=task.pk, actor=self.other, version=3, command_key=uuid4(),
            kind=TaskEvent.Kind.COMPLETED, text="ПЛ и табель исправлены",
        )
        task.refresh_from_db()
        self.assertEqual(task.assignee_id, self.other.pk)
        self.assertEqual(task.status, TaskStatus.COMPLETED)
        self.assertEqual(task.events.get(kind="completed").text, "ПЛ и табель исправлены")
        self.assertEqual(task.events.get(kind="primary_completed").pk, first.pk)
        self.assertEqual(task.events.filter(kind="primary_completed").count(), 1)
        self.assertEqual(Task.objects.count(), 1)

    def test_mixed_work_uses_common_completion_without_extra_requirements(self):
        additional = Direction.objects.create(code="timesheet", name="Табель")
        department = Department.objects.create(code="timesheet", name="Отдел табеля")
        fields = registration(
            self.actor, self.direction, status=TaskStatus.COMPLETED,
            additional_direction=additional, result="Обе части выполнены",
        )
        historical = register_task(**fields)
        self.assertEqual(register_task(**fields).pk, historical.pk)
        self.assertEqual(list(historical.events.order_by("pk").values_list("kind", flat=True)),
                         ["registered", "completed"])
        task = register_task(**registration(
            self.actor, self.direction, status=TaskStatus.IN_PROGRESS, additional_direction=additional,
        ))
        apply_command(
            task_id=task.pk, actor=self.actor, version=1, command_key=uuid4(),
            kind=TaskEvent.Kind.PRIMARY_COMPLETED, text="ПЛ исправлены", continuation_department=department,
        )
        for version, value in ((2, None), (3, additional)):
            apply_command(
                task_id=task.pk, actor=self.actor, version=version, command_key=uuid4(),
                kind=TaskEvent.Kind.EDITED, changes={"additional_direction": value},
            )
        self.assertNotEqual(self.actor.department_id, department.pk)
        apply_command(
            task_id=task.pk, actor=self.actor, version=4, command_key=uuid4(),
            kind=TaskEvent.Kind.COMPLETED, text="Обе части выполнены",
        )
        task.refresh_from_db()
        self.assertEqual(task.status, TaskStatus.COMPLETED)
        self.assertEqual(task.assignee_id, self.actor.pk)
        self.assertEqual(task.events.get(kind="primary_completed").text, "ПЛ исправлены")
        self.assertEqual(task.events.filter(kind="primary_completed").count(), 1)
        ordinary = register_task(**registration(
            self.actor, self.direction, status=TaskStatus.IN_PROGRESS, additional_direction=additional,
        ))
        apply_command(
            task_id=ordinary.pk, actor=self.actor, version=1, command_key=uuid4(),
            kind=TaskEvent.Kind.COMPLETED, text="Обе части выполнены",
        )
        ordinary.refresh_from_db()
        self.assertEqual(ordinary.status, TaskStatus.COMPLETED)
        self.assertFalse(ordinary.events.filter(kind="primary_completed").exists())

    def test_active_classification_and_authorization(self):
        self.organization.is_active = False
        self.organization.save()
        with self.assertRaises(TaskConflict):
            register_task(**registration(self.actor, self.direction, organizations=[self.organization]))
        self.direction.is_active = False
        self.direction.save()
        with self.assertRaises(TaskConflict):
            register_task(**registration(self.actor, self.direction))
        denied = User.objects.create_user(username="denied")
        with self.assertRaises(PermissionDenied):
            register_task(**registration(denied, self.direction))
        self.assertFalse(Task.objects.exists())

    def test_complete_registration_without_fictitious_take(self):
        task = register_task(**registration(
            self.actor, self.direction, status=TaskStatus.COMPLETED, result="Проверка выполнена"
        ))
        self.assertEqual(task.assignee_id, self.actor.pk)
        self.assertEqual(list(task.events.order_by("pk").values_list("kind", flat=True)),
                         ["registered", "completed"])
        with self.assertRaises(TaskConflict):
            register_task(**registration(self.actor, self.direction, status=TaskStatus.COMPLETED))

    def test_take_comment_complete_and_retry(self):
        task = register_task(**registration(self.actor, self.direction))
        take = {"task_id": task.pk, "actor": self.other, "kind": TaskEvent.Kind.TAKEN,
                "version": 1, "command_key": uuid4()}
        apply_command(**take)
        apply_command(**take)
        task.refresh_from_db()
        self.assertEqual(task.assignee, self.other)
        self.assertEqual(task.version, 2)
        complete = {"task_id": task.pk, "actor": self.other, "kind": TaskEvent.Kind.COMPLETED,
                    "version": 2, "command_key": uuid4(), "text": "Результат"}
        with self.assertRaises(PermissionDenied):
            apply_command(**(complete | {"actor": self.actor}))
        apply_command(**complete)
        apply_command(**complete)
        with self.assertRaises(TaskConflict):
            apply_command(**(complete | {"text": "Другой результат"}))
        task.refresh_from_db()
        self.assertEqual(task.status, TaskStatus.COMPLETED)
        self.assertEqual(task.events.count(), 3)
        apply_command(task_id=task.pk, actor=self.actor, kind=TaskEvent.Kind.COMMENT,
                      version=task.version, command_key=uuid4(), text="Уточнение")
        self.assertEqual(task.events.count(), 4)

    def test_comments_from_stale_cards_preserve_state_and_retry(self):
        task = register_task(**registration(self.actor, self.direction, status=TaskStatus.IN_PROGRESS))
        url = reverse("tasks:command", args=[task.pk, "comment"])
        first = {"version": 1, "command_key": uuid4(), "text": "Первый комментарий"}
        second = {"version": 1, "command_key": uuid4(), "text": "Второй комментарий"}
        apply_command(
            task_id=task.pk, actor=self.actor, kind=TaskEvent.Kind.EDITED,
            version=1, command_key=uuid4(), changes={"title": "Изменённая задача"},
        )
        self.client.force_login(self.actor)
        self.assertEqual(self.client.post(url, first).status_code, 302)
        self.client.force_login(self.other)
        self.assertEqual(self.client.post(url, second).status_code, 302)
        self.assertEqual(self.client.post(url, second).status_code, 302)
        self.assertEqual(self.client.post(url, second | {"text": "Другой текст"}).status_code, 409)
        task.refresh_from_db()
        self.assertEqual(task.title, "Изменённая задача")
        self.assertEqual(task.version, 2)
        self.assertCountEqual(
            task.events.filter(kind=TaskEvent.Kind.COMMENT).values_list("text", flat=True),
            [first["text"], second["text"]],
        )
        apply_command(
            task_id=task.pk, actor=self.actor, kind=TaskEvent.Kind.COMPLETED,
            version=2, command_key=uuid4(), text="Выполнено",
        )
        task.refresh_from_db()
        self.assertEqual(task.status, TaskStatus.COMPLETED)
        self.assertEqual(task.version, 3)

    def test_http_permissions_and_post_only(self):
        self.client.force_login(self.actor)
        self.assertEqual(self.client.get(reverse("tasks:index")).status_code, 200)
        self.assertEqual(self.client.get(reverse("tasks:register")).status_code, 200)
        response = self.client.post(reverse("tasks:register"), {
            "registration_key": uuid4(), "title": "Работа", "description": "Основание",
            "direction": self.direction.pk, "status": "in_progress", "priority": 1,
        })
        self.assertEqual(response.status_code, 302)
        task = Task.objects.get()
        detail = reverse("tasks:detail", args=[task.pk])
        url = reverse("tasks:command", args=[task.pk, "completed"])
        data = {"version": 1, "command_key": uuid4(), "text": "Результат"}
        self.client.force_login(self.other)
        self.assertIsNone(self.client.get(detail).context["complete"])
        self.assertEqual(self.client.post(url, data).status_code, 403)
        self.client.force_login(self.actor)
        self.assertEqual(self.client.get(detail).context["complete"]["url"], url)
        self.assertEqual(self.client.get(url).status_code, 405)
        self.assertRedirects(self.client.post(url, data), detail)
        self.assertIsNone(self.client.get(detail).context["complete"])
        self.assertRedirects(self.client.post(url, data), detail)
        new = data | {"command_key": uuid4()}
        self.assertContains(self.client.post(url, new), "Задача изменилась", status_code=409)
        self.assertContains(
            self.client.post(url, new | {"version": 2}),
            "Действие доступно для задачи в работе или ожидании", status_code=409,
        )
        self.assertEqual(Task.objects.get(pk=task.pk).version, 2)
        self.assertEqual(task.events.filter(kind=TaskEvent.Kind.COMPLETED).count(), 1)
        denied = User.objects.create_user(username="denied")
        self.client.force_login(denied)
        self.assertEqual(self.client.get(reverse("tasks:index")).status_code, 403)

    def test_waiting_registration_and_attention(self):
        now = timezone.now()
        fields = registration(self.actor, self.direction, status=TaskStatus.WAITING,
                              wait_reason="Ожидаем ответ", wait_until=now + timedelta(hours=1),
                              due_at=now - timedelta(hours=1))
        task = register_task(**fields)
        self.assertEqual(register_task(**fields).pk, task.pk)
        self.assertEqual(task.events.count(), 1)
        self.assertTrue(task.is_overdue(now))
        self.assertFalse(task.is_wait_due(now))
        self.assertTrue(task.is_wait_due(now + timedelta(hours=2)))
        self.assertEqual(task.status, TaskStatus.WAITING)
        self.assertEqual(list(registry_tasks({"scope": "attention"}, self.actor)), [task])
        self.assertFalse(registry_tasks({"scope": "attention"}, self.other).exists())
        with self.assertRaises(TaskConflict):
            register_task(**(fields | {"wait_until": now + timedelta(hours=2)}))
        with self.assertRaises(IntegrityError), transaction.atomic():
            Task.objects.filter(pk=task.pk).update(wait_reason="")

    def test_wait_extend_resume_and_complete(self):
        task = register_task(**registration(self.actor, self.direction, status=TaskStatus.IN_PROGRESS))
        deadline = timezone.now() + timedelta(hours=1)
        cmd = {"task_id": task.pk, "actor": self.actor, "kind": TaskEvent.Kind.WAITING,
               "version": 1, "command_key": uuid4(), "text": "Запрос отправлен", "wait_until": deadline}
        with self.assertRaises(PermissionDenied):
            apply_command(**(cmd | {"actor": self.other}))
        apply_command(**cmd)
        apply_command(**cmd)
        task.refresh_from_db()
        self.assertEqual(task.status, TaskStatus.WAITING)
        self.assertEqual(task.wait_until, deadline)
        with self.assertRaises(TaskConflict):
            apply_command(**(cmd | {"wait_until": deadline + timedelta(hours=1)}))
        apply_command(**(cmd | {"version": 2, "command_key": uuid4(), "text": "Повторный запрос",
                                "wait_until": deadline + timedelta(hours=2)}))
        apply_command(task_id=task.pk, actor=self.actor, kind=TaskEvent.Kind.RESUMED,
                      version=3, command_key=uuid4())
        task.refresh_from_db()
        self.assertEqual(task.status, TaskStatus.IN_PROGRESS)
        self.assertIsNone(task.wait_until)
        self.assertEqual(task.wait_reason, "")
        apply_command(**(cmd | {"version": 4, "command_key": uuid4()}))
        apply_command(task_id=task.pk, actor=self.actor, kind=TaskEvent.Kind.COMPLETED,
                      version=5, command_key=uuid4(), text="Ответ получен")
        task.refresh_from_db()
        self.assertEqual(task.status, TaskStatus.COMPLETED)
        self.assertIsNone(task.wait_until)
        self.assertEqual(task.events.filter(kind=TaskEvent.Kind.WAITING).count(), 3)

    def test_wait_http(self):
        self.client.force_login(self.actor)
        response = self.client.post(reverse("tasks:register"), {
            "registration_key": uuid4(), "title": "Исходящий запрос", "description": "Основание",
            "direction": self.direction.pk, "status": "waiting", "priority": 1,
            "wait_reason": "Ожидаем ответ", "wait_until": "2099-01-01T10:00",
        })
        self.assertEqual(response.status_code, 302)
        self.assertTrue(Task.objects.filter(status=TaskStatus.WAITING).exists())
        task = register_task(**registration(self.actor, self.direction, status=TaskStatus.IN_PROGRESS))
        response = self.client.post(reverse("tasks:command", args=[task.pk, "waiting"]), {
            "version": 1, "command_key": uuid4(), "text": "Ожидаем ответ",
            "wait_until": "2099-01-01T10:00",
        })
        self.assertEqual(response.status_code, 302)
        response = self.client.get(reverse("tasks:detail", args=[task.pk]))
        self.assertContains(response, "Ожидаем ответ")
        self.assertContains(response, "Продолжить работу")
        self.assertEqual(self.client.post(reverse("tasks:command", args=[task.pk, "resumed"]), {
            "version": 2, "command_key": uuid4()
        }).status_code, 302)

    def test_assignment_keeps_new_until_accepted(self):
        manager = worker("manager")
        manager.user_permissions.add(Permission.objects.get(content_type__app_label="tasks", codename="change_task"))
        task = register_task(**registration(self.actor, self.direction))
        cmd = {"task_id": task.pk, "actor": manager, "kind": TaskEvent.Kind.ASSIGNED,
               "version": 1, "command_key": uuid4(), "text": "Поручение", "assignee": self.other}
        apply_command(**cmd)
        apply_command(**cmd)
        task.refresh_from_db()
        self.assertEqual(task.status, TaskStatus.NEW)
        self.assertEqual(task.assignee_id, self.other.pk)
        self.assertTrue(registry_tasks({"scope": "attention"}, self.other).filter(pk=task.pk).exists())
        event = task.events.get(kind=TaskEvent.Kind.ASSIGNED)
        self.assertIsNone(event.previous_assignee_id)
        self.assertEqual(event.next_assignee_id, self.other.pk)
        with self.assertRaises(TaskConflict):
            apply_command(task_id=task.pk, actor=self.actor, kind=TaskEvent.Kind.TAKEN,
                          version=2, command_key=uuid4())
        apply_command(task_id=task.pk, actor=self.other, kind=TaskEvent.Kind.TAKEN,
                      version=2, command_key=uuid4())
        task.refresh_from_db()
        self.assertEqual(task.status, TaskStatus.IN_PROGRESS)

    def test_claim_and_transfer_waiting_preserve_control(self):
        now = timezone.now()
        task = register_task(**registration(
            self.actor, self.direction, status=TaskStatus.WAITING,
            wait_reason="Ожидаем ответ", wait_until=now + timedelta(hours=1),
            due_at=now + timedelta(days=1),
        ))
        outsider = worker("outsider")
        with self.assertRaises(PermissionDenied):
            apply_command(task_id=task.pk, actor=outsider, kind=TaskEvent.Kind.ASSIGNED,
                          version=1, command_key=uuid4(), text="Передача", assignee=self.other)
        claim = {"task_id": task.pk, "actor": self.other, "kind": TaskEvent.Kind.CLAIMED,
                 "version": 1, "command_key": uuid4(), "text": "Продолжение сменой"}
        apply_command(**claim)
        apply_command(**claim)
        with self.assertRaises(TaskConflict):
            apply_command(**(claim | {"text": "Другая причина"}))
        event = task.events.get(kind=TaskEvent.Kind.CLAIMED)
        self.assertEqual((event.previous_assignee_id, event.next_assignee_id),
                         (self.actor.pk, self.other.pk))
        outsider.is_active = False
        outsider.save()
        transfer = {"task_id": task.pk, "actor": self.other, "kind": TaskEvent.Kind.ASSIGNED,
                    "version": 2, "command_key": uuid4(), "text": "Передача"}
        with self.assertRaises(TaskConflict):
            apply_command(**transfer, assignee=outsider)
        apply_command(**transfer, assignee=self.actor)
        with self.assertRaises(TaskConflict):
            apply_command(**transfer, assignee=outsider)
        task.refresh_from_db()
        self.assertEqual(task.assignee_id, self.actor.pk)
        self.assertEqual(task.status, TaskStatus.WAITING)
        self.assertEqual(task.wait_until, now + timedelta(hours=1))
        self.assertEqual(task.due_at, now + timedelta(days=1))
        self.assertEqual(task.wait_reason, "Ожидаем ответ")

    def test_coordinator_scope_and_http_assignment(self):
        department = Department.objects.create(code="test_analysts", name="Аналитики")
        lead = worker("lead")
        target = worker("target")
        for user in (lead, target, self.actor):
            user.department = department
            user.save()
        coordinate = Permission.objects.get(content_type__app_label="tasks", codename="coordinate_task")
        lead.user_permissions.add(coordinate)
        task = register_task(**registration(self.actor, self.direction, status=TaskStatus.IN_PROGRESS))
        self.client.force_login(lead)
        url = reverse("tasks:command", args=[task.pk, "assigned"])
        data = {"version": 1, "command_key": uuid4(), "text": "Поручение", "assignee": self.other.pk}
        self.assertEqual(self.client.post(url, data).status_code, 403)
        data["assignee"] = target.pk
        self.assertEqual(self.client.post(url, data).status_code, 302)
        self.assertEqual(self.client.post(url, data).status_code, 302)
        lead.user_permissions.remove(coordinate)
        self.assertEqual(self.client.post(url, data).status_code, 302)
        self.assertEqual(self.client.post(url, data | {"version": 2, "command_key": uuid4(), "assignee": self.actor.pk}).status_code, 403)
        view_task = Permission.objects.get(content_type__app_label="tasks", codename="view_task")
        lead.user_permissions.remove(view_task)
        self.assertEqual(self.client.post(url, data).status_code, 403)
        lead.user_permissions.add(coordinate, view_task)
        task.refresh_from_db()
        self.assertEqual(task.assignee_id, target.pk)
        self.assertEqual(task.events.filter(kind=TaskEvent.Kind.ASSIGNED).count(), 1)
        self.assertContains(self.client.get(reverse("tasks:detail", args=[task.pk])), "Ответственный назначен")
        manager = worker("dept_manager")
        manager.department = department
        manager.save()
        manager.user_permissions.add(Permission.objects.get(content_type__app_label="tasks", codename="change_task"))
        with self.assertRaises(PermissionDenied):
            apply_command(task_id=task.pk, actor=lead, kind=TaskEvent.Kind.ASSIGNED,
                          version=2, command_key=uuid4(), text="Поручение", assignee=manager)
        free = register_task(**registration(self.actor, self.direction))
        with self.assertRaises(PermissionDenied):
            apply_command(task_id=free.pk, actor=lead, kind=TaskEvent.Kind.ASSIGNED,
                          version=1, command_key=uuid4(), text="Поручение", assignee=target)
        with self.assertRaises(PermissionDenied):
            apply_command(task_id=task.pk, actor=lead, kind=TaskEvent.Kind.COMPLETED,
                          version=2, command_key=uuid4(), text="Результат")

    def test_cancel_waiting_and_keep_history(self):
        now = timezone.now()
        task = register_task(**registration(
            self.actor, self.direction, status=TaskStatus.WAITING,
            wait_until=now + timedelta(hours=1), wait_reason="Ожидание",
            due_at=now - timedelta(hours=1),
        ))
        cmd = {"task_id": task.pk, "actor": self.actor, "kind": TaskEvent.Kind.CANCELLED,
               "version": 1, "command_key": uuid4(), "text": "Запрос отозван"}
        with self.assertRaises(PermissionDenied):
            apply_command(**(cmd | {"actor": self.other}))
        apply_command(**cmd)
        apply_command(**cmd)
        task.refresh_from_db()
        self.assertEqual(task.status, TaskStatus.CANCELLED)
        self.assertIsNone(task.wait_until)
        self.assertEqual(task.due_at, now - timedelta(hours=1))
        self.assertFalse(task.is_overdue(now))
        self.assertFalse(registry_tasks({"scope": "attention"}, self.actor).filter(pk=task.pk).exists())
        self.assertEqual(task.events.get(kind=TaskEvent.Kind.CANCELLED).details["previous_wait_reason"], "Ожидание")
        with self.assertRaises(TaskConflict):
            register_task(**registration(self.actor, self.direction, status=TaskStatus.CANCELLED))

    def test_reopen_and_recomplete_preserves_results(self):
        task = register_task(**registration(
            self.actor, self.direction, status=TaskStatus.COMPLETED, result="Первый результат"
        ))
        manager = worker("manager")
        manager.user_permissions.add(Permission.objects.get(content_type__app_label="tasks", codename="change_task"))
        cmd = {"task_id": task.pk, "actor": manager, "kind": TaskEvent.Kind.REOPENED,
               "version": 1, "command_key": uuid4(), "text": "Требуется уточнение"}
        with self.assertRaises(PermissionDenied):
            apply_command(**(cmd | {"actor": self.other}))
        apply_command(**cmd)
        task.refresh_from_db()
        self.assertEqual(task.status, TaskStatus.IN_PROGRESS)
        self.assertEqual(task.assignee_id, self.actor.pk)
        apply_command(task_id=task.pk, actor=self.actor, kind=TaskEvent.Kind.COMPLETED,
                      version=2, command_key=uuid4(), text="Новый результат")
        self.assertEqual(list(task.events.filter(kind=TaskEvent.Kind.COMPLETED).order_by("pk").values_list("text", flat=True)),
                         ["Первый результат", "Новый результат"])
        lead = worker("reopen_lead")
        lead.user_permissions.add(Permission.objects.get(content_type__app_label="tasks", codename="coordinate_task"))
        cmd = cmd | {"actor": lead, "version": 3, "command_key": uuid4()}
        with self.assertRaises(PermissionDenied):
            apply_command(**cmd)
        department = Department.objects.create(code="reopen_analysts", name="Аналитики")
        for user in (lead, self.actor):
            user.department = department
            user.save()
        apply_command(**cmd)
        task.refresh_from_db()
        self.assertEqual(task.status, TaskStatus.IN_PROGRESS)

    def test_soft_delete_restore_and_read_only(self):
        task = register_task(**registration(self.actor, self.direction, status=TaskStatus.IN_PROGRESS,
                                            organizations=[self.organization]))
        cmd = {"task_id": task.pk, "actor": self.actor, "kind": TaskEvent.Kind.DELETED,
               "version": 1, "command_key": uuid4(), "text": "Дубликат"}
        with self.assertRaises(PermissionDenied):
            apply_command(**(cmd | {"actor": self.other}))
        apply_command(**cmd)
        apply_command(**cmd)
        task.refresh_from_db()
        self.assertIsNotNone(task.deleted_at)
        self.assertEqual(task.status, TaskStatus.IN_PROGRESS)
        self.assertFalse(registry_tasks({}, self.actor).filter(pk=task.pk).exists())
        self.assertTrue(registry_tasks({"scope": "deleted"}, self.actor).filter(pk=task.pk).exists())
        with self.assertRaises(TaskConflict):
            apply_command(task_id=task.pk, actor=self.other, kind=TaskEvent.Kind.COMMENT,
                          version=2, command_key=uuid4(), text="Комментарий")
        self.client.force_login(self.actor)
        detail = reverse("tasks:detail", args=[task.pk])
        response = self.client.get(detail)
        self.assertContains(response, "Восстановить")
        self.assertNotContains(response, "Добавить комментарий")
        restore = reverse("tasks:command", args=[task.pk, "restored"])
        self.assertEqual(self.client.post(restore, {"version": 2, "command_key": uuid4(),
                                                   "text": "Удалена ошибочно"}).status_code, 302)
        task.refresh_from_db()
        self.assertIsNone(task.deleted_at)
        self.assertEqual(task.status, TaskStatus.IN_PROGRESS)
        self.assertEqual(task.organizations.get(), self.organization)
        self.assertEqual(task.events.count(), 4)
        self.assertTrue(registry_tasks({}, self.actor).filter(pk=task.pk).exists())
        free = register_task(**registration(self.actor, self.direction))
        manager = worker("restore_manager")
        manager.user_permissions.add(Permission.objects.get(content_type__app_label="tasks", codename="change_task"))
        free_cmd = {"task_id": free.pk, "kind": TaskEvent.Kind.DELETED, "version": 1,
                    "command_key": uuid4(), "text": "Ошибка"}
        with self.assertRaises(PermissionDenied):
            apply_command(**free_cmd, actor=self.actor)
        apply_command(**free_cmd, actor=manager)
        apply_command(task_id=free.pk, actor=manager, kind=TaskEvent.Kind.RESTORED,
                      version=2, command_key=uuid4(), text="Вернуть")
        free.refresh_from_db()
        self.assertIsNone(free.assignee_id)
        self.assertIsNone(free.deleted_at)
        self.assertEqual(free.status, TaskStatus.NEW)

    def test_edit_snapshot_retry_and_inactive_classification(self):
        task = register_task(**registration(self.actor, self.direction, status=TaskStatus.IN_PROGRESS,
                                            organizations=[self.organization]))
        self.organization.is_active = False
        self.organization.save()
        target = Organization.objects.create(name="Новая организация")
        fields = {"title": "Уточнённая работа", "organizations": [self.organization, target],
                  "priority": TaskPriority.HIGH}
        cmd = {"task_id": task.pk, "actor": self.actor, "kind": TaskEvent.Kind.EDITED,
               "version": 1, "command_key": uuid4(), "changes": fields}
        with self.assertRaises(PermissionDenied):
            apply_command(**(cmd | {"actor": self.other}))
        apply_command(**cmd)
        apply_command(**cmd)
        task.refresh_from_db()
        self.assertEqual(task.title, fields["title"])
        self.assertEqual(task.version, 2)
        self.assertEqual(task.organizations.count(), 2)
        event = task.events.get(kind=TaskEvent.Kind.EDITED)
        self.assertEqual(event.details["differences"]["title"]["before"], "Проверка путевого листа")
        self.assertEqual(event.details["differences"]["organizations"]["before"][0]["id"], self.organization.pk)
        with self.assertRaises(TaskConflict):
            apply_command(**(cmd | {"changes": fields | {"priority": TaskPriority.CRITICAL}}))
        with self.assertRaises(TaskConflict):
            apply_command(**(cmd | {"version": 2, "command_key": uuid4()}))
        inactive = Organization.objects.create(name="Закрыта", is_active=False)
        with self.assertRaises(TaskConflict):
            apply_command(**(cmd | {"version": 2, "command_key": uuid4(), "changes": {"organizations": [inactive]}}))
        self.assertEqual(task.events.filter(kind=TaskEvent.Kind.EDITED).count(), 1)

    def test_lead_priority_and_due_provenance(self):
        department = Department.objects.create(code="edit_analysts", name="Аналитики")
        lead = worker("edit_lead")
        for user in (lead, self.actor):
            user.department = department
            user.save()
        lead.user_permissions.add(Permission.objects.get(content_type__app_label="tasks", codename="coordinate_task"))
        manager = worker("edit_manager")
        manager.user_permissions.add(Permission.objects.get(content_type__app_label="tasks", codename="change_task"))
        task = register_task(**registration(self.actor, self.direction, status=TaskStatus.IN_PROGRESS))
        deadline = timezone.now() + timedelta(days=1)
        cmd = {"task_id": task.pk, "kind": TaskEvent.Kind.EDITED}
        self.client.force_login(lead)
        url = reverse("tasks:edit", args=[task.pk])
        response = self.client.get(url)
        self.assertContains(response, 'name="priority"')
        self.assertNotContains(response, 'name="title"')
        self.assertNotContains(response, 'name="due_at"')
        self.assertEqual(self.client.post(url, {"version": 1, "command_key": uuid4(), "priority": 2}).status_code, 302)
        with self.assertRaises(PermissionDenied):
            apply_command(**cmd, actor=lead, version=2, command_key=uuid4(), changes={"title": "Недоступно"})
        apply_command(**cmd, actor=manager, version=2, command_key=uuid4(), changes={"due_at": deadline})
        apply_command(task_id=task.pk, actor=manager, kind=TaskEvent.Kind.ASSIGNED,
                      version=3, command_key=uuid4(), text="Передача", assignee=lead)
        with self.assertRaises(PermissionDenied):
            apply_command(**cmd, actor=lead, version=4, command_key=uuid4(), changes={"due_at": None})
        apply_command(**cmd, actor=lead, version=4, command_key=uuid4(), changes={"priority": TaskPriority.CRITICAL})
        task.refresh_from_db()
        self.assertEqual(task.due_at, deadline)
        self.assertContains(self.client.get(url), "Срок руководства или его происхождение не подтверждено.")
        data = {"version": 5, "command_key": uuid4(), "priority": 3,
                "title": "Уточнение", "description": task.description, "direction": self.direction.pk}
        self.assertContains(self.client.post(url, data | {"title": ""}),
                            "Срок руководства или его происхождение не подтверждено.", status_code=400)
        # Прежняя форма включала защищённый срок в реквизиты команды из initial.
        apply_command(**cmd, actor=lead, version=5, command_key=data["command_key"], changes={
            "title": data["title"], "description": task.description, "direction": self.direction,
            "organizations": [], "period_start": None, "period_end": None, "priority": 3, "due_at": deadline,
        })
        updated_deadline = deadline + timedelta(days=1)
        apply_command(**cmd, actor=manager, version=6, command_key=uuid4(), changes={"due_at": updated_deadline})
        self.assertEqual(self.client.post(url, data).status_code, 302)
        task.refresh_from_db()
        self.assertEqual((task.due_at, task.version), (updated_deadline, 7))

    def test_edit_http_and_stale_version(self):
        task = register_task(**registration(self.actor, self.direction, status=TaskStatus.IN_PROGRESS))
        self.client.force_login(self.actor)
        url = reverse("tasks:edit", args=[task.pk])
        self.assertContains(self.client.get(url), "Изменение задачи")
        data = {"version": 1, "command_key": uuid4(), "title": "Новая формулировка",
                "description": "Уточнённое основание", "direction": self.direction.pk, "priority": 2}
        self.assertEqual(self.client.post(url, data).status_code, 302)
        self.assertEqual(self.client.post(url, data).status_code, 302)
        self.assertEqual(self.client.post(url, data | {"command_key": uuid4(), "title": "Устаревшая форма"}).status_code, 409)
        task.refresh_from_db()
        self.assertEqual(task.title, "Новая формулировка")
        self.assertEqual(task.events.filter(kind=TaskEvent.Kind.EDITED).count(), 1)
        response = self.client.get(reverse("tasks:detail", args=[task.pk]))
        self.assertContains(response, "Уточнённое основание")
        self.assertContains(response, "Устное поручение")
        self.assertContains(response, "Сведения о задаче изменены")
        task = apply_command(
            task_id=task.pk, actor=self.actor, kind=TaskEvent.Kind.ASSIGNED, version=task.version,
            command_key=uuid4(), text="Продолжение", assignee=self.other,
        )
        self.assertEqual(self.client.get(url).status_code, 403)
        self.assertEqual(self.client.post(url, data).status_code, 302)
        self.assertEqual(self.client.post(url, data | {"title": "Не тот запрос"}).status_code, 409)
        task.refresh_from_db()
        self.assertEqual(task.version, 3)
        self.assertEqual(task.events.filter(kind=TaskEvent.Kind.EDITED).count(), 1)


class ConcurrentTakeTests(TransactionTestCase):
    def test_two_workers_one_assignee(self):
        first, second = worker("first"), worker("second")
        direction = Direction.objects.create(code="waybills", name="Путевые листы")
        task = register_task(**registration(first, direction))
        barrier = Barrier(2)

        def take(actor_id):
            close_old_connections()
            try:
                actor = User.objects.get(pk=actor_id)
                barrier.wait(timeout=10)
                apply_command(task_id=task.pk, actor=actor, kind=TaskEvent.Kind.TAKEN,
                              version=1, command_key=uuid4())
                return "taken"
            except TaskConflict:
                return "conflict"
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = list(pool.map(take, (first.pk, second.pk)))
        self.assertCountEqual(outcomes, ["taken", "conflict"])
        task.refresh_from_db()
        self.assertIn(task.assignee_id, (first.pk, second.pk))
        self.assertEqual(task.version, 2)
        self.assertEqual(task.events.filter(kind=TaskEvent.Kind.TAKEN).count(), 1)
