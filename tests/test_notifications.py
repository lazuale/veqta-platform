from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier
from unittest.mock import patch
from uuid import uuid4

from django.contrib.auth.models import Group, Permission
from django.db import close_old_connections, connections
from django.test import TestCase, TransactionTestCase
from django.utils import timezone

from directories.models import Department, Direction
from tasks.models import Notification, TaskEvent, TaskStatus
from tasks.notifications import management_recipients
from tasks.services import TaskConflict, apply_command, register_task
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
        cmd = self.command(task, TaskEvent.Kind.ASSIGNED, technical, text="Техническая передача", assignee=self.other)
        event = task.events.get(kind="assigned")
        self.assertFalse(event.details["assigned_by_management"])
        TaskEvent.objects.filter(pk=event.pk).update(details={"version": 1, "assignee_id": self.other.pk})
        count = Notification.objects.count()
        apply_command(**cmd)
        self.assertEqual(Notification.objects.count(), count)
        self.command(task, TaskEvent.Kind.COMPLETED, self.other, text="Готово")
        self.assertFalse(Notification.objects.filter(kind="commission_completed").exists())

    def test_new_issuer_and_coordination_do_not_broadcast(self):
        boss = worker("boss")
        boss.user_permissions.add(Permission.objects.get(content_type__app_label="tasks", codename="change_task"))
        department = Department.objects.create(code="analysts", name="Аналитики")
        for employee in (self.owner, self.other, self.lead):
            employee.department = department
            employee.save(update_fields=["department"])
        self.lead.user_permissions.add(Permission.objects.get(content_type__app_label="tasks", codename="coordinate_task"))
        task = self.create()
        self.command(task, TaskEvent.Kind.ASSIGNED, self.manager, text="Поручение", assignee=self.owner)
        self.command(task, TaskEvent.Kind.TAKEN, self.owner)
        self.command(task, TaskEvent.Kind.ASSIGNED, boss, text="Новое поручение", assignee=self.other)
        self.assertEqual(self.recipients(task, "assigned"), {self.owner.pk, self.other.pk})
        self.command(task, TaskEvent.Kind.ASSIGNED, self.lead, text="Координация", assignee=self.owner)
        self.assertFalse(task.events.filter(kind="assigned").first().details["assigned_by_management"])
        self.command(task, TaskEvent.Kind.COMPLETED, self.owner, text="Готово")
        self.assertEqual(self.recipients(task, "completed"), {boss.pk})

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
        with patch("tasks.notifications.deliver_event", side_effect=RuntimeError("rollback")), self.assertRaises(RuntimeError):
            self.command(task, TaskEvent.Kind.CANCELLED, self.manager, text="Отмена")
        task.refresh_from_db()
        self.assertEqual(task.status, TaskStatus.IN_PROGRESS)
        self.assertFalse(task.events.filter(kind="cancelled").exists())
        self.assertEqual(Notification.objects.count(), 5)
        self.command(task, TaskEvent.Kind.CANCELLED, self.manager, text="Отмена")
        self.assertEqual(self.recipients(task, "cancelled"), {self.owner.pk})


class ConcurrentEventNotificationTests(TransactionTestCase):
    def test_competing_claims_one_notification(self):
        owner, first, second = worker("owner"), worker("first"), worker("second")
        direction = Direction.objects.create(code="fuel", name="ГСМ")
        task = register_task(**registration(owner, direction, status=TaskStatus.IN_PROGRESS))
        barrier = Barrier(2)

        def claim(actor_id):
            close_old_connections()
            try:
                actor = User.objects.get(pk=actor_id)
                barrier.wait(timeout=10)
                apply_command(task_id=task.pk, actor=actor, kind=TaskEvent.Kind.CLAIMED,
                              version=1, command_key=uuid4(), text="Передача")
                return "claimed"
            except TaskConflict:
                return "conflict"
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = list(pool.map(claim, (first.pk, second.pk)))
        self.assertCountEqual(outcomes, ["claimed", "conflict"])
        notice = Notification.objects.get(event__task=task)
        self.assertEqual(notice.recipient_id, owner.pk)
        self.assertEqual(notice.event.kind, "claimed")
        self.assertEqual(task.events.filter(kind="claimed").count(), 1)
