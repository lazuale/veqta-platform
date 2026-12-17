"""C09.3 read diagnostics on isolated synthetic metadata. No changes to application queries."""

import json
import os
import re
import subprocess
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from pathlib import Path
from statistics import median
from time import perf_counter
from unittest.mock import patch
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection, connections
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from directories.models import Direction, DocumentType, Operation, Organization, Site
from documents import services as archive_services
from documents.models import (
    ArchiveOperation,
    Document,
    DocumentEvent,
    DocumentIdentifier,
)
from work import reminder_services, request_services, services
from work.models import (
    Reminder,
    Request,
    RequestEntry,
    RequestEntryDocument,
    Work,
    WorkDocument,
    WorkEvent,
    WorkIdentifier,
)

root = Path(os.environ["VEQTA_EVIDENCE"])
User = get_user_model()
actor = User.objects.create_user(username="evidence-manager")
actor.user_permissions.add(
    Permission.objects.get(content_type__app_label="work", codename="manage_work")
)
people = [actor, *[User.objects.create_user(username=f"evidence-person-{i}") for i in range(7)]]
directions = list(Direction.objects.filter(is_active=True).order_by("pk"))
operation = Operation.objects.filter(is_active=True).exclude(code="other").first()
dtype = DocumentType.objects.filter(is_active=True).first()
orgs = [
    Organization.objects.create(code=f"evidence_org_{i}", name=f"Evidence organization {i}")
    for i in range(4)
]
sites = [
    Site.objects.create(code=f"evidence_site_{i}", name=f"Evidence site {i}") for i in range(6)
]
now, day = timezone.now(), timezone.localdate()
client = Client()
client.force_login(actor)
records = []
plans = root / "sql-plans.jsonl"


def append(path, value):
    with path.open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(value, default=str, ensure_ascii=False) + "\n")


def analyze():
    # The disposable cluster owner runs ANALYZE; the Runtime role is intentionally not an owner.
    subprocess.run(
        ["psql", "-Xw", "-d", "veqta_clean_ci", "-v", "ON_ERROR_STOP=1", "-c", "ANALYZE"],
        check=True,
    )


def profile():
    counts = {}
    for model in (
        Work,
        Document,
        Request,
        Reminder,
        WorkEvent,
        RequestEntry,
        WorkIdentifier,
        DocumentIdentifier,
        WorkDocument,
        DocumentEvent,
        RequestEntryDocument,
        ArchiveOperation,
    ):
        counts[model.__name__] = model.objects.count()
    counts.update(
        open=Work.objects.filter(status="open").count(),
        waiting=Request.objects.filter(status="waiting").count(),
        active_reminders=Reminder.objects.filter(resolved_at__isnull=True).count(),
    )
    return counts


