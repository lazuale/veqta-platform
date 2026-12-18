"""Independent S04 oracles under the real runtime role, with S05 invalid-original guards."""

import json
import threading
import time
from datetime import UTC, date, datetime, timedelta
from datetime import timezone as tz
from unittest.mock import patch

import django
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import close_old_connections, connection
from django.http import Http404

django.setup()

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission

from activity import attempts, history, work
from activity import obligations as ob
from activity.models import (
    CommandAttempt,
    Direction,
    HistoryDocument,
    HistoryFact,
    HistoryReference,
    OperationKind,
    Reminder,
    Request,
    Work,
    WorkIdentifier,
    WorkOrganization,
    WorkSite,
)

checks = []
races = []
DAY = date(2026, 1, 1)
DUE = date(2026, 2, 1)
MOMENT = datetime(2026, 2, 1, 10, tzinfo=UTC)
User = get_user_model()


def ok(label, condition):
    assert condition, label
    checks.append(label)


def image():
    return {
        m.__name__: list(m.objects.order_by("pk").values())
        for m in (
            Work,
            WorkIdentifier,
            WorkOrganization,
            WorkSite,
            Request,
            Reminder,
            HistoryFact,
            HistoryReference,
            HistoryDocument,
            CommandAttempt,
        )
    }


def reject(label, exc, fn, code=None):
    before = image()
    try:
        fn()
    except exc as error:
        if code:
            assert error.code == code, (label, error)
    else:
        raise AssertionError(label)
    ok(label, image() == before)


def employee(name, *extra):
    actor = User.objects.create_user(username="s04-" + name, password="synthetic")
    actor.user_permissions.add(
        *Permission.objects.filter(
            content_type__app_label="activity",
            content_type__model="work",
            codename__in=("view_work", "participate_activity", *extra),
        )
    )
    return actor


alice = employee("alice")
bob = employee("bob")
manager = employee("manager", "manage_activity")
outsider = User.objects.create_superuser(username="s04-super", password="synthetic")
direction = Direction.objects.create(
    label="S04 direction", code="S04_D", is_active=True
)
operation = OperationKind.objects.create(
    label="S04 operation", code="S04_O", is_active=True
)
ctx = {
    "direction": direction.pk,
    "operation": operation.pk,
    "context_note": "actual context",
}


def token(actor, op, wid=None, *, rid=None, mid=None):
    scope = {"kind": "creation"} if wid is None else {"work_id": wid}
    if rid is not None:
        scope["request_id"] = rid
    if mid is not None:
        scope["reminder_id"] = mid
    return attempts.issue_attempt(actor.pk, op, scope)


def wid(result):
    return result["subject"]["id"]


def open_work(actor=alice):
    return wid(work.register_work(actor, ctx, attempt=token(actor, "OP-01")))


def request(w, actor=alice, *, t=None, subject="actual request"):
    return ob.register_request(
        actor,
        w,
        subject,
        "external contact",
        DAY,
        DUE,
        attempt=t or token(actor, "OP-14", w),
    )


def reminder(w, req=None, actor=alice, *, t=None, instant=MOMENT):
    return ob.create_reminder(
        actor, w, req, instant, "follow up", attempt=t or token(actor, "OP-20", w)
    )


def we(w, op, actor=alice):
    return work.expected_work(actor, w, op)


def re(r, op, actor=alice):
    return ob.expected_request(actor, r, op)


def me(m, op, actor=alice):
    return ob.expected_reminder(actor, m, op)


def rt(r, op, actor=alice):
    return token(actor, op, Request.objects.get(pk=r).work_id, rid=r)


def mt(m, op, actor=alice):
    return token(actor, op, Reminder.objects.get(pk=m).work_id, mid=m)


def complete(w, actor=alice, *, e=None, t=None):
    return work.complete_work(
        actor,
        w,
        DAY,
        "actual result",
        expected=e or we(w, "OP-06", actor),
        attempt=t or token(actor, "OP-06", w),
    )


def cancel(w, actor=alice, *, e=None, t=None):
    return work.cancel_work(
        actor,
        w,
        "no_longer_needed",
        "actual cancellation",
        expected=e or we(w, "OP-07", actor),
        attempt=t or token(actor, "OP-07", w),
    )


def response(r, assessment="sufficient", actor=bob, *, e=None, t=None):
    return ob.record_response(
        actor,
        r,
        DAY,
        "response",
        assessment=assessment,
        expected=e or re(r, "OP-16", actor),
        attempt=t or rt(r, "OP-16", actor),
    )


def transfer(r, due, actor=alice, *, e=None, t=None):
    return ob.reschedule_request(
        actor,
        r,
        due,
        "agreed",
        expected=e or re(r, "OP-17", actor),
        attempt=t or rt(r, "OP-17", actor),
    )


def cancel_req(r, actor=alice, *, e=None, t=None):
    return ob.cancel_request(
        actor,
        r,
        "registration_error",
        "incorrect request",
        expected=e or re(r, "OP-18", actor),
        attempt=t or rt(r, "OP-18", actor),
    )


def correct(r, f, actor=alice, *, e=None, t=None):
    return ob.correct_sufficiency(
        actor,
        r,
        f,
        "only partial actually",
        expected=e or re(r, "OP-19", actor),
        attempt=t or rt(r, "OP-19", actor),
    )


def move(m, moment, actor=alice, *, e=None, t=None):
    return ob.reschedule_reminder(
        actor,
        m,
        moment,
        "reschedule",
        expected=e or me(m, "OP-21", actor),
        attempt=t or mt(m, "OP-21", actor),
    )


def handle(m, actor=bob, *, e=None, t=None):
    return ob.handle_reminder(
        actor,
        m,
        "called recipient",
        {"kind": "date", "value": DAY.isoformat()},
        expected=e or me(m, "OP-22", actor),
        attempt=t or mt(m, "OP-22", actor),
    )


