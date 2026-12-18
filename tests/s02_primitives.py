"""Actual role, PostgreSQL transactions and independent frozen shape checks."""

import gzip
import json
import threading
import time
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import django
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import close_old_connections, connection, transaction
from django.http import Http404

django.setup()
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission

from activity import access, attempts, dates, history
from activity.models import (
    CommandAttempt,
    Direction,
    HistoryFact,
    OperationKind,
    Work,
)

E = json.loads(
    gzip.decompress(Path("docs/VEQTA-N08-V01-V05-Final-Blueprint.json.gz").read_bytes())
)["effective_N08"]
NOW = datetime(2026, 12, 18, 12, tzinfo=UTC)
TODAY = date(2026, 12, 18)
checks = []


def ok(label, condition):
    assert condition, label
    checks.append(label)


def reject(label, exc, fn):
    try:
        fn()
    except exc:
        checks.append(label)
    else:
        raise AssertionError(label)


def sample(schema):
    # Independent example fixture from frozen design, never from implementation constants.
    if isinstance(schema, dict):
        result = {k: sample(v) for k, v in schema.items()}
        if set(schema) == {"kind", "value"}:
            result["value"] = "2026-12-17"
        return result
    if isinstance(schema, list):
        tag, child, *_ = schema
        if tag == "nullable":
            return None
        if tag == "enum":
            return child[0]
        if tag == "set":
            return [sample(child)]
        if tag == "changes":
            return {"context_note": {"before": None, "after": "changed"}}
    return {
        "text": "  0001  ",
        "id": 1,
        "bool": True,
        "nonnegative": 0,
        "sha256": "a" * 64,
        "locator": "d-1/2026/k-1/" + "a" * 32,
        "date": "2026-12-17",
        "instant": "2026-12-17T10:00:00+03:00",
        "occurrence": "2026-12-17",
    }[schema]


schemas = E["canonical_payload_schemas"]
ok("all 25 frozen schemas exact", schemas == history.PAYLOAD_SCHEMAS)
payloads = {k: sample(v) for k, v in schemas.items()}
payloads["FACT-03"]["new_assignee"] = {"id": 1, "label": "actor"}
payloads["FACT-16"]["new_due_date"] = "2026-12-19"
payloads["FACT-20"]["previous_and_new_attention"]["new"] = "2026-12-18T10:00:00+03:00"
payloads["FACT-23"]["changes"]["after"]["code"] = "CODE"
for kind, payload in payloads.items():
    if kind.startswith("FACT-"):
        history.validate_payload(kind, payload)
        checks.append(kind + " shape positive independent")
        reject(
            kind + " shape extra key",
            ValidationError,
            lambda kind=kind, payload=payload: history.validate_payload(
                kind, {**payload, "unexpected": 1}
            ),
        )
        key = next(iter(payload))
        reject(
            kind + " shape missing key",
            ValidationError,
            lambda kind=kind, payload=payload, key=key: history.validate_payload(
                kind, {k: v for k, v in payload.items() if k != key}
            ),
        )
ok("Moscow date boundary", dates.validate_fact_date(TODAY, TODAY) == TODAY)
reject(
    "future fact",
    ValidationError,
    lambda: dates.validate_fact_date(TODAY + timedelta(days=1), TODAY),
)
reject(
    "datetime not date", ValidationError, lambda: dates.validate_fact_date(NOW, TODAY)
)
reject(
    "naive attention",
    ValidationError,
    lambda: dates.validate_attention(NOW.replace(tzinfo=None)),
)
reject(
    "future occurrence",
    ValidationError,
    lambda: dates.validate_occurrence(
        {"kind": "instant", "value": "2026-12-18T12:01:00+00:00"}, NOW
    ),
)
ok(
    "Moscow midnight",
    dates.validate_occurrence(
        {"kind": "date", "value": "2026-12-19"}, datetime(2026, 12, 18, 21, tzinfo=UTC)
    )
    is not None,
)
reject(
    "day before Moscow midnight",
    ValidationError,
    lambda: dates.validate_occurrence(
        {"kind": "date", "value": "2026-12-19"},
        datetime(2026, 12, 18, 20, 59, tzinfo=UTC),
    ),
)

