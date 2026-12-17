from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime, time, timedelta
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

from documents import links
from documents.services import ArchiveConflict
from tests.test_documents import ArchiveFixture
from work import request_services, services
from work.models import (
    ContactKind,
    EventKind,
    Request,
    RequestEntry,
    RequestEntryDocument,
    WorkEvent,
)


class RequestTests(ArchiveFixture, TransactionTestCase):
    def register(self, *, work=None, actor=None, key=None, **changes):
        day = timezone.localdate()
        values = {
            "subject": "Сверка путевых листов",
            "recipient": "Участок",
            "occurred_on": day - timedelta(days=2),
            "due_on": day,
            **changes,
        }
        return request_services.register(
            actor or self.actor, (work or self.work).pk, key or uuid4(), **values
        )

    def contact(self, obligation, *, actor=None, key=None, **changes):
        values = {
            "kind": ContactKind.RESPONSE,
            "occurred_on": timezone.localdate(),
            "response_kind": "partial",
            "text": "Переданы сведения",
            **changes,
        }
        return request_services.contact(
            actor or self.actor,
            obligation.work_id,
            obligation.pk,
            key or uuid4(),
            **values,
        )

    def change(self, obligation, kind, *, actor=None, key=None, **data):
        return request_services.change(
            actor or self.actor,
            obligation.work_id,
            obligation.pk,
            key or uuid4(),
            kind,
            reason="После сверки",
            **data,
        )

    def act(self, kind, **values):
        self.work.refresh_from_db()
        return services.act(self.actor, self.work.pk, uuid4(), self.work.revision, kind, **values)

    def complete(self):
        return self.act(EventKind.COMPLETED, text="Завершено", completed_on=timezone.localdate())

    def test_registration_creates_one_sent_and_links_in_one_commit(self):
        document = self.upload()
        day = timezone.localdate()
        key = uuid4()
        url = reverse("work:request_register", args=[self.work.pk])
        data = {
            "command_key": key,
            "subject": "  Оригинал для сверки  ",
            "recipient": "Участок 1",
            "occurred_on": day - timedelta(days=3),
            "due_on": day - timedelta(days=1),
            "documents": [document.pk],
        }
        self.assertEqual(self.client.post(url, data).status_code, 302)
        request = Request.objects.get()
        self.assertEqual(request.subject, "Оригинал для сверки")
        first = request.entries.get()
        self.assertEqual((first.kind, first.occurred_on), ("sent", data["occurred_on"]))
        self.assertEqual(first.document_links.get().document_id, document.pk)
        with transaction.atomic(), self.assertRaises(IntegrityError):
            RequestEntry.objects.create(
                request=request,
                kind="sent",
                actor=self.actor,
                occurred_on=day,
                command_key=uuid4(),
            )
        other = self.register(subject="Независимый запрос", recipient="Участок 2")
        self.assertEqual(other.work_id, request.work_id)
        self.assertEqual(self.work.requests.count(), 2)
        # A committed primary contact cannot be executed again after correction.
        self.change(
            request,
            EventKind.REQUEST_CORRECTED,
            expected_subject=request.subject,
            expected_recipient=request.recipient,
            subject="Уточнённый предмет",
            recipient=request.recipient,
        )
        self.assertEqual(self.client.post(url, data).status_code, 409)
        self.assertEqual(self.client.post(url, {**data, "due_on": day}).status_code, 409)
        self.assertEqual(request.entries.count(), 1)

    def test_noop_deadline_and_identity_keep_history_and_key(self):
        obligation = self.register()
        key = uuid4()
        due = reverse("work:request_action", args=[self.work.pk, obligation.pk, "due"])
        data = {
            "command_key": key,
            "reason": "Сверка",
            "expected_due_on": obligation.due_on,
            "due_on": obligation.due_on,
        }
        self.assertEqual(self.client.post(due, data).status_code, 302)
        self.assertContains(self.client.post(due, data, follow=True), "Изменений нет.")
        self.assertFalse(obligation.events.exists())
        self.assertEqual(obligation.entries.count(), 1)
        self.assertFalse(self.work.events.filter(command_key=key).exists())
        correct = reverse("work:request_action", args=[self.work.pk, obligation.pk, "correct"])
        values = {
            "command_key": uuid4(),
            "reason": "Сверка",
            "expected_subject": obligation.subject,
            "expected_recipient": obligation.recipient,
            "subject": obligation.subject,
            "recipient": obligation.recipient,
        }
        self.assertEqual(self.client.post(correct, values).status_code, 302)
        self.assertFalse(obligation.events.exists())
        self.assertEqual(
            self.client.post(
                due, {**data, "due_on": obligation.due_on + timedelta(days=1)}
            ).status_code,
            302,
        )
        self.assertEqual(obligation.events.count(), 1)
        self.assertEqual(self.client.post(due, data).status_code, 409)
        response = self.client.get(reverse("work:request_index"), {"status": "invalid"})
        self.assertEqual(response.status_code, 400)
        self.assertTrue(response.context["form"].errors)
        self.assertEqual(response.context["page"].paginator.count, 0)

    def test_database_failure_rolls_back_request_and_sent(self):
        document = self.upload()
        manager = RequestEntryDocument.objects
        insert = manager.bulk_create

        def duplicate(rows):
            return insert([*rows, RequestEntryDocument(entry=rows[0].entry, document=document)])

        with (
            patch.object(manager, "bulk_create", side_effect=duplicate),
            self.assertRaises(IntegrityError),
        ):
            self.register(document_ids=[document.pk])
        self.assertFalse(Request.objects.exists())
        self.assertFalse(RequestEntry.objects.exists())

    def test_repeat_and_partial_response_leave_status_and_deadlines(self):
        request = self.register()
        employee = get_user_model().objects.create_user(username="request-colleague")
        repeat_key = uuid4()
        self.contact(
            request, actor=employee, key=repeat_key, kind="repeated", response_kind="", text=""
        )
        with self.assertRaises(ValidationError):
            self.contact(
                request, actor=employee, key=repeat_key, kind="repeated", response_kind="", text=""
            )
        self.assertEqual(request.entries.filter(command_key=repeat_key).count(), 1)
        partial = self.contact(request, actor=employee)
        self.assertEqual(partial.response_kind, "partial")
        request.refresh_from_db()
        self.assertEqual(request.status, "waiting")
        self.assertEqual(request.due_on, request.initial_due_on)
        self.assertIsNone(request.closed_at)
        self.assertFalse(request.events.exists())
        with self.assertRaises(ValidationError):
            self.contact(
                request,
                occurred_on=request.entries.get(kind="sent").occurred_on - timedelta(days=1),
            )
        with self.assertRaises(ValidationError):
            self.register(occurred_on=timezone.localdate() + timedelta(days=1))

    def test_text_response_reopens_only_by_explicit_correction_and_preserves_history(self):
        obligation = self.register()
        url = reverse("work:request_action", args=[self.work.pk, obligation.pk, "respond"])
        values = {
            "command_key": uuid4(),
            "occurred_on": timezone.localdate(),
            "response_kind": "sufficient",
            "text": "Акт согласован",
        }
        self.assertEqual(self.client.post(url, values).status_code, 302)
        self.assertEqual(self.client.post(url, values).status_code, 409)
        self.assertEqual(self.client.post(url, {**values, "text": "Иной ответ"}).status_code, 409)
        obligation.refresh_from_db()
        self.assertEqual(obligation.status, "fulfilled")
        first_response = obligation.entries.get(kind="response")
        self.assertEqual(obligation.closed_at, first_response.recorded_at)
        reopen_url = reverse("work:request_action", args=[self.work.pk, obligation.pk, "reopen"])
        reopen_form = {
            "command_key": uuid4(),
            "expected_closed_at": obligation.closed_at.isoformat(),
            "reason": "Ошибка в оценке",
        }
        self.assertEqual(self.client.post(reopen_url, reopen_form).status_code, 302)
        obligation.refresh_from_db()
        self.assertEqual(obligation.status, "waiting")
        self.assertIsNone(obligation.closed_at)
        self.assertIsNone(obligation.closed_by)
        self.contact(obligation, response_kind="sufficient", text="Исправленный акт")
        self.assertEqual(first_response.response_kind, "sufficient")
        self.assertEqual(obligation.entries.filter(response_kind="sufficient").count(), 2)
        self.assertEqual(obligation.events.get().kind, "request_reopened")

    def test_documentary_answer_requires_own_original_and_protects_last_link(self):
        document = self.upload(role="basis")
        other = self.make_work()
        foreign = self.upload(content=b"foreign")
        original_link = self.work.document_links.get(document=foreign)
        links.correct_link(
            self.actor,
            self.work.pk,
            foreign.pk,
            original_link.pk,
            other.pk,
            "result",
            uuid4(),
            "Контекст",
        )
        obligation = self.register()
        for ids in ([], [foreign.pk]):
            with self.assertRaises(ValidationError):
                self.contact(obligation, response_kind="sufficient", text="   ", document_ids=ids)
        answer = self.contact(
            obligation, response_kind="sufficient", text="", document_ids=[document.pk]
        )
        self.assertEqual(answer.documents.get(), document)
        current = self.work.document_links.get(document=document)
        with self.assertRaises(ArchiveConflict):
            links.correct_link(
                self.actor,
                self.work.pk,
                document.pk,
                current.pk,
                other.pk,
                "basis",
                uuid4(),
                "Перенос",
            )
        links.correct_link(
            self.actor,
            self.work.pk,
            document.pk,
            current.pk,
            self.work.pk,
            "material",
            uuid4(),
            "Роль",
        )
        self.assertEqual(answer.documents.get(), document)

    def test_late_answer_on_closed_work_preserves_fulfilled_result(self):
        obligation = self.register()
        response = self.contact(obligation, response_kind="sufficient")
        self.complete()
        obligation.refresh_from_db()
        components = (obligation.status, obligation.closed_at, obligation.closed_by_id)
        late = self.contact(obligation, response_kind="late", text="Позднее дополнение")
        self.assertEqual(late.kind, "response")
        self.assertGreaterEqual(late.recorded_at, response.recorded_at)
        obligation.refresh_from_db()
        self.assertEqual(
            (obligation.status, obligation.closed_at, obligation.closed_by_id), components
        )
        with self.assertRaises(ValidationError):
            self.change(
                obligation, EventKind.REQUEST_REOPENED, expected_closed_at=obligation.closed_at
            )

    def test_late_answer_to_cancelled_request_uses_moscow_cancellation_date(self):
        sent_on = date(2026, 12, 1)
        cancelled_at = datetime(2026, 12, 3, 21, 5, tzinfo=UTC)  # 4 December in Moscow.
        with patch.object(timezone, "now", return_value=cancelled_at):
            request = self.register(occurred_on=sent_on)
            self.change(request, EventKind.REQUEST_CANCELLED, cancellation_kind="unnecessary")
        url = reverse("work:request_action", args=[self.work.pk, request.pk, "respond"])
        with patch.object(timezone, "now", return_value=cancelled_at + timedelta(days=1)):
            response = self.client.post(
                url,
                {
                    "command_key": uuid4(),
                    "occurred_on": date(2026, 12, 3),
                    "response_kind": "late",
                    "text": "Ответ до отмены",
                },
            )
            self.assertContains(
                response, "Дата позднего ответа не может быть раньше", status_code=400
            )
            for day in (4, 5):
                self.contact(request, response_kind="late", occurred_on=date(2026, 12, day))
        request.refresh_from_db()
        self.assertEqual((request.status, request.closed_at), ("cancelled", cancelled_at))
        self.assertEqual(
            list(
                request.entries.filter(kind="response")
                .order_by("occurred_on")
                .values_list(
                    "occurred_on",
                    flat=True,
                )
            ),
            [date(2026, 12, 4), date(2026, 12, 5)],
        )
        self.assertEqual(request.events.get().kind, EventKind.REQUEST_CANCELLED)

    def test_late_answer_uses_actual_date_of_current_sufficient_contact(self):
        sent_on = date(2026, 12, 1)
        first_recorded_at = datetime(2026, 12, 7, 9, tzinfo=UTC)
        second_recorded_at = datetime(2026, 12, 9, 9, tzinfo=UTC)
        late_key = uuid4()
        earlier_late = {"key": late_key, "response_kind": "late", "occurred_on": date(2026, 12, 4)}
        with patch.object(timezone, "now", return_value=first_recorded_at):
            request = self.register(occurred_on=sent_on)
            first = self.contact(request, response_kind="sufficient", occurred_on=date(2026, 12, 3))
            late = self.contact(request, **earlier_late)
        with patch.object(timezone, "now", return_value=second_recorded_at - timedelta(days=1)):
            self.change(request, EventKind.REQUEST_REOPENED, expected_closed_at=first.recorded_at)
            with self.assertRaisesMessage(ValidationError, "Ключ контакта уже использован"):
                self.contact(request, **earlier_late)
        with patch.object(timezone, "now", return_value=second_recorded_at):
            self.contact(request, response_kind="sufficient", occurred_on=date(2026, 12, 6))
            with self.assertRaisesMessage(
                ValidationError, "Дата позднего ответа не может быть раньше"
            ):
                self.contact(request, response_kind="late", occurred_on=date(2026, 12, 5))
            with self.assertRaisesMessage(ValidationError, "Ключ контакта уже использован"):
                self.contact(request, **earlier_late)
            self.contact(request, response_kind="late", occurred_on=date(2026, 12, 6))
        request.refresh_from_db()
        first.refresh_from_db()
        self.assertEqual(first.occurred_on, date(2026, 12, 3))
        late.refresh_from_db()
        self.assertEqual(late.occurred_on, date(2026, 12, 4))
        self.assertEqual((request.status, request.closed_at), ("fulfilled", second_recorded_at))
        self.assertEqual(request.entries.filter(response_kind="sufficient").count(), 2)
        self.assertEqual(request.entries.filter(response_kind="late").count(), 2)
        self.assertEqual(request.events.get().kind, EventKind.REQUEST_REOPENED)

    def test_late_answer_refuses_missing_or_conflicting_closure_fact(self):
        another_actor = get_user_model().objects.create_user(username="wrong-closure-actor")
        for problem in ("missing", "wrong actor", "ambiguous"):
            with self.subTest(problem=problem):
                request = self.register()
                answer = self.contact(request, response_kind="sufficient")
                if problem == "missing":
                    Request.objects.filter(pk=request.pk).update(
                        closed_at=answer.recorded_at - timedelta(seconds=1)
                    )
                elif problem == "wrong actor":
                    Request.objects.filter(pk=request.pk).update(closed_by=another_actor)
                else:
                    RequestEntry.objects.create(
                        request=request,
                        kind=answer.kind,
                        response_kind=answer.response_kind,
                        occurred_on=answer.occurred_on,
                        recorded_at=answer.recorded_at,
                        actor=self.actor,
                        command_key=uuid4(),
                    )
                with self.assertRaisesMessage(
                    ValidationError, "Не удалось подтвердить дату исполнения запроса"
                ):
                    self.contact(request, response_kind="late")
                self.assertFalse(request.entries.filter(response_kind="late").exists())

    def test_deadline_change_checks_previous_value_and_keeps_initial_due(self):
        obligation = self.register()
        initial = obligation.due_on
        later = initial + timedelta(days=2)
        key = uuid4()
        self.change(
            obligation,
            EventKind.REQUEST_DUE_CHANGED,
            key=key,
            expected_due_on=initial,
            due_on=later,
        )
        with self.assertRaises(ValidationError):
            self.change(
                obligation,
                EventKind.REQUEST_DUE_CHANGED,
                key=key,
                expected_due_on=initial,
                due_on=later,
            )
        with self.assertRaises(ValidationError):
            self.change(
                obligation, EventKind.REQUEST_DUE_CHANGED, expected_due_on=initial, due_on=later
            )
        with self.assertRaises(ValidationError):
            self.change(
                obligation,
                EventKind.REQUEST_DUE_CHANGED,
                key=key,
                expected_due_on=initial,
                due_on=initial,
            )
        obligation.refresh_from_db()
        self.assertEqual(obligation.initial_due_on, initial)
        self.assertEqual(obligation.due_on, later)
        event = obligation.events.get()
        self.assertEqual(
            event.details["changes"]["Срок ответа"],
            {"old": initial.isoformat(), "new": later.isoformat()},
        )
        self.assertEqual(obligation.entries.count(), 1)

    def test_registry_scope_and_moscow_day_boundary(self):
        day = timezone.localdate()
        obligation = self.register(due_on=day)
        older = self.register(due_on=day - timedelta(days=1))
        closed = self.register(due_on=day - timedelta(days=2))
        self.change(closed, EventKind.REQUEST_CANCELLED, cancellation_kind="unnecessary")
        url = reverse("work:request_index")
        before_midnight = datetime.combine(day, time(20, 59, tzinfo=UTC))
        with patch("work.request_views.timezone.now", return_value=before_midnight):
            response = self.client.get(
                url, {"due": "today", "scope": "mine", "direction": self.work.direction_id}
            )
            self.assertEqual(list(response.context["page"]), [obligation])
            self.assertEqual(
                list(self.client.get(url, {"due": "overdue"}).context["page"]), [older]
            )
        with patch(
            "work.request_views.timezone.now", return_value=before_midnight + timedelta(minutes=1)
        ):
            self.assertEqual(
                list(self.client.get(url, {"due": "overdue"}).context["page"]), [older, obligation]
            )
        employee = get_user_model().objects.create_user(username="reassigned")
        services.act(employee, self.work.pk, uuid4(), self.work.revision, EventKind.ASSIGNED)
        self.assertEqual(list(self.client.get(url, {"scope": "mine"}).context["page"]), [])
        self.client.force_login(employee)
        self.assertEqual(
            list(self.client.get(url, {"scope": "mine"}).context["page"]), [older, obligation]
        )

    def test_waiting_blocks_completion_and_atomic_work_cancel_keeps_answers(self):
        waiting = self.register()
        waiting2 = self.register(subject="Отдельный предмет")
        fulfilled = self.register(subject="Исполненный")
        self.contact(fulfilled, response_kind="sufficient")
        with self.assertRaises(ValidationError):
            self.complete()
        event = services.event

        def fail_final_event(work, actor, kind, **kwargs):
            if kind == EventKind.CANCELLED:
                kwargs["occurred_on"] = (
                    timezone.localdate()
                )  # PostgreSQL rejects dates on this event.
            return event(work, actor, kind, **kwargs)

        with (
            patch("work.services.event", side_effect=fail_final_event),
            self.assertRaises(IntegrityError),
        ):
            self.act(EventKind.CANCELLED, cancellation_kind="erroneous", text="Ошибочная работа")
        self.assertEqual(self.work.requests.filter(status="waiting").count(), 2)
        self.assertFalse(
            WorkEvent.objects.filter(kind="request_cancelled", work=self.work).exists()
        )
        self.act(EventKind.CANCELLED, cancellation_kind="erroneous", text="Ошибочная работа")
        for request in (waiting, waiting2):
            request.refresh_from_db()
            self.assertEqual(
                (request.status, request.cancellation_kind), ("cancelled", "erroneous")
            )
            self.assertTrue(request.events.get(kind="request_cancelled").details["via_work"])
            self.assertEqual(request.entries.count(), 1)
        self.contact(waiting, response_kind="late")
        self.act(EventKind.REOPENED, text="Контроль")
        self.assertEqual(self.work.requests.filter(status="cancelled").count(), 2)
        self.assertEqual(self.work.requests.get(pk=fulfilled.pk).status, "fulfilled")

    def test_documented_completion_waits_for_request_and_is_explicit(self):
        proof = self.upload(role="result")
        obligation = self.register()
        with self.assertRaises(ValidationError):
            services.act(
                self.actor,
                self.work.pk,
                uuid4(),
                self.work.revision,
                EventKind.COMPLETED,
                completed_on=timezone.localdate(),
                document_ids=[proof.pk],
            )
        self.contact(obligation, response_kind="sufficient")
        self.work.refresh_from_db()
        self.assertEqual(self.work.status, "open")
        services.act(
            self.actor,
            self.work.pk,
            uuid4(),
            self.work.revision,
            EventKind.COMPLETED,
            completed_on=timezone.localdate(),
            document_ids=[proof.pk],
        )
        self.work.refresh_from_db()
        self.assertEqual(self.work.status, "completed")

    def test_active_employee_records_contacts_but_only_work_manager_changes_request(self):
        employee = get_user_model().objects.create_user(username="employee-other")
        obligation = self.register(actor=employee)
        self.contact(obligation, actor=employee)
        self.client.force_login(employee)
        for action in ("due", "cancel", "correct", "reopen"):
            url = reverse("work:request_action", args=[self.work.pk, obligation.pk, action])
            self.assertEqual(self.client.post(url, {}).status_code, 403)
        self.client.force_login(self.actor)
        with self.assertRaises(PermissionDenied):
            self.change(
                obligation,
                EventKind.REQUEST_CANCELLED,
                actor=employee,
                cancellation_kind="unnecessary",
            )
        employee.user_permissions.add(Permission.objects.get(codename="manage_work"))
        self.change(
            obligation, EventKind.REQUEST_CANCELLED, actor=employee, cancellation_kind="unnecessary"
        )
        obligation.refresh_from_db()
        self.assertEqual(obligation.status, "cancelled")
        with self.assertRaises(ValidationError):
            self.change(
                obligation,
                EventKind.REQUEST_REOPENED,
                actor=employee,
                expected_closed_at=obligation.closed_at,
            )
        employee.is_active = False
        employee.save(update_fields=["is_active"])
        with self.assertRaises(PermissionDenied):
            self.contact(obligation, actor=employee, response_kind="late")
        self.assertEqual(obligation.entries.filter(kind="response").count(), 1)

    def test_concurrent_registration_and_completion_serialize_on_work(self):
        barrier = Barrier(2)

        def race(command):
            try:
                barrier.wait(timeout=10)
                command()
            except ValidationError:
                return False
            finally:
                connections.close_all()
            return True

        with ThreadPoolExecutor(max_workers=2) as pool:
            registration = pool.submit(race, self.register)
            completion = pool.submit(race, self.complete)
            self.assertCountEqual(
                [registration.result(timeout=15), completion.result(timeout=15)], [True, False]
            )
        self.work.refresh_from_db()
        self.assertEqual(
            self.work.status == "open", self.work.requests.filter(status="waiting").exists()
        )

    def test_concurrent_primary_contact_key_rolls_back_losing_request(self):
        other = get_user_model().objects.create_user(username="request-race-actor")
        another = self.make_work()
        key = uuid4()
        ready = Barrier(2)
        insert = RequestEntry.objects.create

        def synchronized(**kwargs):
            if kwargs.get("command_key") == key:
                ready.wait(timeout=10)
            return insert(**kwargs)

        def attempt(work, actor):
            try:
                self.register(work=work, actor=actor, key=key)
                return True
            except ValidationError as exc:
                self.assertIn("Ключ контакта уже использован", str(exc))
                return False
            finally:
                connections.close_all()

        with (
            patch.object(RequestEntry.objects, "create", side_effect=synchronized),
            ThreadPoolExecutor(max_workers=2) as pool,
        ):
            jobs = [
                pool.submit(attempt, work, actor)
                for work, actor in ((self.work, self.actor), (another, other))
            ]
            self.assertCountEqual([job.result(timeout=15) for job in jobs], [True, False])
        self.assertEqual(Request.objects.count(), 1)
        self.assertEqual(
            RequestEntry.objects.get(command_key=key).request_id, Request.objects.get().pk
        )

    def test_concurrent_sufficient_answers_close_only_once(self):
        obligation = self.register()
        barrier = Barrier(2)

        def respond():
            try:
                barrier.wait(timeout=10)
                self.contact(obligation, response_kind="sufficient")
            except ValidationError:
                return False
            finally:
                connections.close_all()
            return True

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = [pool.submit(respond) for _ in range(2)]
            self.assertCountEqual([item.result(timeout=15) for item in results], [True, False])
        obligation.refresh_from_db()
        self.assertEqual(obligation.status, "fulfilled")
        self.assertEqual(obligation.entries.filter(response_kind="sufficient").count(), 1)

    def test_timeline_paginates_both_sources_and_preserves_stable_ties(self):
        obligation = self.register()
        sent = obligation.entries.get()
        WorkEvent.objects.bulk_create(
            [
                WorkEvent(
                    work=self.work,
                    actor=self.actor,
                    kind="comment",
                    recorded_at=sent.recorded_at,
                    text=f"Комментарий {i}",
                )
                for i in range(35)
            ]
        )
        url = reverse("work:detail", args=[self.work.pk])
        first = self.client.get(url, {"request": obligation.pk})
        self.assertContains(first, f'id="request-{obligation.pk}"')
        page = first.context["events"]
        self.assertEqual((len(page), page.paginator.count), (30, 36))
        self.assertEqual(page[0], ("contact", sent))
        event_ids = [item.pk for source, item in page if source == "event"]
        self.assertEqual(event_ids, sorted(event_ids, reverse=True))
        second = self.client.get(url, {"page": 2})
        self.assertEqual(len(second.context["events"]), 6)
        self.assertFalse(obligation.events.exists())
        with transaction.atomic(), self.assertRaises(IntegrityError):
            WorkEvent.objects.create(
                work=self.work, actor=self.actor, kind="request_cancelled", text="без запроса"
            )
