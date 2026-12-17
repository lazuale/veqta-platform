from datetime import date
from html import escape
from urllib.parse import urlsplit
from uuid import uuid4

from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from common.identifiers import normalized_identifier
from directories.models import Direction
from documents.models import DocumentEvent
from tests.test_documents import ArchiveFixture
from work import request_services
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
            self.actor, (work or self.work).pk, uuid4(), subject="Проверка комплекта", recipient="Инженер участка",
            occurred_on=day, due_on=day,
        )

    def test_exact_variants_related_and_bulk(self):
        document = self.upload(identifiers=["00АЛ0012345", "а123вс77"])
        self.identifier(self.work, "00АЛ0012345")
        other = self.make_work()
        self.identifier(other, "A123BC77")
        request = self.obligation()
        request_services.contact(
            self.actor, self.work.pk, request.pk, uuid4(), kind="response", response_kind="sufficient",
            occurred_on=timezone.localdate(), document_ids=[document.pk],
        )
        exact, variant = f"work-{other.pk}", f"document-{document.pk}"
        rows = self.rows(self.get(q="A123BC77"))
        self.assertEqual(next(iter(rows)), exact)
        self.assertEqual(rows[exact]["match"], "Точное совпадение")
        self.assertEqual(rows[variant]["match"], "Вариант написания")
        self.assertEqual(rows[f"request-{request.pk}"]["match"], "Связанное совпадение")
        self.assertFalse(self.rows(self.get(q="АЛ0012345", tab="request")))
        response = self.client.post(reverse("search"), {"identifiers": "00АЛ0012345\n00ал0012345\n00111"})
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Принято 2 · найдено 1 · не найдено 1")
        self.assertEqual(self.rows(response)[variant]["match"], "Точное совпадение")
        self.assertContains(response, 'target="_blank"')
        self.assertEqual(response.context["report"][0]["value"], "00АЛ0012345")
        refined = self.client.post(reverse("search"), {"identifiers": "00АЛ0012345\n00111", "batch_only": "00111"})
        self.assertContains(refined, "Совпадений нет")
        self.assertContains(refined, "Принято 2")
        large = "\n".join(f"{i:04d}" + "Ж" * 251 for i in range(2000))
        result = self.client.post(reverse("search"), {"identifiers": large, "tab": "document"})
        self.assertContains(result, "Принято 2000 · найдено 0 · не найдено 2000")

    def test_historical_context_and_deep_links(self):
        document = self.upload(identifiers=["ПЛ-009"])
        request = self.obligation()
        old_entry = request_services.contact(
            self.actor, self.work.pk, request.pk, uuid4(), kind="response", response_kind="partial",
            occurred_on=timezone.localdate(), text="Сведения о контрольном акте",
        )
        work_fact = WorkEvent.objects.create(work=self.work, actor=self.actor, kind=EventKind.EDITED, details={
            "changes": {"organizations": {"old": [{"id": 77, "name": "Старый подрядчик"}], "new": []}},
            "fingerprint": "technical-hide-490",
        })
        doc_fact = DocumentEvent.objects.create(document=document, actor=self.actor, kind="metadata_changed",
                                               text="Исправлено", command_key=uuid4(), details={
            "changes": {"number": {"old": "Переучтённый номер", "new": "А-001"}},
            "fingerprint": "technical-hide-490",
        })
        request.entries.bulk_create([type(old_entry)(
            request=request, actor=self.actor, kind="repeated", occurred_on=timezone.localdate(),
            command_key=uuid4(), fingerprint="other",
        ) for _ in range(22)])
        WorkEvent.objects.bulk_create([WorkEvent(work=self.work, actor=self.actor, kind="comment", text="Другой факт")
                                       for _ in range(32)])
        DocumentEvent.objects.bulk_create([
            DocumentEvent(document=document, actor=self.actor, kind="metadata_changed", text="Другой факт",
                          command_key=uuid4(), details={"changes": {}}) for _ in range(22)
        ])
        for term, key, fragment in [
            ("Старый подрядчик", f"work_event-{work_fact.pk}", f"work-event-{work_fact.pk}"),
            ("Переучтённый номер", f"document_event-{doc_fact.pk}", f"document-event-{doc_fact.pk}"),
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
            "cancelled", timezone.now(), self.actor, "erroneous",
        )
        old.period_start, old.period_end = date(2026, 12, 12), date(2027, 1, 15)
        old.save()
        self.direction.is_active = False
        self.direction.save(update_fields=["is_active"])
        # A detached current link must not erase the immutable establishment/reason.
        self.identifier(document, "ИБ-00112")
        links = WorkDocument.objects.filter(work=old, document=document)
        self.assertTrue(WorkEventDocument.objects.filter(event__work=old, document=document).exists())
        links.delete()
        related = self.rows(self.get(q="ИБ-00112", direction=self.direction.pk))[f"work-{old.pk}"]
        self.assertEqual(related["match"], "Связанное совпадение")
        response = self.get(q="условное основание", direction=self.direction.pk, organization=self.organizations[0].pk,
                            site=self.sites[0].pk, period_from="2027-01-01", period_to="2027-01-01")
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
            WorkEvent.objects.create(work=work, actor=self.actor, kind=EventKind.COMMENT, text="Стабильный факт")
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
        self.assertTrue(any("UNION ALL" in sql and "LIMIT 25" in sql for sql in sql_statements),
                        [sql[-100:] for sql in sql_statements])
        self.assertLessEqual(len(many), len(few) + 2)
        self.assertContains(self.client.get(reverse("work:index"), {"identifier": "000873"}), "Проверка оригинала")
