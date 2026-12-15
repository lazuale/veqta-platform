from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from configparser import ConfigParser
from datetime import timedelta
from io import StringIO
from pathlib import Path
from threading import Barrier
from time import monotonic
from unittest.mock import patch
from uuid import uuid4

from django.contrib.auth.models import Permission
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import close_old_connections, connection, connections
from django.test import TestCase, TransactionTestCase
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from directories.models import Direction
from tasks.models import Notification, Task, TaskEvent, TaskStatus
from tasks.notification_times import deliver_time, due_anchor, sync_time_notifications, wait_anchor
from tasks.services import apply_command, register_task
from tests.test_tasks import registration, worker


def manager(username):
    user = worker(username)
    user.user_permissions.add(Permission.objects.get(content_type__app_label="tasks", codename="change_task"))
    return user


def run(now):
    errors = []
    counts = sync_time_notifications(now, report=errors.append)
    return counts, errors


def build_anchor_cases(actor, direction, now):
    """Known event IDs from actual commands, plus deliberately inconsistent fixtures."""
    first_date = now - timedelta(hours=2)
    second_date = now - timedelta(hours=1)
    cases = []

    def create(**fields):
        return register_task(**registration(actor, direction, **(
            {"status": TaskStatus.IN_PROGRESS} | fields
        )))

    def registered(task):
        return task.events.get(kind=TaskEvent.Kind.REGISTERED).pk

    def command(task, kind, **fields):
        key = uuid4()
        apply_command(task_id=task.pk, actor=actor, kind=kind, version=task.version,
                      command_key=key, **fields)
        task.refresh_from_db()
        return task.events.get(command_key=key).pk

    def due_case(label, task, expected):
        cases.append((label, task.pk, Notification.Kind.OVERDUE, expected))

    def wait_case(label, task, expected):
        cases.append((label, task.pk, Notification.Kind.WAIT_DUE, expected))

    task = create(due_at=first_date)
    due_case("initial_due", task, registered(task))
    task = create(due_at=first_date)
    command(task, TaskEvent.Kind.EDITED, changes={"due_at": second_date})
    due_case("due_a_b_a", task, command(task, TaskEvent.Kind.EDITED, changes={"due_at": first_date}))
    task = create(due_at=first_date)
    command(task, TaskEvent.Kind.EDITED, changes={"due_at": None})
    due_case("due_reset", task, command(task, TaskEvent.Kind.EDITED, changes={"due_at": first_date}))
    task = create(due_at=first_date)
    command(task, TaskEvent.Kind.COMPLETED, text="Готово")
    due_case("reopened", task, command(task, TaskEvent.Kind.REOPENED, text="Уточнение"))
    task = create()
    Task.objects.filter(pk=task.pk).update(due_at=first_date)
    due_case("missing_due", task, None)
    task = create(due_at=first_date)
    Task.objects.filter(pk=task.pk).update(due_at=second_date)
    due_case("inconsistent_due", task, None)

    def waiting():
        return create(status=TaskStatus.WAITING, wait_until=first_date, wait_reason="Ответ")

    task = waiting()
    wait_case("initial_wait", task, registered(task))
    task = waiting()
    wait_case("wait_changed", task, command(task, TaskEvent.Kind.WAITING,
                                             wait_until=second_date, text="Новый контроль"))
    task = waiting()
    expected = registered(task)
    command(task, TaskEvent.Kind.WAITING, wait_until=first_date, text="Уточнена причина")
    wait_case("wait_reason_only", task, expected)
    task = waiting()
    command(task, TaskEvent.Kind.RESUMED)
    wait_case("wait_reentry", task, command(task, TaskEvent.Kind.WAITING,
                                             wait_until=first_date, text="Новый цикл"))
    task = create()
    Task.objects.filter(pk=task.pk).update(status=TaskStatus.WAITING, wait_until=first_date, wait_reason="Без факта")
    wait_case("missing_wait", task, None)
    task = waiting()
    Task.objects.filter(pk=task.pk).update(wait_until=second_date)
    wait_case("inconsistent_wait", task, None)
    return cases