def add_works(count, closed, start):
    rows = Work.objects.bulk_create(
        [
            Work(
                direction=directions[i % len(directions)],
                operation=operation,
                created_by=actor,
                assignee=None if i % 5 == 0 else people[i % len(people)],
                subject="Evidence content" if i % 7 == 0 else f"Synthetic work {i}",
                due_on=day + timedelta(days=i % 61 - 30) if i % 9 else None,
                created_at=now - timedelta(days=i % 365),
                status="completed" if closed else "open",
                completed_on=day - timedelta(days=i % 365) if closed else None,
                closed_at=now - timedelta(days=i % 365) if closed else None,
                closed_by=actor if closed else None,
            )
            for i in range(start, start + count)
        ],
        batch_size=1000,
    )
    Work.organizations.through.objects.bulk_create(
        [
            Work.organizations.through(work_id=w.pk, organization_id=orgs[i % len(orgs)].pk)
            for i, w in enumerate(rows)
        ],
        batch_size=1000,
    )
    Work.sites.through.objects.bulk_create(
        [
            Work.sites.through(work_id=w.pk, site_id=sites[i % len(sites)].pk)
            for i, w in enumerate(rows)
        ],
        batch_size=1000,
    )
    WorkIdentifier.objects.bulk_create(
        [
            WorkIdentifier(
                work=w,
                value="000777" if i % 8 == 0 else f"EV{start + i:09d}",
                normalized="000777" if i % 8 == 0 else f"ev{start + i:09d}",
            )
            for i, w in enumerate(rows)
        ],
        batch_size=1000,
    )
    WorkEvent.objects.bulk_create(
        [
            WorkEvent(
                work=w,
                actor=actor,
                kind="registered",
                recorded_at=w.created_at,
                details={
                    "context": {
                        "subject": w.subject,
                        "direction": {"name": directions[i % len(directions)].name},
                    }
                },
            )
            for i, w in enumerate(rows)
        ],
        batch_size=1000,
    )
    if closed:
        WorkEvent.objects.bulk_create(
            [
                WorkEvent(
                    work=w,
                    actor=actor,
                    kind="completed",
                    occurred_on=w.completed_on,
                    recorded_at=w.closed_at,
                    text="Evidence historic marker" if i % 11 == 0 else "Synthetic completion",
                )
                for i, w in enumerate(rows)
            ],
            batch_size=1000,
        )
    return rows


def add_docs(works, count, start):
    rows = Document.objects.bulk_create(
        [
            Document(
                direction=directions[i % len(directions)],
                document_type=dtype,
                subject=f"Synthetic document {i}",
                number=f"DN{i:09d}",
                original_filename=f"evidence-{i}.pdf",
                relative_path=f"synthetic-evidence/{i}.pdf",
                size_bytes=1,
                sha256="a" * 64,
                registered_by=actor,
                registered_at=now - timedelta(days=i % 365),
            )
            for i in range(start, start + count)
        ],
        batch_size=1000,
    )
    DocumentIdentifier.objects.bulk_create(
        [
            DocumentIdentifier(
                document=d,
                value="000777" if i % 10 == 0 else f"DO{start + i:09d}",
                normalized="000777" if i % 10 == 0 else f"do{start + i:09d}",
            )
            for i, d in enumerate(rows)
        ],
        batch_size=1000,
    )
    WorkDocument.objects.bulk_create(
        [
            WorkDocument(work=works[i % len(works)], document=d, role="basis")
            for i, d in enumerate(rows)
        ],
        batch_size=1000,
    )
    DocumentEvent.objects.bulk_create(
        [
            DocumentEvent(
                document=d,
                actor=actor,
                kind="metadata_changed",
                text="Evidence correction",
                command_key=uuid4(),
                details={"changes": {"number": {"old": f"OLD{start + i:09d}", "new": d.number}}},
            )
            for i, d in enumerate(rows)
        ],
        batch_size=1000,
    )
    return rows


def add_requests(works, count, closed):
    rows = Request.objects.bulk_create(
        [
            Request(
                work=works[i % len(works)],
                subject="Evidence request",
                recipient="Synthetic recipient",
                initial_due_on=day,
                due_on=day + timedelta(days=i % 21 - 10),
                created_by=actor,
                status="fulfilled" if closed else "waiting",
                closed_at=now if closed else None,
                closed_by=actor if closed else None,
            )
            for i in range(count)
        ],
        batch_size=1000,
    )
    RequestEntry.objects.bulk_create(
        [
            RequestEntry(
                request=r,
                kind=kind,
                response_kind="sufficient" if kind == "response" else "",
                actor=actor,
                occurred_on=day,
                text="Evidence contact",
                command_key=uuid4(),
            )
            for r in rows
            for kind in (("sent", "response") if closed else ("sent",))
        ],
        batch_size=1000,
    )
    return rows