def stop(m, actor=alice, *, e=None, t=None):
    return ob.stop_reminder(
        actor,
        m,
        "no longer needed",
        expected=e or me(m, "OP-23", actor),
        attempt=t or mt(m, "OP-23", actor),
    )


def state(model, pk):
    return model.objects.get(pk=pk).state


def fact(result, i=0):
    return HistoryFact.objects.get(pk=result["fact_ids"][i])


def payload(result, kind, actor, field, subject, i=0):
    f = fact(result, i)
    assert (f.kind, f.actor_id, getattr(f, field)) == (kind, actor.pk, subject)
    return f.payload


def refs(f, role):
    return list(
        HistoryReference.objects.filter(fact_id=f, role=role).values_list(
            "target_fact_id", flat=True
        )
    )


def xmin(model, pk):
    table = connection.ops.quote_name(model._meta.db_table)
    with connection.cursor() as c:
        c.execute(f"SELECT xmin::text FROM {table} WHERE id=%s", [pk])
        return c.fetchone()[0]


# OP02 direct completed route: actual outcome, not a fictional transition.
t = token(alice, "OP-02")
direct = work.register_completed_work(
    alice, ctx, DAY, "done outside platform", attempt=t
)
w0 = wid(direct)
ok(
    "OP02 direct completed own fact",
    state(Work, w0) == "completed" and Work.objects.get(pk=w0).assignee_id == alice.pk,
)
ok(
    "OP02 exact two facts and no intermediate state",
    list(
        HistoryFact.objects.filter(work_id=w0)
        .order_by("id")
        .values_list("kind", flat=True)
    )
    == ["FACT-01", "FACT-04"]
    and fact(direct).payload["initial_state"] == "completed"
    and payload(direct, "FACT-04", alice, "work_id", w0, 1)
    == {"performed_date": DAY.isoformat(), "result_text": "done outside platform"},
)
before = image()
ok(
    "OP02 same token replay",
    work.register_completed_work(alice, ctx, DAY, "done outside platform", attempt=t)
    == direct
    and image() == before,
)
reject(
    "OP02 different intent same token",
    attempts.AttemptConflict,
    lambda: work.register_completed_work(alice, ctx, DAY, "changed", attempt=t),
)
reject(
    "OP02 originals require explicit open registration",
    ValidationError,
    lambda: work.register_completed_work(
        alice, ctx, DAY, "text", [1], attempt=token(alice, "OP-02")
    ),
    "open_registration_required",
)
reject(
    "OP02 future actual date",
    ValidationError,
    lambda: work.register_completed_work(
        alice, ctx, date(9999, 1, 1), "text", attempt=token(alice, "OP-02")
    ),
    "future_fact",
)
reject(
    "OP02 result required",
    ValidationError,
    lambda: work.register_completed_work(
        alice, ctx, DAY, " ", attempt=token(alice, "OP-02")
    ),
)
reject(
    "OP02 technical superuser no bypass",
    Http404,
    lambda: work.register_completed_work(
        outsider, ctx, DAY, "text", attempt=token(outsider, "OP-02")
    ),
)
reject(
    "OP02 receipt requires both FACT01 and FACT04",
    ValidationError,
    lambda: attempts.validate_result(
        "OP-02", {"kind": "creation"}, {**direct, "fact_ids": [direct["fact_ids"][0]]}
    ),
)

w = open_work()
t = token(bob, "OP-14", w)
rr = request(w, bob, t=t)
r = wid(rr)
ok(
    "OP14 exact pending and FACT13",
    state(Request, r) == "pending"
    and payload(rr, "FACT-13", bob, "request_id", r)
    == {
        "sent_date": DAY.isoformat(),
        "initial_due_date": DUE.isoformat(),
        "subject_and_recipient": {
            "subject": "actual request",
            "recipient": "external contact",
        },
    },
)
before = image()
ok("OP14 replay", request(w, bob, t=t) == rr and image() == before)
ok("OP14 independent identical request", wid(request(w, bob)) != r)
reject("OP14 closed parent", ValidationError, lambda: request(w0), "state_conflict")
reject(
    "OP14 unconfirmed originals rejected",
    ValidationError,
    lambda: ob.register_request(
        alice, w, "s", "r", DAY, DUE, [1], attempt=token(alice, "OP-14", w)
    ),
    "invalid_original",
)
reject(
    "OP14 mandatory due",
    ValidationError,
    lambda: ob.register_request(
        alice, w, "s", "r", DAY, None, attempt=token(alice, "OP-14", w)
    ),
)
reject(
    "OP14 no future dispatch",
    ValidationError,
    lambda: ob.register_request(
        alice, w, "s", "r", date(9999, 1, 1), DUE, attempt=token(alice, "OP-14", w)
    ),
    "future_fact",
)
ok("OP14 no automatic reminder", not Reminder.objects.filter(work_id=w).exists())
reject(
    "OP06 pending blocks close",
    ValidationError,
    lambda: complete(w),
    "pending_requests",
)
reject("OP06 non-owner denied", PermissionDenied, lambda: complete(w, bob))
reject(
    "OP06 unconfirmed originals rejected",
    ValidationError,
    lambda: work.complete_work(
        alice,
        w,
        DAY,
        "text",
        [1],
        expected=we(w, "OP-06"),
        attempt=token(alice, "OP-06", w),
    ),
    "invalid_original",
)
reject(
    "OP06 blank no-file result",
    ValidationError,
    lambda: work.complete_work(
        alice, w, DAY, None, expected=we(w, "OP-06"), attempt=token(alice, "OP-06", w)
    ),
)

