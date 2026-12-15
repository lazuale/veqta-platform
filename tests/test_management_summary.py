from datetime import UTC, date, datetime, timedelta
from unittest.mock import patch
from uuid import uuid4

from django.contrib.auth.models import Group, Permission
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from directories.models import Department, Direction, Organization
from directories.models import Direction
from tasks.models import Task, TaskEvent, TaskPriority, TaskStatus
from tasks.queries import management_summary
from tasks.services import apply_command, register_task
from tests.test_tasks import User, registration, worker


class ManagementSummaryTests(TestCase):
    def setUp(self):
        self.manager = worker("manager")
        self.manager.user_permissions.add(Permission.objects.get(
            content_type__app_label="tasks", codename="change_task",
        ))
        self.actor = worker("analyst")
        self.other = worker("other")
        self.direction = Direction.objects.create(code="waybills", name="Путевые листы")
        self.additional = Direction.objects.create(code="timesheet", name="Табель")
        self.now = datetime(2026, 11, 30, 21, 30, tzinfo=UTC)
        self.period = (date(2026, 11, 1), date(2026, 11, 30))
        self.url = reverse("tasks:summary")
        self.client.force_login(self.manager)

    def create(self, **fields):
        actor = fields.pop("actor", self.actor)
        return register_task(**registration(actor, self.direction, **fields))

    def command(self, task, kind, actor=None, **fields):
        task.refresh_from_db()
        apply_command(
            task_id=task.pk, actor=actor or self.manager, kind=kind,
            version=task.version, command_key=uuid4(), **fields,
        )
        task.refresh_from_db()

    def response(self, **params):
        with patch("tasks.views.timezone", wraps=timezone) as clock:
            clock.now.return_value = self.now
            response = self.client.get(self.url, params)
            clock.now.assert_called_once_with()
        return response

    def assert_links_match(self, response):
        with patch("tasks.views.timezone") as clock:
            clock.now.return_value = self.now
            for row in (
                *response.context["metrics"], *response.context["movement"],
                *response.context["assignees"], *response.context["directions"],
            ):
                registry = self.client.get(row["url"])
                self.assertEqual(registry.status_code, 200)
                self.assertTrue(registry.context["form"].is_valid())
                self.assertEqual(registry.context["page"].paginator.count, row["count"], row["url"])

    def test_current_state_distribution_and_every_drilldown(self):
        free = self.create(title="Свободная")
        assigned = self.create(title="Назначенная", due_at=self.now + timedelta(days=1))
        self.command(assigned, TaskEvent.Kind.ASSIGNED, assignee=self.other, text="Назначение")
        working = self.create(status=TaskStatus.IN_PROGRESS, title="В работе", due_at=self.now,
                              additional_direction=self.additional, priority=TaskPriority.CRITICAL)
        waiting = self.create(status=TaskStatus.WAITING, title="Ожидание", wait_reason="Ответ",
                              wait_until=datetime(2099, 1, 1, tzinfo=UTC), due_at=self.now)
        Task.objects.filter(pk=waiting.pk).update(wait_until=self.now)
        future = self.create(status=TaskStatus.IN_PROGRESS, title="Без срока", actor=self.other)
        later = self.create(status=TaskStatus.IN_PROGRESS, title="Будущий срок",
                            due_at=self.now + timedelta(microseconds=1))
        self.create(status=TaskStatus.COMPLETED, result="Готово",
                             due_at=self.now, priority=TaskPriority.CRITICAL)
        cancelled = self.create(title="Отмена", due_at=self.now)
        self.command(cancelled, TaskEvent.Kind.CANCELLED, text="Не требуется")
        deleted = self.create(status=TaskStatus.IN_PROGRESS, due_at=self.now, priority=TaskPriority.CRITICAL)
        self.command(deleted, TaskEvent.Kind.DELETED, text="Дубликат")
        User.objects.filter(pk=self.other.pk).update(is_active=False)
        Direction.objects.filter(pk=self.additional.pk).update(is_active=False)
        response = self.response(date_from="2026-11-01", date_to="2026-11-30")
        self.assertEqual(response.status_code, 200)
        self.assertEqual([row["count"] for row in response.context["metrics"]], [6, 2, 3, 1, 2, 1, 1, 1])
        self.assertEqual({row["assignee_id"]: row["count"] for row in response.context["assignees"]},
                         {None: 1, self.actor.pk: 3, self.other.pk: 2})
        self.assertEqual({row["id"]: row["count"] for row in response.context["directions"]},
                         {self.direction.pk: 6, self.additional.pk: 1})
        self.assertContains(response, "other (неактивен)")
        self.assertContains(response, "Табель (неактивно)")
        self.assertContains(response, "Смешанная задача входит в оба направления")
        self.assert_links_match(response)
        # Проверка границы: за микросекунду до срока нет ни одной просрочки/контроля.
        before = management_summary(self.now - timedelta(microseconds=1))["current"]
        self.assertEqual((before["overdue"], before["wait_due"]), (0, 0))
        self.assertEqual(set(Task.objects.filter(deleted_at__isnull=True).exclude(
            status__in=(TaskStatus.COMPLETED, TaskStatus.CANCELLED)).values_list("pk", flat=True)),
            {free.pk, assigned.pk, working.pk, waiting.pk, future.pk, later.pk})

    def at_registration(self, task, moment):
        Task.objects.filter(pk=task.pk).update(created_at=moment)
        task.events.filter(kind__in=(TaskEvent.Kind.REGISTERED, TaskEvent.Kind.COMPLETED)).update(created_at=moment)
        task.refresh_from_db()

    def command_at(self, task, kind, moment, **fields):
        with patch("tasks.services.timezone.now", return_value=moment):
            self.command(task, kind, **fields)

    def test_movement_calendar_boundaries_recompletion_reopening_and_deletion(self):
        # Ноябрь в Москве: [31.10 21:00 UTC, 30.11 21:00 UTC).
        lower = datetime(2026, 10, 31, 21, tzinfo=UTC)
        upper = datetime(2026, 11, 30, 21, tzinfo=UTC)
        first = self.create(status=TaskStatus.COMPLETED, result="Первый результат")
        self.at_registration(first, lower)
        self.command_at(first, TaskEvent.Kind.REOPENED, lower + timedelta(days=1), text="Уточнить")
        self.command_at(first, TaskEvent.Kind.COMPLETED, upper - timedelta(microseconds=1),
                        text="Второй результат")
        self.command_at(first, TaskEvent.Kind.REOPENED, upper, text="Ещё уточнение")
        old = self.create(status=TaskStatus.IN_PROGRESS)
        self.at_registration(old, lower - timedelta(microseconds=1))
        self.command_at(old, TaskEvent.Kind.COMPLETED, lower, text="Результат")
        outside = self.create(status=TaskStatus.COMPLETED, result="За пределами периода")
        self.at_registration(outside, upper)
        cancelled = self.create()
        self.at_registration(cancelled, upper - timedelta(microseconds=1))
        self.command_at(cancelled, TaskEvent.Kind.CANCELLED, upper, text="Отмена")
        deleted = self.create(status=TaskStatus.COMPLETED, result="Ошибочная регистрация")
        self.at_registration(deleted, lower)
        self.command_at(deleted, TaskEvent.Kind.DELETED, upper, text="Дубликат")
        response = self.response(date_from="2026-11-01", date_to="2026-11-30")
        self.assertEqual([row["count"] for row in response.context["movement"]], [2, 2])
        self.assert_links_match(response)
        with patch("tasks.views.timezone") as clock:
            clock.now.return_value = self.now
            received, completed = [self.client.get(row["url"]).context["page"] for row in response.context["movement"]]
        self.assertCountEqual(list(received), [first, cancelled])
        self.assertCountEqual(list(completed), [first, old])
        self.assertEqual(first.status, TaskStatus.IN_PROGRESS)
        self.assertEqual(first.events.filter(kind=TaskEvent.Kind.COMPLETED).count(), 2)
        self.command_at(deleted, TaskEvent.Kind.RESTORED, upper + timedelta(seconds=1), text="Восстановить")
        restored = self.response(date_from="2026-11-01", date_to="2026-11-30")
        self.assertEqual([row["count"] for row in restored.context["movement"]], [3, 3])
        self.assert_links_match(restored)
        december = self.response(date_from="2026-12-01", date_to="2026-12-01")
        self.assertEqual([row["count"] for row in december.context["movement"]], [1, 1])
        self.assertEqual([row["count"] for row in december.context["metrics"]],
                         [row["count"] for row in restored.context["metrics"]])

    def test_primary_completion_is_not_historical_completion(self):
        department = Department.objects.create(code="continuation", name="Отдел продолжения")
        lower = datetime(2026, 11, 1, tzinfo=UTC)
        mixed = self.create(status=TaskStatus.IN_PROGRESS, additional_direction=self.additional)
        self.at_registration(mixed, lower)
        self.command_at(mixed, TaskEvent.Kind.PRIMARY_COMPLETED, lower + timedelta(days=1),
                        text="Основная часть готова", continuation_department=department)
        historical = self.create(status=TaskStatus.COMPLETED, result="Выполнено ранее",
                                 additional_direction=self.additional)
        self.at_registration(historical, lower)
        response = self.response(date_from="2026-11-01", date_to="2026-11-30")
        self.assertEqual([row["count"] for row in response.context["movement"]], [2, 1])
        self.assert_links_match(response)
        self.command_at(mixed, TaskEvent.Kind.COMPLETED, lower + timedelta(days=2), text="Обе части готовы")
        response = self.response(date_from="2026-11-01", date_to="2026-11-30")
        self.assertEqual([row["count"] for row in response.context["movement"]], [2, 2])
        self.assert_links_match(response)

    def test_default_period_invalid_ranges_and_empty_data(self):
        response = self.response()
        self.assertEqual(response.context["form"].cleaned_data, {
            "date_from": date(2026, 12, 1), "date_to": date(2026, 12, 1),
        })
        self.assertEqual([row["count"] for row in response.context["metrics"]], [0] * 8)
        self.assertEqual([row["count"] for row in response.context["movement"]], [0, 0])
        self.assertFalse(response.context["assignees"])
        self.assertFalse(response.context["directions"])
        self.assert_links_match(response)
        self.create()
        for start, end in (
            ("2026-11-30", "2026-11-01"), ("invalid", "2026-11-01"),
            ("2026-11-01", ""), ("0001-01-01", "2026-11-01"), ("2026-11-01", "9999-12-31"),
        ):
            with self.subTest(start=start, end=end):
                response = self.response(date_from=start, date_to=end)
                self.assertEqual(response.status_code, 200)
                self.assertFalse(response.context["form"].is_valid())
                self.assertFalse(response.context["movement"])
                self.assertEqual(response.context["metrics"][0]["count"], 1)
                for prefix in ("registered", "completed"):
                    registry = self.client.get(reverse("tasks:index"), {
                        f"{prefix}_from": start, f"{prefix}_to": end,
                    })
                    self.assertFalse(registry.context["form"].is_valid())
                    self.assertFalse(list(registry.context["page"]))

    def test_permissions_group_boundary_and_read_only(self):
        lead = worker("lead")
        group = Group.objects.create(name="Ведущие аналитики")
        group.permissions.add(Permission.objects.get(content_type__app_label="tasks", codename="coordinate_task"))
        lead.groups.add(group)
        change_only = User.objects.create_user(username="change-only")
        change_only.user_permissions.add(Permission.objects.get(content_type__app_label="tasks", codename="change_task"))
        self.client.logout()
        self.assertEqual(self.client.get(self.url).status_code, 302)
        for actor in (self.actor, lead, change_only):
            self.client.force_login(actor)
            self.assertEqual(self.client.get(self.url).status_code, 403)
            self.assertNotContains(self.client.get(reverse("home")), self.url)
        self.client.force_login(lead)
        self.assertEqual(self.client.get(reverse("tasks:index")).status_code, 200)
        self.client.force_login(self.manager)
        self.assertContains(self.client.get(reverse("home")), self.url)
        self.assertEqual(self.client.post(self.url).status_code, 405)
        self.assertEqual(self.client.head(self.url).status_code, 200)

    def test_six_subject_queries_and_constant_full_response(self):
        self.create(status=TaskStatus.IN_PROGRESS)
        with self.assertNumQueries(6):
            management_summary(self.now, period=self.period)
        with self.assertNumQueries(4):
            management_summary(self.now)
        with CaptureQueriesContext(connection) as small:
            self.response()
        with CaptureQueriesContext(connection) as small_invalid:
            self.response(date_from="invalid", date_to="2026-11-30")
        for index in range(12):
            actor = worker(f"analyst-{index:02}")
            direction = Direction.objects.create(code=f"direction_{index}", name=f"Направление {index}")
            register_task(**registration(actor, direction, status=TaskStatus.IN_PROGRESS,
                                         additional_direction=self.additional))
        with self.assertNumQueries(6):
            data = management_summary(self.now, period=self.period)
        self.assertEqual(len(data["assignees"]), 13)
        self.assertEqual(len(data["directions"]), 14)
        with CaptureQueriesContext(connection) as large:
            self.response()
        with self.assertNumQueries(4):
            management_summary(self.now)
        with CaptureQueriesContext(connection) as large_invalid:
            self.response(date_from="invalid", date_to="2026-11-30")
        self.assertEqual(len(small), len(large))
        self.assertEqual(len(small_invalid), len(large_invalid))
        self.assertEqual(len(small) - len(small_invalid), 2)
        print(f"G05-M SQL: subject=6, HTTP small={len(small)}, HTTP large={len(large)}", flush=True)