User = get_user_model()
actor = User.objects.create_user(username="s02-actor", password="synthetic")
other = User.objects.create_user(username="s02-other", password="synthetic")
admin = User.objects.create_superuser(username="s02-admin", password="synthetic")
perms = Permission.objects.filter(
    content_type__app_label="activity",
    content_type__model="work",
    codename__in=["view_work", "participate_activity"],
)
actor.user_permissions.add(*perms)
other.user_permissions.add(*perms)
direction = Direction.objects.create(label="S02", code="S02", is_active=True)
operation_kind = OperationKind.objects.create(label="S02", code="S02", is_active=True)
work = Work.objects.create(
    direction=direction,
    operation_kind=operation_kind,
    assignee=actor,
    state="open",
    priority="normal",
)
second = Work.objects.create(
    direction=direction,
    operation_kind=operation_kind,
    assignee=other,
    state="open",
    priority="normal",
)
scope = access.Scope(work_ids=(work.pk,))
reject(
    "technical superuser denied without explicit rights",
    Http404,
    lambda: access.require_scope(admin, scope, "OP-03"),
)
ok("responsible authorized", access.require_scope(actor, scope, "OP-03").may_manage)
reject(
    "unrelated actor denied managed",
    PermissionDenied,
    lambda: access.require_scope(other, scope, "OP-03"),
)
reject(
    "takeover forbidden",
    PermissionDenied,
    lambda: access.require_scope(other, scope, "OP-04", assignee_id=other.pk),
)
reject(
    "missing scope hidden",
    Http404,
    lambda: access.require_scope(actor, access.Scope(work_ids=(2**62,)), "OP-03"),
)
ok(
    "basic collaborator comment",
    access.require_scope(other, scope, "OP-05").actor_id == other.pk,
)
# permission caches must not substitute for fresh state
actor.has_perm("activity.view_work")
actor.user_permissions.remove(
    Permission.objects.get(
        content_type__app_label="activity",
        content_type__model="work",
        codename="view_work",
    )
)
reject(
    "fresh revocation despite cached actor",
    Http404,
    lambda: access.require_scope(actor, scope, "OP-05"),
)
actor.user_permissions.add(*perms)

# Isolated history-and-receipt success unit, not an exposed OP implementation.
token = uuid4()
receipt_scope = {"work_id": work.pk}
intent = {"content": "  ПЛ-0001  ", "occurred": None}
signed = attempts.issue_attempt(actor.pk, "OP-05", receipt_scope)
ok(
    "signed token roundtrip",
    isinstance(
        attempts.decode_attempt(signed, actor.pk, "OP-05", receipt_scope), type(token)
    ),
)
reject(
    "signed token wrong actor",
    attempts.AttemptConflict,
    lambda: attempts.decode_attempt(signed, other.pk, "OP-05", receipt_scope),
)
reject(
    "signed token tamper",
    attempts.AttemptConflict,
    lambda: attempts.decode_attempt(signed + "x", actor.pk, "OP-05", receipt_scope),
)
expected = attempts.sign_expected(actor.pk, "OP-03", receipt_scope, {"last_fact_id": 1})
anchor = attempts.decode_expected(expected, actor.pk, "OP-03", receipt_scope)
attempts.require_expected(anchor, {"last_fact_id": 1})
checks.append("signed expectation equality")
reject(
    "ABA anchor different",
    ValidationError,
    lambda: attempts.require_expected(anchor, {"last_fact_id": 2}),
)
ok(
    "canonical dict order",
    attempts.intent_digest({"b": 1, "a": 2})
    == attempts.intent_digest({"a": 2, "b": 1}),
)
ok(
    "canonical aware instant",
    attempts.intent_digest({"a": NOW})
    == attempts.intent_digest({"a": NOW.astimezone(dates.MOSCOW)}),
)
ok(
    "canonical set equality",
    attempts.intent_digest({"a": {1, 2}}) == attempts.intent_digest({"a": {2, 1}}),
)
ok(
    "sequence order",
    attempts.intent_digest({"a": [1, 2]}) != attempts.intent_digest({"a": [2, 1]}),
)
ok(
    "exact zero and space",
    attempts.intent_digest({"a": "001 "}) != attempts.intent_digest({"a": "1"}),
)
ok("absent vs null", attempts.intent_digest({}) != attempts.intent_digest({"a": None}))


