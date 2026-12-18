"""Independent effect oracles using the actual runtime role and PostgreSQL sessions."""

import json
import threading
import time
from datetime import timedelta
from unittest.mock import patch

import django
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import close_old_connections, connection, transaction
from django.http import Http404
from django.utils import timezone

django.setup()

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission

from activity import attempts, catalog, history, work
from activity.models import (
    CommandAttempt,
    Direction,
    Document,
    HistoryDocument,
    HistoryFact,
    HistoryReference,
    Organization,
    Reminder,
    Request,
    Work,
    WorkDocument,
    WorkIdentifier,
    WorkOrganization,
)

checks = []
races = []
User = get_user_model()


def ok(label, condition):
    assert condition, label
    checks.append(label)


def reject(label, error, fn, code=None):
    before = counts()
    try:
        fn()
    except error as exc:
        if code:
            assert exc.code == code, (label, exc)
    else:
        raise AssertionError(label)
    ok(label, counts() == before)


def counts():
    return [
        m.objects.count()
        for m in (
            Work,
            WorkIdentifier,
            WorkOrganization,
            HistoryFact,
            HistoryDocument,
            HistoryReference,
            CommandAttempt,
        )
    ]


def employee(name, *extra):
    actor = User.objects.create_user(username="s03-" + name, password="synthetic")
    actor.user_permissions.add(
        *Permission.objects.filter(
            content_type__app_label="activity",
            content_type__model="work",
            codename__in=("view_work", "participate_activity", *extra),
        )
    )
    return actor


owner = employee("owner", "manage_activity", "manage_catalog")
alice = employee("alice")
bob = employee("bob")
outsider = User.objects.create_superuser(username="s03-super", password="synthetic")
inactive = employee("inactive")
User.objects.filter(pk=inactive.pk).update(is_active=False)


def token(actor, op, pk=None, kind=None):
    scope = (
        {"catalog_kind": kind, "catalog_id": pk}
        if kind
        else {"kind": "creation"}
        if pk is None
        else {"work_id": pk}
    )
    return attempts.issue_attempt(actor.pk, op, scope)


def create_catalog(kind, label, code=None):
    t = token(owner, "OP-24", kind=kind)
    result = catalog.change_catalog_value(
        owner, kind, None, "create", label, code=code, attempt=t
    )
    ok("catalog create " + kind, result["kind"] == "changed")
    ok(
        "catalog replay " + kind,
        catalog.change_catalog_value(
            owner, kind, None, "create", label, code=code, attempt=t
        )
        == result,
    )
    return result["subject"]["id"]


def edit_catalog(kind, pk, action, label=None, *, e=None, t=None, actor=owner):
    return catalog.change_catalog_value(
        actor,
        kind,
        pk,
        action,
        label,
        expected=e or catalog.expected_catalog(actor, kind, pk),
        attempt=t or token(actor, "OP-24", pk, kind),
    )