def anchor_case_results(cases, *, due_fn=due_anchor, wait_fn=wait_anchor):
    results = {}
    for label, pk, kind, expected in cases:
        task = Task.objects.select_for_update().get(pk=pk)
        actual = due_fn(task) if kind == Notification.Kind.OVERDUE else wait_fn(task)
        assert actual == expected, (label, actual, expected)
        results[label] = actual
    return results


def anchor_case_facts(cases, actor):
    expected = {(actor.pk, anchor, kind) for _, _, kind, anchor in cases if anchor is not None}
    facts = set(Notification.objects.filter(
        event__task_id__in=[pk for _, pk, _, _ in cases],
        kind__in=(Notification.Kind.OVERDUE, Notification.Kind.WAIT_DUE),
    ).values_list("recipient_id", "event_id", "kind"))
    assert facts == expected, (facts, expected)
    return sorted(facts)


class NotificationTimeTests(TestCase):
    def setUp(self):
        self.actor = worker("analyst")
        self.manager = manager("manager")
        self.other = worker("other")
        self.direction = Direction.objects.create(code="fuel", name="ГСМ")
        self.now = timezone.now() + timedelta(days=3)

    def create(self, **fields):
        return register_task(**registration(self.actor, self.direction, status=TaskStatus.IN_PROGRESS, **fields))

    def command(self, task, kind, actor=None, **fields):
        task.refresh_from_db()
        apply_command(task_id=task.pk, actor=actor or self.actor, kind=kind,
                      version=task.version, command_key=uuid4(), **fields)
        task.refresh_from_db()

    def timed(self, task):
        return Notification.objects.filter(event__task=task).exclude(kind__in=("event", "commission_completed"))

    def test_anchor_ids_and_semantic_keys(self):
        cases = build_anchor_cases(self.manager, self.direction, self.now)
        results = anchor_case_results(cases)
        self.assertEqual(len(results), 12)
        counts, errors = run(self.now)
        self.assertEqual((counts["created"], counts["inconsistent"], len(errors)), (8, 4, 4))
        facts = anchor_case_facts(cases, self.manager)
        counts, errors = run(self.now)
        self.assertEqual((counts["created"], counts["existing"], counts["inconsistent"]), (0, 8, 4))
        self.assertEqual(anchor_case_facts(cases, self.manager), facts)

    def test_boundaries_deduplication_change_and_reopen(self):
        task = self.create(due_at=self.now + timedelta(hours=24))
        self.create(due_at=None)
        outside = self.create(due_at=self.now + timedelta(hours=24, microseconds=1))
        counts, errors = run(self.now)
        self.assertFalse(errors)
        self.assertEqual(counts["created"], 1)
        self.assertEqual(self.timed(task).get().kind, "due_soon")
        self.command(outside, TaskEvent.Kind.CANCELLED, text="Вне проверки")
        self.command(task, TaskEvent.Kind.EDITED, changes={"title": "Переименование"})
        self.command(task, TaskEvent.Kind.COMMENT, text="Комментарий")
        self.assertEqual(run(self.now)[0]["created"], 0)
        self.assertEqual(run(task.due_at)[0]["created"], 1)
        self.assertEqual(self.timed(task).count(), 2)
        self.command(task, TaskEvent.Kind.EDITED, changes={"due_at": self.now})
        self.assertEqual(run(self.now)[0]["created"], 1)
        self.command(task, TaskEvent.Kind.EDITED, changes={"due_at": self.now + timedelta(hours=24)})
        self.assertEqual(run(self.now)[0]["created"], 1)
        self.command(task, TaskEvent.Kind.EDITED, changes={"due_at": None})
        run(self.now)
        self.assertEqual(self.timed(task).count(), 4)
        self.command(task, TaskEvent.Kind.EDITED, changes={"due_at": self.now})
        run(self.now)
        self.command(task, TaskEvent.Kind.COMPLETED, text="Готово")
        run(self.now)
        self.command(task, TaskEvent.Kind.REOPENED, actor=self.manager, text="Уточнить")
        run(self.now)
        self.assertEqual(self.timed(task).count(), 6)
        self.assertEqual(self.timed(task).filter(event__kind="reopened", kind="overdue").count(), 1)

    def test_wait_cycle_critical_audience_and_transfer(self):
        task = register_task(**registration(
            self.actor, self.direction, status=TaskStatus.WAITING, due_at=self.now,
            wait_until=self.now, wait_reason="Ответ",
        ))
        counts, errors = run(self.now)
        self.assertFalse(errors)
        self.assertEqual(counts["created"], 2)
        self.command(task, TaskEvent.Kind.WAITING, text="Причина уточнена", wait_until=self.now)
        self.assertEqual(run(self.now)[0]["created"], 0)
        self.command(task, TaskEvent.Kind.EDITED, changes={"priority": 3})
        self.assertEqual(run(self.now)[0]["created"], 2)
        self.assertEqual(self.timed(task).filter(management_only=True).count(), 2)
        self.command(task, TaskEvent.Kind.EDITED, changes={"priority": 1})
        self.command(task, TaskEvent.Kind.EDITED, changes={"priority": 3})
        self.assertEqual(run(self.now)[0]["created"], 0)
        self.command(task, TaskEvent.Kind.ASSIGNED, assignee=self.manager, text="Передача")
        counts, errors = run(self.now)
        self.assertFalse(errors)
        self.assertEqual((counts["created"], counts["promoted"]), (0, 2))
        self.command(task, TaskEvent.Kind.ASSIGNED, actor=self.manager, assignee=self.actor, text="Возврат")
        self.assertEqual(run(self.now)[0]["created"], 0)
        self.command(task, TaskEvent.Kind.RESUMED)
        self.command(task, TaskEvent.Kind.WAITING, text="Новый цикл", wait_until=self.now)
        self.assertEqual(run(self.now)[0]["created"], 2)
        self.command(task, TaskEvent.Kind.DELETED, text="Дубликат")
        self.assertEqual(run(self.now)[0]["candidates"], 0)
        self.command(task, TaskEvent.Kind.RESTORED, text="Возврат")
        self.assertEqual(run(self.now)[0]["created"], 0)

    def test_batch_existing_and_mixed_recipients(self):
        task = self.create(due_at=self.now, priority=3)
        self.assertEqual(run(self.now)[0], Counter(
            candidates=1, created=2, existing=0, promoted=0, skipped=0, inconsistent=0,
        ))
        original = self.timed(task).get(recipient=self.manager)
        Notification.objects.filter(pk=original.pk).update(read_at=self.now)
        new_manager = manager("new-manager")
        self.command(task, TaskEvent.Kind.ASSIGNED, assignee=self.manager, text="Передача")
        counts, errors = run(self.now)
        self.assertFalse(errors)
        self.assertEqual(counts, Counter(
            candidates=1, created=1, existing=1, promoted=1, skipped=0, inconsistent=0,
        ))
        original.refresh_from_db()
        self.assertFalse(original.management_only)
        self.assertEqual(original.read_at, self.now)
        self.assertTrue(self.timed(task).get(recipient=new_manager).management_only)
        self.assertFalse(self.timed(task).get(recipient=self.actor).management_only)
        with self.assertNumQueries(1):
            repeated = Counter()
            deliver_time(original.event_id, Notification.Kind.OVERDUE, self.manager.pk,
                         [self.manager.pk, new_manager.pk], self.now, repeated)
        self.assertEqual(repeated, Counter(existing=2))
        self.assertEqual(run(self.now)[0]["existing"], 2)
        self.assertEqual(self.timed(task).count(), 3)
        new_manager.user_permissions.clear()
        counts, errors = run(self.now)
        self.assertFalse(errors)
        self.assertEqual((counts["existing"], counts["created"], counts["promoted"]), (1, 0, 0))
        self.assertEqual(self.timed(task).count(), 3)

    def test_batch_lookup_scoped_by_event_kind_and_recipient(self):
        task = self.create(due_at=self.now)
        event = task.events.get(kind=TaskEvent.Kind.REGISTERED)
        Notification.objects.create(recipient=self.actor, event=event, kind=Notification.Kind.DUE_SOON)
        Notification.objects.create(recipient=self.other, event=event, kind=Notification.Kind.OVERDUE)
        other_task = self.create(due_at=self.now)
        other_event = other_task.events.get(kind=TaskEvent.Kind.REGISTERED)
        Notification.objects.create(recipient=self.actor, event=other_event, kind=Notification.Kind.OVERDUE)
        counts = Counter()
        deliver_time(event.pk, Notification.Kind.OVERDUE, self.actor.pk, [], self.now, counts)
        self.assertEqual(counts, Counter(created=1))
        self.assertEqual(Notification.objects.filter(kind=Notification.Kind.OVERDUE).count(), 3)
        with self.assertNumQueries(0):
            deliver_time(event.pk, Notification.Kind.OVERDUE, None, [], self.now, Counter())

    def test_batch_rollback_promotion_and_insertion(self):
        task = self.create(due_at=self.now, priority=3)
        run(self.now)
        original = self.timed(task).get(recipient=self.manager)
        Notification.objects.filter(pk=original.pk).update(read_at=self.now)
        self.command(task, TaskEvent.Kind.ASSIGNED, assignee=self.manager, text="Передача")
        first = manager("new-first")
        last = manager("new-last")
        get_or_create = Notification.objects.get_or_create

        def fail_last(**kwargs):
            if kwargs["recipient_id"] == last.pk:
                raise RuntimeError("rollback after promotion and insert")
            return get_or_create(**kwargs)

        with (
            patch.object(Notification.objects, "get_or_create", side_effect=fail_last),
            self.assertRaisesMessage(RuntimeError, "rollback after promotion and insert"),
        ):
            run(self.now)
        original.refresh_from_db()
        self.assertTrue(original.management_only)
        self.assertEqual(original.read_at, self.now)
        self.assertFalse(self.timed(task).filter(recipient__in=[first, last]).exists())
        counts, errors = run(self.now)
        self.assertFalse(errors)
        self.assertEqual((counts["created"], counts["existing"], counts["promoted"]), (2, 1, 1))
        original.refresh_from_db()
        self.assertFalse(original.management_only)
        self.assertEqual(original.read_at, self.now)

    def test_wait_extension_and_lead_not_escalated(self):
        self.other.user_permissions.add(Permission.objects.get(content_type__app_label="tasks", codename="coordinate_task"))
        task = register_task(**registration(
            self.actor, self.direction, status=TaskStatus.WAITING, priority=3,
            wait_until=self.now, wait_reason="Ответ",
        ))
        self.assertEqual(run(self.now)[0]["created"], 2)
        self.assertFalse(self.timed(task).filter(recipient=self.other).exists())
        next_control = self.now + timedelta(hours=1)
        self.command(task, TaskEvent.Kind.WAITING, text="Повторный запрос", wait_until=next_control)
        self.assertEqual(run(self.now)[0]["created"], 0)
        self.assertEqual(run(next_control)[0]["created"], 2)
        self.assertEqual(self.timed(task).filter(event__kind="waiting", kind="wait_due").count(), 2)
        self.command(task, TaskEvent.Kind.COMPLETED, text="Ответ получен")
        self.assertEqual(run(next_control)[0]["candidates"], 0)

    def test_missing_anchor_and_cost(self):
        for _ in range(20):
            task = self.create(due_at=self.now)
            TaskEvent.objects.bulk_create([
                TaskEvent(task=task, actor=self.actor, kind="comment", text=f"Комментарий {j}")
                for j in range(30)
            ])
        for _ in range(30):
            self.create(due_at=self.now + timedelta(days=5))
        broken = self.create(due_at=None)
        Task.objects.filter(pk=broken.pk).update(due_at=self.now)
        started = monotonic()
        with CaptureQueriesContext(connection) as first:
            counts, errors = run(self.now)
        elapsed = monotonic() - started
        self.assertEqual((counts["candidates"], counts["created"], counts["inconsistent"]), (21, 20, 1))
        self.assertEqual(len(errors), 1)
        self.assertIn(f"task={broken.pk}", errors[0])
        anchors = [query for query in first.captured_queries if 'FROM "tasks_taskevent"' in query["sql"]]
        self.assertEqual(len(anchors), 41)
        self.assertTrue(all("LIMIT 1" in query["sql"] for query in anchors))
        started = monotonic()
        with CaptureQueriesContext(connection) as repeat:
            counts, errors = run(self.now)
        self.assertEqual(counts["created"], 0)
        print(f"G05-N TIME: candidates=21; events=41 SQL; first={len(first)} SQL/{elapsed:.3f}s; "
              f"repeat={len(repeat)} SQL/{monotonic() - started:.3f}s", flush=True)

    def test_command_first_run_and_inconsistent_exit(self):
        task = self.create(due_at=self.now)
        output, errors = StringIO(), StringIO()
        with patch("tasks.management.commands.task_notifications.timezone.now", return_value=self.now):
            call_command("task_notifications", stdout=output, stderr=errors)
            self.assertIn("created=1", output.getvalue())
            call_command("task_notifications", stdout=output, stderr=errors)
            self.assertIn("existing=1", output.getvalue())
            broken = self.create(due_at=None)
            Task.objects.filter(pk=broken.pk).update(due_at=self.now)
            with self.assertRaises(CommandError):
                call_command("task_notifications", stdout=output, stderr=errors)
        self.assertIn(f"task={broken.pk}", errors.getvalue())
        self.assertEqual(self.timed(task).count(), 1)

    def test_timer_contract(self):
        for env in ("dev", "prod"):
            root = Path("deploy/systemd")
            service = ConfigParser()
            service.read(root / f"veqta-{env}-notifications.service")
            timer = ConfigParser()
            timer.read(root / f"veqta-{env}-notifications.timer")
            self.assertEqual(service["Service"]["User"], f"veqta-{env}")
            self.assertEqual(service["Service"]["Type"], "oneshot")
            self.assertEqual(service["Service"]["EnvironmentFile"], f"/etc/veqta/{env}.env")
            self.assertTrue(service["Service"]["ExecStart"].endswith("manage.py task_notifications"))
            self.assertEqual(timer["Timer"]["OnCalendar"], "*-*-* *:0/5:00")
            self.assertEqual(timer["Timer"]["Unit"], f"veqta-{env}-notifications.service")


