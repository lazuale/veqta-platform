"""Разовый воспроизводимый PERF-CI; только после restore в одноразовом кластере."""

import hashlib
import importlib.util
import json
import os
import re
import resource
import statistics
import subprocess
import tracemalloc
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
from time import perf_counter
from unittest.mock import patch
from uuid import uuid4

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.core.files import File
from django.core.files.uploadedfile import SimpleUploadedFile, UploadedFile
from django.core.management import call_command
from django.db import close_old_connections, connection, connections, transaction
from django.db.models import Count, F, Q
from django.test import Client, RequestFactory, override_settings
from django.test.utils import setup_test_environment
from django.urls import reverse
from django.utils import timezone

from config.notifications import notification_context
from directories.models import Direction, Organization
from documents import registration, storage, views
from documents.models import (
    ArchivePolicy,
    Document,
    DocumentEvent,
    DocumentOrganization,
    DocumentRegistration,
    DocumentType,
)
from documents.reclassification import (
    finish_reclassification,
    prepare_lifecycle_movement,
    prepare_reclassification,
)
from tasks.models import (
    DocumentRole,
    Notification,
    Task,
    TaskDocument,
    TaskEvent,
    TaskOrganization,
    TaskPriority,
    TaskStatus,
)
from tasks.notification_times import (
    Kind,
    deliver_time,
    due_anchor,
    matches_instant,
    sync_time_notifications,
    wait_anchor,
)
from tasks.notifications import available_notifications, deliver_event
from tasks.queries import (
    OPEN_TASKS,
    completed_filter,
    management_summary,
    overdue_filter,
    registered_filter,
    wait_due_filter,
)
from tasks.services import register_task
from tests.test_notification_times import anchor_case_facts, anchor_case_results, build_anchor_cases

User = get_user_model()
MIB = 1024**2
TABLES = ("tasks_task", "tasks_taskevent", "tasks_notification", "documents_document",
          "documents_documentevent", "documents_documentregistration")
NOW = timezone.now()
P1_ONLY = os.environ.get("VEQTA_PERF_P1") == "1"
P2_ONLY = os.environ.get("VEQTA_PERF_P2") == "1"
P3_ONLY = os.environ.get("VEQTA_PERF_P3") == "1"
P4_ONLY = os.environ.get("VEQTA_PERF_P4") == "1"
P5_ONLY = os.environ.get("VEQTA_PERF_P5") == "1"
P5_INDEX = "tasks_notice_order_idx"
P4_BASE = "c25b63cda30229ad39ae6a94d443bb659e2a6b1c"


def emit(kind, **data):
    print("PERF " + kind + " " + json.dumps(data, ensure_ascii=False, default=str, separators=(",", ":")), flush=True)


def guard():
    lab = os.environ.get("VEQTA_PERF_LAB")
    assert lab and os.environ.get("PGHOST") == lab
    assert Path(lab, "data", "PG_VERSION").read_text().strip() == "19"
    assert settings.VEQTA_ENV == "dev" and connection.settings_dict["NAME"] == "veqta_dev"
    with connection.cursor() as cursor:
        cursor.execute("SELECT current_user, current_database(), inet_server_port()")
        assert cursor.fetchone() == ("svc_platform_dev_migrator", "veqta_dev", 55432)


class Measure:
    def __init__(self):
        self.count = 0
        self.sql_ms = 0
        self.types = Counter()
        self.samples = {}

    def __call__(self, execute, sql, params, many, context):
        started = perf_counter()
        try:
            return execute(sql, params, many, context)
        finally:
            self.count += 1
            self.sql_ms += (perf_counter() - started) * 1000
            upper = sql.upper()
            if upper.startswith(("SAVEPOINT", "RELEASE", "ROLLBACK")):
                label = "savepoint"
            elif "FROM \"tasks_taskevent\"" in sql:
                label = "event"
            elif "FROM \"tasks_notification\"" in sql or "INTO \"tasks_notification\"" in sql:
                label = "notification"
            elif "FROM \"accounts_user\"" in sql or "FROM \"auth_permission\"" in sql:
                label = "identity_permission"
            elif "FROM \"tasks_task\"" in sql:
                label = "task"
            else:
                label = "other"
            self.types[label] += 1
            if upper.startswith("SELECT") and not many and "PG_ADVISORY" not in upper:
                self.samples.setdefault(sql, params)


def measure(fn):
    meter = Measure()
    started = perf_counter()
    with connection.execute_wrapper(meter):
        result = fn()
    return result, meter, (perf_counter() - started) * 1000


def plans(profile, route, meter):
    # Реальные параметры ORM, включая COUNT/PREFETCH. Не EXPLAIN служебных auth/session SQL.
    for index, (sql, params) in enumerate(meter.samples.items()):
        if not any(f'"{table}"' in sql for table in TABLES):
            continue
        with connection.cursor() as cursor:
            cursor.execute("EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) " + sql, params)
            plan = cursor.fetchone()[0][0]
        root = plan["Plan"]
        if route.startswith("p3_"):
            def event_nodes(node):
                if node.get("Relation Name") == "tasks_taskevent":
                    yield {"type": node["Node Type"], "loops": node["Actual Loops"],
                           "rows_per_loop": node["Actual Rows"], "index": node.get("Index Name")}
                for child in node.get("Plans", []):
                    yield from event_nodes(child)

            accesses = list(event_nodes(root))
            emit("P3_PLAN", profile=profile, route=route, index=index,
                 event_scan_loops=sum(node["loops"] for node in accesses),
                 event_nodes=accesses, hit=root.get("Shared Hit Blocks", 0),
                 read=root.get("Shared Read Blocks", 0))
        emit("PLAN", profile=profile, route=route, index=index, sql=sql,
             params=params, execution_ms=plan["Execution Time"], planning_ms=plan["Planning Time"],
             rows=root["Actual Rows"], estimated=root["Plan Rows"],
             hit=root.get("Shared Hit Blocks", 0), read=root.get("Shared Read Blocks", 0),
             plan=root)


def actor(name, management=False):
    user = User.objects.create_user(username=name)
    perms = Permission.objects.filter(content_type__app_label="tasks",
                                      codename__in=("view_task", "add_task", "change_task") if management
                                      else ("view_task", "add_task"))
    user.user_permissions.add(*perms, *Permission.objects.filter(
        content_type__app_label="documents", codename__in=("view_document", "add_document", "change_document"),
    ))
    return user


