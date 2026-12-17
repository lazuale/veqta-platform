from datetime import date, timedelta
from html import escape
from urllib.parse import urlsplit
from uuid import uuid4

from django.db import connection, transaction
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from common.identifiers import normalized_identifier
from directories.models import Direction
from documents import corrections
from documents.models import DocumentEvent
from tests.test_documents import ArchiveFixture
from work import request_services, services
from work.models import EventKind, WorkDocument, WorkEvent, WorkEventDocument


class SearchTests(ArchiveFixture, TestCase):
    def get(self, **params):
        response = self.client.get(reverse("search"), params)
        self.assertEqual(response.status_code, 200)
        return response

    def rows(self, response):
        return {row["id"]: row for row in response.context["page"]}

    def identifier(self, obj, value):
        obj.identifiers.create(value=value, normalized=normalized_identifier(value))

    def obligation(self, work=None):
        day = timezone.localdate()
        return request_services.register(
            self.actor,
            (work or self.work).pk,
            uuid4(),
            subject="Проверка комплекта",
            recipient="Инженер участка",
            occurred_on=day,
            due_on=day,
        )

    def test_malformed_history_retains_valid_facts_in_search_and_cards(self):
        document = self.upload()
        work_fact = WorkEvent.objects.create(
            work=self.work,
            actor=self.actor,
            kind=EventKind.REGISTERED,
            text="Проверка неполной истории",
            details={"context": {"direction": [], "subject": "Сохранённый предмет"}},
        )
        changed = WorkEvent.objects.create(
            work=self.work,
            actor=self.actor,
            kind=EventKind.EDITED,
            text="Проверка неполной истории",
            details={
                "changes": {
                    "direction": [],
                    "subject": {"old": "Достоверное значение", "new": 7},
                }
            },
        )
        doc_fact = DocumentEvent.objects.create(
            document=document,
            actor=self.actor,
            kind="metadata_changed",
            text="Проверка неполной истории",
            command_key=uuid4(),
            details={
                "changes": {
                    "direction": {"old": {}, "new": {"name": "Достоверный архив"}},
                    "number": {"old": "А-001", "new": "А-002"},
                }
            },
        )
        warning = "Историческое значение не подтверждено"
        rows = self.rows(self.get(q="Проверка неполной истории"))
        for key, value in (
            (f"work_event-{work_fact.pk}", "Сохранённый предмет"),
            (f"work_event-{changed.pk}", "Достоверное значение"),
            (f"document_event-{doc_fact.pk}", "А-001"),
        ):
            self.assertIn(warning, rows[key]["historical_fragment"])
            self.assertIn(value, rows[key]["historical_fragment"])
        work_page = self.client.get(reverse("work:detail", args=[self.work.pk]))
        self.assertContains(work_page, warning)
        self.assertContains(work_page, "Достоверное значение")
        document_page = self.client.get(reverse("documents:detail", args=[document.pk]))
        self.assertContains(document_page, warning)
        self.assertContains(document_page, "Достоверный архив")
        self.assertContains(document_page, "А-002")
        for value in ([], "invalid", {"changes": None}, {"changes": []}, {"changes": {}}):
            with self.subTest(value=value):
                WorkEvent.objects.filter(pk=changed.pk).update(details=value)
                DocumentEvent.objects.filter(pk=doc_fact.pk).update(details=value)
                rows = self.rows(self.get(q="Проверка неполной истории"))
                self.assertIn(warning, rows[f"work_event-{changed.pk}"]["historical_fragment"])
                self.assertIn(warning, rows[f"document_event-{doc_fact.pk}"]["historical_fragment"])
                self.assertContains(
                    self.client.get(reverse("work:detail", args=[self.work.pk])), warning
                )
                self.assertContains(
                    self.client.get(reverse("documents:detail", args=[document.pk])), warning
                )
                changed.refresh_from_db()
                doc_fact.refresh_from_db()
                self.assertEqual(changed.details, value)
                self.assertEqual(doc_fact.details, value)

    def test_history_search_does_not_match_malformed_containers_as_facts(self):
        document = self.upload()
        work_fact = WorkEvent.objects.create(
            work=self.work,
            actor=self.actor,
            kind=EventKind.EDITED,
            details={
                "changes": {
                    "subject": {
                        "old": {"technical": "НедостоверныйМаркер"},
                        "new": "ДостоверныйПредмет",
                    },
                    "organizations": {
                        "old": [{"name": "СохранённаяОрганизация", "id": 1}, {}],
                        "new": [],
                    },
                    "identifiers": {
                        "old": ["СохранённыйНомер", {"x": "НедостоверныйНомер"}],
                        "new": [],
                    },
                }
            },
        )
        doc_fact = DocumentEvent.objects.create(
            document=document,
            actor=self.actor,
            kind="metadata_changed",
            text="Исправлено",
            command_key=uuid4(),
            details={
                "changes": {
                    "number": {"old": ["НедостоверныйДокумент"], "new": "ДостоверныйДокумент"}
                }
            },
        )
        for term in ("НедостоверныйМаркер", "НедостоверныйНомер", "НедостоверныйДокумент"):
            self.assertFalse(self.rows(self.get(q=term)))
        for term in ("ДостоверныйПредмет", "СохранённаяОрганизация", "СохранённыйНомер"):
            with self.subTest(term=term):
                self.assertIn(f"work_event-{work_fact.pk}", self.rows(self.get(q=term)))
        self.assertIn(f"document_event-{doc_fact.pk}", self.rows(self.get(q="ДостоверныйДокумент")))

    def test_history_search_respects_event_kind(self):
        document = self.upload()
        details = {
            "context": {"subject": "ЧужойКонтекст"},
            "changes": {
                "subject": {"old": "ЧужойПредмет", "new": "ДругойПредмет"},
                "organizations": {"old": [{"id": 1, "name": "ЧужаяОрганизация"}], "new": []},
                "identifiers": {"old": ["ЧужойИдентификатор"], "new": []},
            },
            "document": {"filename": "ЧужойФайл"},
            "originals": {"1": {"title": "ЧужойОригинал"}},
        }
        comment = WorkEvent.objects.create(
            work=self.work,
            actor=self.actor,
            kind=EventKind.COMMENT,
            text="ДостоверныйКомментарий",
            details=details,
        )
        edited = WorkEvent.objects.create(
            work=self.work,
            actor=self.actor,
            kind=EventKind.EDITED,
            text="ДостоверноеИзменение",
            details={"changes": details["changes"]},
        )
        path = DocumentEvent.objects.create(
            document=document,
            actor=self.actor,
            kind="path_changed",
            text="ДостоверноеРазмещение",
            command_key=uuid4(),
            details={"changes": details["changes"]},
        )
        for term in (
            "ЧужойКонтекст",
            "ЧужойФайл",
            "ЧужойОригинал",
            "ЧужойПредмет",
            "ЧужаяОрганизация",
            "ЧужойИдентификатор",
        ):
            with self.subTest(term=term):
                rows = self.rows(self.get(q=term))
                self.assertNotIn(f"work_event-{comment.pk}", rows)
                self.assertNotIn(f"document_event-{path.pk}", rows)
        for term in ("ЧужойПредмет", "ЧужаяОрганизация", "ЧужойИдентификатор"):
            self.assertIn(f"work_event-{edited.pk}", self.rows(self.get(q=term)))
        self.assertIn(
            f"work_event-{edited.pk}",
            self.rows(self.get(q="ДостоверноеИзменение ЧужойПредмет")),
        )
        self.assertIn(
            f"work_event-{comment.pk}", self.rows(self.get(q="ДостоверныйКомментарий"))
        )
        self.assertIn(
            f"document_event-{path.pk}", self.rows(self.get(q="ДостоверноеРазмещение"))
        )

    def test_exact_variants_related_and_bulk(self):
        document = self.upload(identifiers=["00АЛ0012345", "а123вс77"])
        self.identifier(self.work, "00АЛ0012345")
        other = self.make_work()
        self.identifier(other, "A123BC77")
        request = self.obligation()
        request_services.contact(
            self.actor,
            self.work.pk,
            request.pk,
            uuid4(),
            kind="response",
            response_kind="sufficient",
            occurred_on=timezone.localdate(),
            document_ids=[document.pk],
        )
        exact, variant = f"work-{other.pk}", f"document-{document.pk}"
        rows = self.rows(self.get(q="A123BC77"))
        self.assertEqual(next(iter(rows)), exact)
        self.assertEqual(rows[exact]["match"], "Точное совпадение")
        self.assertEqual(rows[variant]["match"], "Вариант написания")
        self.assertEqual(rows[f"request-{request.pk}"]["match"], "Связанное совпадение")
        self.assertFalse(self.rows(self.get(q="АЛ0012345", tab="request")))
        response = self.client.post(
            reverse("search"), {"identifiers": "00АЛ0012345\n00ал0012345\n00111"}
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Принято 2 · найдено 1 · не найдено 1")
        self.assertEqual(self.rows(response)[variant]["match"], "Точное совпадение")
        self.assertContains(response, 'target="_blank"')
        self.assertEqual(response.context["report"][0]["value"], "00АЛ0012345")
        refined = self.client.post(
            reverse("search"), {"identifiers": "00АЛ0012345\n00111", "batch_only": "00111"}
        )
        self.assertContains(refined, "Совпадений нет")
        self.assertContains(refined, "Принято 2")
        large = "\n".join(f"{i:04d}" + "Ж" * 251 for i in range(2000))
        result = self.client.post(reverse("search"), {"identifiers": large, "tab": "document"})
        self.assertContains(result, "Принято 2000 · найдено 0 · не найдено 2000")

    def test_invalid_batch_refinement_and_filters_fail_closed(self):
        url = reverse("search")
        response = self.client.post(url, {"identifiers": "ABC\n123", "batch_only": "unknown"})
        self.assertContains(
            response, "Выберите идентификатор из введённого списка.", status_code=400
        )
        self.assertIsNone(response.context["page"])
        self.assertFalse(response.context["report"])
        response = self.client.post(url, {"identifiers": "ABC\n123", "batch_only": "ABC"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["batch_only"], "abc")
        self.assertEqual(self.client.get(url, {"batch_only": "unknown"}).status_code, 400)
        response = self.client.get(url, {"tab": "unknown"})
        self.assertEqual(response.status_code, 400)
        self.assertTrue(response.context["form"].errors)
        self.assertIsNone(response.context["page"])

    def test_historical_context_and_deep_links(self):
        document = self.upload(identifiers=["ПЛ-009"])
        request = self.obligation()
        old_entry = request_services.contact(
            self.actor,
            self.work.pk,
            request.pk,
            uuid4(),
            kind="response",
            response_kind="partial",
            occurred_on=timezone.localdate(),
            text="Сведения о контрольном акте",
        )
        work_fact = WorkEvent.objects.create(
            work=self.work,
            actor=self.actor,
            kind=EventKind.EDITED,
            details={
                "changes": {
                    "organizations": {"old": [{"id": 77, "name": "Старый подрядчик"}], "new": []}
                },
                "fingerprint": "technical-hide-490",
            },
        )
        doc_fact = DocumentEvent.objects.create(
            document=document,
            actor=self.actor,
            kind="metadata_changed",
            text="Исправлено",
            command_key=uuid4(),
            details={
                "changes": {"number": {"old": "Переучтённый номер", "new": "А-001"}},
                "fingerprint": "technical-hide-490",
            },
        )
        request.entries.bulk_create(
            [
                type(old_entry)(
                    request=request,
                    actor=self.actor,
                    kind="repeated",
                    occurred_on=timezone.localdate(),
                    command_key=uuid4(),
                )
                for _ in range(22)
            ]
        )
        WorkEvent.objects.bulk_create(
            [
                WorkEvent(work=self.work, actor=self.actor, kind="comment", text="Другой факт")
                for _ in range(32)
            ]
        )
        DocumentEvent.objects.bulk_create(
            [
                DocumentEvent(
                    document=document,
                    actor=self.actor,
                    kind="metadata_changed",
                    text="Другой факт",
                    command_key=uuid4(),
                    details={"changes": {}},
                )
                for _ in range(22)
            ]
        )
        for term, key, fragment in [
            ("Старый подрядчик", f"work_event-{work_fact.pk}", f"work-event-{work_fact.pk}"),
            (
                "Переучтённый номер",
                f"document_event-{doc_fact.pk}",
                f"document-event-{doc_fact.pk}",
            ),
            ("контрольном акте", f"contact-{old_entry.pk}", f"contact-{old_entry.pk}"),
        ]:
            with self.subTest(term=term):
                row = self.rows(self.get(q=term))[key]
                self.assertTrue(row["historical"])
                detail = self.client.get(row["url"].split("#")[0])
                self.assertContains(detail, f'id="{fragment}"')
                self.assertEqual(urlsplit(detail.context["search_url"]).path, reverse("search"))
                self.assertContains(detail, "К результатам поиска")
        self.assertFalse(self.rows(self.get(q="technical-hide-490")))
        self.assertFalse(self.rows(self.get(q="Создание несуществующего факта")))

    def test_distinct_context_date_ranges_and_closed_work(self):
        old = self.work
        other_direction = Direction.objects.exclude(pk=self.direction.pk).first()
        document = self.upload(direction_id=other_direction.pk, subject="условное основание")
        old.subject = "<script>условное основание</script>"
        old.status, old.closed_at, old.closed_by, old.cancellation_kind = (
            "cancelled",
            timezone.now(),
            self.actor,
            "erroneous",
        )
        old.period_start, old.period_end = date(2026, 12, 12), date(2027, 1, 15)
        old.save()
        self.direction.is_active = False
        self.direction.save(update_fields=["is_active"])
        # A detached current link must not erase the immutable establishment/reason.
        self.identifier(document, "ИБ-00112")
        links = WorkDocument.objects.filter(work=old, document=document)
        self.assertTrue(
            WorkEventDocument.objects.filter(event__work=old, document=document).exists()
        )
        links.delete()
        related = self.rows(self.get(q="ИБ-00112", direction=self.direction.pk))[f"work-{old.pk}"]
        self.assertEqual(related["match"], "Связанное совпадение")
        response = self.get(
            q="условное основание",
            direction=self.direction.pk,
            organization=self.organizations[0].pk,
            site=self.sites[0].pk,
            period_from="2027-01-01",
            period_to="2027-01-01",
        )
        result = self.rows(response)
        self.assertIn(f"work-{old.pk}", result)
        self.assertNotIn(f"document-{document.pk}", result)
        self.assertContains(response, escape(old.subject))
        self.assertNotContains(response, old.subject)
        self.assertContains(response, old.get_cancellation_kind_display())
        self.assertNotIn(f"work-{old.pk}", self.rows(self.get(period_from="2027-02-01")))

    def test_global_pagination_and_read_bounds(self):
        self.work.subject = "Стабильный фрагмент"
        self.work.save(update_fields=["subject"])
        self.upload(subject="Стабильный фрагмент")
        self.get(q="Стабильный")
        with CaptureQueriesContext(connection) as few:
            self.get(q="Стабильный")
        for _ in range(33):
            work = self.make_work()
            self.identifier(work, "000873")
            WorkEvent.objects.create(
                work=work, actor=self.actor, kind=EventKind.COMMENT, text="Стабильный факт"
            )
        sql_statements = []

        def capture(execute, sql, params, many, context):
            sql_statements.append(sql)
            return execute(sql, params, many, context)

        with CaptureQueriesContext(connection) as many, connection.execute_wrapper(capture):
            first = self.get(q="Стабильный")
        second = self.get(q="Стабильный", page=2)
        self.assertEqual(len(self.rows(first)), 25)
        self.assertFalse(self.rows(first).keys() & self.rows(second).keys())
        self.assertEqual(list(self.rows(second)), list(self.rows(self.get(q="Стабильный", page=2))))
        self.assertTrue(
            any("UNION ALL" in sql and "LIMIT 25" in sql for sql in sql_statements),
            [sql[-100:] for sql in sql_statements],
        )
        self.assertLessEqual(len(many), len(few) + 2)
        self.assertContains(
            self.client.get(reverse("work:index"), {"identifier": "000873"}), "Проверка оригинала"
        )

    def test_registered_work_history_does_not_inherit_changed_context_or_state(self):
        day = timezone.localdate() - timedelta(days=1)
        data = {
            "direction_id": self.direction.pk,
            "operation_id": self.operation.pk,
            "subject": "Первоначальный предмет",
            "description": "",
            "period_start": None,
            "period_end": None,
            "organizations": [],
            "sites": [],
            "identifiers": [],
            "assignee_id": self.actor.pk,
            "priority": 1,
            "due_on": None,
        }
        work = services.register(self.actor, uuid4(), data)
        registered = work.events.get(kind=EventKind.REGISTERED)
        direction = Direction.objects.exclude(pk=self.direction.pk).filter(is_active=True).first()
        services.edit(
            self.actor,
            work.pk,
            uuid4(),
            work.revision,
            {
                **data,
                "direction_id": direction.pk,
                "subject": "Актуальный предмет",
            },
        )
        work.refresh_from_db()
        edited = work.events.get(kind=EventKind.EDITED)
        services.act(
            self.actor,
            work.pk,
            uuid4(),
            work.revision,
            EventKind.COMPLETED,
            text="Историческое завершение",
            completed_on=day,
        )
        work.refresh_from_db()
        completed = work.events.get(kind=EventKind.COMPLETED)
        services.act(
            self.actor, work.pk, uuid4(), work.revision, EventKind.REOPENED, text="Уточнение"
        )
        result = self.get(q="Первоначальный предмет", direction=direction.pk, tab="work")
        rows = self.rows(result)
        row = rows[f"work_event-{registered.pk}"]
        self.assertEqual(row["name"], registered.get_kind_display())
        self.assertEqual(row["context"], f"{direction.name} · Актуальный предмет")
        self.assertEqual(
            row["historical_fragment"], "При регистрации: Архив · Первоначальный предмет"
        )
        self.assertEqual(row["state"], "Открыта")
        self.assertEqual(row["actor"], self.actor)
        self.assertEqual(row["recorded_at"], registered.recorded_at)
        self.assertContains(
            result, "Сохранённое значение: При регистрации: Архив · Первоначальный предмет"
        )
        self.assertContains(
            result, f"Текущий контекст: Работа №{work.pk} · {direction.name} · Актуальный предмет"
        )
        self.assertContains(
            result, "Предмет: было — Первоначальный предмет; стало — Актуальный предмет"
        )
        self.assertIn(f"work_event-{edited.pk}", rows)
        self.assertNotIn(f"work-{work.pk}", rows)
        self.assertNotIn(
            f"work_event-{registered.pk}",
            self.rows(
                self.get(
                    q="Первоначальный предмет",
                    direction=self.direction.pk,
                    tab="work",
                )
            ),
        )
        result = self.get(q="Историческое завершение", tab="work")
        row = self.rows(result)[f"work_event-{completed.pk}"]
        self.assertEqual(row["name"], "Работа завершена")
        self.assertEqual(row["state"], "Открыта")
        self.assertEqual(row["day"], day)
        self.assertEqual(row["date_label"], "Фактическая дата")
        self.assertEqual(row["historical_fragment"], "")
        self.assertContains(result, "Текущее состояние: Открыта")
        self.assertContains(result, "Работа завершена")
        self.assertContains(result, "Фактическая дата " + day.strftime("%d.%m.%Y"))
        self.assertContains(
            result,
            "Зафиксировано " + timezone.localtime(completed.recorded_at).strftime("%d.%m.%Y %H:%M"),
        )
        self.assertContains(
            self.client.get(row["url"].split("#")[0]), f'id="work-event-{completed.pk}"'
        )
        current = self.get(q="Актуальный предмет", tab="work")
        row = self.rows(current)[f"work-{work.pk}"]
        self.assertFalse(row["historical"])
        self.assertEqual(row["current_parent"], "")
        self.assertEqual(row["historical_fragment"], "")
        self.assertIn("Актуальный предмет", row["name"])

    def test_contact_fact_retains_response_kind_after_closure_and_correction(self):
        obligation = self.obligation()
        day = timezone.localdate()

        def contact(kind, text):
            return request_services.contact(
                self.actor,
                self.work.pk,
                obligation.pk,
                uuid4(),
                kind="response",
                response_kind=kind,
                occurred_on=day,
                text=text,
            )

        partial = contact("partial", "Контактный исторический фрагмент")
        sufficient = contact("sufficient", "Достаточное подтверждение")
        request_services.change(
            self.actor,
            self.work.pk,
            obligation.pk,
            uuid4(),
            EventKind.REQUEST_CORRECTED,
            reason="Уточнение реквизитов",
            expected_subject=obligation.subject,
            expected_recipient=obligation.recipient,
            subject="Новый предмет запроса",
            recipient="Новый адресат",
        )
        late = contact("late", "Позднее подтверждение")
        for entry, label in (
            (partial, "Частичный"),
            (sufficient, "Достаточный"),
            (late, "Поздний"),
        ):
            with self.subTest(label=label), transaction.atomic():
                # Actual PostgreSQL read-only is also checked in the runtime CI shell.
                result = self.get(q=entry.text, tab="request", request_status="fulfilled")
                row = self.rows(result)[f"contact-{entry.pk}"]
                self.assertEqual(row["name"], f"Получен ответ · {label}")
                self.assertEqual(
                    row["current_parent"], "Новый предмет запроса · Текущий адресат: Новый адресат"
                )
                self.assertEqual(row["state"], "Исполнен")
                self.assertEqual(row["historical_fragment"], "")
                self.assertEqual(row["day"], entry.occurred_on)
                self.assertEqual(row["recorded_at"], entry.recorded_at)
                self.assertEqual(row["snippet"], entry.text)
                self.assertContains(result, f"Получен ответ · {label}")
                self.assertContains(result, "Текущее состояние: Исполнен")
                self.assertContains(
                    result,
                    "Текущий контекст: Новый предмет запроса · Текущий адресат: Новый адресат",
                )
                self.assertNotContains(result, "Сохранённое значение:")
                self.assertContains(
                    self.client.get(row["url"].split("#")[0]), f'id="contact-{entry.pk}"'
                )

    def test_document_event_retains_saved_change_after_later_correction(self):
        document = self.upload(subject="Исходный предмет оригинала")
        first_key = uuid4()
        data = corrections.current_values(document)
        corrections.correct(
            self.actor,
            document.pk,
            first_key,
            document.revision,
            {**data, "subject": "Промежуточный предмет оригинала"},
            "Первое исправление",
        )
        document.refresh_from_db()
        event = document.events.get(command_key=first_key)
        self.assertNotIn("fingerprint", event.details)
        # Simulate the technical detail retained in a pre-SF-02.2 historical event.
        legacy_fingerprint = "ab" * 32
        document.events.filter(pk=event.pk).update(
            details={**event.details, "fingerprint": legacy_fingerprint}
        )
        corrections.correct(
            self.actor,
            document.pk,
            uuid4(),
            document.revision,
            {**data, "subject": "Текущий предмет оригинала"},
            "Второе исправление",
        )
        document.refresh_from_db()
        result = self.get(q="Исходный предмет оригинала", tab="document")
        row = self.rows(result)[f"document_event-{event.pk}"]
        self.assertEqual(row["name"], event.get_kind_display())
        self.assertEqual(row["current_parent"], document.title)
        self.assertEqual(
            row["historical_fragment"],
            "Предмет: было — Исходный предмет оригинала; стало — Промежуточный предмет оригинала",
        )
        self.assertContains(result, "Сохранённое значение: " + row["historical_fragment"])
        self.assertContains(result, "Текущий контекст: " + document.title)
        self.assertNotContains(result, str(first_key))
        self.assertNotContains(result, legacy_fingerprint)
        self.assertNotContains(result, document.relative_path)
        self.assertContains(
            self.client.get(row["url"].split("#")[0]), f'id="document-event-{event.pk}"'
        )
        current = self.rows(self.get(q="Текущий предмет оригинала", tab="document"))[
            f"document-{document.pk}"
        ]
        self.assertFalse(current["historical"])
        self.assertEqual(current["name"], document.title)

    def test_historical_only_page_has_bounded_hydration(self):
        def record():
            services.act(
                self.actor,
                self.work.pk,
                uuid4(),
                self.work.revision,
                EventKind.COMMENT,
                text="Уникальная историческая заметка",
            )

        record()
        self.get(q="Уникальная историческая заметка", tab="work")
        with CaptureQueriesContext(connection) as few:
            self.get(q="Уникальная историческая заметка", tab="work")
        for _ in range(30):
            record()
        params = {
            "q": "Уникальная историческая заметка",
            "tab": "work",
            "direction": self.direction.pk,
        }
        self.get(**params)
        with CaptureQueriesContext(connection) as many:
            first = self.get(**params)
        second = self.get(**params, page=2)
        self.assertEqual(len(self.rows(first)), 25)
        self.assertEqual(len(self.rows(second)), 6)
        self.assertFalse(self.rows(first).keys() & self.rows(second).keys())
        self.assertEqual(len(few), len(many))
        self.assertTrue(all(row["historical"] for row in self.rows(first).values()))
        self.assertTrue(all(not row["historical_fragment"] for row in self.rows(first).values()))
        self.assertIn("direction=", first.context["params"])
        self.assertIn("direction=", second.context["params"])