def lock(token, operation="OP-05", value=intent):
    access.require_scope(actor, scope, operation)
    handle = attempts.lock_attempt(
        actor_id=actor.pk,
        operation=operation,
        canonical_intent=value,
        token=token,
        scope=receipt_scope,
        recorded_at=NOW,
    )
    Work.objects.select_for_update().get(pk=work.pk)
    access.require_scope(actor, scope, operation)
    return attempts.begin_or_reconcile(
        locked_attempt=handle,
        actor_id=actor.pk,
        operation=operation,
        canonical_intent=value,
        scope=receipt_scope,
    )


def append_note():
    return history.append(
        "FACT-07", work, actor, NOW, intent, locked_scope={("work", work.pk)}
    )


def note_result(fact):
    return {
        "kind": "changed",
        "subject": {"kind": "work", "id": work.pk},
        "fact_ids": [fact],
    }


with transaction.atomic():
    ready = lock(token)
    fid = append_note()
    attempts.confirm(ready, note_result(fid))
ok(
    "committed fact and receipt",
    CommandAttempt.objects.get(pk=token).result == note_result(fid)
    and HistoryFact.objects.filter(pk=fid).exists(),
)
with transaction.atomic():
    repeat = lock(token)
    ok(
        "exact confirmed replay",
        isinstance(repeat, attempts.Confirmed) and repeat.result == note_result(fid),
    )
ok(
    "replay zero facts",
    HistoryFact.objects.filter(work=work, kind="FACT-07").count() == 1,
)


def conflict():
    with transaction.atomic():
        lock(token, value={"content": "different", "occurred": None})


reject("same token changed intent", attempts.AttemptConflict, conflict)
with transaction.atomic():
    ready = lock(uuid4(), "OP-03", {"changes": {}})
    attempts.confirm(
        ready,
        {
            "kind": "unchanged",
            "subject": {"kind": "work", "id": work.pk},
            "fact_ids": [],
        },
    )
ok("allowed no-op zero new facts", HistoryFact.objects.filter(work=work).count() == 1)
rollback_token = uuid4()
try:
    with transaction.atomic():
        ready = lock(rollback_token)
        failed_fact = append_note()
        attempts.confirm(ready, note_result(failed_fact))
        raise RuntimeError("injected before commit")
except RuntimeError as exc:
    assert str(exc) == "injected before commit"
ok(
    "rollback all",
    not CommandAttempt.objects.filter(pk=rollback_token).exists()
    and not HistoryFact.objects.filter(pk=failed_fact).exists(),
)
reject("history requires atomic", RuntimeError, append_note)


def invalid_history():
    with transaction.atomic():
        Work.objects.select_for_update().get(pk=work.pk)
        history.append(
            "FACT-04",
            work,
            actor,
            NOW,
            {"performed_date": "2026-12-17", "result_text": None},
            locked_scope={("work", work.pk)},
        )


reject("result required without slots", ValidationError, invalid_history)
actor.user_permissions.clear()


def revoked_replay():
    with transaction.atomic():
        lock(token)


reject("revoked replay hidden", Http404, revoked_replay)
actor.user_permissions.add(*perms)


# Real sessions: contender blocked on A, not on simulated mutex.
def race(commit):
    race_token = uuid4()
    entered = threading.Event()
    started = threading.Event()
    release = threading.Event()
    outcomes = []
    errors = []
    pids = []

    def first():
        close_old_connections()
        try:
            with transaction.atomic():
                with connection.cursor() as c:
                    c.execute("SELECT pg_backend_pid()")
                    pids.append(c.fetchone()[0])
                ready = lock(race_token)
                fact = append_note()
                attempts.confirm(ready, note_result(fact))
                entered.set()
                if not release.wait(10):
                    raise AssertionError("release timeout")
                if not commit:
                    transaction.set_rollback(True)
        except Exception as exc:  # noqa: BLE001 - propagate worker failure to main test
            errors.append(str(exc))
        finally:
            close_old_connections()

    def second_session():
        close_old_connections()
        try:
            if not entered.wait(10):
                raise AssertionError("first timeout")
            with transaction.atomic():
                with connection.cursor() as c:
                    c.execute("SELECT pg_backend_pid()")
                    pids.append(c.fetchone()[0])
                started.set()
                ready = lock(race_token)
                if isinstance(ready, attempts.Confirmed):
                    outcomes.append("replay")
                else:
                    fact = append_note()
                    attempts.confirm(ready, note_result(fact))
                    outcomes.append("new")
        except Exception as exc:  # noqa: BLE001 - propagate worker failure to main test
            errors.append(str(exc))
        finally:
            close_old_connections()

    threads = [threading.Thread(target=first), threading.Thread(target=second_session)]
    before = HistoryFact.objects.filter(work=work, kind="FACT-07").count()
    for thread in threads:
        thread.start()
    try:
        assert started.wait(10), errors
        blocked = False
        for _ in range(100):
            with connection.cursor() as c:
                c.execute("SELECT pg_blocking_pids(%s)", [pids[1]])
                if pids[0] in c.fetchone()[0]:
                    blocked = True
                    break
            time.sleep(0.02)
        ok(f"observed pg blocker commit={commit}", blocked)
    finally:
        release.set()
        for thread in threads:
            thread.join(12)
    ok(
        f"race exact result commit={commit}",
        not errors
        and outcomes == ["replay" if commit else "new"]
        and not any(t.is_alive() for t in threads),
    )
    ok(
        f"race one durable fact commit={commit}",
        HistoryFact.objects.filter(work=work, kind="FACT-07").count() == before + 1
        and CommandAttempt.objects.filter(token=race_token, status="confirmed").count()
        == 1,
    )


