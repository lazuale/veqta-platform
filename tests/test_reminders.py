from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from threading import Barrier
from unittest.mock import patch
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError, connections, transaction
from django.test import TransactionTestCase
from django.urls import reverse
from django.utils import timezone

from tests.test_documents import ArchiveFixture
from work import reminder_services as reminders
from work import request_services, services
from work.models import EventKind, Reminder, ReminderResolution, WorkEvent


class ReminderTests(ArchiveFixture, TransactionTestCase):
    def request(self, work=None):
        day = timezone.localdate()
        return request_services.register(
            self.actor,
            (work or self.work).pk,
            uuid4(),
            subject="Проверка ответа",
            recipient="Участок",
            occurred_on=day,
            due_on=day + timedelta(days=2),
        )

    def create(self, *, request=None, work=None, actor=None, key=None, **data):
        values = {"remind_at": timezone.now() + timedelta(days=1), **data}
        return reminders.create(
            actor or self.actor,
            (work or self.work).pk,
            key or uuid4(),
            request_id=request.pk if request else None,
            **values,
        )

    def answer(self, request, kind="sufficient"):
        return request_services.contact(
            self.actor,
            request.work_id,
            request.pk,
            uuid4(),
            kind="response",
            response_kind=kind,
            occurred_on=timezone.localdate(),
            text="Сведения переданы",
        )

    def act(self, kind, **values):
        self.work.refresh_from_db()
        return services.act(self.actor, self.work.pk, uuid4(), self.work.revision, kind, **values)

    def complete(self):
        return self.act(EventKind.COMPLETED, text="Завершено", completed_on=timezone.localdate())

    def resolve(self, item, *, actor=None, key=None, resolution="done", **data):
        values = {"expected_at": item.remind_at, "expected_text": item.text, **data}
        return reminders.resolve(
            actor or self.actor,
            item.work_id,
            item.pk,
            key or uuid4(),
            resolution=resolution,
            **values,
        )

    def transfer(self, item, *, actor=None, key=None, **data):
        values = {
            "expected_at": item.remind_at,
            "expected_text": item.text,
            "remind_at": item.remind_at + timedelta(hours=2),
            "text": item.text,
            **data,
        }
        return reminders.change(
            actor or self.actor, item.work_id, item.pk, key or uuid4(), **values
        )

    def test_http_permissions_precede_invalid_restricted_reminder_input(self):
        item = self.create()
        employee = get_user_model().objects.create_user(username="other-reminder-employee")
        self.client.force_login(employee)
        for action in ("change", "stop"):
            url = reverse("work:reminder_action", args=[self.work.pk, item.pk, action])
            self.assertEqual(self.client.post(url, {}).status_code, 403)
        url = reverse("work:reminder_action", args=[self.work.pk, item.pk, "done"])
        self.assertEqual(self.client.post(url, {}).status_code, 400)
        item.refresh_from_db()
        self.assertIsNone(item.resolved_at)

    def test_creation_in_work_and_request_uses_moscow_time_and_rejects_repeat(self):
        self.work.due_on = timezone.localdate() + timedelta(days=5)
        self.work.save(update_fields=["due_on"])
        obligation = self.request()
        linked = reverse("work:request_reminder_register", args=[self.work.pk, obligation.pk])
        entry = reverse("work:reminder_register", args=[self.work.pk])
        values = {"command_key": uuid4(), "control_date": "2026-01-03", "control_time": "17:25:16"}
        self.assertEqual(self.client.post(entry, values).status_code, 302)
        values["command_key"] = uuid4()
        self.assertEqual(self.client.post(linked, values).status_code, 302)
        self.assertEqual(self.client.post(linked, values).status_code, 409)
        self.assertContains(
            self.client.post(linked, {**values, "text": "Иное"}), "Ключ операции", status_code=409
        )
        one = self.work.reminders.get(request=None)
        related = obligation.reminders.get()
        self.assertEqual(one.remind_at, datetime(2026, 1, 3, 14, 25, 16, tzinfo=UTC))
        self.assertEqual(related.remind_at, one.remind_at)
        self.assertEqual(related.text, "")
        event = related.events.get()
        self.assertEqual(
            (event.kind, event.request_id, event.work_id), ("reminder_created", None, self.work.pk)
        )
        self.assertEqual(event.recorded_at, related.created_at)
        self.create(request=obligation)
        self.create()
        self.assertEqual(obligation.reminders.count(), 2)
        self.assertEqual(self.work.reminders.count(), 4)

    def test_foreign_request_closed_request_and_closed_work_are_rejected(self):
        foreign_work = self.make_work()
        foreign = self.request(work=foreign_work)
        with self.assertRaises(ValidationError):
            self.create(request=foreign)
        url = reverse("work:request_reminder_register", args=[self.work.pk, foreign.pk])
        self.assertEqual(self.client.get(url).status_code, 404)
        obligation = self.request()
        self.answer(obligation)
        with self.assertRaises(ValidationError):
            self.create(request=obligation)
        self.complete()
        with self.assertRaises(ValidationError):
            self.create()
        self.assertFalse(Reminder.objects.exists())

    def test_attention_at_exact_boundary_and_active_order(self):
        moment = datetime(2026, 1, 3, 12, 5, tzinfo=UTC)
        self.create(remind_at=moment + timedelta(microseconds=1), text="Будущий контроль")
        self.create(remind_at=moment, text="Контроль сейчас")
        self.create(remind_at=moment - timedelta(microseconds=1), text="Ранний контроль")
        url = reverse("work:detail", args=[self.work.pk])
        with patch("work.views.timezone.now", return_value=moment):
            response = self.client.get(url)
        self.assertEqual(
            [item.text for item in response.context["reminders"]],
            ["Ранний контроль", "Контроль сейчас", "Будущий контроль"],
        )
        self.assertContains(response, "Требует внимания", count=2)

    def test_reschedule_checks_old_time_and_text_preserves_due_dates_and_rejects_repeat(self):
        self.work.due_on = timezone.localdate()
        self.work.save(update_fields=["due_on"])
        obligation = self.request()
        reminder = self.create(request=obligation, text="Исходный контроль")
        retry = uuid4()
        self.transfer(reminder, key=retry, text="Новый контроль")
        with self.assertRaises(ValidationError):
            self.transfer(reminder, key=retry, text="Новый контроль")
        change_event = reminder.events.get(kind="reminder_changed")
        self.assertEqual(
            change_event.details["changes"]["Содержание"],
            {"old": "Исходный контроль", "new": "Новый контроль"},
        )
        self.assertEqual(
            change_event.details["changes"]["Контрольный момент"]["old"],
            timezone.localtime(reminder.remind_at).isoformat(),
        )
        with self.assertRaisesMessage(ValidationError, "Напоминание изменилось"):
            self.transfer(reminder, text="Устаревший текст")
        with self.assertRaisesMessage(ValidationError, "Ключ операции"):
            self.transfer(reminder, key=retry, text="Изменённый повтор")
        old_work_due, old_request_due = self.work.due_on, obligation.due_on
        self.work.refresh_from_db()
        obligation.refresh_from_db()
        reminder.refresh_from_db()
        self.assertEqual((self.work.due_on, obligation.due_on), (old_work_due, old_request_due))
        count = reminder.events.count()
        key = uuid4()
        self.assertIs(self.transfer(reminder, key=key, remind_at=reminder.remind_at), False)
        self.assertEqual(reminder.events.count(), count)
        self.assertFalse(WorkEvent.objects.filter(command_key=key).exists())

    def test_noop_schedule_redirects_without_consuming_key(self):
        reminder = self.create(remind_at=datetime(2026, 12, 17, 12, 0, tzinfo=UTC), text="Сверка")
        key = uuid4()
        moment = timezone.localtime(reminder.remind_at)
        url = reverse("work:reminder_action", args=[self.work.pk, reminder.pk, "change"])
        data = {
            "command_key": key,
            "expected_at": reminder.remind_at.isoformat(),
            "expected_text": reminder.text,
            "control_date": moment.date(),
            "control_time": moment.time(),
            "text": reminder.text,
        }
        count = reminder.events.count()
        self.assertEqual(self.client.post(url, data).status_code, 302)
        self.assertContains(self.client.post(url, data, follow=True), "Изменений нет.")
        self.assertEqual(reminder.events.count(), count)
        self.assertFalse(WorkEvent.objects.filter(command_key=key).exists())
        self.assertEqual(self.client.post(url, {**data, "text": "Изменено"}).status_code, 302)
        self.assertEqual(self.client.post(url, data).status_code, 409)

    def test_any_active_employee_can_complete_without_closing_parents(self):
        obligation = self.request()
        reminder = self.create(request=obligation)
        employee = get_user_model().objects.create_user(username="control-employee")
        key = uuid4()
        self.resolve(reminder, actor=employee, key=key)
        with self.assertRaises(ValidationError):
            self.resolve(reminder, actor=employee, key=key)
        self.work.refresh_from_db()
        obligation.refresh_from_db()
        reminder.refresh_from_db()
        self.assertEqual(
            (self.work.status, obligation.status, reminder.resolution), ("open", "waiting", "done")
        )
        event = reminder.events.get(kind="reminder_resolved")
        self.assertEqual((event.actor, event.recorded_at), (employee, reminder.resolved_at))
        self.assertEqual(obligation.entries.count(), 1)
        with self.assertRaises(ValidationError):
            self.resolve(reminder)

    def test_control_permissions_follow_work_assignment_and_honor_active_creator(self):
        owner = get_user_model().objects.create_user(username="control-owner")
        employee = get_user_model().objects.create_user(username="new-assignee")
        manager = get_user_model().objects.create_user(username="control-manager")
        manager.user_permissions.add(Permission.objects.get(codename="manage_work"))
        reminder = self.create(actor=owner)
        self.transfer(reminder, actor=owner)
        reminder.refresh_from_db()
        with self.assertRaises(PermissionDenied):
            self.transfer(reminder, actor=employee)
        with self.assertRaises(PermissionDenied):
            self.resolve(reminder, actor=employee, resolution="cancelled", reason="Не требуется")
        services.act(employee, self.work.pk, uuid4(), self.work.revision, EventKind.ASSIGNED)
        owner.is_active = False
        owner.save(update_fields=["is_active"])
        with self.assertRaises(PermissionDenied):
            self.transfer(reminder, actor=owner)
        self.client.force_login(employee)
        page = self.client.get(reverse("work:detail", args=[self.work.pk]))
        self.assertContains(page, f"Перенести напоминание №{reminder.pk}")
        self.transfer(reminder, actor=employee)
        reminder.refresh_from_db()
        self.assertEqual(reminder.created_by, owner)
        with self.assertRaises(ValidationError):
            self.resolve(reminder, actor=manager, resolution="cancelled", reason="  ")
        self.resolve(reminder, actor=manager, resolution="cancelled", reason="Не требуется")
        reminder.refresh_from_db()
        self.assertEqual((reminder.resolution, reminder.resolved_by), ("cancelled", manager))
        self.assertEqual(reminder.events.get(kind="reminder_resolved").text, "Не требуется")

    def test_partial_and_repeat_leave_reminders_sufficient_answer_stops_only_linked(self):
        obligation = self.request()
        a, b = self.create(request=obligation), self.create(request=obligation)
        ordinary = self.create()
        self.answer(obligation, "partial")
        request_services.contact(
            self.actor,
            self.work.pk,
            obligation.pk,
            uuid4(),
            kind="repeated",
            occurred_on=timezone.localdate(),
        )
        request_services.change(
            self.actor,
            self.work.pk,
            obligation.pk,
            uuid4(),
            EventKind.REQUEST_DUE_CHANGED,
            expected_due_on=obligation.due_on,
            due_on=obligation.due_on + timedelta(days=1),
            reason="Согласовано",
        )
        self.assertEqual(self.work.reminders.filter(resolved_at__isnull=True).count(), 3)
        response = self.answer(obligation)
        for reminder in (a, b):
            reminder.refresh_from_db()
            self.assertEqual(
                (reminder.resolution, reminder.resolved_at, reminder.resolved_by_id),
                ("cancelled", response.recorded_at, self.actor.pk),
            )
            self.assertEqual(reminder.events.get(kind="reminder_resolved").text, "Запрос исполнен.")
        self.answer(obligation, "late")
        obligation.refresh_from_db()
        request_services.change(
            self.actor,
            self.work.pk,
            obligation.pk,
            uuid4(),
            EventKind.REQUEST_REOPENED,
            expected_closed_at=obligation.closed_at,
            reason="Преждевременное исполнение",
        )
        self.assertEqual(list(self.work.reminders.filter(resolved_at__isnull=True)), [ordinary])
        self.assertEqual(obligation.entries.count(), 5)

    def test_request_cancellation_and_work_completion_stop_reminders(self):
        obligation = self.request()
        request_reminder = self.create(request=obligation)
        work_reminder = self.create()
        with self.assertRaises(ValidationError):
            self.complete()
        request_services.change(
            self.actor,
            self.work.pk,
            obligation.pk,
            uuid4(),
            EventKind.REQUEST_CANCELLED,
            cancellation_kind="unnecessary",
            reason="Не требуется",
        )
        self.complete()
        self.assertEqual(
            request_reminder.events.get(kind="reminder_resolved").text, "Запрос отменён."
        )
        self.assertEqual(
            work_reminder.events.get(kind="reminder_resolved").text, "Работа завершена."
        )
        self.assertEqual(self.work.reminders.filter(resolution="cancelled").count(), 2)

    def test_work_cancellation_atomically_stops_direct_and_linked_once_and_reopen_retains_history(
        self,
    ):
        obligation = self.request()
        linked, direct = self.create(request=obligation), self.create()
        save_event = services.event

        def reject_reminder_event(work, actor, kind, **kwargs):
            if kind == EventKind.REMINDER_RESOLVED:
                kwargs["reminder"] = None  # The PostgreSQL scope constraint must reject this write.
            return save_event(work, actor, kind, **kwargs)

        with (
            patch("work.services.event", side_effect=reject_reminder_event),
            self.assertRaises(IntegrityError),
        ):
            self.act(EventKind.CANCELLED, cancellation_kind="erroneous", text="Ошибка")
        obligation.refresh_from_db()
        self.assertEqual(obligation.status, "waiting")
        self.assertEqual(self.work.reminders.filter(resolved_at__isnull=True).count(), 2)
        self.assertFalse(self.work.events.filter(kind=EventKind.REMINDER_RESOLVED).exists())
        self.act(EventKind.CANCELLED, cancellation_kind="erroneous", text="Ошибка")
        self.act(EventKind.REOPENED, text="Уточнение")
        self.work.refresh_from_db()
        obligation.refresh_from_db()
        self.assertEqual((self.work.status, obligation.status), ("open", "cancelled"))
        for item, reason in ((linked, "Запрос отменён."), (direct, "Работа отменена.")):
            item.refresh_from_db()
            self.assertEqual(item.resolution, ReminderResolution.CANCELLED)
            event = item.events.get(kind="reminder_resolved")
            self.assertEqual((event.text, event.request_id), (reason, None))

    def test_database_scope_and_resolution_constraints(self):
        obligation = self.request()
        reminder = self.create(request=obligation)
        with transaction.atomic(), self.assertRaises(IntegrityError):
            Reminder.objects.filter(pk=reminder.pk).update(resolution="done")
        for kwargs in (
            {"kind": "comment", "reminder": reminder},
            {"kind": "reminder_created", "request": obligation, "reminder": reminder},
            {"kind": "request_cancelled", "reminder": reminder},
        ):
            with transaction.atomic(), self.assertRaises(IntegrityError):
                WorkEvent.objects.create(
                    work=self.work, actor=self.actor, text="Проверка", **kwargs
                )

    def race(self, first, second):
        barrier = Barrier(2)

        def run(command):
            try:
                barrier.wait(timeout=10)
                command()
            except ValidationError:
                return False
            finally:
                connections.close_all()
            return True

        with ThreadPoolExecutor(max_workers=2) as pool:
            jobs = [pool.submit(run, command) for command in (first, second)]
            return [job.result(timeout=15) for job in jobs]

    def test_create_and_close_serialize_for_work_and_request(self):
        obligation = self.request()
        _, answered = self.race(
            lambda: self.create(request=obligation), lambda: self.answer(obligation)
        )
        self.assertTrue(answered)
        self.assertFalse(obligation.reminders.filter(resolved_at__isnull=True).exists())
        _, completed = self.race(self.create, self.complete)
        self.assertTrue(completed)
        self.assertFalse(self.work.reminders.filter(resolved_at__isnull=True).exists())

    def test_reschedule_and_complete_cannot_both_use_the_same_snapshot(self):
        reminder = self.create()
        results = self.race(lambda: self.transfer(reminder), lambda: self.resolve(reminder))
        self.assertCountEqual(results, [True, False])
        self.assertEqual(reminder.events.exclude(kind=EventKind.REMINDER_CREATED).count(), 1)