d = create_catalog("direction", "Transport", "S03_D")
o = create_catalog("operation_kind", "Check", "S03_O")
k = create_catalog("document_kind", "Memo", "S03_K")
org = create_catalog("organization", "Org")
site = create_catalog("site", "Site")
ctx = {
    "direction": d,
    "operation": o,
    "organizations": [org],
    "sites": [site],
    "identifiers": [
        {"kind": "waybill", "raw_value": f"  00{i:03}  "} for i in range(50)
    ],
}
t = token(alice, "OP-01")
r = work.register_work(alice, ctx, basis_text="source", attempt=t)
wid = r["subject"]["id"]
w = Work.objects.get(pk=wid)
f = HistoryFact.objects.get(pk=r["fact_ids"][0])
ok(
    "OP01 exact defaults",
    (w.state, w.assignee_id, w.due_date, w.priority, w.description)
    == ("open", alice.pk, None, "normal", "source"),
)
ok(
    "OP01 50 exact identifiers",
    set(WorkIdentifier.objects.filter(work=w).values_list("raw_value", flat=True))
    == {i["raw_value"] for i in ctx["identifiers"]},
)
ok(
    "OP01 complete independent initial snapshot",
    f.kind == "FACT-01"
    and f.actor_id == alice.pk
    and f.payload
    == {
        "initial_context": {
            "direction": {"id": d, "label": "Transport"},
            "operation": {"id": o, "label": "Check"},
            "organizations": [{"id": org, "label": "Org"}],
            "sites": [{"id": site, "label": "Site"}],
            "identifiers": ctx["identifiers"],
            "period": None,
            "context_note": None,
            "description": "source",
            "priority": "normal",
            "due_date": None,
        },
        "initial_assignee": {"id": alice.pk, "label": alice.username},
        "initial_state": "open",
    },
)
before = counts()
ok(
    "OP01 replay reordered set",
    work.register_work(
        alice,
        {**ctx, "identifiers": list(reversed(ctx["identifiers"]))},
        basis_text="source",
        attempt=t,
    )
    == r
    and counts() == before,
)
reject(
    "OP01 token conflicting content",
    attempts.AttemptConflict,
    lambda: work.register_work(alice, ctx, basis_text="other", attempt=t),
)
reject(
    "OP01 nonmanager delegates",
    PermissionDenied,
    lambda: work.register_work(
        alice, ctx, assignee=bob.pk, attempt=token(alice, "OP-01")
    ),
)
reject(
    "OP01 inactive assignee",
    ValidationError,
    lambda: work.register_work(
        owner, ctx, assignee=inactive.pk, attempt=token(owner, "OP-01")
    ),
    "assignee_inactive",
)
reject(
    "OP01 superuser without explicit rights",
    Http404,
    lambda: work.register_work(outsider, ctx, attempt=token(outsider, "OP-01")),
)
reject(
    "OP01 duplicate identifiers",
    ValidationError,
    lambda: work.register_work(
        alice,
        {**ctx, "identifiers": [ctx["identifiers"][0]] * 2},
        attempt=token(alice, "OP-01"),
    ),
)
reject(
    "OP01 insufficient subject",
    ValidationError,
    lambda: work.register_work(
        alice, {"direction": d, "operation": o}, attempt=token(alice, "OP-01")
    ),
    "invalid_context",
)
r2 = work.register_work(alice, ctx, assignee=None, attempt=token(alice, "OP-01"))
unassigned = r2["subject"]["id"]
ok(
    "OP01 explicit unassigned and independent equal registration",
    unassigned != wid and Work.objects.get(pk=unassigned).assignee_id is None,
)


def expected(op, actor=alice, pk=wid, **kw):
    return work.expected_work(actor, pk, op, **kw)


def change(changes, e=None, t=None, reason=None, actor=alice, pk=wid):
    return work.change_work(
        actor,
        pk,
        changes,
        reason=reason,
        expected=e or expected("OP-03", actor, pk),
        attempt=t or token(actor, "OP-03", pk),
    )


first_ids = dict(WorkIdentifier.objects.filter(work=w).values_list("raw_value", "pk"))
e = expected("OP-03")
res = change({"description": "new", "identifiers": ctx["identifiers"][:-1]}, e=e)
fact = HistoryFact.objects.get(pk=res["fact_ids"][0])
ok(
    "OP03 exact diff only",
    fact.payload["changes"]["description"] == {"before": "source", "after": "new"}
    and set(fact.payload["changes"]) == {"description", "identifiers"},
)
ok(
    "OP03 preserves unchanged relation identities",
    dict(WorkIdentifier.objects.filter(work=w).values_list("raw_value", "pk"))
    == {k: v for k, v in first_ids.items() if k != ctx["identifiers"][-1]["raw_value"]},
)
change({"description": "source", "identifiers": ctx["identifiers"]})
reject(
    "OP03 ABA equal input stale",
    ValidationError,
    lambda: change({"description": "source"}, e=e),
    "stale",
)
before = counts()
ok(
    "OP03 fresh no-op receipt only",
    change({"description": "source"})["kind"] == "unchanged"
    and counts() == [*before[:-1], before[-1] + 1],
)
reject(
    "OP03 mass assignment",
    ValidationError,
    lambda: change({"state": "completed"}),
    "forbidden_field",
)
reject(
    "OP03 unauthorized",
    PermissionDenied,
    lambda: work.change_work(
        bob,
        wid,
        {"description": "x"},
        expected=expected("OP-03"),
        attempt=token(bob, "OP-03", wid),
    ),
)
edit_catalog("organization", org, "deactivate")
ok(
    "OP03 retains retired choice",
    change({"description": "retired remains"})["kind"] == "changed",
)
change({"organizations": []})
reject(
    "OP03 cannot reselect retired",
    ValidationError,
    lambda: change({"organizations": [org]}),
    "invalid_context",
)
old_catalog = catalog.expected_catalog(owner, "direction", d)
edit_catalog("direction", d, "rename", "Renamed")
edit_catalog("direction", d, "rename", "Transport")
reject(
    "OP24 ABA",
    ValidationError,
    lambda: edit_catalog("direction", d, "rename", "Transport", e=old_catalog),
    "stale",
)
before = counts()
ok(
    "OP24 no-op",
    edit_catalog("direction", d, "rename", "Transport")["kind"] == "unchanged"
    and counts() == [*before[:-1], before[-1] + 1],
)
reject(
    "OP24 separate authority",
    PermissionDenied,
    lambda: catalog.change_catalog_value(
        alice,
        "direction",
        d,
        "rename",
        "x",
        expected=old_catalog,
        attempt=token(alice, "OP-24", d, "direction"),
    ),
)
ok("OP24 old history untouched", HistoryFact.objects.get(pk=f.pk).payload == f.payload)