def seed(start, end, candidates, long_history, owner, employees, dirs, org, kind):
    hot = None
    hot_doc = None
    for offset in range(start, end, 1000):
        tasks = []
        documents = []
        for i in range(offset, min(offset + 1000, end)):
            status = (TaskStatus.NEW, TaskStatus.IN_PROGRESS, TaskStatus.WAITING,
                      TaskStatus.COMPLETED, TaskStatus.CANCELLED)[i % 5]
            candidate = i - start < candidates
            if candidate:
                status = TaskStatus.WAITING if i % 2 else TaskStatus.IN_PROGRESS
            assignee = None if status == TaskStatus.NEW and i % 2 else employees[i % len(employees)]
            if i == start:
                assignee = owner
            waiting = status == TaskStatus.WAITING
            due = NOW - timedelta(hours=1) if candidate else NOW + timedelta(days=10)
            created = NOW - timedelta(days=i % 90)
            tasks.append(Task(
                title=f"PERF {'rare-marker' if i % 101 == 0 else 'операция'} {i}",
                description="Синтетическое основание " * 4, direction=dirs[i % len(dirs)],
                additional_direction=dirs[(i + 1) % len(dirs)] if i % 3 == 0 else None,
                status=status, assignee=assignee, created_by=owner, created_at=created,
                due_at=due, wait_until=due if waiting else None, wait_reason="Ответ" if waiting else "",
                priority=3 if candidate and i % 2 else 1 + i % 2,
                registration_key=uuid4(), deleted_at=NOW if i % 29 == 0 and not candidate else None,
                period_start=created.date(), period_end=created.date(),
            ))
            documents.append(Document(
                title=f"PERF {'rare-marker' if i % 101 == 0 else 'оригинал'} {i}", document_type=kind,
                direction=dirs[i % len(dirs)], organization_scope="organizations",
                document_date=created.date(), registered_by=owner, registered_at=created,
                original_filename=f"perf-{i}.txt", sha256=f"{i + 1000000:064x}", size_bytes=1024,
                relative_path=f"PERF/{i % 10:02}/2026/{i % 12 + 1:02}/perf-{i}.txt", is_deleted=i % 37 == 0,
            ))
        with transaction.atomic():
            Task.objects.bulk_create(tasks, batch_size=1000)
            Document.objects.bulk_create(documents, batch_size=1000)
            TaskOrganization.objects.bulk_create([TaskOrganization(task=t, organization=org) for t in tasks])
            DocumentOrganization.objects.bulk_create([
                DocumentOrganization(document=d, organization=org) for d in documents
            ])
            TaskDocument.objects.bulk_create([
                TaskDocument(task=t, document=d, role="result") for t, d in zip(tasks, documents, strict=True)
            ])
            TaskEvent.objects.bulk_create([
                TaskEvent(task=t, actor=owner, kind="registered", created_at=t.created_at,
                          next_assignee=t.assignee, details={
                              "status": t.status, "due_at": t.due_at.isoformat(),
                              "wait_until": t.wait_until.isoformat() if t.wait_until else None,
                          }) for t in tasks
            ])
            TaskEvent.objects.bulk_create([
                TaskEvent(task=t, actor=owner, kind="completed", text="Готово", created_at=NOW)
                for t in tasks if t.status == TaskStatus.COMPLETED
            ])
            comments = TaskEvent.objects.bulk_create([
                TaskEvent(task=t, actor=employees[0], kind="comment", text="Проверено", created_at=NOW)
                for t in tasks
            ])
            Notification.objects.bulk_create([
                Notification(recipient=owner, event=e, kind="event", read_at=NOW if i % 3 else None)
                for i, e in enumerate(comments)
            ])
            DocumentEvent.objects.bulk_create([
                DocumentEvent(document=d, actor=owner, kind="registered") for d in documents
            ])
            DocumentRegistration.objects.bulk_create([
                DocumentRegistration(id=uuid4(), relative_path=d.relative_path, document=d,
                                     payload={"sha256": d.sha256}) for d in documents
            ])
            DocumentRegistration.objects.bulk_create([
                DocumentRegistration(id=uuid4(), relative_path=f"PERF/pending/{d.pk}.txt",
                                     payload={"sha256": f"{d.pk + 9000000:064x}"})
                for d in documents[::50]
            ])
        if hot is None:
            hot, hot_doc = tasks[0], documents[1]
    with transaction.atomic():
        if P2_ONLY:
            # Add a waiting long-history counterpart and a proven appointment
            # before the comment tail. Same Tasks and current obligations.
            waiting = Task.objects.get(pk=hot.pk + 1)
            assert waiting.status == TaskStatus.WAITING
            issuer = User.objects.get(username="perf-manager-1")
            TaskEvent.objects.create(task=hot, actor=issuer, kind="assigned", text="Поручение",
                                     next_assignee=hot.assignee, details={"assigned_by_management": True})
            TaskEvent.objects.bulk_create([
                TaskEvent(task=waiting, actor=owner, kind="comment", text=f"Контроль {i}")
                for i in range(long_history)
            ], batch_size=1000)
        TaskEvent.objects.bulk_create([
            TaskEvent(task=hot, actor=owner, kind="comment", text=f"История {i}")
            for i in range(long_history)
        ], batch_size=1000)
        DocumentEvent.objects.bulk_create([
            DocumentEvent(document=hot_doc, actor=owner, kind="reclassified")
            for _ in range(long_history)
        ], batch_size=1000)
        links = list(Document.objects.filter(relative_path__startswith="PERF/", is_deleted=False)
                     .exclude(pk__in=hot.document_links.values("document_id")).order_by("pk")[:min(long_history, 1500)])
        TaskDocument.objects.bulk_create([
            TaskDocument(task=hot, document=d, role="result") for d in links
        ], batch_size=1000)
        TaskDocument.objects.bulk_create([
            TaskDocument(task=t, document=hot_doc, role="material")
            for t in Task.objects.filter(title__startswith="PERF ").exclude(pk=hot.pk).order_by("pk")[:min(long_history, 1500)]
        ], batch_size=1000)
    with connection.cursor() as cursor:
        cursor.execute("ANALYZE")
    return hot, hot_doc


def http(profile, client, name, url, query=None):
    def request():
        response = client.get(url, query or {})
        assert response.status_code == 200, (name, response.status_code)
        return response
    response, meter, first = measure(request)
    samples = [measure(request)[2] for _ in range(3)]
    emit("HTTP", profile=profile, route=name, first_ms=round(first, 3),
         warm_ms=round(statistics.median(samples), 3), sql=meter.count,
         sql_ms=round(meter.sql_ms, 3), html=len(response.content), groups=meter.types)
    if name in {"tasks", "task_deep", "documents", "doc_deep", "task_card", "doc_card", "summary", "notifications", "archive_leaf"}:
        tracemalloc.start()
        request()
        _, peak = tracemalloc.get_traced_memory()
        tracemalloc.stop()
        emit("MEMORY", profile=profile, route=name, python_peak_bytes=peak,
             process_highwater_kib=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss)
    plans(profile, name, meter)


def temporal(profile, label):
    errors = []
    counts, meter, elapsed = measure(lambda: sync_time_notifications(NOW, report=errors.append))
    assert not errors, errors[:5]
    emit("TIME", profile=profile, run=label, counts=counts, sql=meter.count,
         elapsed_ms=round(elapsed, 3), sql_ms=round(meter.sql_ms, 3), groups=meter.types)
    if label == "repeat":
        plans(profile, "time_repeat", meter)
    return counts


# Exact pre-P1 deliver_time from 969e542dd48ec1a18f86e89d52f06ae465740ecb.
# Only the name differs. Diagnostic baseline, never imported by the application.
def deliver_time_before_p1(anchor_id, kind, personal_id, managers, now, counts):
    recipients = set(managers)
    if personal_id is not None:
        recipients.add(personal_id)
    for recipient_id in sorted(recipients):
        management_only = recipient_id != personal_id
        notice, created = Notification.objects.get_or_create(
            recipient_id=recipient_id, event_id=anchor_id, kind=kind,
            defaults={"management_only": management_only, "created_at": now},
        )
        counts["created" if created else "existing"] += 1
        if not created and notice.management_only and not management_only:
            Notification.objects.filter(pk=notice.pk).update(management_only=False)
            counts["promoted"] += 1


def p1_snapshot():
    return list(Notification.objects.filter(
        kind__in=("due_soon", "overdue", "wait_due"),
    ).order_by("recipient_id", "event_id", "kind").values_list(
        "recipient_id", "event_id", "kind", "management_only", "created_at", "read_at",
    ))


def p1_compare(label, *, readonly=False):
    before = p1_snapshot()

    def variant(name, original):
        if readonly:
            with patch("tasks.notification_times.deliver_time", new=original):
                counts = temporal("stress", f"p1_{label}_{name}")
            return counts, p1_snapshot()
        # Same transaction depth for both variants; rollback outside measurement.
        with transaction.atomic():
            with patch("tasks.notification_times.deliver_time", new=original):
                counts = temporal("stress", f"p1_{label}_{name}")
            facts = p1_snapshot()
            transaction.set_rollback(True)
        assert p1_snapshot() == before
        return counts, facts

    baseline_result = variant("before", deliver_time_before_p1)
    current_result = variant("after", deliver_time)
    assert baseline_result == current_result
    counts, facts = current_result
    if readonly:
        assert counts["created"] == 0 and counts["promoted"] == 0 and facts == before
    elif label == "first":
        assert counts["created"] > 0 and counts["existing"] == 0
    else:
        assert counts["created"] > 0 and counts["existing"] > 0
    emit("P1_EQUAL", stage=label, counts=counts, facts=len(facts),
         initial_facts=len(before), outer_transaction=not readonly)


def p1_first_and_mixed():
    # Only the guarded disposable migrator lab: remove temporal facts in a
    # rolled-back fixture transaction to replay first delivery on identical tasks.
    before = p1_snapshot()
    with transaction.atomic():
        Notification.objects.filter(kind__in=("due_soon", "overdue", "wait_due")).delete()
        p1_compare("first")
        transaction.set_rollback(True)
    assert p1_snapshot() == before
    p1_compare("mixed")


def anchor_probe(profile, task, label):
    with transaction.atomic():
        locked = Task.objects.select_for_update().get(pk=task.pk)
        result, meter, elapsed = measure(lambda: due_anchor(locked))
        assert result is not None
        samples = [measure(lambda: due_anchor(locked))[2] for _ in range(5)]
        emit("ANCHOR", profile=profile, route=label, events=locked.events.count(), sql=meter.count,
             first_ms=round(elapsed, 3), warm_ms=round(statistics.median(samples), 3))
        plans(profile, label, meter)


def concurrent_probe():
    barrier = Barrier(2)

    def run():
        close_old_connections()
        try:
            barrier.wait(timeout=15)
            errors = []
            counts, meter, elapsed = measure(lambda: sync_time_notifications(NOW, report=errors.append))
            assert not errors
            return {"counts": counts, "sql": meter.count, "ms": round(elapsed, 3)}
        finally:
            connections.close_all()

    started = perf_counter()
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: run(), range(2)))
    assert all(r["counts"]["created"] == 0 for r in results)
    emit("CONCURRENT", workers=results, wall_ms=round((perf_counter() - started) * 1000, 3))



