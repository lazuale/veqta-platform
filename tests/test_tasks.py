from uuid import uuid4

from django.conf import settings
from django.contrib.auth.models import Permission
from django.db import IntegrityError, transaction
from django.test import Client, TestCase
from django.urls import reverse

from directories.models import Direction
from tasks.models import Task, TaskEvent, TaskPriority, TaskStatus

from .factories import make_organization, make_user


def task_employee(*permissions):
    user = make_user(administrator=False)
    user.user_permissions.add(
        *Permission.objects.filter(
            content_type__app_label="tasks",
            codename__in=permissions,
        )
    )
    return user


class TaskHttpTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.direction = Direction.objects.create(name="Путевые листы")
        cls.organization = make_organization("Аренда", enabled=False)
        cls.employee = task_employee("view_task", "add_task")
        cls.colleague = task_employee("view_task", "add_task")
        cls.manager = task_employee("view_task", "change_task")

    def setUp(self):
        self.client.force_login(self.employee)

    def form_data(self, **overrides):
        return {
            "registration_key": uuid4(),
            "title": "Сверить путевые листы",
            "description": "Получено поручение по телефону.",
            "direction": self.direction.pk,
            "status": TaskStatus.NEW,
            "priority": TaskPriority.NORMAL,
            **overrides,
        }

    def register(self, **overrides):
        response = self.client.post(reverse("tasks:register"), self.form_data(**overrides))
        self.assertEqual(response.status_code, 302)
        return Task.objects.get(pk=int(response.url.strip("/").split("/")[-1]))

    def command(self, task, kind, **overrides):
        return self.client.post(
            reverse("tasks:command", args=[task.pk, kind]),
            {"version": task.version, "command_key": uuid4(), **overrides},
        )

    def test_registration_claim_and_completion_replay_without_duplicate_events(self):
        data = self.form_data(
            organizations=[self.organization.pk],
            period_start="2026-12-01",
            due_at="2026-12-14T12:30",
            priority=TaskPriority.HIGH,
        )
        registration = self.client.post(reverse("tasks:register"), data)
        self.assertEqual(registration.status_code, 302)
        self.assertRedirects(self.client.post(reverse("tasks:register"), data), registration.url)
        task = Task.objects.get()
        self.assertIsNone(task.assignee_id)
        self.assertEqual(list(task.organizations.all()), [self.organization])
        self.assertEqual(task.period_start, task.period_end)
        self.assertEqual(task.get_priority_display(), "Высокий")
        self.assertIsNotNone(task.due_at)
        filtered = reverse("tasks:index") + "?scope=unassigned"
        self.assertContains(self.client.get(filtered), task.title)

        self.client.force_login(self.colleague)
        claim = {"version": task.version, "command_key": uuid4()}
        self.assertEqual(self.command(task, TaskEvent.Kind.TAKEN, **claim).status_code, 302)
        self.assertEqual(self.command(task, TaskEvent.Kind.TAKEN, **claim).status_code, 302)
        task.refresh_from_db()
        self.assertEqual(task.assignee, self.colleague)
        self.assertEqual(task.created_by, self.employee)
        self.assertNotContains(self.client.get(filtered), task.title)
        self.assertEqual(self.command(task, TaskEvent.Kind.COMPLETED, text="   ").status_code, 400)
        finish = {"text": "Расхождения устранены.", "command_key": uuid4()}
        self.assertEqual(self.command(task, TaskEvent.Kind.COMPLETED, **finish).status_code, 302)
        self.assertEqual(self.command(task, TaskEvent.Kind.COMPLETED, **finish).status_code, 302)

        task.refresh_from_db()
        self.assertEqual(task.status, TaskStatus.COMPLETED)
        self.assertEqual(
            list(task.events.order_by("pk").values_list("kind", flat=True)),
            [
                TaskEvent.Kind.REGISTERED,
                TaskEvent.Kind.TAKEN,
                TaskEvent.Kind.COMPLETED,
            ],
        )
        self.assertContains(self.client.get(registration.url), finish["text"])

    def test_object_permissions_and_current_version(self):
        task = self.register(status=TaskStatus.IN_PROGRESS)
        self.client.force_login(self.colleague)
        self.assertEqual(
            self.command(task, TaskEvent.Kind.COMPLETED, text="Чужой результат").status_code, 403
        )
        self.assertEqual(
            self.command(
                task, TaskEvent.Kind.COMMENT, text="Проверены исходные данные."
            ).status_code,
            302,
        )
        self.client.force_login(self.manager)
        response = self.command(task, TaskEvent.Kind.COMPLETED, text="Готово.")
        self.assertContains(response, "Задача изменилась", status_code=409)
        self.assertContains(response, "Готово.", status_code=409)
        task.refresh_from_db()
        self.assertEqual(task.status, TaskStatus.IN_PROGRESS)
        self.assertEqual(
            self.command(task, TaskEvent.Kind.COMPLETED, text="Готово.").status_code, 302
        )
        self.assertEqual(task.events.get(kind=TaskEvent.Kind.COMPLETED).actor, self.manager)

    def test_csrf_and_module_permission(self):
        task = self.register()
        url = reverse("tasks:command", args=[task.pk, TaskEvent.Kind.TAKEN])
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.employee)
        self.assertEqual(client.get(url).status_code, 405)
        data = {"version": task.version, "command_key": uuid4()}
        self.assertEqual(client.post(url, data).status_code, 403)
        client.get(reverse("tasks:detail", args=[task.pk]))
        token = client.cookies[settings.CSRF_COOKIE_NAME].value
        self.assertEqual(client.post(url, data, HTTP_X_CSRFTOKEN=token).status_code, 302)
        client.force_login(make_user(administrator=False))
        self.assertEqual(client.get(reverse("tasks:index")).status_code, 403)
        self.assertEqual(client.get(reverse("tasks:detail", args=[task.pk])).status_code, 403)

    def test_completed_registration_and_database_assignee_constraint(self):
        response = self.client.post(
            reverse("tasks:register"), self.form_data(status=TaskStatus.COMPLETED)
        )
        self.assertContains(response, "Укажите фактический результат работы.", status_code=400)
        self.assertFalse(Task.objects.exists())
        task = self.register(status=TaskStatus.COMPLETED, result="Ответ передан на участок.")
        self.assertEqual(task.assignee, self.employee)
        self.assertEqual(
            task.events.get(kind=TaskEvent.Kind.COMPLETED).text, "Ответ передан на участок."
        )
        with self.assertRaises(IntegrityError), transaction.atomic():
            Task.objects.filter(pk=task.pk).update(assignee=None)
