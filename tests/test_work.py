from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier, Event
from unittest.mock import patch
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import IntegrityError, connections, transaction
from django.test import TestCase, TransactionTestCase
from django.urls import reverse
from django.utils import timezone

from directories.models import Direction, Operation, Organization
from documents import links
from documents import services as archive_services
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
            "command_key": str(uuid4()),
            "direction": self.direction.pk,
            "operation": self.operation.pk,
            "assignee": self.actor.pk,
            "priority": 1,
            "originals-TOTAL_FORMS": 0,
            "originals-INITIAL_FORMS": 0,
            **extra,
        }

    def register(self, **extra):
        response = self.client.post(reverse("work:register"), self.data(**extra))
        self.assertEqual(response.status_code, 302)
        return Work.objects.latest("pk")

    def action(self, work, action, **extra):
        return self.client.post(
            reverse("work:action", args=[work.pk, action]),
            {
                "command_key": str(uuid4()),
                "revision": work.revision,
                **extra,
            },
        )

    def test_registration_context_and_idempotency(self):
        org = Organization.objects.create(code="avm", name="АВМ")
        data = self.data(organizations=[org.pk], identifiers="0001\n0002\n0001")
        url = reverse("work:register")
        first = self.client.post(url, data)
        self.assertEqual(first.status_code, 302)
        self.assertContains(
            self.client.post(url, data), "Работа уже зарегистрирована", status_code=409
        )
        self.assertEqual(Work.objects.count(), 1)
        work = Work.objects.get()
        self.assertEqual(work.title, "Исправление · Путевые листы · АВМ")
        self.assertEqual(set(work.identifiers.values_list("value", flat=True)), {"0001", "0002"})
        self.assertEqual(work.events.count(), 1)
        self.assertEqual(self.client.post(url, {**data, "subject": "different"}).status_code, 409)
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
        self.assertEqual(
            self.action(
                work, "complete", text="Повторно исправлено", completed_on=timezone.localdate()
            ).status_code,
            302,
        )
        work.refresh_from_db()
        self.assertEqual(work.events.filter(kind="completed").count(), 2)
        self.assertContains(
            self.client.get(reverse("work:detail", args=[work.pk])), "Повторно исправлено"
        )

    def test_invalid_period_result_and_other(self):
        for values in [
            {"period_start": "2026-01-01"},
            {"already_completed": "on"},
            {"operation": Operation.objects.get(code="other").pk},
            {"completed_on": "2026-01-01"},
        ]:
            with self.subTest(values=values):
                self.assertEqual(
                    self.client.post(reverse("work:register"), self.data(**values)).status_code, 400
                )
        self.assertFalse(Work.objects.exists())

    def test_access_self_assignment_and_stale_revision(self):
        work = self.register()
        self.client.force_login(self.other)
        self.assertEqual(self.client.get(reverse("work:detail", args=[work.pk])).status_code, 200)
        for action in ("take", "comment"):
            url = reverse("work:action", args=[work.pk, action])
            self.assertEqual(self.client.get(url).status_code, 405)
        for action in ("complete", "cancel", "reopen"):
            url = reverse("work:action", args=[work.pk, action])
            self.assertEqual(self.client.get(url).status_code, 403)
            self.assertEqual(self.client.post(url, {}).status_code, 403)
        self.assertEqual(
            self.action(work, "cancel", cancellation_kind="unnecessary", text="Нет").status_code,
            403,
        )
        self.assertEqual(self.action(work, "take").status_code, 302)
        self.assertEqual(
            self.action(
                work, "complete", text="Готово", completed_on=timezone.localdate()
            ).status_code,
            409,
        )
        work.refresh_from_db()
        self.assertEqual(work.assignee, self.other)
        self.assertEqual(work.created_by, self.actor)
        self.assertEqual(
            self.action(
                work, "complete", text="Готово", completed_on=timezone.localdate()
            ).status_code,
            302,
        )

    def test_manager_and_erroneous_cancellation(self):
        work = self.register()
        self.other.user_permissions.add(Permission.objects.get(codename="manage_work"))
        self.client.force_login(self.other)
        self.assertEqual(
            self.action(work, "cancel", cancellation_kind="erroneous", text="Дубль").status_code,
            302,
        )
        work.refresh_from_db()
        self.assertEqual(work.cancellation_kind, "erroneous")
        self.assertEqual(work.status, WorkStatus.CANCELLED)
        self.assertEqual(self.action(work, "comment", text="Уточнено").status_code, 302)

    def test_edit_snapshot_and_stale_form(self):
        work = self.register()
        url = reverse("work:edit", args=[work.pk])
        data = self.data(revision=work.revision, subject="Городня")
        self.assertEqual(self.client.post(url, data).status_code, 302)
        self.assertContains(self.client.post(url, data), "Работа была изменена", status_code=409)
        self.assertContains(
            self.client.post(url, {**data, "subject": "Другой"}),
            "Работа была изменена",
            status_code=409,
        )
        work.refresh_from_db()
        self.assertEqual(work.subject, "Городня")
        self.assertEqual(work.events.get(kind="edited").details["changes"]["subject"]["old"], "")
        self.assertEqual(
            self.client.post(url, self.data(revision=1, subject="Другой")).status_code, 409
        )
        work.refresh_from_db()
        self.assertEqual(work.subject, "Городня")

    def test_http_and_noop_contract_preserve_work_history_and_key(self):
        work = self.register()
        edit_url = reverse("work:edit", args=[work.pk])
        key = uuid4()
        data = self.data(command_key=key, revision=work.revision)
        self.assertEqual(self.client.post(edit_url, data).status_code, 302)
        self.assertContains(self.client.post(edit_url, data, follow=True), "Изменений нет.")
        take_key = uuid4()
        self.assertEqual(self.action(work, "take", command_key=take_key).status_code, 302)
        work.refresh_from_db()
        self.assertEqual(work.revision, 1)
        self.assertEqual(work.events.count(), 1)
        self.assertFalse(WorkEvent.objects.filter(command_key__in=[key, take_key]).exists())
        self.assertEqual(self.client.post(edit_url, {**data, "revision": "bad"}).status_code, 400)
        self.assertEqual(self.client.post(edit_url, {**data, "revision": 2}).status_code, 409)
        self.assertEqual(
            self.client.post(edit_url, {**data, "subject": "Изменение"}).status_code, 302
        )
        self.assertTrue(WorkEvent.objects.filter(command_key=key).exists())
        self.assertEqual(self.client.post(edit_url, {**data, "revision": 2}).status_code, 409)
        for url in (reverse("work:index"), reverse("work:detail", args=[work.pk])):
            self.assertEqual(self.client.get(url).status_code, 200)
            self.assertEqual(self.client.head(url).status_code, 200)
            self.assertEqual(self.client.post(url).status_code, 405)
        response = self.client.get(reverse("work:index"), {"status": "invalid"})
        self.assertEqual(response.status_code, 400)
        self.assertTrue(response.context["form"].errors)
        self.assertEqual(response.context["page"].paginator.count, 0)

    def test_inactive_directory_cannot_be_selected_for_new_work(self):
        self.direction.is_active = False
        self.direction.save()
        self.assertEqual(self.client.post(reverse("work:register"), self.data()).status_code, 400)
        self.assertFalse(Work.objects.exists())

    def test_database_constraints(self):
        work = self.register()
        for values in [
            {"status": "completed"},
            {"priority": 7},
            {"period_start": timezone.localdate(), "period_end": None},
            {"revision": 0},
        ]:
            with (
                self.subTest(values=values),
                self.assertRaises(IntegrityError),
                transaction.atomic(),
            ):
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

    def test_registration_repeat_rejects_inactive_classifiers_and_assignee(self):
        org = Organization.objects.create(code="replay_org", name="Организация")
        data = self.data(assignee=self.other.pk, organizations=[org.pk])
        url = reverse("work:register")
        first = self.client.post(url, data)
        self.assertEqual(first.status_code, 302)
        self.other.is_active = False
        self.other.save(update_fields=["is_active"])
        self.assertEqual(self.client.post(url, {**data, "command_key": uuid4()}).status_code, 400)
        for record in (self.direction, self.operation, org):
            record.is_active = False
            record.save(update_fields=["is_active"])
        self.assertEqual(self.client.post(url, data).status_code, 400)
        self.assertEqual(self.client.post(url, {**data, "command_key": uuid4()}).status_code, 400)
        self.assertEqual(self.client.post(url, {**data, "subject": "Изменено"}).status_code, 400)
        self.assertEqual(Work.objects.count(), 1)
        self.assertEqual(WorkEvent.objects.count(), 1)
        payload = {
            "direction_id": self.direction.pk,
            "operation_id": self.operation.pk,
            "organizations": [org.pk],
            "sites": [],
            "period_start": None,
            "period_end": None,
            "subject": "",
            "description": "",
            "assignee_id": self.other.pk,
            "priority": 1,
            "due_on": None,
            "identifiers": [],
        }
        self.actor.is_active = False
        self.actor.save(update_fields=["is_active"])
        with self.assertRaises(PermissionDenied):
            services.register(self.actor, WorkEvent.objects.get().command_key, payload)

    def test_default_completion_date_repeat_after_moscow_day_changes(self):
        day = timezone.localdate()
        data = self.data(already_completed="on", result="Готово", completed_on="")
        url = reverse("work:register")
        with patch("django.utils.timezone.localdate", return_value=day):
            first = self.client.post(url, data)
            self.assertEqual(first.status_code, 302)
        work = Work.objects.get()
        with patch("django.utils.timezone.localdate", return_value=day + timedelta(days=1)):
            self.assertContains(
                self.client.post(url, data), "Работа уже зарегистрирована", status_code=409
            )
            self.assertContains(
                self.client.post(url, {**data, "completed_on": day}),
                "Работа уже зарегистрирована",
                status_code=409,
            )
        work.refresh_from_db()
        self.assertEqual(work.completed_on, day)
        self.assertEqual(work.events.filter(kind=EventKind.COMPLETED).count(), 1)

    def test_edit_repeat_rejects_after_reassignment_closure_and_reclassification(self):
        work = self.register()
        url = reverse("work:edit", args=[work.pk])
        data = self.data(revision=work.revision, subject="Первое изменение", assignee=self.other.pk)
        self.assertEqual(self.client.post(url, data).status_code, 302)
        work.refresh_from_db()
        self.client.force_login(self.other)
        changed_direction = Direction.objects.create(
            code="replay_direction", name="Новое направление"
        )
        changed = self.data(
            direction=changed_direction.pk,
            revision=work.revision,
            subject="Следующее изменение",
            assignee=self.other.pk,
        )
        self.assertEqual(self.client.post(url, changed).status_code, 302)
        work.refresh_from_db()
        self.assertEqual(
            self.action(
                work, "complete", text="Готово", completed_on=timezone.localdate()
            ).status_code,
            302,
        )
        self.other.is_active = False
        self.other.save(update_fields=["is_active"])
        self.direction.is_active = False
        self.direction.save(update_fields=["is_active"])
        self.client.force_login(self.actor)
        self.assertEqual(self.client.post(url, data).status_code, 403)
        self.assertEqual(self.client.post(url, {**data, "subject": "Подмена"}).status_code, 403)
        work.refresh_from_db()
        self.assertEqual(work.status, WorkStatus.COMPLETED)
        self.assertEqual(work.subject, "Следующее изменение")
        self.assertEqual(work.events.filter(kind=EventKind.EDITED).count(), 2)

    def test_closed_edit_repeat_rejects_after_reopen(self):
        work = self.register()
        self.assertEqual(
            self.action(
                work, "complete", text="Готово", completed_on=timezone.localdate()
            ).status_code,
            302,
        )
        work.refresh_from_db()
        url = reverse("work:edit", args=[work.pk])
        data = self.data(revision=work.revision, subject="Исправленный контекст")
        data.pop("assignee")
        data.pop("priority")
        self.assertEqual(self.client.post(url, data).status_code, 302)
        work.refresh_from_db()
        self.assertEqual(self.action(work, "reopen", text="Уточнение").status_code, 302)
        work.refresh_from_db()
        changed = self.data(
            revision=work.revision, subject="Новый контекст", assignee=self.other.pk, priority=3
        )
        self.assertEqual(self.client.post(url, changed).status_code, 302)
        self.assertEqual(self.client.post(url, data).status_code, 403)
        self.assertEqual(self.client.post(url, {**data, "subject": "Изменено"}).status_code, 403)
        work.refresh_from_db()
        self.assertEqual(
            (work.subject, work.assignee_id, work.priority), ("Новый контекст", self.other.pk, 3)
        )
        self.assertEqual(work.events.filter(kind=EventKind.EDITED).count(), 2)

    def test_registration_records_subject_date_without_technical_markers(self):
        day = timezone.localdate()
        data = self.data(already_completed="on", result="Готово", completed_on=day)
        url = reverse("work:register")
        self.assertEqual(self.client.post(url, data).status_code, 302)
        work = Work.objects.get()
        self.assertEqual(set(work.events.get(kind=EventKind.REGISTERED).details), {"context"})
        with patch("django.utils.timezone.localdate", return_value=day + timedelta(days=1)):
            self.assertContains(
                self.client.post(url, {**data, "completed_on": ""}),
                "Работа уже зарегистрирована",
                status_code=409,
            )
        self.assertEqual(Work.objects.count(), 1)
        self.assertEqual(work.events.filter(kind=EventKind.COMPLETED).count(), 1)

    def test_used_lifecycle_keys_reject_even_after_later_transitions(self):
        work = self.register()
        for action, payload in (
            ("complete", {"text": "Готово", "completed_on": timezone.localdate()}),
            ("reopen", {"text": "Уточнение"}),
            ("cancel", {"text": "Ошибка", "cancellation_kind": "erroneous"}),
            ("reopen", {"text": "Возврат"}),
        ):
            work.refresh_from_db()
            data = {"command_key": uuid4(), "revision": work.revision, **payload}
            url = reverse("work:action", args=[work.pk, action])
            self.assertEqual(self.client.post(url, data).status_code, 302)
            work.refresh_from_db()
            revision = work.revision
            facts = work.events.count()
            self.assertEqual(self.client.post(url, {**data, "revision": revision}).status_code, 409)
            work.refresh_from_db()
            self.assertEqual(work.revision, revision)
            self.assertEqual(work.events.count(), facts)