# Exact pre-P3 implementation at 863cf33d995cfd10e764311d02c3569c783b273c.
# Only the function name differs; application predicates remain shared.
def management_summary_before_p3(now, *, period=None):
    """Пять предметных запросов; в Python объединяются только агрегаты направлений."""
    opened = Task.objects.filter(OPEN_TASKS)
    current = opened.aggregate(
        opened=Count("pk"),
        new=Count("pk", filter=Q(status=TaskStatus.NEW)),
        in_progress=Count("pk", filter=Q(status=TaskStatus.IN_PROGRESS)),
        waiting=Count("pk", filter=Q(status=TaskStatus.WAITING)),
        overdue=Count("pk", filter=overdue_filter(now)),
        wait_due=Count("pk", filter=wait_due_filter(now)),
        critical=Count("pk", filter=Q(priority=TaskPriority.CRITICAL)),
        unassigned=Count("pk", filter=Q(assignee__isnull=True)),
    )
    movement = None
    if period is not None:
        movement = Task.objects.filter(deleted_at__isnull=True).aggregate(
            registered=Count("pk", filter=registered_filter(*period)),
            completed=Count("pk", filter=completed_filter(*period)),
        )
    assignees = list(opened.values("assignee_id", "assignee__username", "assignee__is_active")
                     .annotate(count=Count("pk")).order_by("assignee__username", "assignee_id"))
    directions = {}
    for field in ("direction", "additional_direction"):
        rows = (opened.exclude(**{f"{field}__isnull": True})
                .values(f"{field}_id", f"{field}__name", f"{field}__is_active")
                .annotate(count=Count("pk")).order_by())
        for row in rows:
            key = row[f"{field}_id"]
            item = directions.setdefault(key, {
                "id": key, "name": row[f"{field}__name"], "active": row[f"{field}__is_active"], "count": 0,
            })
            item["count"] += row["count"]
    return {
        "current": current, "movement": movement, "assignees": assignees,
        "directions": sorted(directions.values(), key=lambda item: (item["name"].casefold(), item["id"])),
    }



def p3_distribution(hot, owner):
    # Synthetic historical completions of currently open tasks, with repeats.
    # Preserve the existing dense completion day and add a sparse older day.
    ids = list(Task.objects.filter(pk__gte=hot.pk, status=TaskStatus.IN_PROGRESS)
               .order_by("pk").values_list("pk", flat=True))[::13]
    older = NOW - timedelta(days=7)
    TaskEvent.objects.bulk_create([
        TaskEvent(task_id=pk, actor=owner, kind=TaskEvent.Kind.COMPLETED, created_at=older, text="История")
        for pk in ids
        for _ in range(2)
    ], batch_size=1000)
    with connection.cursor() as cursor:
        cursor.execute("ANALYZE tasks_taskevent")
    emit("P3_DISTRIBUTION", added_unique=len(ids), added_events=2 * len(ids), older=older)


def p3_http_facts(response):
    assert response.status_code == 200
    # Django masks the same CSRF secret randomly on every render.
    html = re.sub(rb'(name="csrfmiddlewaretoken" value=")[^"]+(")', rb'\g<1>CSRF\g<2>', response.content)
    return (html, {key: response.context[key] for key in ("metrics", "movement", "assignees", "directions", "as_of")})


def p3_compare(profile, client):
    today = timezone.localdate(NOW)
    cases = (
        ("empty", (today + timedelta(days=1), today + timedelta(days=1))),
        ("dense", (today, today)),
        ("sparse", (today - timedelta(days=7), today - timedelta(days=7))),
        ("wide", (today - timedelta(days=100), today)),
        ("invalid", None),
    )
    variants = {"base": management_summary_before_p3, "candidate": management_summary}
    url = reverse("tasks:summary")
    budgets = {}
    for label, period in cases:
        query = dict(zip(("date_from", "date_to"), period, strict=True)) if period else {
            "date_from": "invalid", "date_to": today,
        }
        for layer in ("subject", "http"):
            def run(variant, layer=layer, period=period, query=query):
                fn = variants[variant]
                if layer == "subject":
                    return fn(NOW, period=period)
                with patch("tasks.views.management_summary", fn):
                    return client.get(url, query)

            def facts(result, layer=layer):
                return result if layer == "subject" else p3_http_facts(result)

            samples = {variant: [] for variant in variants}
            memory = {variant: [] for variant in variants}
            expected = facts(run("base"))
            assert expected == facts(run("candidate")), (profile, label, layer)
            for repeat in range(5):
                order = list(variants) if repeat % 2 == 0 else list(reversed(variants))
                for variant in order:
                    result, meter, elapsed = measure(lambda variant=variant: run(variant))
                    assert facts(result) == expected, (profile, label, layer, variant)
                    budget = (5 if variant == "base" else 6) if period else 4
                    if layer == "subject":
                        assert meter.count == budget, (profile, label, variant, meter.count)
                    samples[variant].append((elapsed, meter.sql_ms, meter.count))
                    if repeat == 0:
                        plans(profile, f"p3_{label}_{layer}_{variant}", meter)
            for variant in variants:
                for _ in range(3):
                    tracemalloc.start()
                    result = run(variant)
                    _, peak = tracemalloc.get_traced_memory()
                    tracemalloc.stop()
                    assert facts(result) == expected
                    memory[variant].append(peak)
                times, sql_times, counts = zip(*samples[variant], strict=True)
                assert len(set(counts)) == 1
                budgets[label, layer, variant] = counts[0]
                emit("P3_AB", profile=profile, period=label, layer=layer, variant=variant,
                     samples_ms=[round(value, 3) for value in times],
                     median_ms=round(statistics.median(times), 3),
                     sql_median_ms=round(statistics.median(sql_times), 3), sql=counts[0],
                     memory_peaks=memory[variant], memory_median=statistics.median(memory[variant]),
                     process_highwater_kib=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss,
                     result=expected if layer == "subject" else {
                         "html_bytes": len(expected[0]), "html_sha256": hashlib.sha256(expected[0]).hexdigest(),
                     })
            delta = samples["candidate"][0][2] - samples["base"][0][2]
            assert delta == (1 if period else 0), (profile, label, layer, delta)
            emit("P3_EQUAL", profile=profile, period=label, layer=layer, equal=True, sql_delta=delta)
    return budgets

def movement_probe(owner):
    period = (NOW.date().replace(day=1), NOW.date())
    result, meter, elapsed = measure(lambda: management_summary(NOW, period=period))
    emit("AB_MOVEMENT", variant="current_summary", sql=meter.count, ms=round(elapsed, 3),
         counts=result["movement"])
    plans("stress", "ab_summary", meter)

    def alternative():
        return {
            "registered": Task.objects.filter(registered_filter(*period)).count(),
            "completed": Task.objects.filter(completed_filter(*period)).count(),
        }

    movement, meter, elapsed = measure(alternative)
    assert movement == result["movement"]
    emit("AB_MOVEMENT", variant="separate_exists_where", sql=meter.count, ms=round(elapsed, 3), counts=movement)
    plans("stress", "ab_movement_where", meter)
    assert owner.is_active


def index_probe(owner, reader, client):
    # Все DDL только в откатываемой транзакции. Никаких постоянных индексов.
    def sample(label, fn):
        result, meter, elapsed = measure(fn)
        samples = [measure(fn)[2] for _ in range(3)]
        emit("AB_INDEX", variant=label, sql=meter.count, first_ms=round(elapsed, 3),
             warm_ms=round(statistics.median(samples), 3))
        plans("stress", label, meter)
        return result

    def unread(user):
        return available_notifications(user).filter(read_at__isnull=True).count()

    def inbox():
        return list(available_notifications(owner).select_related("event__task")[:25])

    def document_page():
        response = client.get(reverse("documents:index"))
        assert response.status_code == 200
        return len(response.content)

    def folder_page():
        response = client.get(reverse("documents:archive"), {"path": "PERF/01/2026/02"})
        assert response.status_code == 200
        return len(response.content)

    for user in (owner, reader):
        user.has_perm("tasks.view_task")
    for label, ddl, fn in (
        ("unread_heavy", "CREATE INDEX perf_probe_unread ON tasks_notification (recipient_id, event_id) WHERE read_at IS NULL", lambda: unread(owner)),
        ("unread_light", "CREATE INDEX perf_probe_unread ON tasks_notification (recipient_id, event_id) WHERE read_at IS NULL", lambda: unread(reader)),
        ("inbox_order", "CREATE INDEX perf_probe_order ON tasks_notification (recipient_id, created_at DESC, id DESC)", inbox),
        ("document_order", "CREATE INDEX perf_probe_doc_order ON documents_document (registered_at DESC, id DESC) WHERE NOT is_deleted", document_page),
        ("archive_prefix", "CREATE INDEX perf_probe_prefix ON documents_document (relative_path varchar_pattern_ops) WHERE NOT is_deleted", folder_page),
    ):
        before = sample(label + "_before", fn)
        with transaction.atomic():
            with connection.cursor() as cursor:
                cursor.execute(ddl)
            after = sample(label + "_probe", fn)
            assert before == after
            transaction.set_rollback(True)
        with connection.cursor() as cursor:
            cursor.execute("SELECT count(*) FROM pg_indexes WHERE indexname LIKE 'perf_probe_%%'")
            assert cursor.fetchone()[0] == 0


