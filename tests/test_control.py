from datetime import UTC, date, datetime, timedelta
from unittest.mock import patch
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from directories.models import Direction, Operation, Organization, Site
from portal.control import ASSIGNEE_COLUMNS, DIRECTION_COLUMNS
from work import services
from work.models import EventKind, Priority, Reminder, Request, Work, WorkEvent


class ControlTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        user_model = get_user_model()
        cls.manager = user_model.objects.create_user(username="manager")
        cls.manager.user_permissions.add(
            Permission.objects.get(codename="manage_work", content_type__app_label="work")
        )
        cls.worker = user_model.objects.create_user(username="worker")
        cls.staff = user_model.objects.create_user(username="staff", is_staff=True)
        cls.former = user_model.objects.create_user(username="former", is_active=False)
        cls.direction = Direction.objects.get(code="waybills")
        cls.inactive_direction = Direction.objects.create(
            code="disused", name="Прежнее направление", is_active=False
        )
        cls.operation = Operation.objects.get(code="correction")
        cls.org = Organization.objects.create(code="control_org", name="Основная организация")
        cls.other_org = Organization.objects.create(
            code="another_org", name="Дополнительная организация"
        )
        cls.site = Site.objects.create(code="control_site", name="Участок контроля")
        cls.other_site = Site.objects.create(code="another_site", name="Второй участок")

    def setUp(self):
        self.now = datetime(2026, 12, 16, 21, 0, tzinfo=UTC)  # Midnight of 17 December in Moscow.
        self.today = timezone.localdate(self.now)
        self.client.force_login(self.manager)

    def work(self, **fields):
        return Work.objects.create(
            **{
                "direction": self.direction,
                "operation": self.operation,
                "created_by": self.manager,
                "assignee": self.worker,
                "subject": "Сверка",
                **fields,
            }
        )

    def obligation(self, work, due_on, **fields):
        return Request.objects.create(
            work=work,
            created_by=self.manager,
            subject="Ответ",
            recipient="Участок",
            initial_due_on=due_on,
            due_on=due_on,
            **fields,
        )

    def reminder(self, work, instant, **fields):
        return Reminder.objects.create(
            work=work, created_by=self.manager, remind_at=instant, **fields
        )

    def view(self, name="control", **params):
        with patch.object(timezone, "now", return_value=self.now):
            response = self.client.get(reverse(name), params)
        self.assertEqual(response.status_code, 200)
        return response

    def metrics(self, response):
        return {
            entry["key"]: entry["count"]
            for group in response.context["indicators"]
            for entry in group
        }

    def events(self, response):
        return {entry["key"]: entry["count"] for entry in response.context["movement"]}

    def test_control_permission_protects_summary_and_fact_urls(self):
        self.assertContains(self.view(), "Текущее состояние")
        for user in (self.worker, self.staff):
            self.client.force_login(user)
            self.assertNotContains(self.client.get(reverse("home")), 'href="/control/"')
            self.assertEqual(self.client.get(reverse("control")).status_code, 403)
            for metric in ("completed", "late_work"):
                self.assertEqual(
                    self.client.get(reverse("control_facts"), {"metric": metric}).status_code, 403
                )
        self.client.logout()
        self.assertRedirects(self.client.get(reverse("control")), "/login/?next=/control/")

    def test_grain_boundaries_context_and_drilldown_counts(self):
        before = self.today - timedelta(days=1)
        overdue = self.work(due_on=before, priority=Priority.CRITICAL)
        overdue.organizations.set([self.org, self.other_org])
        overdue.sites.set([self.site, self.other_site])
        unassigned = self.work(assignee=None)
        inactive = self.work(
            direction=self.inactive_direction, assignee=self.former, due_on=self.today
        )
        cancelled = self.work(
            status="cancelled",
            cancellation_kind="unnecessary",
            closed_by=self.manager,
            closed_at=self.now,
            due_on=before,
        )
        self.obligation(overdue, before)
        self.obligation(overdue, before)
        self.obligation(unassigned, before)
        self.obligation(inactive, self.today)
        self.obligation(
            inactive, before, status="fulfilled", closed_at=self.now, closed_by=self.manager
        )
        self.reminder(overdue, self.now)
        self.reminder(inactive, self.now + timedelta(microseconds=1))
        self.reminder(
            overdue, self.now, resolved_at=self.now, resolved_by=self.manager, resolution="done"
        )
        self.reminder(cancelled, self.now)
        expected = {
            "open_work": 3,
            "late_work": 1,
            "today_work": 1,
            "undated_work": 1,
            "unassigned_work": 1,
            "inactive_work": 1,
            "critical_work": 1,
            "waiting_request": 4,
            "late_request": 3,
            "today_request": 1,
            "active_reminder": 2,
            "due_reminder": 1,
        }
        overview = self.view()
        self.assertEqual(self.metrics(overview), expected)
        self.assertContains(overview, self.inactive_direction.name)
        self.assertContains(overview, self.former.username)
        self.assertContains(overview, "Не назначен")
        for section, columns in (
            ("directions", DIRECTION_COLUMNS),
            ("assignees", ASSIGNEE_COLUMNS),
        ):
            rows = overview.context[section]
            for index, key in enumerate(columns):
                self.assertEqual(sum(row["cells"][index]["count"] for row in rows), expected[key])
        for key, quantity in expected.items():
            detail = self.view("control_facts", metric=key)
            self.assertEqual(detail.context["page"].paginator.count, quantity)
        scoped = self.view(organization=self.org.pk, site=self.other_site.pk)
        self.assertEqual(self.metrics(scoped)["open_work"], 1)
        self.assertEqual(self.metrics(scoped)["late_request"], 2)
        former = self.view("control_facts", metric="waiting_request", by_assignee=self.former.pk)
        self.assertEqual(former.context["page"].paginator.count, 1)
        services.act(self.manager, overdue.pk, uuid4(), overdue.revision, EventKind.ASSIGNED)
        moved = self.view(assignee=self.manager.pk)
        self.assertEqual(self.metrics(moved)["waiting_request"], 2)
        self.assertEqual(self.metrics(moved)["due_reminder"], 1)
        self.assertEqual(self.metrics(self.view(assignee=self.worker.pk))["waiting_request"], 0)

    def test_movement_counts_transitions_and_uses_moscow_recording_interval(self):
        work = self.work()
        start = datetime(2026, 11, 30, 21, 0, tzinfo=UTC)

        def event(kind, instant, **values):
            return WorkEvent.objects.create(
                work=work, actor=self.manager, kind=kind, recorded_at=instant, **values
            )

        event(EventKind.REGISTERED, start)
        first = event(
            EventKind.COMPLETED, start + timedelta(days=2), occurred_on=date(2026, 11, 28)
        )
        event(EventKind.REOPENED, start + timedelta(days=3), text="Возврат к работе")
        second = event(
            EventKind.COMPLETED, start + timedelta(days=5), occurred_on=date(2026, 12, 3)
        )
        event(
            EventKind.CANCELLED,
            start + timedelta(days=6),
            text="Утрата необходимости",
            details={"cancellation_kind": "unnecessary"},
        )
        event(
            EventKind.CANCELLED,
            start + timedelta(days=7),
            text="Дубль",
            details={"cancellation_kind": "erroneous"},
        )
        event(EventKind.CANCELLED, start + timedelta(days=8), text="Старая отмена")
        event(
            EventKind.CANCELLED,
            start + timedelta(days=9),
            text="Неизвестный тип",
            details={"cancellation_kind": "legacy"},
        )
        event(
            EventKind.CANCELLED,
            start - timedelta(microseconds=1),
            text="До месяца",
            details={"cancellation_kind": "unnecessary"},
        )
        event(EventKind.COMPLETED, start + timedelta(days=31), occurred_on=date(2026, 12, 31))
        WorkEvent.objects.bulk_create(
            [
                WorkEvent(
                    work=work,
                    actor=self.manager,
                    kind=EventKind.COMMENT,
                    recorded_at=self.now + timedelta(seconds=index),
                    text="Поздняя заметка",
                )
                for index in range(35)
            ]
        )
        default = self.view()
        self.assertEqual(
            self.events(default),
            {
                "registered": 1,
                "completed": 2,
                "cancelled_unnecessary": 1,
                "cancelled_erroneous": 1,
                "cancelled_unknown": 2,
                "reopened": 1,
            },
        )
        other_period = self.view(start="2026-11-01", end="2026-11-30")
        self.assertEqual(self.events(other_period)["cancelled_unnecessary"], 1)
        self.assertEqual(sum(self.events(other_period).values()), 1)
        self.assertEqual(self.metrics(default), self.metrics(other_period))
        detail = self.view(
            "control_facts",
            metric="completed",
            start="2026-12-01",
            end="2026-12-31",
            assignee=work.assignee_id,
        )
        self.assertEqual([row["item"].pk for row in detail.context["page"]], [second.pk, first.pk])
        self.assertContains(detail, "28.11.2026")
        self.assertContains(detail, f"Текущий контекст Work: {work.direction} · {work.subject}")
        self.assertContains(detail, self.manager.username)
        target = detail.context["page"].object_list[-1]["url"].split("#")[0]
        response = self.client.get(target)
        self.assertContains(response, f'id="work-event-{first.pk}"')
        self.assertIn("assignee=", response.context["control_url"])
        self.assertIn("start=2026-12-01", response.context["control_url"])

    def test_group_query_count_is_bounded(self):
        self.work()
        with CaptureQueriesContext(connection) as few:
            self.view()
        for index in range(20):
            member = get_user_model().objects.create_user(username=f"worker-{index}")
            direction = Direction.objects.create(
                code=f"control_{index}", name=f"Направление {index}"
            )
            work = self.work(assignee=member, direction=direction)
            self.obligation(work, self.today)
            self.reminder(work, self.now)
        with CaptureQueriesContext(connection) as many:
            response = self.view()
        self.assertEqual(len(few), len(many))
        self.assertEqual(
            sum("UNION ALL" in query["sql"] and "GROUP BY" in query["sql"] for query in many), 1
        )
        self.assertEqual(len(response.context["assignees"]), 15)
        self.assertEqual(len(self.view(assignees=2).context["assignees"]), 6)
