from datetime import timedelta
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.db import IntegrityError, transaction
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from directories.models import Direction, Operation, Organization
from work.models import Work, WorkEvent, WorkStatus

User = get_user_model()


class WorkTests(TestCase):
    def setUp(self):
        self.actor = User.objects.create_user(username="analyst")
        self.other = User.objects.create_user(username="other")
        self.client.force_login(self.actor)
        self.direction = Direction.objects.get(code="waybills")
        self.operation = Operation.objects.get(code="correction")

    def data(self, **extra):
        return {
            "command_key": str(uuid4()), "direction": self.direction.pk,
            "operation": self.operation.pk, "assignee": self.actor.pk, "priority": 1,
            **extra,
        }

    def register(self, **extra):
        response = self.client.post(reverse("work:register"), self.data(**extra))
        self.assertEqual(response.status_code, 302)
        return Work.objects.latest("pk")

    def action(self, work, action, **extra):
        return self.client.post(reverse("work:action", args=[work.pk, action]), {
            "command_key": str(uuid4()), "revision": work.revision, **extra,
        })

    def test_registration_context_and_idempotency(self):
        org = Organization.objects.create(code="avm", name="АВМ")
        data = self.data(organizations=[org.pk], identifiers="0001\n0002\n0001")
        url = reverse("work:register")
        first = self.client.post(url, data)
        self.assertEqual(first.status_code, 302)
        self.assertEqual(self.client.post(url, data).url, first.url)
        self.assertEqual(Work.objects.count(), 1)
        work = Work.objects.get()
        self.assertEqual(work.title, "Исправление · Путевые листы · АВМ")
        self.assertEqual(set(work.identifiers.values_list("value", flat=True)), {"0001", "0002"})
        self.assertEqual(work.events.count(), 1)
        self.assertEqual(self.client.post(url, {**data, "subject": "different"}).status_code, 200)
        self.assertEqual(Work.objects.count(), 1)
        self.assertContains(self.client.get(first.url), "0001")
        self.assertContains(self.client.get(reverse("work:index")), "Исправление")

    def test_completed_registration_and_reopen_keep_history(self):
        work = self.register(already_completed="on", result="Исправлено", completed_on="2026-01-01")
        self.assertEqual(work.status, WorkStatus.COMPLETED)
        self.assertEqual(work.events.get(kind="completed").text, "Исправлено")
        self.assertEqual(self.action(work, "reopen", text="Уточнение").status_code, 302)
        work.refresh_from_db()
        self.assertIsNone(work.completed_on)
        self.assertEqual(work.status, WorkStatus.OPEN)
        self.assertEqual(self.action(work, "complete", text="Повторно исправлено",
                                     completed_on=timezone.localdate()).status_code, 302)
        work.refresh_from_db()
        self.assertEqual(work.events.filter(kind="completed").count(), 2)
        self.assertContains(self.client.get(reverse("work:detail", args=[work.pk])), "Повторно исправлено")

    def test_invalid_period_result_and_other(self):
        for values in [
            {"period_start": "2026-01-01"},
            {"already_completed": "on"},
            {"operation": Operation.objects.get(code="other").pk},
            {"completed_on": "2026-01-01"},
        ]:
            with self.subTest(values=values):
                self.assertEqual(self.client.post(reverse("work:register"), self.data(**values)).status_code, 200)
        self.assertFalse(Work.objects.exists())

    def test_access_self_assignment_and_stale_revision(self):
        work = self.register()
        self.client.force_login(self.other)
        self.assertEqual(self.client.get(reverse("work:detail", args=[work.pk])).status_code, 200)
        self.assertEqual(self.action(work, "cancel", cancellation_kind="unnecessary", text="Нет").status_code, 403)
        self.assertEqual(self.action(work, "take").status_code, 302)
        self.assertEqual(self.action(work, "complete", text="Готово", completed_on=timezone.localdate()).status_code, 200)
        work.refresh_from_db()
        self.assertEqual(work.assignee, self.other)
        self.assertEqual(work.created_by, self.actor)
        self.assertEqual(self.action(work, "complete", text="Готово", completed_on=timezone.localdate()).status_code, 302)

    def test_manager_and_erroneous_cancellation(self):
        work = self.register()
        self.other.user_permissions.add(Permission.objects.get(codename="manage_work"))
        self.client.force_login(self.other)
        self.assertEqual(self.action(work, "cancel", cancellation_kind="erroneous", text="Дубль").status_code, 302)
        work.refresh_from_db()
        self.assertEqual(work.cancellation_kind, "erroneous")
        self.assertEqual(work.status, WorkStatus.CANCELLED)
        self.assertEqual(self.action(work, "comment", text="Уточнено").status_code, 302)

    def test_edit_snapshot_and_stale_form(self):
        work = self.register()
        url = reverse("work:edit", args=[work.pk])
        data = self.data(revision=work.revision, subject="Городня")
        self.assertEqual(self.client.post(url, data).status_code, 302)
        self.assertEqual(self.client.post(url, data).status_code, 302)
        work.refresh_from_db()
        self.assertEqual(work.subject, "Городня")
        self.assertEqual(work.events.get(kind="edited").details["changes"]["subject"]["old"], "")
        self.assertEqual(self.client.post(url, self.data(revision=1, subject="Другой")).status_code, 200)
        work.refresh_from_db()
        self.assertEqual(work.subject, "Городня")

    def test_inactive_directory_cannot_be_selected_for_new_work(self):
        self.direction.is_active = False
        self.direction.save()
        self.assertEqual(self.client.post(reverse("work:register"), self.data()).status_code, 200)
        self.assertFalse(Work.objects.exists())

    def test_database_constraints(self):
        work = self.register()
        for values in [
            {"status": "completed"}, {"priority": 7},
            {"period_start": timezone.localdate(), "period_end": None},
            {"revision": 0},
        ]:
            with self.subTest(values=values), self.assertRaises(IntegrityError), transaction.atomic():
                Work.objects.filter(pk=work.pk).update(**values)
        with self.assertRaises(IntegrityError), transaction.atomic():
            WorkEvent.objects.create(work=work, actor=self.actor, kind="registered")

    def test_registry_scope_and_overdue(self):
        work = self.register(due_on=timezone.localdate() - timedelta(days=1), assignee="")
        response = self.client.get(reverse("work:index"), {"status": "open", "scope": "unassigned"})
        self.assertContains(response, "Просрочено")
        self.assertContains(response, "Не назначен")
        detail = self.client.get(reverse("work:detail", args=[work.pk]))
        self.assertContains(detail, "Не назначен")
        self.assertContains(detail, "Принять на себя")
        self.assertContains(response, reverse("work:detail", args=[work.pk]))
        response = self.client.get(reverse("work:index"), {"status": "open", "scope": "mine"})
        self.assertNotContains(response, reverse("work:detail", args=[work.pk]))