t = rt(r, "OP-15", bob)
c = ob.record_contact(bob, r, DAY, "call", attempt=t)
ok(
    "OP15 append-only exact past contact",
    payload(c, "FACT-14", bob, "request_id", r)
    == {"contact_date": DAY.isoformat(), "content": "call"}
    and Request.objects.get(pk=r).due_date == DUE
    and state(Request, r) == "pending",
)
ok("OP15 replay", ob.record_contact(bob, r, DAY, "call", attempt=t) == c)
ok(
    "OP15 identical content distinct contact",
    ob.record_contact(bob, r, DAY, "call", attempt=rt(r, "OP-15", bob))["fact_ids"]
    != c["fact_ids"],
)
reject(
    "OP15 unconfirmed originals rejected",
    ValidationError,
    lambda: ob.record_contact(bob, r, DAY, "call", [1], attempt=rt(r, "OP-15", bob)),
    "invalid_original",
)

e = re(r, "OP-17")
v = xmin(Request, r)
ok(
    "OP17 same due receipt-only xmin",
    transfer(r, DUE, e=e)["kind"] == "unchanged" and xmin(Request, r) == v,
)
p = transfer(r, DUE + timedelta(days=1), e=e)
ok(
    "OP17 exact old/new and reason",
    payload(p, "FACT-16", alice, "request_id", r)
    == {
        "previous_due_date": DUE.isoformat(),
        "new_due_date": (DUE + timedelta(days=1)).isoformat(),
        "reason": "agreed",
    },
)
transfer(r, DUE)
reject("OP17 date ABA", ValidationError, lambda: transfer(r, DUE, e=e), "stale")
reject("OP17 member not owner", PermissionDenied, lambda: transfer(r, DUE, bob))
ok(
    "OP17 original due retained",
    fact(rr).payload["initial_due_date"] == DUE.isoformat(),
)

lm = wid(reminder(w, r, bob))
im = wid(reminder(w, None, alice))
hm = wid(reminder(w, r, alice))
ok(
    "OP20 independent and linked exact identities",
    Reminder.objects.get(pk=im).request_id is None
    and Reminder.objects.get(pk=lm).request_id == r,
)
ok(
    "OP20 FACT19 exact snapshot",
    HistoryFact.objects.get(reminder_id=lm, kind="FACT-19").payload
    == {
        "action_context": {"work_id": w, "action_note": "follow up"},
        "initial_attention_at": MOMENT.isoformat(),
        "request_identity_snapshot": {"id": r, "label": "actual request"},
    },
)
reject("OP20 cross-parent link", Http404, lambda: reminder(w0, r))
reject("OP20 closed work", ValidationError, lambda: reminder(w0), "state_conflict")
reject(
    "OP20 naive time",
    ValidationError,
    lambda: reminder(w, None, instant=datetime(2026, 1, 1)),
    "invalid_instant",
)
t = token(alice, "OP-20", w)
rp = reminder(w, None, t=t)
ok("OP20 repeat one reminder", reminder(w, None, t=t) == rp)

e = me(lm, "OP-21", bob)
v = xmin(Reminder, lm)
ok(
    "OP21 timezone-equivalent receipt no row update",
    move(lm, MOMENT.astimezone(tz(timedelta(hours=3))), bob, e=e)["kind"] == "unchanged"
    and xmin(Reminder, lm) == v,
)
p = move(lm, MOMENT + timedelta(hours=1), bob, e=e)
ok(
    "OP21 exact moments",
    payload(p, "FACT-20", bob, "reminder_id", lm)
    == {
        "previous_and_new_attention": {
            "previous": MOMENT.isoformat(),
            "new": (MOMENT + timedelta(hours=1)).isoformat(),
        },
        "reason": "reschedule",
    },
)
move(lm, MOMENT, bob)
reject("OP21 moment ABA", ValidationError, lambda: move(lm, MOMENT, bob, e=e), "stale")
reject(
    "OP21 unrelated employee cannot transfer",
    PermissionDenied,
    lambda: move(im, MOMENT, bob),
)
p = handle(hm, bob)
ok(
    "OP22 actual handling not fulfillment",
    payload(p, "FACT-21", bob, "reminder_id", hm)
    == {
        "action": "called recipient",
        "occurred": {"kind": "date", "value": DAY.isoformat()},
    }
    and state(Reminder, hm) == "handled"
    and state(Request, r) == "pending"
    and state(Work, w) == "open",
)
reject(
    "OP22 handled cannot repeat new token",
    ValidationError,
    lambda: handle(hm),
    "state_conflict",
)
sm = wid(reminder(w, None, bob))
p = stop(sm, bob)
ok(
    "OP23 creator stop exact no causal ref",
    state(Reminder, sm) == "stopped"
    and payload(p, "FACT-22", bob, "reminder_id", sm) == {"reason": "no longer needed"}
    and refs(p["fact_ids"][0], "causal_closure") == [],
)
reject("OP23 noncreator nonmanager", PermissionDenied, lambda: stop(im, bob))
reject(
    "OP23 stopped not handled", ValidationError, lambda: handle(sm), "state_conflict"
)

