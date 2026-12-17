from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Event
from unittest.mock import patch
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.core.exceptions import ValidationError
from django.db import IntegrityError, connections, transaction
from django.test import TestCase, TransactionTestCase
from django.urls import reverse
from django.utils import timezone

from directories.models import Direction, Operation, Organization
from tests.test_documents import ArchiveFixture
from work import reminder_services, request_services, services
from work.models import EventKind, Work, WorkEvent, WorkEventDocument, WorkStatus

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
        self.assertContains(self.client.post(url, {**data, "subject": "Другой"}), "Ключ операции уже использован")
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


class WorkCommandRaceTests(ArchiveFixture, TransactionTestCase):
    def collide(self, key, losing_command):
        winner = User.objects.create_user(username="command-key-winner")
        winning_work = self.make_work()
        loser_at_insert = Event()
        winner_committed = Event()
        record_event = services.event

        def wait_for_winner(work, actor, kind, **kwargs):
            if work.pk == self.work.pk and kwargs.get("key") == key:
                # The losing transaction has passed replay and reached the insert with its own locks held.
                loser_at_insert.set()
                self.assertTrue(winner_committed.wait(timeout=10))
            return record_event(work, actor, kind, **kwargs)

        def win():
            try:
                self.assertTrue(loser_at_insert.wait(timeout=10))
                services.act(winner, winning_work.pk, key, winning_work.revision, EventKind.COMMENT, text="Первый")
            finally:
                winner_committed.set()
                connections.close_all()

        def lose():
            try:
                return losing_command()
            finally:
                connections.close_all()

        with patch.object(services, "event", side_effect=wait_for_winner), ThreadPoolExecutor(max_workers=2) as pool:
            loser = pool.submit(lose)
            pool.submit(win).result(timeout=15)
            outcome = loser.result(timeout=15)
        self.assertEqual(WorkEvent.objects.get(command_key=key).work_id, winning_work.pk)
        return outcome

    def assert_open_revision(self, revision):
        self.work.refresh_from_db()
        self.assertEqual((self.work.status, self.work.revision), (WorkStatus.OPEN, revision))
        self.assertIsNone(self.work.closed_at)

    def test_concurrent_cancel_key_conflict_rolls_back_requests_reminders_and_history(self):
        day = timezone.localdate()
        request = request_services.register(
            self.actor, self.work.pk, uuid4(), subject="Сверка", recipient="Участок", occurred_on=day, due_on=day,
        )
        reminders = [reminder_services.create(
            self.actor, self.work.pk, uuid4(), request_id=request_id, text="Контроль",
            remind_at=timezone.now() + timedelta(days=1),
        ) for request_id in (None, request.pk)]
        history_before = list(self.work.events.order_by("pk").values_list("pk", flat=True))
        revision = self.work.revision
        key = uuid4()
        response = self.collide(key, lambda: self.client.post(
            reverse("work:action", args=[self.work.pk, "cancel"]), {
                "command_key": key, "revision": revision, "text": "Отмена", "cancellation_kind": "unnecessary",
            },
        ))
        self.assertContains(response, "Ключ операции уже использован")
        self.assert_open_revision(revision)
        request.refresh_from_db()
        self.assertEqual(request.status, "waiting")
        self.assertIsNone(request.closed_at)
        self.assertEqual(request.entries.get().kind, "sent")
        for reminder in reminders:
            reminder.refresh_from_db()
            self.assertIsNone(reminder.resolved_at)
        self.assertEqual(list(self.work.events.order_by("pk").values_list("pk", flat=True)), history_before)

    def test_concurrent_edit_key_conflict_rolls_back_context(self):
        revision = self.work.revision
        key = uuid4()
        original_subject = self.work.subject
        original_organizations = set(self.work.organizations.values_list("pk", flat=True))
        data = {field: getattr(self.work, field) for field in services.CONTEXT_KEYS}
        data.update(subject="Другое", organizations=[], sites=[], identifiers=["001"])

        def edit():
            with self.assertRaisesMessage(ValidationError, "Ключ операции уже использован"):
                services.edit(self.actor, self.work.pk, key, revision, data)

        self.collide(key, edit)
        self.assert_open_revision(revision)
        self.assertEqual(self.work.subject, original_subject)
        self.assertEqual(set(self.work.organizations.values_list("pk", flat=True)), original_organizations)
        self.assertFalse(self.work.identifiers.exists())
        self.assertFalse(self.work.events.exists())

    def test_concurrent_documented_completion_key_conflict_preserves_work_and_original(self):
        document = self.upload(role="result")
        history_links = WorkEventDocument.objects.filter(document=document)
        links_before = list(history_links.order_by("pk").values_list("pk", flat=True))
        reminder = reminder_services.create(
            self.actor, self.work.pk, uuid4(), text="Контроль", remind_at=timezone.now() + timedelta(days=1),
        )
        revision = self.work.revision
        key = uuid4()

        def complete():
            with self.assertRaisesMessage(ValidationError, "Ключ операции уже использован"):
                services.act(self.actor, self.work.pk, key, revision, EventKind.COMPLETED,
                             completed_on=timezone.localdate(), document_ids=[document.pk])

        self.collide(key, complete)
        self.assert_open_revision(revision)
        self.assertIsNone(self.work.completed_on)
        reminder.refresh_from_db()
        self.assertIsNone(reminder.resolved_at)
        self.assertTrue(self.work.document_links.filter(document=document, role="result").exists())
        self.assertFalse(self.work.events.filter(kind=EventKind.COMPLETED).exists())
        self.assertEqual(list(history_links.order_by("pk").values_list("pk", flat=True)), links_before)
