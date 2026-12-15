from uuid import uuid4

from django.conf import settings
from django.contrib.auth.models import Permission
from django.db import connection
from django.test import Client, TestCase
from django.urls import reverse
from django.utils import timezone

from directories.models import Direction
from tasks.models import Notification, TaskEvent, TaskStatus
from tasks.services import apply_command, register_task
from tests.test_notification_times import manager
from tests.test_tasks import registration, worker


class NotificationViewTests(TestCase):
    def setUp(self):
        self.owner = worker("owner")
        self.other = worker("other")
        self.manager = manager("manager")
        self.direction = Direction.objects.create(code="fuel", name="ГСМ")
        self.task = register_task(**registration(self.owner, self.direction, status=TaskStatus.IN_PROGRESS))
        self.url = reverse("tasks:notifications")
        self.client.force_login(self.owner)

    def comment(self, count=1):
        for index in range(count):
            apply_command(task_id=self.task.pk, actor=self.other, kind=TaskEvent.Kind.COMMENT,
                          version=1, command_key=uuid4(), text=f"Комментарий {index}")

    def command(self, kind, **fields):
        self.task.refresh_from_db()
        apply_command(task_id=self.task.pk, actor=self.owner, kind=kind,
                      version=self.task.version, command_key=uuid4(), **fields)

    def test_list_count_csrf_read_and_history(self):
        self.comment(2)
        notices = list(Notification.objects.order_by("pk"))
        response = self.client.get(self.url)
        self.assertEqual(response.context["unread_notifications"], 2)
        self.assertEqual(response.context["page"].paginator.count, 2)
        self.assertEqual(Notification.objects.filter(read_at__isnull=True).count(), 2)
        self.assertEqual(self.client.get(reverse("tasks:detail", args=[self.task.pk])).status_code, 200)
        self.assertEqual(Notification.objects.filter(read_at__isnull=True).count(), 2)
        read = reverse("tasks:notification_read", args=[notices[0].pk])
        self.assertEqual(self.client.get(read).status_code, 405)
        csrf = Client(enforce_csrf_checks=True)
        csrf.force_login(self.owner)
        self.assertEqual(csrf.post(read).status_code, 403)
        csrf.get(self.url)
        self.assertEqual(csrf.post(read, HTTP_X_CSRFTOKEN=csrf.cookies[settings.CSRF_COOKIE_NAME].value).status_code, 302)
        notices[0].refresh_from_db()
        moment = notices[0].read_at
        self.client.post(read)
        notices[0].refresh_from_db()
        self.assertEqual(notices[0].read_at, moment)
        self.assertEqual(self.client.get(self.url).context["unread_notifications"], 1)
        self.command(TaskEvent.Kind.DELETED, text="Дубликат")
        self.assertEqual(self.client.get(self.url).context["page"].paginator.count, 0)
        self.assertEqual(self.client.post(read).status_code, 404)
        self.command(TaskEvent.Kind.RESTORED, text="Возврат")
        self.assertEqual(self.client.get(self.url).context["unread_notifications"], 1)
        self.client.post(reverse("tasks:notifications_read_all"))
        self.assertEqual(self.client.get(self.url).context["unread_notifications"], 0)
        notices[0].refresh_from_db()
        self.assertEqual(notices[0].read_at, moment)
        self.client.force_login(self.other)
        self.assertEqual(self.client.post(read).status_code, 404)
        self.assertEqual(self.client.get(self.url).context["page"].paginator.count, 0)

    def test_permissions_and_pagination_constant_queries(self):
        self.comment()
        def measured():
            queries = []

            def count(execute, sql, params, many, context):
                queries.append(sql)
                return execute(sql, params, many, context)

            with connection.execute_wrapper(count):
                response = self.client.get(self.url)
            return response, len(queries)

        response, small = measured()
        self.assertEqual(response.context["page"].paginator.count, 1)
        self.comment(26)
        response, large = measured()
        self.assertEqual(response.context["page"].paginator.count, 27)
        self.assertEqual(len(response.context["page"]), 25)
        self.assertEqual(len(self.client.get(self.url, {"page": 2}).context["page"]), 2)
        self.assertGreater(small, 0)
        self.assertEqual(small, large)
        print(f"G05-N LIST SQL: one={small}; 25={large}", flush=True)
        self.owner.user_permissions.clear()
        self.assertEqual(self.client.get(self.url).status_code, 403)
        self.assertEqual(self.client.post(reverse("tasks:notifications_read_all")).status_code, 403)
        self.owner.user_permissions.add(Permission.objects.get(content_type__app_label="tasks", codename="view_task"))
        self.assertEqual(self.client.get(self.url).context["unread_notifications"], 27)

    def test_management_revocation_and_personal_visibility(self):
        event = self.task.events.get(kind="registered")
        notice = Notification.objects.create(
            recipient=self.manager, event=event, kind="overdue", management_only=True,
        )
        personal = Notification.objects.create(recipient=self.manager, event=event, kind="due_soon")
        self.client.force_login(self.manager)
        self.assertEqual(self.client.get(self.url).context["unread_notifications"], 2)
        self.manager.user_permissions.remove(Permission.objects.get(content_type__app_label="tasks", codename="change_task"))
        self.assertEqual(self.client.get(self.url).context["unread_notifications"], 1)
        self.assertEqual(self.client.post(reverse("tasks:notification_read", args=[notice.pk])).status_code, 404)
        self.client.post(reverse("tasks:notifications_read_all"))
        notice.refresh_from_db()
        personal.refresh_from_db()
        self.assertIsNone(notice.read_at)
        self.assertIsNotNone(personal.read_at)
        self.manager.user_permissions.add(Permission.objects.get(content_type__app_label="tasks", codename="change_task"))
        self.assertEqual(self.client.get(self.url).context["unread_notifications"], 1)

    def test_equal_timestamp_pages_have_no_duplicates_or_missing_facts(self):
        self.comment(77)
        now = timezone.now()
        Notification.objects.all().update(created_at=now)
        expected = list(Notification.objects.filter(recipient=self.owner).order_by("-pk").values_list("pk", flat=True))
        read_ids = expected[::3]
        Notification.objects.filter(pk__in=read_ids).update(read_at=now)
        before = list(Notification.objects.order_by("pk").values_list("pk", "read_at"))
        actual = []
        for number in range(1, 5):
            response = self.client.get(self.url, {"page": number})
            self.assertEqual(response.status_code, 200)
            page = response.context["page"]
            self.assertEqual(page.paginator.count, 77)
            self.assertEqual([notice.pk for notice in page], expected[(number - 1) * 25:number * 25])
            actual.extend(notice.pk for notice in page)
            self.assertEqual(response.context["unread_notifications"], 77 - len(read_ids))
        self.assertEqual(actual, expected)
        self.assertEqual(list(Notification.objects.order_by("pk").values_list("pk", "read_at")), before)