class ConcurrentNotificationTimeTests(TransactionTestCase):
    def test_two_runs_one_fact(self):
        actor = worker("analyst")
        direction = Direction.objects.create(code="fuel", name="ГСМ")
        now = timezone.now()
        task = register_task(**registration(actor, direction, status=TaskStatus.IN_PROGRESS, due_at=now))
        barrier = Barrier(2)

        def run_parallel():
            close_old_connections()
            try:
                barrier.wait(timeout=10)
                return run(now)
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: run_parallel(), range(2)))
        self.assertEqual(sum(counts["created"] for counts, _ in results), 1)
        self.assertTrue(all(not errors for _, errors in results))
        self.assertEqual(Notification.objects.filter(event__task=task, kind="overdue").count(), 1)
        task.refresh_from_db()
        self.assertEqual(task.version, 1)
        self.assertEqual(task.events.count(), 2)

    def test_two_mixed_runs_promote_once_and_keep_read_at(self):
        actor = worker("analyst")
        boss = manager("boss")
        direction = Direction.objects.create(code="fuel", name="ГСМ")
        now = timezone.now()
        task = register_task(**registration(actor, direction, status=TaskStatus.IN_PROGRESS,
                                            due_at=now, priority=3))
        self.assertEqual(run(now)[0]["created"], 2)
        original = Notification.objects.get(event__task=task, kind="overdue", recipient=boss)
        Notification.objects.filter(pk=original.pk).update(read_at=now)
        apply_command(task_id=task.pk, actor=actor, kind=TaskEvent.Kind.ASSIGNED,
                      version=task.version, command_key=uuid4(), assignee=boss, text="Передача")
        new_boss = manager("new-boss")
        barrier = Barrier(2)

        def parallel():
            close_old_connections()
            try:
                barrier.wait(timeout=10)
                return run(now)
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: parallel(), range(2)))
        self.assertTrue(all(not errors for _, errors in results))
        self.assertEqual(sum(counts["created"] for counts, _ in results), 1)
        self.assertEqual(sum(counts["existing"] for counts, _ in results), 3)
        self.assertEqual(sum(counts["promoted"] for counts, _ in results), 1)
        original.refresh_from_db()
        self.assertFalse(original.management_only)
        self.assertEqual(original.read_at, now)
        self.assertTrue(Notification.objects.get(event__task=task, kind="overdue",
                                                 recipient=new_boss).management_only)
        self.assertEqual(Notification.objects.filter(event__task=task, kind="overdue").count(), 3)