e = re(r, "OP-16", bob)
v = xmin(Request, r)
p = response(r, "partial", e=e)
ok(
    "OP16 partial exact state and no row update",
    payload(p, "FACT-15", bob, "request_id", r)
    == {
        "response_date": DAY.isoformat(),
        "response_text": "response",
        "control_outcome": {
            "classification": "partial",
            "before": "pending",
            "after": "pending",
        },
    }
    and xmin(Request, r) == v
    and state(Reminder, lm) == "active",
)
transfer(r, DUE + timedelta(days=3))
result = response(r, e=e)
cause = result["fact_ids"][0]
ok(
    "OP16 sufficient exact epoch independent of due/partial",
    payload(result, "FACT-15", bob, "request_id", r)["control_outcome"]
    == {"classification": "sufficient", "before": "pending", "after": "fulfilled"},
)
ok(
    "OP16 stops only active linked",
    state(Reminder, lm) == "stopped"
    and state(Reminder, hm) == "handled"
    and state(Reminder, im) == "active"
    and len(result["fact_ids"]) == 2
    and refs(result["fact_ids"][1], "causal_closure") == [cause],
)
reject(
    "OP16 reject stale pending as late",
    ValidationError,
    lambda: response(r, "late", e=e),
    "stale",
)
reject(
    "OP15 closed request",
    ValidationError,
    lambda: ob.record_contact(bob, r, DAY, "late", attempt=rt(r, "OP-15", bob)),
    "state_conflict",
)
reject("OP20 fulfilled link", ValidationError, lambda: reminder(w, r), "state_conflict")
p = response(r, "late")
ok(
    "OP16 late explicit append-only",
    fact(p).payload["control_outcome"]
    == {"classification": "late", "before": "fulfilled", "after": "fulfilled"}
    and state(Request, r) == "fulfilled",
)
reject(
    "OP16 unconfirmed original rejected",
    ValidationError,
    lambda: ob.record_response(
        bob,
        r,
        DAY,
        "late",
        [1],
        assessment="late",
        expected=re(r, "OP-16", bob),
        attempt=rt(r, "OP-16", bob),
    ),
    "invalid_original",
)
reject(
    "OP19 late fact not sufficient",
    ValidationError,
    lambda: correct(r, p["fact_ids"][0]),
    "state_conflict",
)
e19 = re(r, "OP-19")
cor = correct(r, cause, e=e19)
ok(
    "OP19 exact effective ref and original due retained",
    state(Request, r) == "pending"
    and refs(cor["fact_ids"][0], "corrected_sufficiency") == [cause]
    and fact(cor).payload == {"reason": "only partial actually"}
    and Request.objects.get(pk=r).due_date == DUE + timedelta(days=3)
    and state(Reminder, lm) == "stopped",
)
reject("OP16 control ABA", ValidationError, lambda: response(r, e=e), "stale")
reject(
    "OP19 already corrected fresh attempt",
    ValidationError,
    lambda: correct(r, cause, e=e19),
    "stale",
)
newm = wid(reminder(w, r))
newres = response(r)
ok(
    "OP19 no old reminder reactivation",
    state(Reminder, newm) == "stopped" and state(Reminder, lm) == "stopped",
)
reject(
    "OP19 not latest effective sufficient",
    ValidationError,
    lambda: correct(r, cause),
    "state_conflict",
)
reject(
    "OP02 forged cascade results",
    ValidationError,
    lambda: attempts.validate_result(
        "OP-02",
        {"kind": "creation"},
        {**direct, "fact_ids": [direct["fact_ids"][0], newres["fact_ids"][0]]},
    ),
)

# OP18 separate cancellation stops linked only; Work cancellation uses one parent cause.
r2 = Request.objects.filter(work_id=w, state="pending").get().pk
m2 = wid(reminder(w, r2))
p = cancel_req(r2)
ok(
    "OP18 exact independent cancellation facts",
    payload(p, "FACT-17", alice, "request_id", r2)
    == {
        "reason_kind_and_text": {
            "kind": "registration_error",
            "text": "incorrect request",
        }
    }
    and refs(p["fact_ids"][0], "parent_cancellation") == []
    and refs(p["fact_ids"][1], "causal_closure") == [p["fact_ids"][0]]
    and state(Reminder, m2) == "stopped"
    and state(Reminder, im) == "active",
)
p = response(r2, "late")
ok(
    "OP16 explicit late for cancelled",
    fact(p).payload["control_outcome"]
    == {"classification": "late", "before": "cancelled", "after": "cancelled"},
)
e = we(w, "OP-06")
t = token(alice, "OP-06", w)
p = complete(w, e=e, t=t)
ok(
    "OP06 exact completion all active reminders stopped",
    state(Work, w) == "completed"
    and fact(p).payload
    == {"performed_date": DAY.isoformat(), "result_text": "actual result"}
    and not Reminder.objects.filter(work_id=w, state="active").exists()
    and all(refs(f, "causal_closure") == [p["fact_ids"][0]] for f in p["fact_ids"][1:])
    and state(Reminder, hm) == "handled",
)
ok("OP06 same attempt replay", complete(w, e=e, t=t) == p)
reject(
    "OP06 new attempt closed", ValidationError, lambda: complete(w), "state_conflict"
)
reject(
    "OP19 closed Work",
    ValidationError,
    lambda: correct(r, newres["fact_ids"][0]),
    "state_conflict",
)
ok(
    "OP16 late after parent closure",
    response(r, "late")["kind"] == "changed" and state(Work, w) == "completed",
)
work.reopen_work(
    alice,
    w,
    "new context",
    expected_closure=we(w, "OP-08"),
    attempt=token(alice, "OP-08", w),
)
reject("OP06 Work lifecycle ABA", ValidationError, lambda: complete(w, e=e), "stale")
ok(
    "OP08 no child resurrection",
    not Reminder.objects.filter(work_id=w, state="active").exists()
    and not Request.objects.filter(work_id=w, state="pending").exists(),
)

w2 = open_work()
r3 = wid(request(w2))
r4 = wid(request(w2))
r5 = wid(request(w2))
response(r5)
ma = wid(reminder(w2, r3))
mb = wid(reminder(w2, r4))
mc = wid(reminder(w2))
md = wid(reminder(w2, r3))
handle(md)
p = cancel(w2)
facts = [HistoryFact.objects.get(pk=f) for f in p["fact_ids"]]
ok(
    "OP07 exact primary and sorted child order",
    [f.kind for f in facts]
    == ["FACT-05", "FACT-17", "FACT-17", "FACT-22", "FACT-22", "FACT-22"]
    and [f.request_id for f in facts[1:3]] == [r3, r4]
    and [f.reminder_id for f in facts[3:]] == [ma, mb, mc],
)
ok(
    "OP07 parent cancellation refs exact",
    all(refs(f.pk, "parent_cancellation") == [facts[0].pk] for f in facts[1:3])
    and all(refs(f.pk, "causal_closure") == [facts[0].pk] for f in facts[3:]),
)
ok(
    "OP07 retains fulfilled and handled",
    state(Work, w2) == "cancelled"
    and state(Request, r5) == "fulfilled"
    and state(Reminder, md) == "handled"
    and not Request.objects.filter(work_id=w2, state="pending").exists()
    and not Reminder.objects.filter(work_id=w2, state="active").exists(),
)
ok(
    "OP07 no fabricated performed fact",
    not HistoryFact.objects.filter(work_id=w2, kind="FACT-04").exists(),
)
reject(
    "OP07 foreign cascade receipt rejected",
    ValidationError,
    lambda: attempts.validate_result(
        "OP-07",
        {"work_id": w2},
        {**p, "fact_ids": [*p["fact_ids"], newres["fact_ids"][-1]]},
    ),
)