class WorkCommandRaceTests(ArchiveFixture, TransactionTestCase):
    def test_concurrent_registration_key_rolls_back_losing_work(self):
        other = User.objects.create_user(username="registration-race-actor")
        direction = Direction.objects.create(code="race_direction", name="Другое направление")
        operation = Operation.objects.create(code="race_operation", name="Другая операция")
        key = uuid4()
        ready = Barrier(2)
        insert = services.event
        original_count = Work.objects.count()

        def synchronized(work, actor, kind, **kwargs):
            if kwargs.get("key") == key:
                ready.wait(timeout=10)
            return insert(work, actor, kind, **kwargs)

        def attempt(actor, direction_id, operation_id):
            data = {field: getattr(self.work, field) for field in services.CONTEXT_KEYS}
            data.update(
                direction_id=direction_id,
                operation_id=operation_id,
                assignee_id=actor.pk,
                organizations=[],
                sites=[],
                identifiers=["race"],
            )
            try:
                services.register(actor, key, data)
                return True
            except ValidationError as exc:
                self.assertIn("Ключ операции уже использован", str(exc))
                return False
            finally:
                connections.close_all()

        with (
            patch.object(services, "event", side_effect=synchronized),
            ThreadPoolExecutor(max_workers=2) as pool,
        ):
            jobs = [
                pool.submit(attempt, *args)
                for args in (
                    (self.actor, self.direction.pk, self.operation.pk),
                    (other, direction.pk, operation.pk),
                )
            ]
            self.assertCountEqual([job.result(timeout=15) for job in jobs], [True, False])
        self.assertEqual(Work.objects.count(), original_count + 1)
        self.assertEqual(WorkEvent.objects.get(command_key=key).work.identifiers.count(), 1)

    def collide(self, key, losing_command):
        winner = User.objects.create_user(username="command-key-winner")
        winning_work = self.make_work()
        loser_at_insert = Event()
        winner_committed = Event()
        record_event = services.event

        def wait_for_winner(work, actor, kind, **kwargs):
            if work.pk == self.work.pk and kwargs.get("key") == key:
                # The losing transaction has passed the key check and reached the insert with its own locks held.
                loser_at_insert.set()
                self.assertTrue(winner_committed.wait(timeout=10))
            return record_event(work, actor, kind, **kwargs)

        def win():
            try:
                self.assertTrue(loser_at_insert.wait(timeout=10))
                services.act(
                    winner,
                    winning_work.pk,
                    key,
                    winning_work.revision,
                    EventKind.COMMENT,
                    text="Первый",
                )
            finally:
                winner_committed.set()
                connections.close_all()

        def lose():
            try:
                return losing_command()
            finally:
                connections.close_all()

        with (
            patch.object(services, "event", side_effect=wait_for_winner),
            ThreadPoolExecutor(max_workers=2) as pool,
        ):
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
            self.actor,
            self.work.pk,
            uuid4(),
            subject="Сверка",
            recipient="Участок",
            occurred_on=day,
            due_on=day,
        )
        reminders = [
            reminder_services.create(
                self.actor,
                self.work.pk,
                uuid4(),
                request_id=request_id,
                text="Контроль",
                remind_at=timezone.now() + timedelta(days=1),
            )
            for request_id in (None, request.pk)
        ]
        history_before = list(self.work.events.order_by("pk").values_list("pk", flat=True))
        revision = self.work.revision
        key = uuid4()
        response = self.collide(
            key,
            lambda: self.client.post(
                reverse("work:action", args=[self.work.pk, "cancel"]),
                {
                    "command_key": key,
                    "revision": revision,
                    "text": "Отмена",
                    "cancellation_kind": "unnecessary",
                },
            ),
        )
        self.assertContains(response, "Ключ операции уже использован", status_code=409)
        self.assert_open_revision(revision)
        request.refresh_from_db()
        self.assertEqual(request.status, "waiting")
        self.assertIsNone(request.closed_at)
        self.assertEqual(request.entries.get().kind, "sent")
        for reminder in reminders:
            reminder.refresh_from_db()
            self.assertIsNone(reminder.resolved_at)
        self.assertEqual(
            list(self.work.events.order_by("pk").values_list("pk", flat=True)), history_before
        )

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
        self.assertEqual(
            set(self.work.organizations.values_list("pk", flat=True)), original_organizations
        )
        self.assertFalse(self.work.identifiers.exists())
        self.assertFalse(self.work.events.exists())

    def test_concurrent_documented_completion_key_conflict_preserves_work_and_original(self):
        document = self.upload(role="result")
        history_links = WorkEventDocument.objects.filter(document=document)
        links_before = list(history_links.order_by("pk").values_list("pk", flat=True))
        reminder = reminder_services.create(
            self.actor,
            self.work.pk,
            uuid4(),
            text="Контроль",
            remind_at=timezone.now() + timedelta(days=1),
        )
        revision = self.work.revision
        key = uuid4()

        def complete():
            with self.assertRaisesMessage(ValidationError, "Ключ операции уже использован"):
                services.act(
                    self.actor,
                    self.work.pk,
                    key,
                    revision,
                    EventKind.COMPLETED,
                    completed_on=timezone.localdate(),
                    document_ids=[document.pk],
                )

        self.collide(key, complete)
        self.assert_open_revision(revision)
        self.assertIsNone(self.work.completed_on)
        reminder.refresh_from_db()
        self.assertIsNone(reminder.resolved_at)
        self.assertTrue(self.work.document_links.filter(document=document, role="result").exists())
        self.assertFalse(self.work.events.filter(kind=EventKind.COMPLETED).exists())
        self.assertEqual(
            list(history_links.order_by("pk").values_list("pk", flat=True)), links_before
        )

    def test_document_link_collision_with_work_comment_rolls_back(self):
        document = self.upload()
        relation = self.work.document_links.get()
        target = self.make_work()
        key = uuid4()
        before = list(document.work_event_links.values_list("pk", flat=True))

        def correct():
            return self.client.post(
                reverse("documents:correct_link", args=[self.work.pk, relation.pk, document.pk]),
                {"target": target.pk, "role": "material", "command_key": key, "reason": "Перенос"},
            )

        response = self.collide(key, correct)
        self.assertContains(response, "Ключ операции уже использован", status_code=409)
        self.assertTrue(
            Work.objects.get(pk=self.work.pk).document_links.filter(pk=relation.pk).exists()
        )
        self.assertFalse(target.document_links.exists())
        self.assertEqual(list(document.work_event_links.values_list("pk", flat=True)), before)

    def test_attachment_key_conflict_rolls_back_link_history_and_revision(self):
        document = self.upload()
        key = uuid4()
        revision = self.work.revision
        before = list(self.work.events.values_list("pk", flat=True))

        def attach():
            with self.assertRaisesMessage(ValidationError, "Ключ операции уже использован"):
                archive_services.attach(
                    self.actor, self.work.pk, document.pk, key, "material", revision=revision
                )

        self.collide(key, attach)
        self.assert_open_revision(revision)
        self.assertEqual(list(self.work.events.values_list("pk", flat=True)), before)
        self.assertEqual(document.work_links.get(work=self.work).role, "basis")

    def test_independent_document_commands_contend_on_same_event_uuid(self):
        first = self.upload()
        second_actor = User.objects.create_user(username="second-document-actor")
        second_work = self.make_work()
        second_work.assignee = second_actor
        second_work.save(update_fields=["assignee"])
        second = archive_services.register(
            second_actor,
            second_work.pk,
            uuid4(),
            self.data(),
            SimpleUploadedFile("second.pdf", b"second original"),
        )
        pairs = [(self.actor, self.work, first), (second_actor, second_work, second)]

        def race(key, command):
            barrier = Barrier(2)
            record = services.event

            def synchronized(work, actor, kind, **kwargs):
                if kwargs.get("key") == key:
                    barrier.wait(timeout=10)
                return record(work, actor, kind, **kwargs)

            def attempt(pair):
                try:
                    command(*pair)
                except ValidationError as exc:
                    self.assertIn("Ключ операции уже использован", str(exc))
                    return False
                finally:
                    connections.close_all()
                return True

            with (
                patch.object(services, "event", side_effect=synchronized),
                ThreadPoolExecutor(max_workers=2) as pool,
            ):
                results = [pool.submit(attempt, pair) for pair in pairs]
                results = [future.result(timeout=15) for future in results]
            self.assertCountEqual(results, [True, False])
            self.assertEqual(WorkEvent.objects.filter(command_key=key).count(), 1)
            return results

        key = uuid4()

        def correct(actor, work, document):
            relation = document.work_links.get(work=work)
            links.correct_link(
                actor, work.pk, document.pk, relation.pk, work.pk, "material", key, "Уточнение"
            )

        results = race(key, correct)
        for success, (_, work, document) in zip(results, pairs, strict=True):
            self.assertEqual(
                document.work_links.get(work=work).role, "material" if success else "basis"
            )
            self.assertEqual(
                work.events.filter(kind=EventKind.DOCUMENT_DETACHED).count(), int(success)
            )
        for actor, work, _ in pairs:
            work.refresh_from_db()
            services.act(
                actor,
                work.pk,
                uuid4(),
                work.revision,
                EventKind.COMPLETED,
                text="Готово",
                completed_on=timezone.localdate(),
            )
        key = uuid4()
        results = race(
            key,
            lambda actor, work, document: links.add_historical(
                actor,
                work.pk,
                document.pk,
                key,
                "Историческое дополнение",
            ),
        )
        for success, (_, work, document) in zip(results, pairs, strict=True):
            self.assertEqual(
                work.events.filter(kind=EventKind.DOCUMENT_HISTORICAL).count(), int(success)
            )
            self.assertEqual(
                WorkEventDocument.objects.filter(
                    event__work=work,
                    event__kind=EventKind.DOCUMENT_HISTORICAL,
                    document=document,
                ).count(),
                int(success),
            )

    def test_unrelated_event_constraint_is_not_masked_by_uuid_conflict(self):
        document = self.upload()
        relation = document.work_links.get()
        before = list(document.work_event_links.values_list("pk", flat=True))
        record = services.event

        def invalid(work, actor, kind, **kwargs):
            return record(work, actor, kind, **{**kwargs, "text": ""})

        with (
            patch.object(services, "event", side_effect=invalid),
            self.assertRaises(IntegrityError),
        ):
            links.correct_link(
                self.actor,
                self.work.pk,
                document.pk,
                relation.pk,
                self.work.pk,
                "material",
                uuid4(),
                "Исправление",
            )
        self.assertEqual(document.work_links.get().pk, relation.pk)
        self.assertEqual(list(document.work_event_links.values_list("pk", flat=True)), before)
