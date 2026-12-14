from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.core.exceptions import PermissionDenied
from django.db import IntegrityError, close_old_connections, connections, transaction
from django.test import TestCase, TransactionTestCase
from django.urls import reverse
from django.utils import timezone

from directories.models import Direction, Organization
from tasks.models import Task, TaskEvent, TaskPriority, TaskStatus
from tasks.queries import registry_tasks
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
        self.assertEqual(self.client.get(reverse("tasks:detail", args=[task.pk])).status_code, 200)
        url = reverse("tasks:command", args=[task.pk, "completed"])
        self.assertEqual(self.client.get(url).status_code, 405)
        self.assertEqual(self.client.post(url, {
            "version": 1, "command_key": uuid4(), "text": "Результат"
        }).status_code, 302)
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