P2_INDEX = "tasks_event_task_pk_idx"
P2_RELEVANT_INDEX = "tasks_event_anchor_idx"
P2_KINDS = ("registered", "edited", "reopened", "waiting", "resumed", "completed", "cancelled", "assigned")


# Exact pre-P2 anchors from 8e5ff117b2fe7f2a05008e7c29e1141f2fb5df36.
# Only names differ; current implementation is imported from Tasks.
def due_anchor_before_p2(task):
    source = task.events.filter(
        Q(kind=Kind.REGISTERED) | Q(kind=Kind.EDITED, details__differences__has_key="due_at")
    ).first()
    if source is None:
        return None
    value = (source.details.get("differences", {}).get("due_at", {}).get("after")
             if source.kind == Kind.EDITED else source.details.get("due_at"))
    if not matches_instant(value, task.due_at):
        return None
    reopened = task.events.filter(kind=Kind.REOPENED, pk__gt=source.pk).values_list("pk", flat=True).first()
    return reopened or source.pk


def wait_anchor_before_p2(task):
    starts = Q(kind=Kind.REGISTERED, details__status=TaskStatus.WAITING) | Q(kind=Kind.WAITING)
    exits = (Kind.RESUMED, Kind.COMPLETED, Kind.CANCELLED, Kind.REOPENED)
    latest = task.events.filter(starts | Q(kind__in=exits)).first()
    if latest is None or latest.kind in exits or not matches_instant(latest.details.get("wait_until"), task.wait_until):
        return None
    anchor = task.events.filter(
        Q(kind=Kind.REGISTERED, details__status=TaskStatus.WAITING)
        | (Q(kind=Kind.WAITING) & (
            Q(details__previous_wait_until__isnull=True)
            | ~Q(details__previous_wait_until=F("details__wait_until"))
        ))
    ).first()
    if anchor is None or not matches_instant(anchor.details.get("wait_until"), task.wait_until):
        return None
    if task.events.filter(kind__in=exits, pk__gt=anchor.pk).exists():
        return None
    return anchor.pk


def p2_index_inventory(profile, variant):
    with connection.cursor() as cursor:
        cursor.execute("""
            SELECT indexname, indexdef, pg_relation_size(indexname::regclass)
            FROM pg_indexes WHERE schemaname = 'public' AND tablename = 'tasks_taskevent'
            ORDER BY indexname
        """)
        rows = cursor.fetchall()
    emit("P2_INDEXES", profile=profile, variant=variant, indexes=rows)
    return {name: definition for name, definition, _ in rows}


def p2_read(profile, variant, label, fn):
    result, meter, first = measure(fn)
    warm = [measure(fn)[2] for _ in range(3)]
    emit("P2_READ", profile=profile, variant=variant, route=label, result=result,
         sql=meter.count, first_ms=round(first, 3), warm_ms=round(statistics.median(warm), 3))
    plans(profile, f"p2_{variant}_{label}", meter)
    return result


def p2_reads(profile, variant, hot, due_fn=due_anchor, wait_fn=wait_anchor):
    old = Task.objects.filter(title__startswith="PERF ", status=TaskStatus.IN_PROGRESS,
                              due_at__lt=NOW).order_by("pk").first()
    old_wait = Task.objects.filter(title__startswith="PERF ", status=TaskStatus.WAITING,
                                   wait_until__lte=NOW).order_by("pk").first()
    results = {}
    for label, task, anchor in (
        ("due_long", hot, due_fn), ("due_old", old, due_fn),
        ("wait_long", Task.objects.get(pk=hot.pk + 1), wait_fn), ("wait_old", old_wait, wait_fn),
    ):
        locked = Task.objects.select_for_update().get(pk=task.pk)
        expected = locked.events.get(kind=TaskEvent.Kind.REGISTERED).pk
        actual = p2_read(profile, variant, label, lambda locked=locked, anchor=anchor: anchor(locked))
        assert actual == expected, (label, actual, expected)
        results[label] = actual
        emit("P2_HISTORY", profile=profile, route=label, task=task.pk, events=locked.events.count())

    def page(offset):
        return [event.pk for event in hot.events.select_related(
            "actor", "previous_assignee", "next_assignee",
        )[offset:offset + 25]]

    for offset in (0, min(250, hot.events.count() - 25)):
        results[f"history_{offset}"] = p2_read(
            profile, variant, f"history_{offset}", lambda offset=offset: page(offset),
        )
    results["history_old_count"] = p2_read(profile, variant, "history_old_count", old.events.count)
    results["history_old_0"] = p2_read(profile, variant, "history_old_0", lambda: [
        event.pk for event in old.events.select_related("actor", "previous_assignee", "next_assignee")[:25]
    ])
    for label, task in (("issuer", hot), ("issuer_old", old)):
        results[label] = p2_read(profile, variant, label, lambda task=task: task.events.filter(
            kind=TaskEvent.Kind.ASSIGNED, details__assigned_by_management=True,
        ).values_list("actor_id", flat=True).first())
        assert results[label] == User.objects.get(username="perf-manager-1").pk
    return results


def p2_insert(profile, variant, owner):
    # Both excluded COMMENT and included EDITED: native single-row ORM
    # INSERT, 400 rows each, same payload/transaction depth. Rollback
    # excludes commit/fsync overhead; no permanent event modifications.
    ids = list(Task.objects.filter(title__startswith="PERF ").order_by("pk").values_list("pk", flat=True)[:400])
    for kind in (TaskEvent.Kind.COMMENT, TaskEvent.Kind.EDITED):
        times = []
        sql_times = []
        details = {"differences": {"due_at": {"before": NOW.isoformat(), "after": (
            NOW + timedelta(hours=1)
        ).isoformat()}}} if kind == TaskEvent.Kind.EDITED else {}
        for _ in range(3):
            with transaction.atomic():
                def insert(kind=kind, details=details):
                    for pk in ids:
                        TaskEvent.objects.create(task_id=pk, actor=owner, kind=kind, details=details,
                                                 text="P2 write probe", created_at=NOW)
                _, meter, elapsed = measure(insert)
                assert meter.count == len(ids)
                times.append(elapsed)
                sql_times.append(meter.sql_ms)
                transaction.set_rollback(True)
        emit("P2_WRITE", profile=profile, variant=variant, event_kind=kind, rows=len(ids), trials=3,
             wall_ms=[round(value, 3) for value in times], median_ms=round(statistics.median(times), 3),
             sql_ms=round(statistics.median(sql_times), 3))


def p2_command(profile, variant):
    before = p1_snapshot()
    with transaction.atomic():
        Notification.objects.filter(kind__in=("due_soon", "overdue", "wait_due")).delete()
        first = temporal(profile, f"p2_{variant}_first")
        first_facts = p1_snapshot()
        assert first["existing"] == 0
        transaction.set_rollback(True)
    assert p1_snapshot() == before
    with transaction.atomic():
        mixed = temporal(profile, f"p2_{variant}_mixed")
        mixed_facts = p1_snapshot()
        repeat = temporal(profile, f"p2_{variant}_repeat")
        assert mixed["existing"] > 0 and mixed["created"] > 0
        assert repeat["created"] == repeat["promoted"] == 0
        assert p1_snapshot() == mixed_facts
        transaction.set_rollback(True)
    assert p1_snapshot() == before
    return first, first_facts, mixed, mixed_facts, repeat


def p2_ddl(name):
    if name == P2_INDEX:
        return f"CREATE INDEX {name} ON tasks_taskevent (task_id, id)"
    kinds = ", ".join(f"'{kind}'" for kind in P2_KINDS)
    return f"CREATE INDEX {name} ON tasks_taskevent (task_id, id) WHERE kind IN ({kinds})"


