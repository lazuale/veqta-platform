from datetime import timedelta
from unittest.mock import patch
from uuid import uuid4

from django.contrib.auth.models import Group, Permission
from django.test import TestCase
from django.utils import timezone

from directories.models import Direction
from tasks.models import Notification, TaskEvent, TaskStatus
from tasks.notifications import management_recipients
from tasks.services import apply_command, register_task
from tests.test_tasks import User, registration, worker


class EventNotificationTests(TestCase):
    def setUp(self):
        self.owner = worker("owner")
        self.other = worker("other")
        self.manager = worker("manager")
        self.lead = worker("lead")
        self.manager.user_permissions.add(Permission.objects.get(content_type__app_label="tasks", codename="change_task"))
        self.direction = Direction.objects.create(code="fuel", name="ГСМ")

    def create(self, **fields):
        return register_task(**registration(self.owner, self.direction, **fields))

    def command(self, task, kind, actor, **fields):
        task.refresh_from_db()
        cmd = dict(task_id=task.pk, kind=kind, actor=actor, version=task.version, command_key=uuid4(), **fields)
        apply_command(**cmd)
        task.refresh_from_db()
        return cmd

    def recipients(self, task, kind):
        event = task.events.filter(kind=kind).first()
        return set(Notification.objects.filter(event=event).values_list("recipient_id", flat=True))

    def test_assignments_and_commission_origin(self):
        task = self.create()
        self.assertFalse(Notification.objects.exists())
        cmd = self.command(task, TaskEvent.Kind.ASSIGNED, self.manager, text="Поручение", assignee=self.owner)
        apply_command(**cmd)
        self.assertTrue(task.events.get(kind="assigned").details["assigned_by_management"])
        self.assertEqual(self.recipients(task, "assigned"), {self.owner.pk})
        self.assertEqual(Notification.objects.count(), 1)
        self.command(task, TaskEvent.Kind.TAKEN, self.owner)
        self.command(task, TaskEvent.Kind.ASSIGNED, self.owner, text="Передача", assignee=self.other)
        self.assertFalse(task.events.filter(kind="assigned").first().details["assigned_by_management"])
        self.assertEqual(self.recipients(task, "assigned"), {self.other.pk})
        self.command(task, TaskEvent.Kind.CLAIMED, self.owner, text="Беру обратно")
        self.assertEqual(self.recipients(task, "claimed"), {self.other.pk})
        self.command(task, TaskEvent.Kind.COMPLETED, self.owner, text="Готово")
        self.assertEqual(self.recipients(task, "completed"), {self.manager.pk})
        self.command(task, TaskEvent.Kind.REOPENED, self.manager, text="Уточнить")
        self.assertEqual(self.recipients(task, "reopened"), {self.owner.pk})
        self.command(task, TaskEvent.Kind.COMPLETED, self.owner, text="Уточнено")
        self.assertEqual(Notification.objects.filter(kind="commission_completed").count(), 2)
        self.command(task, TaskEvent.Kind.REOPENED, self.manager, text="Снова")
        self.manager.user_permissions.clear()
        self.command(task, TaskEvent.Kind.COMPLETED, self.owner, text="Готово снова")
        self.assertEqual(Notification.objects.filter(kind="commission_completed").count(), 2)

    def test_explicit_management_and_legacy_assignment(self):
        technical = User.objects.create_superuser(username="technical")
        self.assertFalse(management_recipients().filter(pk=technical.pk).exists())
        group = Group.objects.create(name="Руководство")
        group.permissions.add(Permission.objects.get(content_type__app_label="tasks", codename="change_task"))
        self.lead.groups.add(group)
        self.assertTrue(management_recipients().filter(pk=self.lead.pk).exists())
        task = self.create(status=TaskStatus.IN_PROGRESS)
        self.command(task, TaskEvent.Kind.ASSIGNED, technical, text="Техническая передача", assignee=self.other)
        event = task.events.get(kind="assigned")
        self.assertFalse(event.details["assigned_by_management"])
        TaskEvent.objects.filter(pk=event.pk).update(details={"version": 1, "assignee_id": self.other.pk})
        self.command(task, TaskEvent.Kind.COMPLETED, self.other, text="Готово")
        self.assertFalse(Notification.objects.filter(kind="commission_completed").exists())

    def test_edits_waiting_comments_and_rollback(self):
        task = self.create(status=TaskStatus.IN_PROGRESS)
        deadline = timezone.now() + timedelta(days=2)
        cmd = self.command(task, TaskEvent.Kind.EDITED, self.manager,
                           changes={"title": "Уточнение", "due_at": deadline, "priority": 3})
        apply_command(**cmd)
        self.assertEqual(Notification.objects.count(), 1)
        self.command(task, TaskEvent.Kind.EDITED, self.manager, changes={"priority": 1})
        self.assertEqual(Notification.objects.count(), 1)
        self.command(task, TaskEvent.Kind.EDITED, self.manager, changes={"due_at": None})
        self.command(task, TaskEvent.Kind.WAITING, self.manager, text="Ответ", wait_until=deadline)
        self.command(task, TaskEvent.Kind.RESUMED, self.manager, text="")
        self.command(task, TaskEvent.Kind.COMMENT, self.other, text="Комментарий")
        self.command(task, TaskEvent.Kind.COMMENT, self.owner, text="Свой")
        self.assertEqual(Notification.objects.count(), 5)
        with patch("tasks.notifications.deliver_event", side_effect=RuntimeError("rollback")):
            with self.assertRaises(RuntimeError):
                self.command(task, TaskEvent.Kind.CANCELLED, self.manager, text="Отмена")
        task.refresh_from_db()
        self.assertEqual(task.status, TaskStatus.IN_PROGRESS)
        self.assertFalse(task.events.filter(kind="cancelled").exists())
        self.assertEqual(Notification.objects.count(), 5)
        self.command(task, TaskEvent.Kind.CANCELLED, self.manager, text="Отмена")
        self.assertEqual(self.recipients(task, "cancelled"), {self.owner.pk})
