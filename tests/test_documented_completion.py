from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Event
from unittest.mock import patch
from uuid import uuid4

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError, connections, transaction
from django.test import TransactionTestCase
from django.urls import reverse
from django.utils import timezone

from documents import corrections, links
from documents import services as archive_services
from tests.test_documents import ArchiveFixture
from work import services
from work.models import EventKind, Work, WorkEvent, WorkEventDocument, WorkStatus


class DocumentedCompletionTests(ArchiveFixture, TransactionTestCase):
    def complete(self, originals=(), *, key=None, text="", revision=None):
        return services.act(
            self.actor,
            self.work.pk,
            key or uuid4(),
            self.work.revision if revision is None else revision,
            EventKind.COMPLETED,
            text=text,
            completed_on=timezone.localdate(),
            document_ids=[document.pk for document in originals],
        )

    def action_url(self):
        return reverse("work:action", args=[self.work.pk, "complete"])

    def result(self):
        return self.work.events.get(kind=EventKind.COMPLETED)

    def test_document_only_through_action_and_only_explicitly_selected_originals(self):
        proof = self.upload(role="result", subject="Акт подтверждения")
        self.upload(role="result", content=b"unselected", subject="Дополнительный акт")
        material = self.upload(role="material", content=b"material", subject="Материал")
        form = self.client.get(self.action_url())
        self.assertContains(form, "Акт подтверждения")
        self.assertNotContains(form, material.title)
        result = self.client.post(
            self.action_url(),
            {
                "command_key": uuid4(),
                "revision": self.work.revision,
                "completed_on": timezone.localdate(),
                "documents": [proof.pk],
                "text": "   ",
            },
        )
        self.assertEqual(result.status_code, 302)
        event = self.result()
        self.assertEqual(event.text, "")
        self.assertEqual(event.document_links.get().document_id, proof.pk)
        self.work.refresh_from_db()
        self.assertEqual(self.work.status, WorkStatus.COMPLETED)
        self.assertEqual(self.work.closed_at, event.recorded_at)
        self.assertEqual(self.work.completed_on, event.occurred_on)
        page = self.client.get(reverse("work:detail", args=[self.work.pk]))
        self.assertContains(page, f"{proof.title} · {proof.original_filename}", count=2)

    def test_missing_and_invalid_snapshots_are_not_reconstructed(self):
        proof = self.upload(role="result")
        valid = self.upload(role="result", content=b"valid proof", subject="Достоверный оригинал")
        self.complete((proof, valid), text="Сохранённый результат")
        fact = self.result()
        good = fact.details["originals"][str(valid.pk)]
        warning = "Исторические реквизиты оригинала не подтверждены"
        url = reverse("work:detail", args=[self.work.pk])
        for bad in (
            None,
            {},
            {"title": "Неполный"},
            {"title": 7, "filename": "x", "context": "y"},
            {"title": "x", "filename": "y", "context": ""},
            "invalid",
        ):
            with self.subTest(snapshot=bad):
                details = {"originals": {str(valid.pk): good}}
                if bad is not None:
                    details["originals"][str(proof.pk)] = bad
                WorkEvent.objects.filter(pk=fact.pk).update(details=details)
                response = self.client.get(url)
                self.assertContains(response, warning, count=2)
                self.assertContains(response, f"Оригинал №{proof.pk}", count=2)
                self.assertContains(response, f"{good['title']} · {good['filename']}", count=2)
                self.assertContains(response, "Сохранённый результат")
                self.assertNotContains(response, "Неполный")
                fact.refresh_from_db()
                self.assertEqual(fact.details, details)
        for details in ({}, {"originals": None}, {"originals": []}, []):
            with self.subTest(details=details):
                WorkEvent.objects.filter(pk=fact.pk).update(details=details)
                response = self.client.get(url)
                self.assertContains(response, warning, count=4)
                self.assertContains(response, f"Оригинал №{proof.pk}", count=2)
                self.assertContains(response, f"Оригинал №{valid.pk}", count=2)
                fact.refresh_from_db()
                self.assertEqual(fact.details, details)

    def test_completed_work_without_event_exposes_missing_history(self):
        self.complete(text="Сохранённый результат")
        fact = self.result()
        WorkEvent.objects.filter(pk=fact.pk).delete()
        self.work.refresh_from_db()
        revision = self.work.revision
        url = reverse("work:detail", args=[self.work.pk])
        self.assertContains(self.client.get(url), "событие завершения работы отсутствует")
        self.work.refresh_from_db()
        self.assertEqual(self.work.status, WorkStatus.COMPLETED)
        self.assertEqual(self.work.revision, revision)
        self.assertFalse(self.work.events.filter(kind=EventKind.COMPLETED).exists())

    def test_ambiguous_completion_is_not_selected_as_current_result(self):
        self.complete(text="Сохранённый результат")
        fact = self.result()
        WorkEvent.objects.create(
            work=self.work,
            actor=self.actor,
            kind=EventKind.COMPLETED,
            occurred_on=fact.occurred_on,
            recorded_at=fact.recorded_at,
            text="Другое завершение",
        )
        response = self.client.get(reverse("work:detail", args=[self.work.pk]))
        self.assertIsNone(response.context["result"])
        self.assertContains(response, "событие завершения работы отсутствует или неоднозначно")
        self.assertContains(response, "Сохранённый результат", count=1)
        self.assertContains(response, "Другое завершение", count=1)

    def test_previous_completion_is_history_not_current_result(self):
        self.complete(text="Предыдущий результат")
        previous = self.result()
        self.work.refresh_from_db()
        services.act(
            self.actor,
            self.work.pk,
            uuid4(),
            self.work.revision,
            EventKind.REOPENED,
            text="Уточнение результата",
        )
        self.work.refresh_from_db()
        self.complete(text="Актуальный результат")
        self.work.refresh_from_db()
        current = self.work.events.get(kind=EventKind.COMPLETED, recorded_at=self.work.closed_at)
        url = reverse("work:detail", args=[self.work.pk])
        response = self.client.get(url)
        self.assertEqual(response.context["result"].pk, current.pk)
        self.assertContains(response, "Предыдущий результат", count=1)
        self.assertContains(response, "Актуальный результат", count=2)

        for field, value in (
            ("recorded_at", previous.recorded_at),
            ("actor_id", type(self.actor).objects.create_user(username="other-closer").pk),
            ("occurred_on", previous.occurred_on.replace(year=previous.occurred_on.year - 1)),
        ):
            with self.subTest(field=field):
                WorkEvent.objects.filter(pk=current.pk).update(**{field: value})
                response = self.client.get(url)
                self.assertIsNone(response.context["result"])
                self.assertContains(response, "событие завершения работы отсутствует")
                self.assertContains(response, "Предыдущий результат", count=1)
                self.assertContains(response, "Актуальный результат", count=1)
                current.refresh_from_db()
                self.assertEqual(getattr(current, field), value)
                WorkEvent.objects.filter(pk=current.pk).update(
                    recorded_at=self.work.closed_at,
                    actor_id=self.work.closed_by_id,
                    occurred_on=self.work.completed_on,
                )

        WorkEvent.objects.filter(pk=current.pk).delete()
        before = list(self.work.events.order_by("pk").values())
        work_before = Work.objects.filter(pk=self.work.pk).values().get()
        response = self.client.get(url)
        self.assertIsNone(response.context["result"])
        self.assertContains(response, "событие завершения работы отсутствует")
        self.assertContains(response, "Предыдущий результат", count=1)
        self.assertNotContains(response, "Актуальный результат")
        self.assertEqual(list(self.work.events.order_by("pk").values()), before)
        self.assertEqual(Work.objects.filter(pk=self.work.pk).values().get(), work_before)

    def test_empty_ineligible_foreign_and_unauthorized_completion_is_rejected(self):
        self.upload(role="result", subject="Не выбрано")
        material = self.upload(role="material", content=b"material")
        foreign = self.upload(role="material", content=b"foreign")
        original_link = self.work.document_links.get(document=foreign)
        other = self.make_work()
        links.correct_link(
            self.actor,
            self.work.pk,
            foreign.pk,
            original_link.pk,
            other.pk,
            "result",
            uuid4(),
            "Другая работа",
        )
        for originals, text in (((), "  \t "), ((material,), "Текст допустим"), ((foreign,), "")):
            with self.assertRaises(ValidationError):
                self.complete(originals, text=text)
        outsider = type(self.actor).objects.create_user(username="completion-outsider")
        with self.assertRaises(PermissionDenied):
            services.act(
                outsider,
                self.work.pk,
                uuid4(),
                self.work.revision,
                EventKind.COMPLETED,
                text="Чужая работа",
                completed_on=timezone.localdate(),
            )
        self.assertFalse(self.work.events.filter(kind=EventKind.COMPLETED).exists())

    def test_text_multiple_originals_canonical_set_and_retry_after_reopen(self):
        a = self.upload(role="result")
        b = self.upload(role="result", content=b"second")
        revision = self.work.revision
        key = uuid4()
        self.complete((a, b), key=key, text="Проверено")
        with self.assertRaises(ValidationError):
            self.complete((b, a), key=key, text="Проверено")
        event = self.result()
        self.assertEqual(event.text, "Проверено")
        self.assertEqual(
            set(event.document_links.values_list("document_id", flat=True)), {a.pk, b.pk}
        )
        self.work.refresh_from_db()
        services.act(
            self.actor,
            self.work.pk,
            uuid4(),
            self.work.revision,
            EventKind.REOPENED,
            text="Уточнение",
        )
        self.work.refresh_from_db()
        form = self.client.get(self.action_url()).context["form"]
        self.assertFalse(form["documents"].value())
        current_link = self.work.document_links.get(document=a, role="result")
        links.correct_link(
            self.actor,
            self.work.pk,
            a.pk,
            current_link.pk,
            self.work.pk,
            "material",
            uuid4(),
            "Уточнение роли",
        )
        unchanged_retry = self.client.post(
            self.action_url(),
            {
                "command_key": key,
                "revision": revision,
                "text": "Проверено",
                "completed_on": timezone.localdate(),
                "documents": [b.pk, a.pk],
            },
        )
        self.assertEqual(unchanged_retry.status_code, 400)
        self.assertTrue(unchanged_retry.context["form"].errors)
        with self.assertRaisesMessage(ValidationError, "Ключ операции уже использован"):
            self.complete((b,), key=key, text="Проверено", revision=revision)
        self.work.refresh_from_db()
        self.assertEqual(self.work.status, WorkStatus.OPEN)
        self.complete((b,), text="Повторно проверено")
        new_event = self.work.events.filter(kind=EventKind.COMPLETED).latest("pk")
        self.assertEqual(new_event.document_links.get().document_id, b.pk)
        self.assertEqual(event.document_links.count(), 2)

    def test_postgresql_failure_rolls_back_completion_event_and_historical_links(self):
        proof = self.upload(role="result")
        save = Work.save
        linked_before = WorkEventDocument.objects.count()

        def invalid_closure(work, *args, **kwargs):
            work.closed_by_id = None  # The PostgreSQL closure CHECK rejects the last write.
            return save(work, *args, **kwargs)

        with patch.object(Work, "save", new=invalid_closure), self.assertRaises(IntegrityError):
            self.complete((proof,))
        self.work.refresh_from_db()
        self.assertEqual(self.work.status, WorkStatus.OPEN)
        self.assertEqual(WorkEventDocument.objects.count(), linked_before)
        self.assertFalse(self.work.events.filter(kind=EventKind.COMPLETED).exists())

    def test_correction_after_completion_preserves_snapshot_and_historical_addition_is_separate(
        self,
    ):
        proof = self.upload(role="result", number="ИСХ-001")
        before = proof.title
        original_path = proof.relative_path
        self.complete((proof,))
        fact = self.result()
        self.assertEqual(fact.details["originals"][str(proof.pk)]["title"], before)
        corrections.correct(
            self.actor,
            proof.pk,
            uuid4(),
            proof.revision,
            {**corrections.current_values(proof), "organizations": [], "number": "УТОЧ-002"},
            "Уточнение",
        )
        proof.refresh_from_db()
        self.assertEqual(proof.number, "УТОЧ-002")
        self.assertEqual(proof.relative_path, original_path)
        links.add_historical(self.actor, self.work.pk, proof.pk, uuid4(), "Поздняя сверка")
        fact.refresh_from_db()
        self.assertEqual(fact.details["originals"][str(proof.pk)]["title"], before)
        self.assertEqual(fact.document_links.get().document_id, proof.pk)
        self.assertEqual(
            self.work.events.get(kind=EventKind.DOCUMENT_HISTORICAL).document_links.count(), 1
        )
        self.assertContains(
            self.client.get(reverse("work:detail", args=[self.work.pk])), before, count=2
        )

    def test_concurrent_link_transfer_cannot_remove_last_association_after_completion_or_reopen(
        self,
    ):
        proof = self.upload(role="result")
        relation = self.work.document_links.get(document=proof)
        other = self.make_work()
        entered = Event()

        def transfer():
            try:
                entered.set()
                links.correct_link(
                    self.actor,
                    self.work.pk,
                    proof.pk,
                    relation.pk,
                    other.pk,
                    "result",
                    uuid4(),
                    "Перенос",
                )
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=1) as pool:
            with transaction.atomic():
                self.complete((proof,))
                competing = pool.submit(transfer)
                self.assertTrue(entered.wait(10))
            with self.assertRaises(archive_services.ArchiveConflict):
                competing.result(timeout=10)
        self.work.refresh_from_db()
        services.act(
            self.actor,
            self.work.pk,
            uuid4(),
            self.work.revision,
            EventKind.REOPENED,
            text="Доработка",
        )
        with self.assertRaises(archive_services.ArchiveConflict):
            transfer()
        links.correct_link(
            self.actor,
            self.work.pk,
            proof.pk,
            relation.pk,
            self.work.pk,
            "material",
            uuid4(),
            "Смена назначения",
        )
        self.assertEqual(proof.work_links.get().role, "material")
        self.assertEqual(self.result().document_links.get().document_id, proof.pk)

    def test_only_one_concurrent_completion_can_use_the_same_work_revision(self):
        proof = self.upload(role="result")
        starting = Barrier(2)

        def attempt():
            try:
                starting.wait(timeout=10)
                self.complete((proof,))
            except ValidationError:
                return False
            finally:
                connections.close_all()
            return True

        with ThreadPoolExecutor(max_workers=2) as pool:
            first, second = pool.submit(attempt), pool.submit(attempt)
            self.assertCountEqual(
                [first.result(timeout=15), second.result(timeout=15)], [True, False]
            )
        self.assertEqual(self.result().document_links.get().document_id, proof.pk)