def measure(name, url, data, method="get", repetitions=5, phase=""):
    def request():
        return getattr(client, method)(url, data)

    warm = request()
    if warm.status_code != 200:
        raise AssertionError((name, warm.status_code))
    elapsed = []
    for _ in range(repetitions):
        start = perf_counter()
        response = request()
        elapsed.append((perf_counter() - start) * 1000)
        assert response.status_code == 200
    queries = []
    counts = Counter()

    def capture(execute, sql, params, many, context):
        start = perf_counter()
        result = execute(sql, params, many, context)
        queries.append({"sql": sql, "params": params, "ms": (perf_counter() - start) * 1000})
        return result

    # Counting model hydration without altering Django's classmethod fast-path contract.
    from contextlib import ExitStack

    def counter(model):
        original = model.from_db

        def counted(cls, *args, **kwargs):
            counts[model.__name__] += 1
            return original(*args, **kwargs)

        return classmethod(counted)

    with ExitStack() as stack:
        for model in (Work, Document, Request, Reminder, WorkEvent, RequestEntry, DocumentEvent):
            stack.enter_context(patch.object(model, "from_db", counter(model)))
        stack.enter_context(connection.execute_wrapper(capture))
        response = request()
    assert response.status_code == 200
    # HTTP response and model materialization are measured independently.
    result = {
        "phase": phase,
        "name": name,
        "http_ms": elapsed,
        "median_ms": median(elapsed),
        "sql_count": len(queries),
        "sql_ms": sum(q["ms"] for q in queries),
        "materialized": dict(counts),
        "html_bytes": len(response.content),
    }
    if name.startswith("search"):
        total = re.search(rb'id="results-title"[^>]*>[^<]*<span[^>]*>([0-9]+)', response.content)
        result["found"] = int(total[1]) if total else None
    records.append(result)
    append(root / "measurements.jsonl", result)
    print("C09_METRIC", json.dumps(result, ensure_ascii=False), flush=True)
    for index, q in enumerate(queries):
        # Exclude authentication/session queries and their opaque keys from published evidence.
        if (
            "django_session" in q["sql"]
            or "accounts_user" in q["sql"]
            and "work_" not in q["sql"]
            and "documents_" not in q["sql"]
        ):
            continue
        if not q["sql"].lstrip(" (\t\n").upper().startswith("SELECT"):
            continue
        entry = {"phase": phase, "scenario": name, "index": index, **q}
        if name.startswith("search") and ("UNION" in q["sql"] or "COUNT" in q["sql"].upper()):
            with connection.cursor() as cursor:
                cursor.execute("EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) " + q["sql"], q["params"])
                entry["plan"] = cursor.fetchone()[0]
        append(plans, entry)


def run_reads(phase):
    search = reverse("search")
    scenarios = [
        ("search_common", search, {"q": "000777"}, "get"),
        ("search_rare", search, {"q": "EV000000001"}, "get"),
        ("search_missing", search, {"q": "NEVERMATCH987"}, "get"),
        (
            "search_batch_2000",
            search,
            {"identifiers": "\n".join(f"EV{i:09d}" for i in range(2000))},
            "post",
        ),
        ("search_text", search, {"q": "Evidence content"}, "get"),
        ("search_history", search, {"q": "Evidence historic marker"}, "get"),
        ("search_link", search, {"q": "DO000000001", "tab": "work"}, "get"),
        ("search_context", search, {"direction": directions[0].pk}, "get"),
        ("search_filtered", search, {"q": "Evidence", "direction": directions[0].pk}, "get"),
        ("search_deep", search, {"q": "000777", "page": 30}, "get"),
        ("workspace_department", reverse("home"), {"scope": "department"}, "get"),
        ("workspace_mine", reverse("home"), {"scope": "mine"}, "get"),
        (
            "workspace_unassigned",
            reverse("home"),
            {"scope": "department", "unassigned": "on"},
            "get",
        ),
        ("control_all", reverse("control"), {}, "get"),
        ("control_filtered", reverse("control"), {"direction": directions[0].pk}, "get"),
        (
            "control_month",
            reverse("control_facts"),
            {"metric": "completed", "start": day.replace(day=1), "end": day},
            "get",
        ),
        (
            "control_year",
            reverse("control_facts"),
            {"metric": "completed", "start": day - timedelta(days=365), "end": day},
            "get",
        ),
        ("control_late", reverse("control_facts"), {"metric": "late_work"}, "get"),
    ]
    for name, url, data, method in scenarios:
        measure(name, url, data, method, phase=phase)