def race(label, fn1, fn2, hook_module, hook_name, hold_predicate, while_blocked=None):
    entered, release, started = threading.Event(), threading.Event(), threading.Event()
    pids, results, errors = {}, {}, {}
    original = getattr(hook_module, hook_name)

    def hook(*args, **kwargs):
        result = original(*args, **kwargs)
        if threading.current_thread().name == "s04-first" and hold_predicate(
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
        a = threading.Thread(target=worker, args=(1, fn1), name="s04-first")
        b = threading.Thread(target=worker, args=(2, fn2), name="s04-second")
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


# Both legal serialization orders for critical parent-child and sibling pairs.
def winner(label, fn1, fn2, kind, loser=None):
    results, errors = race(
        label, fn1, fn2, history, "append", lambda *a, **k: a[0] == kind
    )
    if loser:
        ok(label + " exact outcomes", set(results) == {1} and loser in errors[2])
    else:
        ok(label + " exact outcomes", len(results) == 2 and not errors)
    return results


for first_complete in (True, False):
    w3 = open_work()
    e = we(w3, "OP-06")
    if first_complete:
        winner(
            "close before request",
            lambda e=e, w3=w3: complete(w3, e=e),
            lambda w3=w3: request(w3),
            "FACT-04",
            "state_conflict",
        )
        ok(
            "closed before request no child",
            not Request.objects.filter(work_id=w3).exists(),
        )
    else:
        winner(
            "request before close",
            lambda w3=w3: request(w3),
            lambda e=e, w3=w3: complete(w3, e=e),
            "FACT-13",
            "pending_requests",
        )
        ok(
            "request before close parent open",
            state(Work, w3) == "open"
            and Request.objects.filter(work_id=w3, state="pending").count() == 1,
        )
for first_complete in (True, False):
    w3 = open_work()
    e = we(w3, "OP-06")
    if first_complete:
        winner(
            "close before reminder",
            lambda e=e, w3=w3: complete(w3, e=e),
            lambda w3=w3: reminder(w3),
            "FACT-04",
            "state_conflict",
        )
    else:
        result = winner(
            "reminder before close",
            lambda w3=w3: reminder(w3),
            lambda e=e, w3=w3: complete(w3, e=e),
            "FACT-19",
        )
        ok(
            "created reminder stopped by closer",
            state(Reminder, wid(result[1])) == "stopped"
            and refs(result[2]["fact_ids"][1], "causal_closure")
            == [result[2]["fact_ids"][0]],
        )
for first_cancel in (True, False):
    w3 = open_work()
    r6 = wid(request(w3))
    m = wid(reminder(w3, r6))
    ew = we(w3, "OP-07")
    er = re(r6, "OP-16", bob)
    if first_cancel:
        winner(
            "work cancel before sufficient",
            lambda ew=ew, w3=w3: cancel(w3, e=ew),
            lambda er=er, r6=r6: response(r6, e=er),
            "FACT-05",
            "stale",
        )
        ok(
            "cancel first both stopped/cancelled",
            state(Request, r6) == "cancelled" and state(Reminder, m) == "stopped",
        )
    else:
        result = winner(
            "sufficient before work cancel",
            lambda er=er, r6=r6: response(r6, e=er),
            lambda ew=ew, w3=w3: cancel(w3, e=ew),
            "FACT-15",
        )
        ok(
            "fulfilled child preserved no repeated stop",
            state(Request, r6) == "fulfilled" and len(result[2]["fact_ids"]) == 1,
        )
for first_cancel in (True, False):
    w3 = open_work()
    r6 = wid(request(w3))
    m = wid(reminder(w3, r6))
    ec = re(r6, "OP-18")
    er = re(r6, "OP-16", bob)
    if first_cancel:
        winner(
            "request cancel before sufficient",
            lambda ec=ec, r6=r6: cancel_req(r6, e=ec),
            lambda er=er, r6=r6: response(r6, e=er),
            "FACT-17",
            "stale",
        )
        ok(
            "request cancel wins",
            state(Request, r6) == "cancelled" and state(Reminder, m) == "stopped",
        )
    else:
        winner(
            "sufficient before request cancel",
            lambda er=er, r6=r6: response(r6, e=er),
            lambda ec=ec, r6=r6: cancel_req(r6, e=ec),
            "FACT-15",
            "stale",
        )
        ok(
            "response wins",
            state(Request, r6) == "fulfilled" and state(Reminder, m) == "stopped",
        )
for first_response in (True, False):
    w3 = open_work()
    r6 = wid(request(w3))
    er = re(r6, "OP-16", bob)
    if first_response:
        winner(
            "sufficient before linked reminder",
            lambda er=er, r6=r6: response(r6, e=er),
            lambda r6=r6, w3=w3: reminder(w3, r6),
            "FACT-15",
            "state_conflict",
        )
    else:
        result = winner(
            "linked reminder before sufficient",
            lambda r6=r6, w3=w3: reminder(w3, r6),
            lambda er=er, r6=r6: response(r6, e=er),
            "FACT-19",
        )
        ok("linked creation stopped", state(Reminder, wid(result[1])) == "stopped")
for first_cancel in (True, False):
    w3 = open_work()
    m = wid(reminder(w3))
    ew = we(w3, "OP-07")
    em = me(m, "OP-22", bob)
    if first_cancel:
        winner(
            "cancel before handle",
            lambda ew=ew, w3=w3: cancel(w3, e=ew),
            lambda em=em, m=m: handle(m, e=em),
            "FACT-05",
            "stale",
        )
        ok("cancel first stopped", state(Reminder, m) == "stopped")
    else:
        result = winner(
            "handle before cancel",
            lambda em=em, m=m: handle(m, e=em),
            lambda ew=ew, w3=w3: cancel(w3, e=ew),
            "FACT-21",
        )
        ok(
            "handle first preserved",
            state(Reminder, m) == "handled" and len(result[2]["fact_ids"]) == 1,
        )
for first_move in (True, False):
    w3 = open_work()
    r6 = wid(request(w3))
    ed = re(r6, "OP-17")
    er = re(r6, "OP-16", bob)
    if first_move:
        winner(
            "due move before sufficient",
            lambda ed=ed, r6=r6: transfer(r6, DUE + timedelta(days=1), e=ed),
            lambda er=er, r6=r6: response(r6, e=er),
            "FACT-16",
        )
        ok(
            "due not control transition",
            state(Request, r6) == "fulfilled"
            and Request.objects.get(pk=r6).due_date == DUE + timedelta(days=1),
        )
    else:
        winner(
            "sufficient before due move",
            lambda er=er, r6=r6: response(r6, e=er),
            lambda ed=ed, r6=r6: transfer(r6, DUE + timedelta(days=1), e=ed),
            "FACT-15",
            "stale",
        )
for first_move in (True, False):
    w3 = open_work()
    m = wid(reminder(w3))
    em = me(m, "OP-21")
    eh = me(m, "OP-22", bob)
    if first_move:
        winner(
            "moment before handle",
            lambda em=em, m=m: move(m, MOMENT + timedelta(hours=1), e=em),
            lambda eh=eh, m=m: handle(m, e=eh),
            "FACT-20",
        )
        ok("moment not active transition", state(Reminder, m) == "handled")
    else:
        winner(
            "handle before moment",
            lambda eh=eh, m=m: handle(m, e=eh),
            lambda em=em, m=m: move(m, MOMENT + timedelta(hours=1), e=em),
            "FACT-21",
            "stale",
        )
w3 = open_work()
e6 = we(w3, "OP-06")
e7 = we(w3, "OP-07")
winner(
    "complete before cancellation",
    lambda: complete(w3, e=e6),
    lambda: cancel(w3, e=e7),
    "FACT-04",
    "stale",
)
w3 = open_work()
e6 = we(w3, "OP-06")
e7 = we(w3, "OP-07")
winner(
    "cancel before completion",
    lambda: cancel(w3, e=e7),
    lambda: complete(w3, e=e6),
    "FACT-05",
    "stale",
)
w3 = open_work()
t = token(alice, "OP-14", w3)
result = winner(
    "same request token", lambda: request(w3, t=t), lambda: request(w3, t=t), "FACT-13"
)
ok(
    "same token exactly one child",
    result[1] == result[2] and Request.objects.filter(work_id=w3).count() == 1,
)
# Actual revocation between early protected intent and W acquisition.
w3 = open_work()
r6 = wid(request(w3))
e = re(r6, "OP-17")
participate = Permission.objects.get(
    content_type__app_label="activity",
    content_type__model="work",
    codename="participate_activity",
)
results, errors = race(
    "revoke during W wait",
    lambda: ob.record_contact(bob, r6, DAY, "hold", attempt=rt(r6, "OP-15", bob)),
    lambda: transfer(r6, DUE + timedelta(days=1), e=e),
    history,
    "append",
    lambda *a, **k: a[0] == "FACT-14",
    while_blocked=lambda: alice.user_permissions.remove(participate),
)
ok(
    "fresh auth rejects revoke",
    set(results) == {1}
    and errors[2].startswith("PermissionDenied")
    and Request.objects.get(pk=r6).due_date == DUE,
)
alice.user_permissions.add(participate)

# Atomic failure injection after genuine receipt confirmation for all 13 operations.
original_confirm = attempts.confirm


def fail_confirm(*a, **k):
    original_confirm(*a, **k)
    raise RuntimeError("injected post-confirmation")


def atomic_failure(label, fn):
    with patch.object(attempts, "confirm", fail_confirm):
        reject(label, RuntimeError, fn)


w3 = open_work()
m = wid(reminder(w3))
e = we(w3, "OP-06")
t = token(alice, "OP-06", w3)
atomic_failure(
    "OP06 rollback terminal, stops, references, receipt", lambda: complete(w3, e=e, t=t)
)
ok("OP06 retry after rollback", complete(w3, e=e, t=t)["kind"] == "changed")
w3 = open_work()
r6 = wid(request(w3))
m = wid(reminder(w3, r6))
m2 = wid(reminder(w3))
atomic_failure("OP07 rollback all children and receipt", lambda: cancel(w3))
atomic_failure(
    "OP02 rollback both facts and work",
    lambda: work.register_completed_work(
        alice, ctx, DAY, "text", attempt=token(alice, "OP-02")
    ),
)
atomic_failure("OP14 rollback request and ledger", lambda: request(w3))
atomic_failure(
    "OP15 rollback contact",
    lambda: ob.record_contact(bob, r6, DAY, "contact", attempt=rt(r6, "OP-15", bob)),
)
atomic_failure("OP16 rollback sufficient and linked stop", lambda: response(r6))
atomic_failure("OP17 rollback due", lambda: transfer(r6, DUE + timedelta(days=1)))
atomic_failure("OP18 rollback cancel and linked stop", lambda: cancel_req(r6))
atomic_failure("OP20 rollback reminder", lambda: reminder(w3, r6))
atomic_failure("OP21 rollback instant", lambda: move(m, MOMENT + timedelta(hours=1)))
atomic_failure("OP22 rollback handled", lambda: handle(m))
atomic_failure("OP23 rollback stopped", lambda: stop(m))
p = response(r6)
atomic_failure(
    "OP19 rollback correction and ref", lambda: correct(r6, p["fact_ids"][0])
)
# Mid-cascade cut, not only end-of-transaction cut.
real_append = history.append


def cut(*a, **k):
    result = real_append(*a, **k)
    if a[0] == "FACT-22":
        raise RuntimeError("injected after first stop")
    return result


with patch.object(history, "append", cut):
    reject("OP07 intermediate real stop rollback", RuntimeError, lambda: cancel(w3))


# Remaining S04/S03 cross-owner critical pairs, both applicable orders.
def pair_assignment_close(first_assignment):
    w3 = open_work()
    ea = work.expected_work(alice, w3, "OP-04", assignee_id=bob.pk)
    ec = we(w3, "OP-06")

    def assign():
        return work.assign_work(
            alice, w3, bob.pk, expected=ea, attempt=token(alice, "OP-04", w3)
        )

    if first_assignment:
        winner(
            "assignment before close",
            assign,
            lambda: complete(w3, e=ec),
            "FACT-03",
            "PermissionDenied",
        )
        ok(
            "new assignee retains open",
            state(Work, w3) == "open" and Work.objects.get(pk=w3).assignee_id == bob.pk,
        )
    else:
        winner(
            "close before assignment",
            lambda: complete(w3, e=ec),
            assign,
            "FACT-04",
            "stale",
        )
        ok(
            "closed old assignee retained",
            state(Work, w3) == "completed"
            and Work.objects.get(pk=w3).assignee_id == alice.pk,
        )


def pair_correction_close(first_correction):
    w3 = open_work()
    r6 = wid(request(w3))
    f = response(r6)["fact_ids"][0]
    ec = re(r6, "OP-19")
    ew = we(w3, "OP-06")
    if first_correction:
        winner(
            "correction before close",
            lambda: correct(r6, f, e=ec),
            lambda: complete(w3, e=ew),
            "FACT-18",
            "pending_requests",
        )
        ok(
            "restored pending blocks close",
            state(Work, w3) == "open" and state(Request, r6) == "pending",
        )
    else:
        winner(
            "close before correction",
            lambda: complete(w3, e=ew),
            lambda: correct(r6, f, e=ec),
            "FACT-04",
            "stale",
        )
        ok(
            "closed Work preserves fulfillment",
            state(Work, w3) == "completed" and state(Request, r6) == "fulfilled",
        )


def pair_cancel_reminder(first_cancel):
    w3 = open_work()
    e = we(w3, "OP-07")
    if first_cancel:
        winner(
            "cancel before reminder",
            lambda: cancel(w3, e=e),
            lambda: reminder(w3),
            "FACT-05",
            "state_conflict",
        )
    else:
        result = winner(
            "reminder before cancel",
            lambda: reminder(w3),
            lambda: cancel(w3, e=e),
            "FACT-19",
        )
        ok(
            "new reminder stopped once",
            state(Reminder, wid(result[1])) == "stopped"
            and len(result[2]["fact_ids"]) == 2,
        )


def pair_late_correction(first_correction):
    w3 = open_work()
    r6 = wid(request(w3))
    f = response(r6)["fact_ids"][0]
    ec = re(r6, "OP-19")
    er = re(r6, "OP-16", bob)
    if first_correction:
        winner(
            "correction before late",
            lambda: correct(r6, f, e=ec),
            lambda: response(r6, "late", e=er),
            "FACT-18",
            "stale",
        )
    else:
        winner(
            "late before correction",
            lambda: response(r6, "late", e=er),
            lambda: correct(r6, f, e=ec),
            "FACT-15",
        )
        ok("late not control transition", state(Request, r6) == "pending")


def pair_request_stop(first_cancel):
    w3 = open_work()
    r6 = wid(request(w3))
    m = wid(reminder(w3, r6))
    ec = re(r6, "OP-18")
    em = me(m, "OP-23")
    if first_cancel:
        winner(
            "request cancel before stop",
            lambda: cancel_req(r6, e=ec),
            lambda: stop(m, e=em),
            "FACT-17",
            "stale",
        )
    else:
        result = winner(
            "stop before request cancel",
            lambda: stop(m, e=em),
            lambda: cancel_req(r6, e=ec),
            "FACT-22",
        )
        ok(
            "explicit stop not duplicated",
            len(result[2]["fact_ids"]) == 1
            and HistoryFact.objects.filter(reminder_id=m, kind="FACT-22").count() == 1,
        )


def pair_moment_stop(first_stop):
    w3 = open_work()
    m = wid(reminder(w3))
    em = me(m, "OP-21")
    es = me(m, "OP-23")
    if first_stop:
        winner(
            "stop before moment",
            lambda: stop(m, e=es),
            lambda: move(m, MOMENT + timedelta(hours=1), e=em),
            "FACT-22",
            "stale",
        )
    else:
        winner(
            "moment before stop",
            lambda: move(m, MOMENT + timedelta(hours=1), e=em),
            lambda: stop(m, e=es),
            "FACT-20",
        )
        ok("transfer does not inhibit explicit stop", state(Reminder, m) == "stopped")


for first in (True, False):
    pair_assignment_close(first)
    pair_correction_close(first)
    pair_cancel_reminder(first)
    pair_late_correction(first)
    pair_request_stop(first)
    pair_moment_stop(first)

w3 = open_work()
r6 = wid(request(w3))
f = response(r6)["fact_ids"][0]
complete(w3)
ec = re(r6, "OP-19")
ew = we(w3, "OP-08")


def reopen():
    return work.reopen_work(
        alice, w3, "new context", expected_closure=ew, attempt=token(alice, "OP-08", w3)
    )


winner(
    "reopen before old correction",
    reopen,
    lambda: correct(r6, f, e=ec),
    "FACT-06",
    "stale",
)
ok("reopen not automatic pending", state(Request, r6) == "fulfilled")
ok(
    "fresh correction after reopen",
    correct(r6, f)["kind"] == "changed" and state(Request, r6) == "pending",
)
w3 = open_work()
r6 = wid(request(w3))
f = response(r6)["fact_ids"][0]
complete(w3)
ec = re(r6, "OP-19")
ew = we(w3, "OP-08")
results, errors = race(
    "closed correction before reopen",
    lambda: correct(r6, f, e=ec),
    reopen,
    ob,
    "_lock",
    lambda *a, **k: True,
)
ok(
    "closed correction denied then reopen",
    set(results) == {2}
    and "state_conflict" in errors[1]
    and state(Request, r6) == "fulfilled"
    and state(Work, w3) == "open",
)

# Direct completed text is enough meaning; do not copy result into description.
direct2 = work.register_completed_work(
    alice,
    {"direction": direction.pk, "operation": operation.pk},
    DAY,
    "only factual result",
    attempt=token(alice, "OP-02"),
)
d2 = wid(direct2)
ok(
    "OP02 no duplicated result in context",
    Work.objects.get(pk=d2).description is None
    and fact(direct2, 1).payload["result_text"] == "only factual result",
)
p = work.change_work(
    alice,
    d2,
    {"context_note": None},
    reason="metadata verification",
    expected=we(d2, "OP-03"),
    attempt=token(alice, "OP-03", d2),
)
ok(
    "OP03 direct result remains meaningful without duplicate description",
    p["kind"] == "unchanged",
)


# Replay after causal effects and state changes; actual historical result must remain stable.
# Replay each remaining operation after a later valid state transition.
def replay_oracle(label, fn, advance):
    result = fn()
    advance(result)
    before = image()
    ok(label, fn() == result and image() == before)


w3 = open_work()
r6 = wid(request(w3))
m = wid(reminder(w3, r6))
e = re(r6, "OP-16", bob)
t = rt(r6, "OP-16", bob)
replay_oracle(
    "OP16 replay after correction",
    lambda: response(r6, e=e, t=t),
    lambda result: correct(r6, result["fact_ids"][0]),
)
e = re(r6, "OP-17")
t = rt(r6, "OP-17")
replay_oracle(
    "OP17 replay after new due",
    lambda: transfer(r6, DUE + timedelta(days=1), e=e, t=t),
    lambda _: transfer(r6, DUE + timedelta(days=2)),
)
e = re(r6, "OP-17")
t = rt(r6, "OP-17")
replay_oracle(
    "OP17 no-op receipt replay after new due",
    lambda: transfer(r6, DUE + timedelta(days=2), e=e, t=t),
    lambda _: transfer(r6, DUE),
)
e = re(r6, "OP-18")
t = rt(r6, "OP-18")
replay_oracle(
    "OP18 replay after parent completion",
    lambda: cancel_req(r6, e=e, t=t),
    lambda _: complete(w3),
)
w3 = open_work()
r6 = wid(request(w3))
f = response(r6)["fact_ids"][0]
e = re(r6, "OP-19")
t = rt(r6, "OP-19")
replay_oracle(
    "OP19 replay after subsequent sufficiency",
    lambda: correct(r6, f, e=e, t=t),
    lambda _: response(r6),
)
w3 = open_work()
m = wid(reminder(w3))
e = me(m, "OP-21")
t = mt(m, "OP-21")
replay_oracle(
    "OP21 replay after terminal handling",
    lambda: move(m, MOMENT + timedelta(hours=1), e=e, t=t),
    lambda _: handle(m),
)
m = wid(reminder(w3))
e = me(m, "OP-22", bob)
t = mt(m, "OP-22", bob)
replay_oracle(
    "OP22 replay after Work cancellation",
    lambda: handle(m, e=e, t=t),
    lambda _: cancel(w3),
)
w3 = open_work()
m = wid(reminder(w3))
e = me(m, "OP-23")
t = mt(m, "OP-23")
replay_oracle(
    "OP23 replay after parent completion",
    lambda: stop(m, e=e, t=t),
    lambda _: complete(w3),
)
w3 = open_work()
r6 = wid(request(w3))
reminder(w3, r6)
e = we(w3, "OP-07")
t = token(alice, "OP-07", w3)
replay_oracle(
    "OP07 replay even after reopen",
    lambda: cancel(w3, e=e, t=t),
    lambda _: work.reopen_work(
        alice,
        w3,
        "actual reopening",
        expected_closure=we(w3, "OP-08"),
        attempt=token(alice, "OP-08", w3),
    ),
)
# Immutable result validation must reject a later, genuine but unrelated cascade.
old = cancel(w3)
other_w = open_work()
reminder(other_w)
other = cancel(other_w)
reject(
    "OP07 receipt rejects later unrelated causal fact",
    ValidationError,
    lambda: attempts.validate_result(
        "OP-07",
        {"work_id": w3},
        {**old, "fact_ids": [*old["fact_ids"], other["fact_ids"][-1]]},
    ),
)


def cut_initial(*a, **k):
    result = real_append(*a, **k)
    if a[0] == "FACT-01":
        raise RuntimeError("cut between FACT01 and FACT04")
    return result


with patch.object(history, "append", cut_initial):
    reject(
        "OP02 cut between actual initial and completion facts",
        RuntimeError,
        lambda: work.register_completed_work(
            alice, ctx, DAY, "actual", attempt=token(alice, "OP-02")
        ),
    )
# No unauthorized data shape diagnostics before child access and no future occurrence.
reject(
    "OP16 unauthorized malformed request hidden",
    Http404,
    lambda: ob.record_response(
        outsider, r6, "notdate", None, assessment="late", expected="bad", attempt="bad"
    ),
)
w3 = open_work()
m = wid(reminder(w3))
reject(
    "OP22 no future known occurrence",
    ValidationError,
    lambda: ob.handle_reminder(
        bob,
        m,
        "call",
        {"kind": "date", "value": "9999-12-31"},
        expected=me(m, "OP-22", bob),
        attempt=mt(m, "OP-22", bob),
    ),
    "future_fact",
)
print(json.dumps({"checks": checks, "count": len(checks), "races": races}, indent=2))