def assign(actor, target, pk=wid, e=None, t=None):
    return work.assign_work(
        actor,
        pk,
        target,
        expected=e or expected("OP-04", actor, pk, assignee_id=target),
        attempt=t or token(actor, "OP-04", pk),
    )


ea = expected("OP-04", alice, assignee_id=alice.pk)
assign(alice, bob.pk)
assign(bob, alice.pk)
reject(
    "OP04 assignment ABA",
    ValidationError,
    lambda: assign(alice, alice.pk, e=ea),
    "stale",
)
before = counts()
ok(
    "OP04 no-op",
    assign(alice, alice.pk)["kind"] == "unchanged"
    and counts() == [*before[:-1], before[-1] + 1],
)
reject("OP04 takeover forbidden", PermissionDenied, lambda: assign(bob, bob.pk))
reject(
    "OP04 inactive",
    ValidationError,
    lambda: assign(alice, inactive.pk),
    "assignee_inactive",
)


def race(label, fn1, fn2, hook_module, hook_name, hold_predicate, while_blocked=None):
    entered, release, started = threading.Event(), threading.Event(), threading.Event()
    pids, results, errors = {}, {}, {}
    original = getattr(hook_module, hook_name)

    def hook(*args, **kwargs):
        result = original(*args, **kwargs)
        if threading.current_thread().name == "s03-first" and hold_predicate(
            *args, **kwargs
        ):
            entered.set()
            assert release.wait(12)
        return result

    def worker(i, fn):
        close_old_connections()
        try:
            with connection.cursor() as c:
                c.execute("SELECT pg_backend_pid()")
                pids[i] = c.fetchone()[0]
            if i == 2:
                started.set()
            results[i] = fn()
        except (
            ValidationError,
            PermissionDenied,
            Http404,
            RuntimeError,
            AssertionError,
        ) as exc:
            errors[i] = type(exc).__name__ + ":" + str(exc)
        finally:
            connection.close()

    with patch.object(hook_module, hook_name, hook):
        a = threading.Thread(target=worker, args=(1, fn1), name="s03-first")
        b = threading.Thread(target=worker, args=(2, fn2), name="s03-second")
        a.start()
        try:
            assert entered.wait(12), errors
            b.start()
            assert started.wait(12)
            deadline = time.monotonic() + 8
            observed = []
            while time.monotonic() < deadline:
                with connection.cursor() as c:
                    c.execute("SELECT pg_blocking_pids(%s)", [pids[2]])
                    observed = c.fetchone()[0]
                if pids[1] in observed:
                    break
                time.sleep(0.025)
            ok(label + " observed actual blocking", pids[1] in observed)
            if while_blocked is not None:
                while_blocked()
        finally:
            release.set()
            a.join(14)
            if b.ident:
                b.join(14)
        assert not a.is_alive() and not b.is_alive()
    races.append(
        {
            "case": label,
            "pids": pids,
            "blockers": observed,
            "results": results,
            "errors": errors,
        }
    )
    return results, errors