def p2_compare(profile, hot, owner):
    initial = p2_index_inventory(profile, "initial")
    installed = [name for name in (P2_INDEX, P2_RELEVANT_INDEX) if name in initial]
    assert installed == [P2_RELEVANT_INDEX], installed

    def sample(variant, name=None):
        due_fn, wait_fn = ((due_anchor, wait_anchor) if name in installed else
                           (due_anchor_before_p2, wait_anchor_before_p2))
        results = p2_reads(profile, variant, hot, due_fn, wait_fn)
        p2_insert(profile, variant, owner)
        command = None
        if profile == "stress" and (name is None or name in installed):
            with patch.multiple("tasks.notification_times", due_anchor=due_fn, wait_anchor=wait_fn):
                command = p2_command(profile, variant)
        return results, command

    # Drop only the chosen performance index in the baseline probe if present.
    # Both variants at equal transaction depth; all DDL rolled back.
    with transaction.atomic():
        for name in installed:
            with connection.cursor() as cursor:
                cursor.execute(f"DROP INDEX public.{name}")
        before = sample("base")
        transaction.set_rollback(True)
    for variant, name in (("composite", P2_INDEX), ("relevant", P2_RELEVANT_INDEX)):
        with transaction.atomic():
            if name not in installed:
                with connection.cursor() as cursor:
                    for current in installed:
                        cursor.execute(f"DROP INDEX public.{current}")
                    started = perf_counter()
                    cursor.execute(p2_ddl(name))
                    elapsed = (perf_counter() - started) * 1000
                    cursor.execute("SELECT pg_relation_size(%s::regclass)", [name])
                    size = cursor.fetchone()[0]
                emit("P2_BUILD", profile=profile, variant=variant, ms=round(elapsed, 3), bytes=size)
            p2_index_inventory(profile, variant)
            after = sample(variant, name)
            transaction.set_rollback(True)
        assert before[0] == after[0]
        if after[1] is not None:
            assert before[1] == after[1]
        emit("P2_EQUAL", profile=profile, variant=variant, installed=name in installed,
             anchor_and_history=True, command=after[1] is not None)
    assert set(p2_index_inventory(profile, "restored")) == set(initial)


def p2_semantics(owner, direction):
    # Independent semantic fixtures, created once with real commands. Keep
    # their exact PKs unchanged across plans; rollback each delivery and DDL.
    now = NOW + timedelta(days=3)
    with transaction.atomic():
        cases = build_anchor_cases(owner, direction, now)
        with connection.cursor() as cursor:
            cursor.execute("SET CONSTRAINTS ALL IMMEDIATE")
        initial = p2_index_inventory("contract", "initial")
        installed = [name for name in (P2_INDEX, P2_RELEVANT_INDEX) if name in initial]
        before = None
        assert installed == [P2_RELEVANT_INDEX], installed
        variants = [
            ("base", None, due_anchor_before_p2, wait_anchor_before_p2),
            ("composite", P2_INDEX, due_anchor_before_p2, wait_anchor_before_p2),
            ("relevant", P2_RELEVANT_INDEX, due_anchor, wait_anchor),
        ]
        for variant, name, due_fn, wait_fn in variants:
            with transaction.atomic():
                with connection.cursor() as cursor:
                    for current in installed:
                        if current != name:
                            cursor.execute(f"DROP INDEX public.{current}")
                    if name and name not in installed:
                        cursor.execute(p2_ddl(name))
                anchors = anchor_case_results(cases, due_fn=due_fn, wait_fn=wait_fn)
                errors = []
                with patch.multiple("tasks.notification_times", due_anchor=due_fn, wait_anchor=wait_fn):
                    counts = sync_time_notifications(now, report=errors.append)
                facts = anchor_case_facts(cases, owner)
                assert counts["created"] == 8 and counts["inconsistent"] == len(errors) == 4
                result = anchors, facts, counts, errors
                if before is None:
                    before = result
                else:
                    assert before == result
                emit("P2_CONTRACT", variant=variant, anchors=anchors, keys=facts, counts=counts)
                transaction.set_rollback(True)
        transaction.set_rollback(True)


def inventory():
    with connection.cursor() as cursor:
        cursor.execute("""
            SELECT tablename, indexname, indexdef, pg_relation_size(indexname::regclass)
            FROM pg_indexes WHERE schemaname = 'public'
            AND (tablename LIKE 'tasks_%%' OR tablename LIKE 'documents_%%')
            ORDER BY tablename, indexname
        """)
        for table, index, definition, size in cursor.fetchall():
            emit("INDEX", table=table, index=index, definition=definition, bytes=size)



def p5_indexes():
    with connection.cursor() as cursor:
        cursor.execute("""
            SELECT indexname, indexdef, pg_relation_size(indexname::regclass)
            FROM pg_indexes WHERE schemaname = 'public' AND tablename = 'tasks_notification'
            ORDER BY indexname
        """)
        return cursor.fetchall()


def p5_ddl(create):
    started = perf_counter()
    with connection.cursor() as cursor:
        if create:
            cursor.execute(f"CREATE INDEX {P5_INDEX} ON tasks_notification "
                           "(recipient_id, created_at DESC, id DESC)")
        else:
            cursor.execute(f"DROP INDEX public.{P5_INDEX}")
    return round((perf_counter() - started) * 1000, 3)


def p5_read(profile, variant, label, fn, facts):
    expected = facts(fn())
    times, sql_times, counts, peaks = [], [], [], []
    for trial in range(5):
        result, meter, elapsed = measure(fn)
        assert facts(result) == expected
        if trial == 0:
            plans(profile, f"p5_{variant}_{label}", meter)
        times.append(round(elapsed, 3))
        sql_times.append(round(meter.sql_ms, 3))
        counts.append(meter.count)
    for _ in range(3):
        tracemalloc.start()
        result = fn()
        _, peak = tracemalloc.get_traced_memory()
        tracemalloc.stop()
        assert facts(result) == expected
        peaks.append(peak)
    assert len(set(counts)) == 1
    emit("P5_READ", profile=profile, variant=variant, route=label, samples_ms=times,
         median_ms=statistics.median(times), sql_median_ms=statistics.median(sql_times),
         sql=counts[0], memory_peaks=peaks, memory_median=statistics.median(peaks),
         result=expected)
    return expected, counts[0]


def p5_visibility(owner, restricted, light, hot, start, end):
    # Equal created_at across the entire synthetic journal; mixed read states.
    events = list(TaskEvent.objects.filter(kind=Kind.COMMENT, task__title__startswith="PERF ", text="Проверено")
                  .order_by("pk").values_list("pk", flat=True)[start:end])
    assert len(events) == end - start
    for offset in range(0, len(events), 1000):
        Notification.objects.filter(recipient=owner, event_id__in=events[offset:offset+1000]).update(created_at=NOW)
    Notification.objects.bulk_create([
        Notification(recipient=restricted, event_id=pk, kind="overdue",
                     management_only=i % 5 != 0, created_at=NOW, read_at=NOW if i % 3 else None)
        for i, pk in enumerate(events, start)
    ], batch_size=1000)
    # Document audience exclusion, independent of management-only exclusion.
    attachments = TaskEvent.objects.bulk_create([
        TaskEvent(task=hot, actor=owner, kind=Kind.DOCUMENT_ATTACHED, created_at=NOW)
        for _ in range(min(100, end - start))
    ])
    Notification.objects.bulk_create([
        Notification(recipient=restricted, event=event, kind="event", created_at=NOW)
        for event in attachments
    ])
    if start == 0:
        Notification.objects.bulk_create([
            Notification(recipient=light, event_id=pk, kind="event", created_at=NOW)
            for pk in events[:12]
        ])
    with connection.cursor() as cursor:
        cursor.execute("ANALYZE")