active = add_works(3200, False, 0)
docs = add_docs(active, 1000, 0)
requests = add_requests(active, 2400, False)
Reminder.objects.bulk_create(
    [
        Reminder(
            work=active[i % len(active)],
            created_by=actor,
            remind_at=now + timedelta(hours=i % 100 - 50),
        )
        for i in range(4000)
    ],
    batch_size=1000,
)
RequestEntryDocument.objects.create(entry=requests[0].entries.get(), document=docs[0])
analyze()
append(root / "profile.jsonl", {"phase": "baseline", **profile()})
run_reads("baseline")
closed = add_works(60000, True, 100000)
add_docs(closed, 25000, 100000)
add_requests(closed, 45000, True)
analyze()
append(root / "profile.jsonl", {"phase": "history", **profile()})
run_reads("history")


# Independent connections exercising mixed reads and writes in the isolated database.
def worker(index):
    started = perf_counter()
    try:
        local = Client()
        person = people[index % len(people)]
        local.force_login(person)
        payload = {
            "direction_id": directions[0].pk,
            "operation_id": operation.pk,
            "subject": f"Concurrent evidence {index}",
            "description": "",
            "period_start": None,
            "period_end": None,
            "organizations": [],
            "sites": [],
            "identifiers": [],
            "assignee_id": person.pk,
            "priority": 1,
            "due_on": None,
        }
        assert local.get(reverse("home"), {"scope": "mine"}).status_code == 200
        assert local.get(reverse("search"), {"q": "EV000000001"}).status_code == 200
        key = uuid4()
        work = services.register(person, key, payload)
        try:
            services.register(person, key, payload)
        except ValidationError:
            pass
        else:
            raise AssertionError("Repeated registration was accepted")
        request = request_services.register(
            person,
            work.pk,
            uuid4(),
            subject="Concurrent request",
            recipient="Synthetic",
            occurred_on=day,
            due_on=day,
        )
        reminder = reminder_services.create(
            person, work.pk, uuid4(), remind_at=now, request_id=request.pk
        )
        doc = archive_services.register(
            person,
            work.pk,
            uuid4(),
            {
                "direction_id": directions[0].pk,
                "document_type_id": dtype.pk,
                "organizations": [],
                "sites": [],
                "period_start": None,
                "period_end": None,
                "document_date": None,
                "subject": "Concurrent file",
                "number": "",
                "role": "basis",
                "identifiers": [],
                "confirm_duplicate": False,
            },
            SimpleUploadedFile(f"concurrent-{index}.pdf", f"unique concurrent {index}".encode()),
        )
        request_services.contact(
            person,
            work.pk,
            request.pk,
            uuid4(),
            kind="response",
            response_kind="sufficient",
            occurred_on=day,
            document_ids=[doc.pk],
        )
        reminder.refresh_from_db()
        assert reminder.resolution == "cancelled"
        assert work.events.filter(kind="registered").count() == 1
        assert work.document_links.filter(document=doc).count() == 1
        assert request.entries.filter(kind="sent").count() == 1
        return {"worker": index, "work": work.pk, "ms": (perf_counter() - started) * 1000}
    finally:
        connections.close_all()


with ThreadPoolExecutor(max_workers=4) as executor:
    concurrent = list(executor.map(worker, range(8)))
append(root / "concurrency.jsonl", concurrent)
print("C09_CONCURRENCY", json.dumps(concurrent), flush=True)
print("C09_PERFORMANCE completed", flush=True)