race(True)
race(False)
# Group-based authority evaluated by one fresh statement, no implicit superuser.
from django.contrib.auth.models import Group
from django.test.utils import CaptureQueriesContext

group = Group.objects.create(name="s02-managers")
manage_permission = Permission.objects.get(
    content_type__app_label="activity",
    content_type__model="work",
    codename="manage_activity",
)
group.permissions.add(manage_permission)
other.groups.add(group)
with CaptureQueriesContext(connection) as captured:
    delegated = access.require_scope(other, scope, "OP-03")
ok(
    "native group authority in one statement",
    delegated.may_manage and len(captured) == 1,
)
other.groups.remove(group)
reject(
    "group revoke",
    PermissionDenied,
    lambda: access.require_scope(other, scope, "OP-03"),
)

# All physical FACT envelopes, relational slots and reference roles.
from activity.models import (
    Document,
    DocumentKind,
    HistoryDocument,
    HistoryReference,
    Reminder,
    Request,
    WorkDocument,
)

dk = DocumentKind.objects.create(label="S02", code="S02", is_active=True)
doc = Document.objects.create(
    direction=direction,
    document_kind=dk,
    original_name="s02.pdf",
    size_bytes=0,
    sha256="b" * 64,
    relative_path="d-1/2026/k-1/" + "b" * 32,
)
doc2 = Document.objects.create(
    direction=direction,
    document_kind=dk,
    original_name="previous.pdf",
    size_bytes=0,
    sha256="c" * 64,
    relative_path="d-1/2026/k-1/" + "c" * 32,
)
WorkDocument.objects.create(work=work, document=doc, purpose="basis")
WorkDocument.objects.create(work=second, document=doc, purpose="material")
req = Request.objects.create(
    work=work, subject="s02", recipient="synthetic", due_date=TODAY, state="pending"
)
rem = Reminder.objects.create(work=work, request=req, attention_at=NOW, state="active")
p = payloads
p["FACT-01"]["initial_context"]["direction"] = {
    "id": direction.pk,
    "label": direction.label,
}
p["FACT-01"]["initial_context"]["operation"] = {
    "id": operation_kind.pk,
    "label": operation_kind.label,
}
p["FACT-08"]["initial_archive_context"].update(
    {
        "direction": {"id": direction.pk, "label": direction.label},
        "document_kind": {"id": dk.pk, "label": dk.label},
        "relative_path": doc.relative_path,
        "sha256": doc.sha256,
        "original_name": doc.original_name,
    }
)
p["FACT-04"]["result_text"] = "synthetic result"
p["FACT-15"]["response_text"] = "synthetic response"
p["FACT-15"]["control_outcome"] = {
    "classification": "sufficient",
    "before": "pending",
    "after": "fulfilled",
}
p["FACT-19"]["action_context"]["work_id"] = work.pk
p["FACT-19"]["request_identity_snapshot"] = {"id": req.pk, "label": req.subject}
p["FACT-23"]["changes"]["identity"] = {"kind": "direction", "id": direction.pk}
p["FACT-23"]["changes"]["after"] = {
    "code": direction.code,
    "label": direction.label,
    "is_active": True,
}
snapshot = p["history_document.snapshot"]
snapshot.update(
    {
        "direction": {"id": direction.pk, "label": direction.label},
        "document_kind": {"id": dk.pk, "label": dk.label},
        "display_name": "original label",
    }
)
roots = {
    ("work", work.pk),
    ("work", second.pk),
    ("document", doc.pk),
    ("document", doc2.pk),
    ("direction", direction.pk),
}


