"""R2 regression and bounded-read diagnostics on real PostgreSQL, synthetic metadata only."""

import json
from contextlib import contextmanager
from datetime import timedelta
from statistics import median
from time import perf_counter
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import parse_qs
from uuid import uuid4

from django.conf import settings
from django.db import connection
from django.test import TestCase, TransactionTestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from common.identifiers import normalized_identifier
from documents.models import ArchiveOperation, Document, DocumentIdentifier
from tests.test_documents import ArchiveFixture
from work import reminder_services, request_services, services
from work.forms import CompleteForm
from work.models import (
    EventKind,
    RequestEntry,
    Work,
    WorkDocument,
    WorkEvent,
    WorkIdentifier,
    WorkStatus,
)
from work.request_forms import RequestRegisterForm


class WorkRegistryTests(ArchiveFixture, TestCase):
    def test_canonical_filters_and_stable_pages(self):
        now = timezone.now()
        records = []
        for i in range(180):
            closed = i % 3 == 0
            records.append(
                Work(
                    direction=self.direction,
                    operation=self.operation,
                    created_by=self.actor,
                    assignee=self.actor if i % 2 else None,
                    created_at=now - timedelta(seconds=i // 2),
                    status=WorkStatus.COMPLETED if closed else WorkStatus.OPEN,
                    completed_on=timezone.localdate() if closed else None,
                    closed_at=now if closed else None,
                    closed_by=self.actor if closed else None,
                )
            )
        Work.objects.bulk_create(records)
        expected = list(
            Work.objects.filter(status=WorkStatus.OPEN)
            .order_by("-created_at", "-pk")
            .values_list("pk", flat=True)
        )
        url = reverse("work:index")
        actual = []
        for number in (1, 2, 3):
            response = self.client.get(url, {"page": number} if number > 1 else {})
            page = response.context["page"]
            self.assertEqual(page.paginator.count, len(expected))
            self.assertEqual(
                parse_qs(response.context["params"]), {"status": ["open"], "scope": ["all"]}
            )
            actual.extend(item.pk for item in page)
            self.assertTrue(all(item.status == WorkStatus.OPEN for item in page))
        self.assertEqual(actual, expected)
        response = self.client.get(url, {"status": "all", "page": 2})
        self.assertEqual(response.context["page"].paginator.count, Work.objects.count())
        self.assertTrue(
            any(item.status == WorkStatus.COMPLETED for item in response.context["page"])
        )
        for status in ("invalid", ""):
            response = self.client.get(url, {"status": status})
            self.assertFalse(response.context["form"].is_valid())
            self.assertEqual(response.context["page"].paginator.count, 0)
        mine = Work.objects.filter(status=WorkStatus.OPEN, assignee=self.actor)
        WorkIdentifier.objects.bulk_create(
            [WorkIdentifier(work=item, value="0001", normalized="0001") for item in mine]
        )
        filters = {"scope": "mine", "direction": self.direction.pk, "identifier": "0001"}
        response = self.client.get(url, {**filters, "page": 2})
        self.assertEqual(response.context["page"].paginator.count, mine.count())
        self.assertEqual(
            parse_qs(response.context["params"]),
            {
                **{name: [str(value)] for name, value in filters.items()},
                "status": ["open"],
            },
        )
        response = self.client.get(url, {"scope": "unassigned"})
        self.assertEqual(
            response.context["page"].paginator.count,
            Work.objects.filter(status=WorkStatus.OPEN, assignee=None).count(),
        )


class CollectionFixture(ArchiveFixture):
    def add_metadata(self, count, *, start=0, role="result"):
        # Synthetic rows exercise SQL and HTML, not publication or download.
        documents = Document.objects.bulk_create(
            [
                Document(
                    direction=self.direction,
                    document_type=self.document_type,
                    subject=f"Синтетический оригинал {i:05d}",
                    number=f"S-{i:05d}",
                    registered_by=self.actor,
                    original_filename=f"synthetic-{i:05d}.pdf",
                    relative_path=f"synthetic/{i:05d}.pdf",
                    size_bytes=1,
                    sha256="a" * 64,
                )
                for i in range(start, start + count)
            ],
            batch_size=500,
        )
        WorkDocument.objects.bulk_create(
            [WorkDocument(work=self.work, document=doc, role=role) for doc in documents],
            batch_size=500,
        )
        return documents

    def complete_url(self):
        return reverse("work:action", args=[self.work.pk, "complete"])

    def picker(self, response):
        return response.context["form"].original_picker

    def selected(self, response):
        return {item["pk"] for item in self.picker(response)["selected"]}


class PickerTests(CollectionFixture, TransactionTestCase):
    def test_independent_document_pages_preserve_fact_and_return_context(self):
        docs = self.add_metadata(65)
        WorkDocument.objects.create(work=self.work, document=docs[0], role="basis")
        fact = WorkEvent.objects.create(
            work=self.work, actor=self.actor, kind=EventKind.COMMENT, text="Исторический факт"
        )
        obligation = request_services.register(
            self.actor,
            self.work.pk,
            uuid4(),
            subject="Сверка",
            recipient="Участок",
            occurred_on=timezone.localdate(),
            due_on=timezone.localdate(),
        )
        contact = obligation.entries.get()
        reminder = reminder_services.create(
            self.actor,
            self.work.pk,
            uuid4(),
            remind_at=timezone.now() + timedelta(days=1),
            text="Контроль",
        )
        url = reverse("work:detail", args=[self.work.pk])
        filters = {
            "fact": fact.pk,
            "workspace": "scope=mine",
            "request": obligation.pk,
            "contact": contact.pk,
            "reminder": reminder.pk,
            "requests": 1,
            "contacts": 1,
            "reminders": 1,
        }
        response = self.client.get(url, {"documents": 2, **filters})
        page = response.context["document_links"]
        self.assertEqual((page.number, len(page.object_list), page.paginator.count), (2, 30, 66))
        self.assertEqual(
            parse_qs(response.context["pagination_params"]["documents"]),
            {name: [str(value)] for name, value in filters.items()},
        )
        self.assertEqual(response.context["selected_request"].pk, obligation.pk)
        self.assertEqual(response.context["request_contacts"].object_list[0].pk, contact.pk)
        self.assertEqual(response.context["reminders"].object_list[0].pk, reminder.pk)
        self.assertIn("documents=2", response.context["pagination_params"]["page"])
        self.assertContains(response, f"work-event-{fact.pk}")
        self.assertContains(response, "связей: 66")
        actual = []
        for number in (1, 2, 3):
            actual.extend(
                link.pk
                for link in self.client.get(url, {"documents": number}).context["document_links"]
            )
        self.assertEqual(
            actual,
            list(
                self.work.document_links.order_by(
                    "-document__registered_at",
                    "document_id",
                    "role",
                    "pk",
                ).values_list("pk", flat=True)
            ),
        )
        self.assertContains(response, "Скачать")
        self.assertContains(response, "Исправить связь")

    def test_completion_picker_navigation_selection_validation_and_duplicate_rejection(self):
        first = self.upload(role="result", subject="Первый оригинал")
        self.add_metadata(30)
        last = self.upload(role="result", subject="Последний оригинал", content=b"last")
        material = self.upload(role="material", content=b"material")
        WorkDocument.objects.create(work=self.work, document=first, role="basis")
        DocumentIdentifier.objects.create(
            document=last, value="000ABC", normalized=normalized_identifier("000ABC")
        )
        other = self.make_work()
        foreign = self.upload(role="result", content=b"foreign")
        WorkDocument.objects.filter(work=self.work, document=foreign).update(work=other)
        url = self.complete_url()
        response = self.client.get(url)
        picker = self.picker(response)
        self.assertEqual((picker["page"].paginator.count, len(picker["candidates"])), (32, 25))
        self.assertEqual(len({row["pk"] for row in picker["candidates"]}), 25)
        key = str(response.context["form"]["command_key"].value())
        fields = {
            "command_key": key,
            "revision": self.work.revision,
            "text": "Результат сохранён",
            "completed_on": timezone.localdate(),
        }
        before = self.work.events.count()
        response = self.client.post(url, {**fields, "documents": [first.pk], "originals_page": 2})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.selected(response), {first.pk})
        self.assertIn(last.pk, {row["pk"] for row in self.picker(response)["candidates"]})
        self.assertEqual(self.work.events.count(), before)
        self.assertEqual(str(response.context["form"]["command_key"].value()), key)
        self.assertContains(response, fields["text"])
        self.assertContains(response, str(fields["completed_on"]))
        response = self.client.post(
            url,
            {
                **fields,
                "documents": [first.pk, last.pk],
                "originals_page": 1,
                "originals_q": "000abc",
            },
        )
        self.assertEqual(self.selected(response), {first.pk, last.pk})
        self.assertEqual([row["pk"] for row in self.picker(response)["candidates"]], [last.pk])
        response = self.client.post(url, {**fields, "documents": [last.pk], "originals_page": 1})
        self.assertEqual(self.selected(response), {last.pk})
        for query in (f"№{first.pk}", first.subject, first.original_filename, first.number):
            response = self.client.post(url, {**fields, "originals_page": 1, "originals_q": query})
            self.assertIn(first.pk, {row["pk"] for row in self.picker(response)["candidates"]})
        bad = self.client.post(
            url, {**fields, "completed_on": "bad-date", "documents": [first.pk, last.pk]}
        )
        self.assertEqual(self.selected(bad), {first.pk, last.pk})
        self.assertTrue(bad.context["form"].errors)
        for doc in (foreign, material):
            bad = self.client.post(url, {**fields, "documents": [doc.pk]})
            self.assertTrue(bad.context["form"].errors)
            self.assertTrue(self.picker(bad)["invalid_selection"])
            self.assertFalse(self.work.events.filter(kind=EventKind.COMPLETED).exists())
        data = {**fields, "documents": [first.pk, last.pk, first.pk]}
        counts = (Document.objects.count(), ArchiveOperation.objects.count())
        self.assertEqual(self.client.post(url, data).status_code, 302)
        self.assertEqual(self.client.post(url, data).status_code, 409)
        event = self.work.events.get(kind=EventKind.COMPLETED)
        self.assertEqual(
            set(event.document_links.values_list("document_id", flat=True)), {first.pk, last.pk}
        )
        self.assertEqual((Document.objects.count(), ArchiveOperation.objects.count()), counts)

    def test_request_picker_all_contacts_and_duplicate_rejection(self):
        first = self.upload(role="basis", subject="Первый")
        self.add_metadata(30, role="material")
        last = self.upload(role="material", content=b"last", subject="Последний")
        WorkDocument.objects.create(work=self.work, document=first, role="result")
        url = reverse("work:request_register", args=[self.work.pk])
        day = timezone.localdate()
        fields = {
            "command_key": uuid4(),
            "subject": "Сверить",
            "recipient": "Участок",
            "occurred_on": day,
            "due_on": day,
            "text": "Текст контакта",
        }
        response = self.client.post(url, {**fields, "documents": [first.pk], "originals_page": 2})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.selected(response), {first.pk})
        self.assertEqual(self.picker(response)["page"].paginator.count, 32)
        self.assertFalse(self.work.requests.exists())
        self.assertContains(response, "Участок")
        self.assertContains(response, str(fields["command_key"]))
        data = {**fields, "documents": [first.pk, last.pk]}
        bad = self.client.post(url, {**data, "due_on": "bad-date"})
        self.assertEqual(bad.status_code, 400)
        self.assertEqual(self.selected(bad), {first.pk, last.pk})
        self.assertContains(bad, fields["recipient"], status_code=400)
        self.assertContains(bad, str(fields["command_key"]), status_code=400)
        self.assertEqual(self.client.post(url, data).status_code, 302)
        obligation = self.work.requests.get()
        self.assertEqual(obligation.entries.get().document_links.count(), 2)
        for action, response_kind in (
            ("repeat", ""),
            ("respond", "partial"),
            ("respond", "sufficient"),
        ):
            contact_url = reverse("work:request_action", args=[self.work.pk, obligation.pk, action])
            fields = {"command_key": uuid4(), "occurred_on": day, "text": "Ответ"}
            if response_kind:
                fields["response_kind"] = response_kind
            before = obligation.entries.count()
            response = self.client.post(
                contact_url, {**fields, "documents": [first.pk], "originals_page": 2}
            )
            self.assertEqual(response.status_code, 200)
            self.assertEqual(self.selected(response), {first.pk})
            self.assertEqual(obligation.entries.count(), before)
            payload = {**fields, "documents": [first.pk, last.pk]}
            self.assertEqual(self.client.post(contact_url, payload).status_code, 302)
            self.assertEqual(
                self.client.post(contact_url, payload).status_code,
                400 if response_kind == "sufficient" else 409,
            )
            self.assertEqual(obligation.entries.count(), before + 1)
        self.work.refresh_from_db()
        services.act(
            self.actor,
            self.work.pk,
            uuid4(),
            self.work.revision,
            EventKind.COMPLETED,
            text="Выполнено",
            completed_on=day,
        )
        fields = {"command_key": uuid4(), "occurred_on": day, "response_kind": "late", "text": ""}
        response = self.client.post(
            contact_url, {**fields, "documents": [last.pk], "originals_page": 1}
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.selected(response), {last.pk})
        payload = {**fields, "documents": [last.pk]}
        self.assertEqual(self.client.post(contact_url, payload).status_code, 302)
        # A historical-only association must not be a current eligible original.
        WorkDocument.objects.filter(work=self.work, document=last).delete()
        WorkDocument.objects.create(work=self.make_work(), document=last, role="material")
        rejected = self.client.post(contact_url, payload)
        self.assertEqual(rejected.status_code, 400)
        self.assertTrue(self.picker(rejected)["invalid_selection"])
        self.assertEqual(
            self.client.post(contact_url, {**payload, "command_key": uuid4()}).status_code, 400
        )
        self.assertEqual(RequestEntry.objects.filter(command_key=fields["command_key"]).count(), 1)
        self.assertEqual(self.client.post(url, data).status_code, 400)
        self.assertEqual(self.work.requests.count(), 1)

    def test_technical_field_limit_is_controlled_without_truncation(self):
        limit = settings.DATA_UPLOAD_MAX_NUMBER_FIELDS
        self.assertEqual(limit, 1000)
        response = self.client.post(
            self.complete_url(),
            {
                "command_key": uuid4(),
                "revision": self.work.revision,
                "completed_on": timezone.localdate(),
                "documents": list(range(1, limit + 1)),
            },
        )
        self.assertContains(response, "Превышен технический лимит", status_code=400)
        self.assertFalse(self.work.events.filter(kind=EventKind.COMPLETED).exists())


