from collections import Counter
from datetime import UTC, datetime, timedelta
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.db import connection
from django.db.models.signals import post_init
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from directories.models import Direction, Operation, Organization, Site
from portal.workspace import PAGE_SIZE
from work import services
from work.models import EventKind, Reminder, Request, Work


class WorkspaceTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.actor = get_user_model().objects.create_user(username="workspace-actor")
        cls.colleague = get_user_model().objects.create_user(username="workspace-colleague")
        cls.inactive = get_user_model().objects.create_user(
            username="workspace-inactive", is_active=False
        )
        cls.direction = Direction.objects.get(code="waybills")
        cls.operation = Operation.objects.get(code="correction")

    def setUp(self):
        self.client.force_login(self.actor)
        self.now = datetime(2026, 12, 16, 21, 0, tzinfo=UTC)  # Midnight of 17 December in Moscow.
        self.today = timezone.localdate(self.now)

    def work(self, **fields):
        return Work.objects.create(
            **{
                "direction": self.direction,
                "operation": self.operation,
                "created_by": self.actor,
                "assignee": self.actor,
                "subject": "Сверка",
                **fields,
            }
        )

    def obligation(self, work, due_on=None, **fields):
        due_on = due_on or self.today
        return Request.objects.create(
            work=work,
            created_by=self.colleague,
            subject="Сведения",
            recipient="Участок",
            initial_due_on=due_on,
            due_on=due_on,
            **fields,
        )

    def reminder(self, work, moment=None, **fields):
        return Reminder.objects.create(
            work=work,
            created_by=self.colleague,
            text="Проверить",
            **{
                "remind_at": moment or self.now,
                **fields,
            },
        )

    def workspace(self, **params):
        with patch.object(timezone, "now", return_value=self.now):
            response = self.client.get(reverse("home"), params)
        self.assertEqual(response.status_code, 200)
        return response

    def keys(self, response):
        return [row["key"] for row in response.context["page"]]

    def test_scopes_assignment_and_inactive_assignee(self):
        mine = self.work()
        another = self.work(assignee=self.colleague)
        unassigned = self.work(assignee=None)
        inactive = self.work(assignee=self.inactive)
        request = self.obligation(mine)
        reminder = self.reminder(mine, request=request)
        extra = self.reminder(unassigned)
        mine_keys = [f"work-{mine.pk}", f"request-{request.pk}", f"reminder-{reminder.pk}"]
        self.assertCountEqual(self.keys(self.workspace()), mine_keys)
        department = self.workspace(scope="department")
        self.assertCountEqual(
            self.keys(department),
            [
                *mine_keys,
                f"work-{another.pk}",
                f"work-{unassigned.pk}",
                f"reminder-{extra.pk}",
                f"work-{inactive.pk}",
            ],
        )
        self.assertContains(department, "Неактивен")
        unassigned_response = self.workspace(scope="department", unassigned="on")
        self.assertCountEqual(
            self.keys(unassigned_response), [f"work-{unassigned.pk}", f"reminder-{extra.pk}"]
        )
        self.assertNotContains(unassigned_response, self.inactive.username)
        services.act(self.colleague, mine.pk, uuid4(), mine.revision, EventKind.ASSIGNED)
        self.assertEqual(self.keys(self.workspace()), [])
        self.client.force_login(self.colleague)
        self.assertCountEqual(self.keys(self.workspace()), [*mine_keys, f"work-{another.pk}"])

    def test_time_groups_cover_active_data_and_counts_once(self):
        before, after = self.today - timedelta(days=1), self.today + timedelta(days=1)
        late, today, soon, undated = (
            self.work(due_on=day) for day in (before, self.today, after, None)
        )
        closed = self.work(
            status="cancelled",
            closed_at=self.now,
            closed_by=self.actor,
            cancellation_kind="erroneous",
        )
        late_request, today_request, future_request = (
            self.obligation(today, day) for day in (before, self.today, after)
        )
        self.obligation(today, status="fulfilled", closed_at=self.now, closed_by=self.actor)
        at_boundary = self.reminder(today, request=today_request)
        later_today = self.reminder(today, self.now + timedelta(seconds=1))
        tomorrow = self.reminder(today, self.now + timedelta(days=1))
        self.reminder(today, resolved_at=self.now, resolved_by=self.actor, resolution="done")
        self.obligation(closed)
        self.reminder(closed)
        organizations = [
            Organization.objects.create(code=f"org_{i}", name=f"Компания {i}") for i in range(2)
        ]
        sites = [Site.objects.create(code=f"site_{i}", name=f"Участок {i}") for i in range(2)]
        today.organizations.set(organizations)
        today.sites.set(sites)
        expected = {
            "attention": [
                f"request-{late_request.pk}",
                f"work-{late.pk}",
                f"reminder-{at_boundary.pk}",
            ],
            "today": [
                f"reminder-{later_today.pk}",
                f"request-{today_request.pk}",
                f"work-{today.pk}",
            ],
            "upcoming": [
                f"reminder-{tomorrow.pk}",
                f"request-{future_request.pk}",
                f"work-{soon.pk}",
            ],
            "undated": [f"work-{undated.pk}"],
        }
        result = self.workspace()
        self.assertEqual(self.keys(result), [key for keys in expected.values() for key in keys])
        self.assertEqual([group["count"] for group in result.context["groups"]], [3, 3, 3, 1])
        self.assertEqual([count for _, count in result.context["totals"]], [4, 3, 3])
        self.assertContains(result, "Момент наступил", count=1)
        self.assertContains(result, "Просрочено", count=2)
        for group, keys in expected.items():
            filtered = self.workspace(group=group)
            self.assertEqual(self.keys(filtered), keys)
            self.assertEqual(filtered.context["page"].paginator.count, len(keys))
        self.assertEqual(self.keys(self.workspace(group="undated", kind="request")), [])

    def test_global_pagination_filters_and_page_bounded_queries(self):
        source = self.work(due_on=self.today)
        self.obligation(source)
        self.reminder(source, self.now + timedelta(seconds=1))
        with CaptureQueriesContext(connection) as small_queries:
            self.workspace(scope="department")
        for index in range(PAGE_SIZE + 2):
            work = self.work(due_on=self.today, priority=3 if index == 0 else 1)
            self.reminder(work, self.now + timedelta(seconds=1))
            self.obligation(work)
        foreign = self.work(direction=Direction.objects.exclude(pk=self.direction.pk).first())
        seen = Counter()

        def loaded(sender, **kwargs):
            seen[sender] += 1

        for model in (Work, Request, Reminder):
            post_init.connect(loaded, sender=model)
            self.addCleanup(post_init.disconnect, loaded, sender=model)
        with CaptureQueriesContext(connection) as large_queries:
            result = self.workspace(scope="department")
        self.assertLessEqual(len(large_queries), len(small_queries))
        self.assertEqual(len(result.context["page"].object_list), PAGE_SIZE)
        self.assertLessEqual(seen[Work], PAGE_SIZE)
        self.assertLessEqual(seen[Request] + seen[Reminder], PAGE_SIZE)
        self.assertEqual(
            sum(
                "UNION ALL" in query["sql"] and "LIMIT 30" in query["sql"]
                for query in large_queries
            ),
            1,
        )
        params = {"scope": "department", "group": "today", "direction": self.direction.pk}
        pages = [self.keys(self.workspace(**params, page=page)) for page in range(1, 5)]
        flat = [key for page in pages for key in page]
        self.assertEqual(len(flat), 3 * (PAGE_SIZE + 3))
        self.assertEqual(len(set(flat)), len(flat))
        self.assertNotIn(f"work-{foreign.pk}", flat)
        self.assertEqual(pages[1], self.keys(self.workspace(**params, page=2)))
        self.assertTrue(all(key.startswith("reminder-") for key in pages[0]))
        self.assertTrue(
            all(
                key.startswith("request-")
                for key in self.keys(self.workspace(**params, kind="request"))
            )
        )

    def test_links_select_request_and_reminder_beyond_first_local_page_and_return(self):
        work = self.work(due_on=self.today)
        for _ in range(20):
            self.obligation(work)
            self.reminder(work)
        last_request = self.obligation(work)
        last_reminder = self.reminder(work, request=last_request)
        params = {"scope": "department", "direction": self.direction.pk, "group": "attention"}
        reminder = next(
            row
            for row in self.workspace(**params).context["page"]
            if row["key"] == f"reminder-{last_reminder.pk}"
        )
        request = next(
            row
            for row in self.workspace(scope="department", kind="request").context["page"]
            if row["key"] == f"request-{last_request.pk}"
        )
        work_row = self.workspace(scope="department", kind="work").context["page"][0]
        work_path = reverse("work:detail", args=[work.pk])
        for row, fragment in (
            (request, f"request-{last_request.pk}"),
            (reminder, f"reminder-{last_reminder.pk}"),
            (work_row, ""),
        ):
            location = urlsplit(row["url"])
            self.assertEqual((location.path, location.fragment), (work_path, fragment))
            detail = self.client.get(row["url"].split("#")[0])
            self.assertEqual(detail.status_code, 200)
            if fragment:
                self.assertContains(detail, f'id="{fragment}"')
            returned = urlsplit(detail.context["workspace_url"])
            self.assertEqual(returned.path, reverse("home"))
            self.assertEqual(
                parse_qs(returned.query), parse_qs(parse_qs(location.query)["workspace"][0])
            )
        self.assertEqual(detail.context["work"], work)