def slot(name, document=doc):
    return {"document_id": document.pk, "slot": name, "snapshot": snapshot}


def ref(role, target):
    return {"role": role, "target_fact_id": target}


written = {}


def put(kind, subject, slots=(), references=()):
    fid = history.append(
        kind, subject, actor, NOW, p[kind], slots, references, locked_scope=roots
    )
    written[kind] = fid
    return fid


with transaction.atomic():
    Direction.objects.select_for_update().get(pk=direction.pk)
    list(
        Work.objects.select_for_update()
        .filter(pk__in=[work.pk, second.pk])
        .order_by("pk")
    )
    list(
        Document.objects.select_for_update()
        .filter(pk__in=[doc.pk, doc2.pk])
        .order_by("pk")
    )
    put("FACT-01", work)
    put("FACT-02", work)
    put("FACT-03", work)
    put("FACT-04", work, [slot("completion_original")])
    put("FACT-06", work, references=[ref("previous_closure", written["FACT-04"])])
    put("FACT-05", work)
    put("FACT-07", work, [slot("comment_original")])
    source = put("FACT-10", work, [slot("assignment_basis")])
    put("FACT-08", doc, references=[ref("initial_assignment", source)])
    put("FACT-09", doc)
    replacement = history.append(
        "FACT-10",
        second,
        actor,
        NOW,
        p["FACT-10"],
        [slot("assignment_material")],
        locked_scope=roots,
    )
    put(
        "FACT-11",
        work,
        references=[
            ref("corrected_assignment", source),
            ref("replacement_assignment", replacement),
        ],
    )
    put("FACT-12", doc, [slot("previous_edition", doc2)])
    put("FACT-13", req, [slot("contact_original")])
    put("FACT-14", req, [slot("contact_original")])
    put("FACT-15", req, [slot("contact_original")])
    put("FACT-16", req)
    put("FACT-17", req, references=[ref("parent_cancellation", written["FACT-05"])])
    put("FACT-18", req, references=[ref("corrected_sufficiency", written["FACT-15"])])
    put("FACT-19", rem)
    put("FACT-20", rem)
    put("FACT-21", rem)
    put("FACT-22", rem, references=[ref("causal_closure", written["FACT-17"])])
    put("FACT-23", direction)
    put("FACT-24", work, references=[ref("corrected_assertion", written["FACT-07"])])
ok(
    "actual append all 24 FACT kinds",
    set(written) == set(E["facts"])
    and HistoryFact.objects.filter(pk__in=written.values()).count() == 24,
)
ok(
    "all relational roles actual rows",
    set(
        HistoryReference.objects.filter(fact_id__in=written.values()).values_list(
            "role", flat=True
        )
    )
    == {
        "previous_closure",
        "initial_assignment",
        "corrected_assignment",
        "replacement_assignment",
        "parent_cancellation",
        "corrected_sufficiency",
        "causal_closure",
        "corrected_assertion",
    },
)
ok(
    "frozen document snapshot",
    HistoryDocument.objects.get(fact_id=written["FACT-04"]).snapshot["display_name"]
    == "original label",
)
Document.objects.filter(pk=doc.pk).update(number="changed metadata")
ok(
    "later correction no snapshot mutation",
    HistoryDocument.objects.get(fact_id=written["FACT-04"]).snapshot["display_name"]
    == "original label",
)


def invalid_ref():
    with transaction.atomic():
        Work.objects.select_for_update().get(pk=second.pk)
        history.append(
            "FACT-24",
            second,
            actor,
            NOW,
            p["FACT-24"],
            references=[ref("corrected_assertion", written["FACT-07"])],
            locked_scope=roots,
        )


reject("cross-work reference denied", ValidationError, invalid_ref)


def duplicate_correction():
    with transaction.atomic():
        Work.objects.select_for_update().get(pk=work.pk)
        history.append(
            "FACT-11",
            work,
            actor,
            NOW,
            p["FACT-11"],
            references=[
                ref("corrected_assignment", source),
                ref("replacement_assignment", replacement),
            ],
            locked_scope=roots,
        )