@contextmanager
def count_materialized(model):
    # Keep a real classmethod: Django inspects from_db.__func__ on its fast path.
    original = model.from_db
    counter = SimpleNamespace(call_count=0)

    def counted(cls, *args, **kwargs):
        counter.call_count += 1
        return original(*args, **kwargs)

    with patch.object(model, "from_db", classmethod(counted)):
        yield counter


class BoundedReadDiagnostics(CollectionFixture, TestCase):
    def test_r2_read_scaling_and_postgresql_plans(self):
        samples = []
        previous = 0
        urls = {
            "detail": reverse("work:detail", args=[self.work.pk]),
            "completion": self.complete_url(),
            "contact": reverse("work:request_register", args=[self.work.pk]),
        }
        selected = []
        for size in (100, 1000, 10000):
            docs = self.add_metadata(size - previous, start=previous)
            if not selected:
                selected = [docs[0].pk, docs[1].pk]
            previous = size
            with connection.cursor() as cursor:
                cursor.execute("ANALYZE documents_document")
                cursor.execute("ANALYZE work_workdocument")
            record = {"size": size}
            for name, url in urls.items():
                self.client.get(url)
                durations = []
                for _ in range(3):
                    started = perf_counter()
                    response = self.client.get(url)
                    durations.append((perf_counter() - started) * 1000)
                with (
                    CaptureQueriesContext(connection) as queries,
                    count_materialized(Document) as loaded,
                    count_materialized(WorkDocument) as linked,
                ):
                    response = self.client.get(url)
                    self.assertEqual(response.status_code, 200)
                record[name] = {
                    "sql": len(queries),
                    "documents": loaded.call_count,
                    "links": linked.call_count,
                    "html": len(response.content),
                    "http_ms": round(median(durations), 3),
                }
                self.assertEqual(loaded.call_count, 30 if name == "detail" else 25)
                self.assertEqual(linked.call_count, 30 if name == "detail" else 0)
            fields = {
                "command_key": uuid4(),
                "revision": self.work.revision,
                "text": "Результат",
                "completed_on": timezone.localdate(),
                "documents": selected,
                "originals_page": 2,
            }
            validation_queries = {}
            for name, form_type, data in (
                ("completion", CompleteForm, fields),
                (
                    "contact",
                    RequestRegisterForm,
                    {
                        **fields,
                        "subject": "Сверка",
                        "recipient": "Участок",
                        "occurred_on": timezone.localdate(),
                        "due_on": timezone.localdate(),
                    },
                ),
            ):
                form = form_type(data, work=self.work)
                with (
                    CaptureQueriesContext(connection) as queries,
                    count_materialized(Document) as loaded,
                ):
                    started = perf_counter()
                    self.assertTrue(form.is_valid(), form.errors)
                    validation_ms = (perf_counter() - started) * 1000
                validation_sql = len(queries)
                self.assertEqual((validation_sql, loaded.call_count), (1, 2))
                with (
                    CaptureQueriesContext(connection) as queries_picker,
                    count_materialized(Document) as loaded_picker,
                ):
                    started = perf_counter()
                    picker = form.original_picker
                    picker_ms = (perf_counter() - started) * 1000
                self.assertEqual((len(picker["candidates"]), len(picker["selected"])), (25, 2))
                picker_sql = len(queries_picker)
                self.assertEqual((picker_sql, loaded_picker.call_count), (3, 27))
                validation_queries[name] = form.fields["documents"].queryset.filter(pk__in=selected)
                # Full HTTP navigation with the same two IDs and a stable second page.
                self.client.post(urls[name], data)
                durations = []
                for _ in range(3):
                    started = perf_counter()
                    response = self.client.post(urls[name], data)
                    durations.append((perf_counter() - started) * 1000)
                with (
                    CaptureQueriesContext(connection) as http_queries,
                    count_materialized(Document) as http_loaded,
                ):
                    response = self.client.post(urls[name], data)
                    self.assertEqual(response.status_code, 200)
                self.assertEqual(
                    {row["pk"] for row in response.context["form"].original_picker["selected"]},
                    set(selected),
                )
                self.assertLessEqual(http_loaded.call_count, 29)
                record[f"{name}_selected"] = {
                    "validation_sql": validation_sql,
                    "validation_documents": loaded.call_count,
                    "validation_ms": round(validation_ms, 3),
                    "picker_sql": picker_sql,
                    "picker_documents": loaded_picker.call_count,
                    "picker_ms": round(picker_ms, 3),
                    "sql": len(http_queries),
                    "documents": http_loaded.call_count,
                    "html": len(response.content),
                    "http_ms": round(median(durations), 3),
                }
            self.assertFalse(self.work.events.exists())
            self.assertFalse(self.work.requests.exists())
            samples.append(record)
            print("R2_METRIC " + json.dumps(record, ensure_ascii=False), flush=True)
            for name, qs in (
                (
                    "links",
                    self.work.document_links.select_related(
                        "document", "document__document_type"
                    ).order_by("-document__registered_at", "document_id", "role", "pk")[:30],
                ),
                (
                    "result_candidates",
                    services.result_originals(self.work)
                    .select_related("document_type")
                    .order_by("pk")[:25],
                ),
                (
                    "contact_candidates",
                    request_services.originals(self.work)
                    .select_related("document_type")
                    .order_by("pk")[:25],
                ),
                ("completion_validation", validation_queries["completion"]),
                ("contact_validation", validation_queries["contact"]),
            ):
                plan = json.loads(qs.explain(analyze=True, buffers=True, format="json"))[0]
                print("R2_PLAN " + json.dumps({"size": size, "name": name, **plan}), flush=True)
        for name in (*urls, "completion_selected", "contact_selected"):
            self.assertEqual(len({row[name]["sql"] for row in samples}), 1)
            self.assertEqual(len({row[name]["documents"] for row in samples}), 1)
            self.assertLess(samples[-1][name]["html"], samples[0][name]["html"] + 2000)