e1 = expected("OP-04", alice, unassigned, assignee_id=alice.pk)
e2 = expected("OP-04", bob, unassigned, assignee_id=bob.pk)
results, errors = race(
    "self take",
    lambda: assign(alice, alice.pk, unassigned, e1),
    lambda: assign(bob, bob.pk, unassigned, e2),
    history,
    "append",
    lambda *a, **k: a[0] == "FACT-03",
)
ok(
    "OP04 only one winner",
    set(results) == {1}
    and errors[2].startswith("PermissionDenied")
    and Work.objects.get(pk=unassigned).assignee_id == alice.pk
    and HistoryFact.objects.filter(work_id=unassigned, kind="FACT-03").count() == 1,
)
nt = token(alice, "OP-05", wid)
note = lambda: work.add_work_note(alice, wid, "comment", attempt=nt)
results, errors = race(
    "same note token", note, note, history, "append", lambda *a, **k: a[0] == "FACT-07"
)
ok(
    "OP05 concurrent replay exactly one fact",
    not errors
    and results[1] == results[2]
    and HistoryFact.objects.filter(work=w, kind="FACT-07").count() == 1,
)
noteid = results[1]["fact_ids"][0]
reject(
    "OP05 future occurrence",
    ValidationError,
    lambda: work.add_work_note(
        alice,
        wid,
        "future",
        occurred={"kind": "date", "value": "9999-12-31"},
        attempt=token(alice, "OP-05", wid),
    ),
    "future_fact",
)
ok(
    "OP05 distinct identical event",
    work.add_work_note(alice, wid, "comment", attempt=token(alice, "OP-05", wid))[
        "fact_ids"
    ]
    != [noteid],
)
# Admitted S04/S05 states are synthetic fixtures, never exposed as application writers.
now = timezone.now()
doc = Document.objects.create(
    direction_id=d,
    document_kind_id=k,
    original_name="original.pdf",
    size_bytes=1,
    sha256="d" * 64,
    relative_path=f"d-{d}/2026/k-{k}/" + "d" * 32,
)
snap = {
    "direction": {"id": d, "label": "Transport"},
    "document_kind": {"id": k, "label": "Memo"},
    "organizations": [],
    "sites": [],
    "identifiers": [],
    "period": None,
    "context_note": None,
    "number": None,
    "document_date": None,
    "display_name": "original.pdf",
}
with transaction.atomic():
    WorkDocument.objects.create(work=w, document=doc, purpose="basis")
    scope = {("work", wid), ("document", doc.pk)}
    a = history.append(
        "FACT-10",
        w,
        alice,
        now,
        {"meaning_and_occurred": {"meaning": "assignment", "occurred": None}},
        [{"document_id": doc.pk, "slot": "assignment_basis", "snapshot": snap}],
        locked_scope=scope,
    )
    archive = {key: value for key, value in snap.items() if key != "display_name"}
    archive.update(
        original_name=doc.original_name,
        relative_path=doc.relative_path,
        size_bytes=1,
        sha256=doc.sha256,
    )
    history.append(
        "FACT-08",
        doc,
        alice,
        now,
        {"initial_archive_context": archive},
        references=[{"role": "initial_assignment", "target_fact_id": a}],
        locked_scope=scope,
    )
res = work.add_work_note(
    bob, wid, "original note", original_ids=[doc.pk], attempt=token(bob, "OP-05", wid)
)
hd = HistoryDocument.objects.get(fact_id=res["fact_ids"][0])
ok(
    "OP05 exact original snapshot",
    hd.snapshot == snap and hd.slot == "comment_original",
)
reject(
    "OP05 unrelated document",
    ValidationError,
    lambda: work.add_work_note(
        alice,
        unassigned,
        "x",
        original_ids=[doc.pk],
        attempt=token(alice, "OP-05", unassigned),
    ),
    "invalid_original",
)
edit_catalog("document_kind", k, "rename", "Other label")
ok(
    "OP05 snapshot unaffected by rename",
    HistoryDocument.objects.get(pk=hd.pk).snapshot == snap,
)