reject("already corrected assignment rejected", ValidationError, duplicate_correction)

# Receipt shape, terminal/pending behavior, and refusal to commit file success without binding.
reject(
    "invalid receipt scope",
    ValidationError,
    lambda: attempts.validate_scope("OP-03", {"work_id": True}),
)
reject(
    "OP-29 cannot mint receipt",
    ValidationError,
    lambda: attempts.validate_scope("OP-29", receipt_scope),
)
reject(
    "wrong expected scope",
    ValidationError,
    lambda: attempts.decode_expected(
        expected, actor.pk, "OP-03", {"work_id": second.pk}
    ),
)
reject(
    "unknown no-op forbidden",
    ValidationError,
    lambda: attempts.validate_result(
        "OP-05",
        receipt_scope,
        {
            "kind": "unchanged",
            "subject": {"kind": "work", "id": work.pk},
            "fact_ids": [],
        },
    ),
)
reject(
    "wrong FACT kind in receipt",
    ValidationError,
    lambda: attempts.validate_result(
        "OP-05", receipt_scope, note_result(written["FACT-04"])
    ),
)
reject(
    "wrong subject in receipt",
    ValidationError,
    lambda: attempts.validate_result(
        "OP-05",
        receipt_scope,
        {
            "kind": "changed",
            "subject": {"kind": "work", "id": second.pk},
            "fact_ids": [fid],
        },
    ),
)
# Deliberate direct SQL/ORM fixture of invalid persisted DB-only pending; trusted owner never commits it.
orphan_token = uuid4()
with transaction.atomic():
    attempts.lock_attempt(
        actor_id=actor.pk,
        operation="OP-05",
        canonical_intent=intent,
        token=orphan_token,
        scope=receipt_scope,
        recorded_at=NOW,
    )


def orphan_retry():
    with transaction.atomic():
        lock(orphan_token)


reject(
    "ordinary committed pending is incident",
    attempts.ReceiptIntegrityError,
    orphan_retry,
)
file_token = uuid4()
file_intent = {"name": "synthetic.pdf", "size": 0, "sha256": "d" * 64}
reservation = {
    "relative_path": "d-1/2026/k-1/" + file_token.hex,
    "size_bytes": 0,
    "sha256": "d" * 64,
}


def file_lock():
    return attempts.lock_attempt(
        actor_id=actor.pk,
        operation="OP-09",
        canonical_intent=file_intent,
        token=file_token,
        scope=receipt_scope,
        recorded_at=NOW,
        file_reservation=reservation,
    )


with transaction.atomic():
    handle = file_lock()
    attempts.begin_or_reconcile(
        locked_attempt=handle,
        actor_id=actor.pk,
        operation="OP-09",
        canonical_intent=file_intent,
        scope=receipt_scope,
    )
ok(
    "file pending durable reservation",
    CommandAttempt.objects.get(pk=file_token).status == "pending",
)
with transaction.atomic():
    handle = file_lock()
    ready = attempts.begin_or_reconcile(
        locked_attempt=handle,
        actor_id=actor.pk,
        operation="OP-09",
        canonical_intent=file_intent,
        scope=receipt_scope,
    )
    reject(
        "unbound file confirm refused",
        attempts.AttemptConflict,
        lambda: attempts.confirm(
            ready,
            {
                "kind": "changed",
                "subject": {"kind": "document", "id": doc.pk},
                "fact_ids": [written["FACT-08"]],
            },
        ),
    )
# S05 owns transition. Direct synthetic terminal state tests technical reader only.
CommandAttempt.objects.filter(pk=file_token).update(status="abandoned")


def abandoned_retry():
    with transaction.atomic():
        handle = file_lock()
        attempts.begin_or_reconcile(
            locked_attempt=handle,
            actor_id=actor.pk,
            operation="OP-09",
            canonical_intent=file_intent,
            scope=receipt_scope,
        )


reject("abandoned token terminal", attempts.AttemptConflict, abandoned_retry)

print(
    json.dumps(
        {
            "checks": checks,
            "count": len(checks),
            "shape_count": 24,
            "real_session_orders": 2,
        },
        ensure_ascii=False,
        indent=2,
    )
)