def p5_reads(profile, variant, users):
    results = {}
    for label, user in users:
        user = User.objects.get(pk=user.pk)
        user.has_perm("tasks.view_task")
        client = Client()
        client.force_login(user)
        total = available_notifications(user).count()
        raw = Notification.objects.filter(recipient=user).count()
        ordered = list(available_notifications(user).values_list("created_at", "pk"))
        assert ordered == sorted(ordered, reverse=True)
        expected = [pk for _, pk in ordered]
        assert len(expected) == len(set(expected)) == total
        results[f"{label}_full_order"] = hashlib.sha256(json.dumps(expected).encode()).hexdigest()
        emit("P5_VISIBILITY", profile=profile, variant=variant, audience=label,
             raw=raw, visible=total, hidden=raw-total)
        results[f"{label}_count"] = p5_read(
            profile, variant, f"{label}_count", lambda user=user: available_notifications(user).count(),
            lambda result: result)
        results[f"{label}_unread"] = p5_read(
            profile, variant, f"{label}_unread",
            lambda user=user: available_notifications(user).filter(read_at__isnull=True).count(),
            lambda result: result)
        offsets = sorted({0, max(0, (total // 50) * 25), max(0, ((total - 1) // 25) * 25)})
        for offset in offsets:
            def page(user=user, offset=offset):
                return list(available_notifications(user).select_related("event__task")[offset:offset+25])

            def page_facts(items):
                return [(item.pk, item.read_at) for item in items]

            key = f"{label}_{offset}"
            results[key] = p5_read(profile, variant, key, page, page_facts)
            assert [pk for pk, _ in results[key][0]] == expected[offset:offset+25]

            def request(client=client, offset=offset):
                response = client.get(reverse("tasks:notifications"), {"page": offset//25+1})
                assert response.status_code == 200
                return response

            def http_facts(response):
                page = response.context["page"]
                html = re.sub(rb'(name="csrfmiddlewaretoken" value=")[^"]+(")', rb'\g<1>CSRF\g<2>',
                              response.content)
                return (page_facts(page), page.paginator.count,
                        response.context["unread_notifications"], hashlib.sha256(html).hexdigest())

            results[f"{key}_http"] = p5_read(profile, variant, f"{key}_http", request, http_facts)
            assert results[f"{key}_http"][0][0] == results[key][0]
        assert list(available_notifications(user).values_list("pk", flat=True)) == expected
    return results


class P5WriteMeter(Measure):
    def __init__(self):
        super().__init__()
        self.write_ms = Counter()
        self.write_count = Counter()

    def __call__(self, execute, sql, params, many, context):
        started = perf_counter()
        try:
            return super().__call__(execute, sql, params, many, context)
        finally:
            verb = sql.split(None, 1)[0].upper()
            if verb in ("INSERT", "UPDATE", "DELETE"):
                self.write_ms[verb] += (perf_counter() - started) * 1000
                self.write_count[verb] += 1


def p5_write(profile, variant, label, fn, cleanup, *, outer=True, trials=3):
    results, rows = [], []
    for _ in range(trials):
        meter = P5WriteMeter()
        commits = []
        real_commit = connection.commit

        def commit(real_commit=real_commit, commits=commits):
            started = perf_counter()
            try:
                return real_commit()
            finally:
                commits.append((perf_counter() - started) * 1000)

        started = perf_counter()
        with patch.object(connection, "commit", side_effect=commit), connection.execute_wrapper(meter):
            if outer:
                with transaction.atomic():
                    result = fn()
            else:
                result = fn()
        elapsed = (perf_counter() - started) * 1000
        results.append(result)
        rows.append({"wall_ms": round(elapsed, 3), "sql": meter.count,
                     "sql_ms": round(meter.sql_ms, 3), "write_count": meter.write_count,
                     "write_ms": {key: round(value, 3) for key, value in meter.write_ms.items()},
                     "commits": len(commits), "commit_ms": round(sum(commits), 3)})
        cleanup()
    assert all(result == results[0] for result in results)
    assert len({row["sql"] for row in rows}) == 1
    emit("P5_WRITE", profile=profile, variant=variant, route=label, samples=rows,
         median_ms=statistics.median(row["wall_ms"] for row in rows),
         median_commit_ms=statistics.median(row["commit_ms"] for row in rows), result=results[0])
    return results[0], rows[0]["sql"]


def p5_writes(profile, variant, owner, hot, light, event):
    results = {}
    # Use an event whose actor differs from the recipient, and avoid the seeded owner fact.
    def single():
        deliver_event(event)
        return Notification.objects.filter(event=event, recipient=owner, kind="event").count()

    results["single"] = p5_write(profile, variant, "single", single,
                                 lambda: Notification.objects.filter(event=event).delete())
    assert results["single"][0] == 1
    anchor = hot.events.get(kind=Kind.REGISTERED)
    notice, _ = Notification.objects.get_or_create(
        recipient=owner, event=anchor, kind="overdue",
        defaults={"management_only": True, "created_at": NOW, "read_at": NOW},
    )
    def promote():
        counts = Counter(created=0, existing=0, promoted=0)
        deliver_time(anchor.pk, Notification.Kind.OVERDUE, owner.pk, [owner.pk], NOW, counts)
        notice.refresh_from_db()
        assert not notice.management_only and notice.read_at == NOW
        return dict(counts)

    results["promotion"] = p5_write(profile, variant, "promotion", promote,
                                     lambda: Notification.objects.filter(pk=notice.pk).update(management_only=True))
    notice.delete()
    assert results["promotion"][0]["promoted"] == 1
    client = Client()
    client.force_login(owner)
    unread = available_notifications(owner).filter(read_at__isnull=True)
    ids = list(unread.values_list("pk", flat=True))
    def mark_one():
        response = client.post(reverse("tasks:notification_read", args=[ids[0]]))
        assert response.status_code == 302
        return Notification.objects.filter(pk=ids[0], read_at__isnull=False).count()

    def mark_all():
        response = client.post(reverse("tasks:notifications_read_all"))
        assert response.status_code == 302
        return unread.count()

    results["read_one"] = p5_write(profile, variant, "read_one", mark_one,
                                    lambda: Notification.objects.filter(pk=ids[0]).update(read_at=None))
    def restore_read():
        for offset in range(0, len(ids), 1000):
            Notification.objects.filter(pk__in=ids[offset:offset+1000]).update(read_at=None)

    results["read_all"] = p5_write(profile, variant, "read_all", mark_all, restore_read)
    assert results["read_all"][0] == 0
    assert unread.count() == len(ids)
    if profile == "stress":
        temporal_notices = Notification.objects.filter(kind__in=("due_soon", "overdue", "wait_due")).exclude(
            recipient_id=light.pk)
        # Restrict cleanup to facts created by this command, not the visibility fixture.
        before = set(temporal_notices.values_list("pk", flat=True))
        def sync():
            errors = []
            counts = sync_time_notifications(NOW, report=errors.append)
            assert not errors, errors[:5]
            return dict(counts)

        def cleanup():
            created = [pk for pk in temporal_notices.values_list("pk", flat=True) if pk not in before]
            Notification.objects.filter(pk__in=created).delete()

        results["first"] = p5_write(profile, variant, "first", sync, cleanup, outer=False)
        sync()
        results["repeat"] = p5_write(profile, variant, "repeat", sync, lambda: None, outer=False)
        assert results["repeat"][0]["created"] == results["repeat"][0]["promoted"] == 0
        concurrent_probe()
        cleanup()
    return results


def p5_compare(profile, owner, restricted, light, hot):
    original = p5_indexes()
    installed = any(row[0] == P5_INDEX for row in original)
    if installed:
        p5_ddl(False)
    try:
        # Both variants use real commits, not rollback-only timing. No index
        # forcing. Read fixtures restored between write samples.
        users = (("heavy", owner), ("restricted", restricted), ("light", light))
        event = TaskEvent.objects.create(task=hot, actor=light, kind=Kind.COMMENT, text="P5 delivery")
        before = p5_reads(profile, "base", users)
        elapsed = p5_ddl(True)
        indexes = p5_indexes()
        emit("P5_BUILD", profile=profile, ms=elapsed, indexes=indexes)
        after = p5_reads(profile, "candidate", users)
        assert before == after, (profile, "read mismatch")
        p5_ddl(False)
        before_write = p5_writes(profile, "base", owner, hot, light, event)
        with connection.cursor() as cursor:
            cursor.execute("VACUUM (ANALYZE) tasks_notification")
        p5_ddl(True)
        after_write = p5_writes(profile, "candidate", owner, hot, light, event)
        assert before_write == after_write, (profile, "write mismatch")
        emit("P5_EQUAL", profile=profile, reads=len(before), writes=before_write, equal=True)
    finally:
        if any(row[0] == P5_INDEX for row in p5_indexes()):
            p5_ddl(False)
        if installed:
            p5_ddl(True)
    assert [(row[0], row[1]) for row in p5_indexes()] == [(row[0], row[1]) for row in original]


def database_profiles():
    owner = actor("perf-manager-0", True)
    employees = [actor(f"perf-worker-{i}") for i in range(12)]
    dirs = [Direction.objects.create(code=f"perf_{i}", name=f"PERF {i}") for i in range(10)]
    org = Organization.objects.create(name="PERF организация", external_id="perf-org")
    kind = DocumentType.objects.create(code="perf_meta", name="PERF метаданные")
    client = Client()
    client.force_login(owner)
    if P5_ONLY:
        restricted = actor("perf-p5-restricted")
        restricted.user_permissions.remove(Permission.objects.get(
            content_type__app_label="documents", codename="view_document"))
        light = actor("perf-p5-light")
    old_n = 0
    managers = 1
    p3_budgets = None
    for name, n, candidates, history, target_managers in (
        ("small", 1000, 10, 300, 2),
        ("medium", 30000, 100, 3000, 6),
        ("stress", 100000, 400, 10000, 12),
    ):
        for i in range(managers, target_managers):
            actor(f"perf-manager-{i}", True)
        managers = target_managers
        hot, hot_doc = seed(old_n, n, candidates, history, owner, employees, dirs, org, kind)
        if P5_ONLY:
            p5_visibility(owner, restricted, light, hot, old_n, n)
            p5_compare(name, owner, restricted, light, hot)
            old_n = n
            continue
        old_n = n
        emit("DATA", profile=name, tasks=Task.objects.count(), documents=Document.objects.count(),
             task_events=TaskEvent.objects.count(), document_events=DocumentEvent.objects.count(),
             links=TaskDocument.objects.count(), notices=Notification.objects.count(),
             registrations=DocumentRegistration.objects.count(),
             statuses=list(Task.objects.values("status").order_by("status").annotate(
                 count=Count("pk"))),
             hot_events=hot.events.count(), hot_links=hot.document_links.count(),
             hot_doc_events=hot_doc.events.count(), managers_added=managers,
             timestamp=NOW.isoformat())
        if P3_ONLY:
            p3_distribution(hot, owner)
            with patch("tasks.views.timezone.now", return_value=NOW):
                budgets = p3_compare(name, client)
            if p3_budgets is None:
                p3_budgets = budgets
            assert budgets == p3_budgets, (name, budgets, p3_budgets)
            continue
        if P2_ONLY:
            p2_compare(name, hot, owner)
        if not P1_ONLY and not P2_ONLY:
            for route, url, query in (
                ("tasks", reverse("tasks:index"), {}),
                ("tasks_search", reverse("tasks:index"), {"q": "rare-marker"}),
                ("tasks_direction", reverse("tasks:index"), {"direction": dirs[0].pk}),
                ("task_deep", reverse("tasks:index"), {"page": max(1, n // 50)}),
                ("home", reverse("home"), {}),
                ("flow", reverse("home"), {"scope": "flow"}),
                ("documents", reverse("documents:index"), {}),
                ("documents_search", reverse("documents:index"), {"q": "rare-marker"}),
                ("doc_deep", reverse("documents:index"), {"page": max(1, n // 50)}),
                ("archive_root", reverse("documents:archive"), {}),
                ("archive_leaf", reverse("documents:archive"), {"path": "PERF/01/2026/02"}),
                ("picker", reverse("task_document_pick", args=[hot.pk]), {"q": "rare-marker"}),
                ("task_card", reverse("tasks:detail", args=[hot.pk]), {"history": 5, "documents": 5}),
                ("doc_card", reverse("documents:detail", args=[hot_doc.pk]), {"history": 5, "tasks": 5}),
                ("summary", reverse("tasks:summary"), {}),
                ("notifications", reverse("tasks:notifications"), {}),
                ("notification_deep", reverse("tasks:notifications"), {"page": max(1, n // 50)}),
            ):
                http(name, client, route, url, query)
            request = RequestFactory().get("/")
            request.user = User.objects.get(pk=owner.pk)
            request.user.has_perm("tasks.view_task")  # isolate shell cost after ordinary Django auth
            result, meter, elapsed = measure(lambda request=request: notification_context(request))
            emit("SHELL", profile=name, sql=meter.count, elapsed_ms=round(elapsed, 3), unread=result["unread_notifications"])
            plans(name, "shell", meter)
            with transaction.atomic():
                _, meter, elapsed = measure(lambda: registration._check_duplicates("f" * 64, ()))
                emit("DUPLICATE", profile=name, sql=meter.count, elapsed_ms=round(elapsed, 3))
                plans(name, "duplicate", meter)
            short = Task.objects.filter(title__startswith="PERF ", status=TaskStatus.IN_PROGRESS, due_at__lt=NOW).exclude(pk=hot.pk).order_by("pk").first()
            anchor_probe(name, hot, "anchor_long")
            anchor_probe(name, short, "anchor_short")
        if name == "stress" and not P2_ONLY:
            p1_first_and_mixed()
        temporal(name, "first")
        repeat = temporal(name, "repeat")
        assert repeat["created"] == 0 and repeat["promoted"] == 0
        if name == "small":
            actor("perf-manager-extra", True)
            temporal(name, "extra_manager")
            repeat = temporal(name, "repeat_extra_manager")
            assert repeat["created"] == 0
            concurrent_probe()
        if name == "stress" and P2_ONLY:
            p2_semantics(owner, dirs[0])
        if name == "stress" and not P2_ONLY:
            p1_compare("repeat", readonly=True)
            if not P1_ONLY:
                movement_probe(owner)
                index_probe(owner, employees[0], client)
    inventory()



def p4_source(path):
    return subprocess.check_output(["git", "show", f"{P4_BASE}:{path}"], text=True)


def p4_baseline_module(root, name):
    path = Path(root, f"{name}.py")
    path.write_text(p4_source(f"tasks/{name}.py"))
    spec = importlib.util.spec_from_file_location(f"tasks._perf_p4_{name}", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def p4_templates(source):
    config = settings.TEMPLATES[0]
    return [{
        **config, "APP_DIRS": False,
        "OPTIONS": {
            **config["OPTIONS"],
            "loaders": [("django.template.loaders.cached.Loader", [
                ("django.template.loaders.locmem.Loader", {"tasks/detail.html": source}),
                "django.template.loaders.filesystem.Loader",
                "django.template.loaders.app_directories.Loader",
            ])],
        },
    }]


def p4_sample(profile, variant, label, request, expected_status, selected):
    def facts(response):
        assert response.status_code == expected_status, (profile, variant, label, response.status_code)
        form = response.context["complete"]["form"]
        field = form.fields["result_document_ids"]
        assert field.clean(form["result_document_ids"].value()) == selected
        if variant == "base":
            choices = len(field.widget.choices)
        else:
            choices = len(response.context["result_page"])
            assert choices <= 25
        return choices, len(response.content)

    expected = facts(request())
    elapsed, sql_times, counts, peaks = [], [], [], []
    for _ in range(5):
        response, meter, duration = measure(request)
        assert facts(response)[0] == expected[0]
        elapsed.append(duration)
        sql_times.append(meter.sql_ms)
        counts.append(meter.count)
    for _ in range(3):
        tracemalloc.start()
        response = request()
        _, peak = tracemalloc.get_traced_memory()
        tracemalloc.stop()
        assert facts(response)[0] == expected[0]
        peaks.append(peak)
    assert len(set(counts)) == 1
    emit("P4_AB", profile=profile, variant=variant, route=label,
         choices=expected[0], html_bytes=expected[1], sql=counts[0],
         ms=[round(value, 3) for value in elapsed], median_ms=round(statistics.median(elapsed), 3),
         sql_median_ms=round(statistics.median(sql_times), 3),
         memory_peaks=peaks, memory_median=statistics.median(peaks),
         process_highwater_kib=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss)
    return counts[0]


def p4_complete(client, url, task, data):
    with transaction.atomic():
        response = client.post(url, data)
        assert response.status_code == 302, response.status_code
        assert client.post(url, data).status_code == 302
        completed = Task.objects.get(pk=task.pk)
        assert completed.status == TaskStatus.COMPLETED
        event = completed.events.get(kind=TaskEvent.Kind.COMPLETED)
        facts = (completed.status, completed.version, event.text, event.details)
        transaction.set_rollback(True)
    assert not task.events.filter(kind=TaskEvent.Kind.COMPLETED).exists()
    return facts


def p4_profiles():
    owner = actor("perf-p4-manager", True)
    direction = Direction.objects.create(code="perf_p4", name="PERF P4")
    kind = DocumentType.objects.create(code="perf_p4", name="PERF P4")
    task = register_task(actor=owner, registration_key=uuid4(), status=TaskStatus.IN_PROGRESS,
                         result="", organizations=[], title="PERF P4", description="Основание",
                         direction=direction, period_start=None, period_end=None, due_at=None, priority=1)
    client = Client()
    client.force_login(owner)
    detail = reverse("tasks:detail", args=[task.pk])
    url = reverse("tasks:command", args=[task.pk, "completed"])
    old_template = p4_source("tasks/templates/tasks/detail.html")
    new_template = Path("tasks/templates/tasks/detail.html").read_text()
    with TemporaryDirectory() as root:
        baseline_forms = p4_baseline_module(root, "forms")
        baseline_views = p4_baseline_module(root, "views")
        baseline_views.TaskCommandForm = baseline_forms.TaskCommandForm
        ids = []
        budgets = None
        for count in (25, 301, 1501, 10000):
            originals = Document.objects.bulk_create([
                Document(title=f"PERF оригинал {index:05}", document_type=kind, direction=direction,
                         organization_scope="common", document_date=NOW.date(), registered_by=owner,
                         original_filename="source.txt", relative_path=f"PERF P4/{index:05}.txt",
                         sha256=f"{index + 2000000:064x}", size_bytes=8)
                for index in range(len(ids), count)
            ], batch_size=1000)
            TaskDocument.objects.bulk_create([
                TaskDocument(task=task, document=document, role=DocumentRole.RESULT)
                for document in originals
            ], batch_size=1000)
            ids.extend(document.pk for document in originals)
            selected = [ids[0], ids[24]]
            data = {"version": task.version, "command_key": str(uuid4()), "text": "PERF результат",
                    "result_document_ids": selected}
            invalid = data | {"version": 0}
            with connection.cursor() as cursor:
                cursor.execute("ANALYZE")
            before = None
            candidate_budgets = []
            for variant, template in (("base", old_template), ("candidate", new_template)):
                with ExitStack() as stack:
                    stack.enter_context(override_settings(TEMPLATES=p4_templates(template)))
                    if variant == "base":
                        stack.enter_context(patch("tasks.views._render_card", baseline_views._render_card))
                        stack.enter_context(patch("tasks.views.TaskCommandForm", baseline_forms.TaskCommandForm))
                    initial_sql = p4_sample(count, variant, "initial", lambda: client.get(detail), 200, [])
                    selected_sql = p4_sample(count, variant, "selected",
                                             lambda invalid=invalid: client.post(url, invalid), 400, selected)
                    facts = p4_complete(client, url, task, data)
                    if before is None:
                        before = facts
                    else:
                        assert before == facts
                        assert facts[3]["result_document_ids"] == selected
                        candidate_budgets = [initial_sql, selected_sql]
                        last = (count + 24) // 25
                        candidate_budgets.append(p4_sample(
                            count, variant, "navigate",
                            lambda data=data, last=last: client.post(url, data | {"result_page": last}),
                            200, selected))
                        # Pick an original different from the fixed pair, even on the first profile.
                        picked = ids[-1] if count > 25 else ids[1]
                        candidate_budgets.append(p4_sample(
                            count, variant, "pick",
                            lambda data=data, picked=picked, last=last: client.post(
                                url, data | {"result_pick": picked, "result_page_number": last}),
                            200, [*selected, picked]))
            assert not task.events.filter(kind=TaskEvent.Kind.COMPLETED).exists()
            if budgets is None:
                budgets = candidate_budgets
            # One-page vs multi-page template rendering does not add SQL.
            assert candidate_budgets == budgets, (count, candidate_budgets, budgets)
            emit("P4_EQUAL", profile=count, snapshots=True, replay=True, navigation_read_only=True,
                 selected=selected, budgets=candidate_budgets)


def file_profiles():
    owner = actor("perf-file-manager", True)
    direction = Direction.objects.create(code="perf_files", name="PERF файлы")
    kind = DocumentType.objects.create(code="perf_file", name="PERF файл")
    ArchivePolicy.objects.create(direction=direction, folder="PERF files", monthly=True)
    task = register_task(actor=owner, registration_key=uuid4(), status=TaskStatus.IN_PROGRESS,
                         result="", organizations=[], title="PERF file task", description="Основание",
                         direction=direction, period_start=None, period_end=None, due_at=None, priority=1)
    client = Client()
    client.force_login(owner)
    counts = Counter()
    original_chunks = File.chunks
    original_digest = hashlib.file_digest
    original_stage = views.stage_upload

    def chunks(file, *args, **kwargs):
        if isinstance(file, UploadedFile):
            counts["upload_passes"] += 1
        for chunk in original_chunks(file, *args, **kwargs):
            if isinstance(file, UploadedFile):
                counts["upload_read_bytes"] += len(chunk)
            yield chunk

    def digest(file, *args, **kwargs):
        counts["full_hash_reads"] += 1
        counts["full_hash_bytes"] += os.fstat(file.fileno()).st_size
        return original_digest(file, *args, **kwargs)

    def stage(*args, **kwargs):
        result = original_stage(*args, **kwargs)
        counts["staging_writes"] += 1
        counts["staging_write_bytes"] += result.size_bytes
        return result

    def counted(fn, key):
        def wrapped(*args, **kwargs):
            counts[key] += 1
            return fn(*args, **kwargs)
        return wrapped

    def sample(label, fn, expected=None, stream=False):
        counts.clear()
        result, meter, elapsed = measure(fn)
        if expected is not None:
            assert result.status_code == expected, (label, result.status_code)
        if stream:
            started = perf_counter()
            counts["download_bytes"] = sum(len(chunk) for chunk in result.streaming_content)
            result.close()
            counts["download_stream_ms"] = round((perf_counter() - started) * 1000, 3)
        emit("FILE", route=label, ms=round(elapsed, 3), sql=meter.count,
             sql_ms=round(meter.sql_ms, 3), ops=dict(counts),
             expected_findmnt=4 * counts["storage_roots"])
        return result

    def fields(title):
        return {"document_type": kind.pk, "title": title, "direction": direction.pk,
                "organization_scope": "common", "document_date": "2026-12-14"}

    def original(byte):
        return SimpleUploadedFile("sample.txt", byte * (3 * MIB))

    with TemporaryDirectory() as tmp, ExitStack() as stack:
        root = Path(tmp).resolve()
        archive, staging = root / "archive", root / "staging"
        for path in (archive, staging, root / "trash"):
            path.mkdir()
        stack.enter_context(override_settings(DOCUMENTS_UNC_ROOT=r"\\server\share\archive"))

        def roots():
            counts["storage_roots"] += 1
            return archive, staging

        for module in ("views", "registration", "reclassification"):
            stack.enter_context(patch(f"documents.{module}.storage_roots", side_effect=roots))
        for name in ("_directory", "archive_path_if_parent_exists", "_sync_directory"):
            stack.enter_context(patch.object(storage, name, side_effect=counted(getattr(storage, name), name)))
        stack.enter_context(patch.object(File, "chunks", chunks))
        stack.enter_context(patch.object(hashlib, "file_digest", digest))
        stack.enter_context(patch.object(views, "stage_upload", side_effect=stage))
        stack.enter_context(patch.object(os, "fsync", side_effect=counted(os.fsync, "fsync")))
        stack.enter_context(patch.object(os, "link", side_effect=counted(os.link, "link")))

        url = reverse("documents:register")
        ticket = client.get(url).context["form"]["registration_key"].value()
        sample("register", lambda: client.post(url, {
            **fields("PERF single"), "registration_key": ticket, "original": original(b"a"),
        }), 302)
        doc = Document.objects.get(title="PERF single")
        sample("register_retry", lambda: client.post(url, {
            **fields("PERF single"), "registration_key": ticket, "original": original(b"a"),
        }), 302)
        linked = reverse("task_document_register", args=[task.pk])
        ticket = client.get(linked).context["form"]["registration_key"].value()
        sample("linked_register", lambda: client.post(linked, {
            **fields("PERF linked"), "registration_key": ticket, "original": original(b"b"), "role": "basis",
        }), 302)
        batch = reverse("documents:register_batch")
        ticket = client.get(batch).context["ticket"]
        sample("batch_two", lambda: client.post(batch, {
            **fields("PERF batch"), "batch_ticket": ticket,
            "form-TOTAL_FORMS": "2", "form-INITIAL_FORMS": "0",
            "form-0-original": original(b"c"), "form-1-original": original(b"d"),
        }), 200)
        replace = reverse("documents:replace", args=[doc.pk])
        ticket = client.get(replace).context["form"]["registration_key"].value()
        sample("replace", lambda: client.post(replace, {
            **fields("PERF replacement"), "registration_key": ticket,
            "original": original(b"e"), "reason": "Уточнение",
        }), 302)
        doc = Document.objects.get(title="PERF replacement")
        metadata = Document(title="PERF moved", document_type=kind, direction=direction,
                            organization_scope="common", document_date=NOW.date() + timedelta(days=40))
        sample("reclassify", lambda: finish_reclassification(prepare_reclassification(
            actor=owner, document_id=doc.pk, metadata=metadata,
        ).pk))
        for action in ("deleted", "restored"):
            sample(action, lambda action=action: finish_reclassification(prepare_lifecycle_movement(
                actor=owner, document_id=doc.pk, kind=action, reason="Проверка",
            ).pk))
        sample("download", lambda: client.get(reverse("documents:download", args=[doc.pk])), 200, stream=True)
        ticket = client.get(url).context["form"]["registration_key"].value()
        with patch("documents.registration.DocumentEvent.objects.create", side_effect=OSError("PERF interruption")):
            sample("interrupted_registration", lambda: client.post(url, {
                **fields("PERF recovery"), "registration_key": ticket, "original": original(b"f"),
            }), 503)
        intent = DocumentRegistration.objects.get(payload__title="PERF recovery")
        sample("operator_resume", lambda: call_command("document_registrations", "--resume", str(intent.pk)))
        sample("operator_repeat", lambda: call_command("document_registrations", "--resume", str(intent.pk)))
        assert not list(staging.iterdir())
        # Native command overhead only, local filesystem; no CIFS claim.
        timings = []
        for _ in range(20):
            started = perf_counter()
            subprocess.check_output(["/usr/bin/findmnt", "-n", "-T", str(archive), "-o", "FSTYPE"], text=True)
            timings.append((perf_counter() - started) * 1000)
        emit("FINDMNT_LOCAL", median_ms=statistics.median(timings), n=len(timings))


guard()
setup_test_environment()
emit("ENV", postgres=connection.pg_version, python=os.sys.version, rss_kib=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss)
if P4_ONLY:
    p4_profiles()
else:
    if not P3_ONLY and not P5_ONLY:
        file_profiles()
    database_profiles()
emit("DONE", rss_kib=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss)