def close_fixture(kind):
    with transaction.atomic():
        row = Work.objects.select_for_update(no_key=True).get(pk=wid)
        row.state = "completed" if kind == "FACT-04" else "cancelled"
        row.save(update_fields=["state"])
        payload = (
            {"performed_date": datestr, "result_text": "finished"}
            if kind == "FACT-04"
            else {"reason": "cancelled", "reason_kind": "no_longer_needed"}
        )
        return history.append(
            kind,
            row,
            alice,
            now - timedelta(seconds=1),
            payload,
            locked_scope={("work", wid)},
        )


datestr = (now - timedelta(days=1)).date().isoformat()
closure = close_fixture("FACT-04")
req = Request.objects.create(
    work=w,
    subject="synthetic prior",
    recipient="external",
    due_date=datestr,
    state="fulfilled",
)
rem = Reminder.objects.create(work=w, request=req, attention_at=now, state="stopped")
reject(
    "OP03 closed due no-op forbidden",
    ValidationError,
    lambda: change({"due_date": None}, reason="correction"),
    "state_conflict",
)
reject(
    "OP03 closed reason required",
    ValidationError,
    lambda: change({"description": "closed correction"}),
    "reason_required",
)
ok(
    "OP03 closed descriptive correction",
    change({"description": "closed correction"}, reason="typo")["kind"] == "changed",
)
closed_note = work.add_work_note(
    bob, wid, "closed note", attempt=token(bob, "OP-05", wid)
)
ok(
    "OP05 closed addition no reopen",
    Work.objects.get(pk=wid).state == "completed" and closed_note["kind"] == "changed",
)
e = expected("OP-08")
rt = token(alice, "OP-08", wid)
re = work.reopen_work(alice, wid, "new basis", expected_closure=e, attempt=rt)
ok(
    "OP08 exact closure reference and child non-resurrection",
    Work.objects.get(pk=wid).state == "open"
    and HistoryReference.objects.filter(
        fact_id=re["fact_ids"][0], target_fact_id=closure, role="previous_closure"
    ).exists()
    and Request.objects.get(pk=req.pk).state == "fulfilled"
    and Reminder.objects.get(pk=rem.pk).state == "stopped",
)
ok(
    "OP08 same token reconciliation",
    work.reopen_work(alice, wid, "new basis", expected_closure=e, attempt=rt) == re,
)
closure2 = close_fixture("FACT-05")
reject(
    "OP08 lifecycle ABA",
    ValidationError,
    lambda: work.reopen_work(
        alice, wid, "again", expected_closure=e, attempt=token(alice, "OP-08", wid)
    ),
    "stale",
)
res = work.reopen_work(
    alice,
    wid,
    "again",
    expected_closure=expected("OP-08"),
    attempt=token(alice, "OP-08", wid),
)
ok(
    "OP08 transition order not wall clock",
    HistoryReference.objects.filter(
        fact_id=res["fact_ids"][0], target_fact_id=closure2
    ).exists(),
)
oldnote = HistoryFact.objects.get(pk=noteid).payload
ec = expected("OP-25", fact_id=noteid)
tc = token(alice, "OP-25", wid)
before = Work.objects.filter(pk=wid).values().get()
res = work.correct_work_assertion(
    alice, wid, noteid, "actual detail", "mistaken date", expected=ec, attempt=tc
)
ok(
    "OP25 append only exact assertion",
    HistoryReference.objects.filter(
        fact_id=res["fact_ids"][0], target_fact_id=noteid, role="corrected_assertion"
    ).exists()
    and HistoryFact.objects.get(pk=noteid).payload == oldnote
    and Work.objects.filter(pk=wid).values().get() == before,
)
ok(
    "OP25 replay",
    work.correct_work_assertion(
        alice, wid, noteid, "actual detail", "mistaken date", expected=ec, attempt=tc
    )
    == res,
)
reject(
    "OP25 correction anchor stale",
    ValidationError,
    lambda: work.correct_work_assertion(
        alice,
        wid,
        noteid,
        "again",
        "reason",
        expected=ec,
        attempt=token(alice, "OP-25", wid),
    ),
    "stale",
)
reject(
    "OP25 specialized closure not correction target",
    ValidationError,
    lambda: expected("OP-25", fact_id=closure),
    "invalid_assertion",
)

# Inject failures only after genuine underlying writes.
real_confirm = attempts.confirm


def fail_after_confirmation(*args, **kw):
    real_confirm(*args, **kw)
    raise RuntimeError("injected post-confirmation failure")


e = expected("OP-03")
t = token(alice, "OP-03", wid)
before = Work.objects.filter(pk=wid).values().get()
with patch.object(attempts, "confirm", fail_after_confirmation):
    reject(
        "OP03 rollback after actual receipt confirmation",
        RuntimeError,
        lambda: change({"description": "failure"}, e=e, t=t),
    )
ok(
    "OP03 current values rolled back",
    Work.objects.filter(pk=wid).values().get() == before,
)
ok(
    "OP03 retry after rollback",
    change({"description": "failure"}, e=e, t=t)["kind"] == "changed",
)

# Lock order C before W, deactivation waits for real registration and vice versa.
org2 = create_catalog("organization", "race selection")
e = catalog.expected_catalog(owner, "organization", org2)
ct = token(alice, "OP-01")
results, errors = race(
    "selection before deactivation",
    lambda: work.register_work(
        alice, {"direction": d, "operation": o, "organizations": [org2]}, attempt=ct
    ),
    lambda: edit_catalog("organization", org2, "deactivate", e=e),
    history,
    "append",
    lambda *a, **kw: a[0] == "FACT-01",
)
ok(
    "C shared selection precedes deactivation",
    not errors
    and len(results) == 2
    and not Organization.objects.get(pk=org2).is_active,
)
org3 = create_catalog("organization", "reverse order")
e = catalog.expected_catalog(owner, "organization", org3)
results, errors = race(
    "deactivation before selection",
    lambda: edit_catalog("organization", org3, "deactivate", e=e),
    lambda: work.register_work(
        alice,
        {"direction": d, "operation": o, "organizations": [org3]},
        attempt=token(alice, "OP-01"),
    ),
    history,
    "append",
    lambda *a, **kw: a[0] == "FACT-23",
)
ok(
    "C deactivation forbids newly selected retired",
    set(results) == {1} and "invalid_context" in errors[2],
)
# W serializes edits; assert stale loser and actual post-lock timestamp.
e1 = expected("OP-03")
e2 = expected("OP-03")
results, errors = race(
    "concurrent context edits",
    lambda: change({"description": "winner"}, e=e1),
    lambda: change({"description": "loser"}, e=e2),
    history,
    "append",
    lambda *a, **k: a[0] == "FACT-02",
)
ok(
    "OP03 no lost update",
    set(results) == {1}
    and "stale" in errors[2]
    and Work.objects.get(pk=wid).description == "winner",
)
e = expected("OP-03")
participation = Permission.objects.get(
    content_type__app_label="activity",
    content_type__model="work",
    codename="participate_activity",
)
results, errors = race(
    "revoke during W wait",
    lambda: work.add_work_note(bob, wid, "hold W", attempt=token(bob, "OP-05", wid)),
    lambda: change({"description": "revoked"}, e=e),
    history,
    "append",
    lambda *a, **k: a[0] == "FACT-07",
    while_blocked=lambda: alice.user_permissions.remove(participation),
)
ok(
    "fresh final authorization denies revocation completed before check",
    set(results) == {1}
    and errors[2].startswith("PermissionDenied")
    and Work.objects.get(pk=wid).description == "winner",
)
reject("OP05 revoked replay denied", PermissionDenied, note)
alice.user_permissions.add(participation)
boundaries = []
results, errors = race(
    "timestamp after W wait",
    lambda: work.add_work_note(bob, wid, "hold W", attempt=token(bob, "OP-05", wid)),
    lambda: work.add_work_note(
        alice, wid, "record after W", attempt=token(alice, "OP-05", wid)
    ),
    history,
    "append",
    lambda *a, **k: a[0] == "FACT-07",
    while_blocked=lambda: boundaries.append(timezone.now()),
)
ok(
    "FACT recorded_at after W acquired",
    not errors
    and HistoryFact.objects.get(pk=results[2]["fact_ids"][0]).recorded_at
    >= boundaries[0],
)


# Exact state and ledger rollback for each authorized owner path, after actual confirmation.
def image():
    from activity.models import DocumentKind, OperationKind, Site, WorkSite

    return {
        m.__name__: list(m.objects.order_by("pk").values())
        for m in (
            Work,
            WorkIdentifier,
            WorkOrganization,
            WorkSite,
            Direction,
            OperationKind,
            DocumentKind,
            Organization,
            Site,
            Document,
            WorkDocument,
            HistoryFact,
            HistoryDocument,
            HistoryReference,
            CommandAttempt,
            Request,
            Reminder,
        )
    }


def failure_oracle(label, fn):
    prior = image()
    with patch.object(attempts, "confirm", fail_after_confirmation):
        try:
            fn()
        except RuntimeError as exc:
            assert str(exc) == "injected post-confirmation failure"
        else:
            raise AssertionError(label)
    ok(label, image() == prior)


fresh_ctx = {"direction": d, "operation": o, "context_note": "atomic"}
failure_oracle(
    "OP01 all writes rolled back",
    lambda: work.register_work(alice, fresh_ctx, attempt=token(alice, "OP-01")),
)
failure_oracle("OP04 assignment rolled back", lambda: assign(alice, bob.pk))
failure_oracle(
    "OP05 history and slots rolled back",
    lambda: work.add_work_note(
        alice,
        wid,
        "atomic original",
        original_ids=[doc.pk],
        attempt=token(alice, "OP-05", wid),
    ),
)
failure_oracle(
    "OP24 create rolled back",
    lambda: catalog.change_catalog_value(
        owner,
        "site",
        None,
        "create",
        "atomic site",
        attempt=token(owner, "OP-24", kind="site"),
    ),
)
failure_oracle(
    "OP24 rename rolled back",
    lambda: edit_catalog("direction", d, "rename", "atomic rename"),
)
failure_oracle(
    "OP25 history and reference rolled back",
    lambda: work.correct_work_assertion(
        alice,
        wid,
        noteid,
        "atomic correction",
        "reason",
        expected=expected("OP-25", fact_id=noteid),
        attempt=token(alice, "OP-25", wid),
    ),
)
closure3 = close_fixture("FACT-05")
failure_oracle(
    "OP08 reopen rolled back",
    lambda: work.reopen_work(
        alice,
        wid,
        "atomic reopen",
        expected_closure=expected("OP-08"),
        attempt=token(alice, "OP-08", wid),
    ),
)
ok(
    "OP08 no consumed closure after rollback",
    not HistoryReference.objects.filter(
        target_fact_id=closure3, role="previous_closure"
    ).exists(),
)
reject(
    "OP04 closed no-op rejected",
    ValidationError,
    lambda: assign(alice, alice.pk),
    "state_conflict",
)


# Independent literal payload oracles and physical no-op (tuple version).
def payload(result, kind, actor, subject_field, subject):
    fact = HistoryFact.objects.get(pk=result["fact_ids"][0])
    assert len(result["fact_ids"]) == 1
    assert (fact.kind, fact.actor_id, getattr(fact, subject_field)) == (
        kind,
        actor.pk,
        subject,
    )
    return fact.payload


c2 = {"direction": d, "operation": o, "context_note": "exact detail"}
r1 = work.register_work(alice, c2, attempt=token(alice, "OP-01"))
r2 = work.register_work(alice, c2, attempt=token(alice, "OP-01"))
id2 = r1["subject"]["id"]
ok(
    "OP01 identical intent distinct tokens create independent facts",
    r1["subject"] != r2["subject"]
    and payload(r1, "FACT-01", alice, "work_id", id2)
    == payload(r2, "FACT-01", alice, "work_id", r2["subject"]["id"]),
)
res = change(
    {
        "period": {"start": "2026-01-01", "end": "2026-01-31"},
        "due_date": "2026-02-01",
        "context_note": None,
    },
    actor=alice,
    pk=id2,
)
ok(
    "OP03 exact nullable period and due delta",
    payload(res, "FACT-02", alice, "work_id", id2)
    == {
        "changes": {
            "period": {
                "before": None,
                "after": {"start": "2026-01-01", "end": "2026-01-31"},
            },
            "due_date": {"before": None, "after": "2026-02-01"},
            "context_note": {"before": "exact detail", "after": None},
        },
        "reason": None,
    },
)
res = assign(alice, bob.pk, id2)
ok(
    "OP04 exact before-after identities",
    payload(res, "FACT-03", alice, "work_id", id2)
    == {
        "previous_assignee": {"id": alice.pk, "label": alice.username},
        "new_assignee": {"id": bob.pk, "label": bob.username},
    },
)


def xmin(model, pk):
    table = connection.ops.quote_name(model._meta.db_table)
    with connection.cursor() as c:
        c.execute(f"SELECT xmin::text FROM {table} WHERE id=%s", [pk])
        return c.fetchone()[0]


v = xmin(Work, id2)
ok(
    "OP04 no-op does not update tuple",
    assign(bob, bob.pk, id2)["kind"] == "unchanged" and xmin(Work, id2) == v,
)
ok(
    "OP03 no-op does not update tuple",
    change({"due_date": "2026-02-01"}, actor=bob, pk=id2)["kind"] == "unchanged"
    and xmin(Work, id2) == v,
)
res = work.add_work_note(
    bob,
    id2,
    "actual historical content",
    occurred={"kind": "date", "value": "2026-01-01"},
    attempt=token(bob, "OP-05", id2),
)
ok(
    "OP05 exact text and occurred",
    payload(res, "FACT-07", bob, "work_id", id2)
    == {
        "content": "actual historical content",
        "occurred": {"kind": "date", "value": "2026-01-01"},
    }
    and xmin(Work, id2) == v,
)
other_fact = res["fact_ids"][0]
reject(
    "OP25 foreign assertion rejected",
    ValidationError,
    lambda: expected("OP-25", fact_id=other_fact),
    "invalid_assertion",
)
n = expected("OP-25", bob, id2, fact_id=other_fact)
res = work.correct_work_assertion(
    bob,
    id2,
    other_fact,
    "actual day 2",
    "wrong day",
    expected=n,
    attempt=token(bob, "OP-25", id2),
)
ok(
    "OP25 exact correction payload",
    payload(res, "FACT-24", bob, "work_id", id2)
    == {"correction": "actual day 2", "reason": "wrong day"}
    and xmin(Work, id2) == v,
)
n2 = expected("OP-25", bob, id2, fact_id=other_fact)
res2 = work.correct_work_assertion(
    bob,
    id2,
    other_fact,
    "actual day 3",
    "new evidence",
    expected=n2,
    attempt=token(bob, "OP-25", id2),
)
ok(
    "OP25 subsequent correction retains both facts",
    HistoryReference.objects.filter(
        target_fact_id=other_fact, role="corrected_assertion"
    ).count()
    == 2
    and res2["fact_ids"] != res["fact_ids"],
)
res = work.reopen_work(
    alice,
    wid,
    "reopen synthetic",
    expected_closure=expected("OP-08"),
    attempt=token(alice, "OP-08", wid),
)
ok(
    "OP08 exact cause payload",
    payload(res, "FACT-06", alice, "work_id", wid) == {"reason": "reopen synthetic"},
)
reject(
    "OP08 fresh open cannot reopen",
    ValidationError,
    lambda: work.reopen_work(
        alice,
        wid,
        "again",
        expected_closure=expected("OP-08"),
        attempt=token(alice, "OP-08", wid),
    ),
    "state_conflict",
)
original = Direction.objects.get(pk=d)
res = edit_catalog("direction", d, "rename", "Exact label")
ok(
    "OP24 exact identity and before-after",
    payload(res, "FACT-23", owner, "direction_id", d)
    == {
        "changes": {
            "identity": {"kind": "direction", "id": d},
            "before": {
                "code": original.code,
                "is_active": True,
                "label": original.label,
            },
            "after": {"code": original.code, "is_active": True, "label": "Exact label"},
        }
    },
)
vcat = xmin(Direction, d)
ok(
    "OP24 no-op does not update tuple",
    edit_catalog("direction", d, "rename", "Exact label")["kind"] == "unchanged"
    and xmin(Direction, d) == vcat,
)
print(json.dumps({"checks": checks, "count": len(checks), "races": races}, indent=2))
