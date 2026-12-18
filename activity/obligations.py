"""Request and Reminder owner. Every child mutation is serialized under parent W."""

from datetime import UTC, date, datetime
from typing import Literal

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.db import connection, transaction
from django.db.models import Q
from django.http import Http404
from django.utils import timezone

from . import access, assignments, attempts, dates, history
from .models import HistoryFact, HistoryReference, Reminder, Request, Work

ReasonKind = Literal["registration_error", "no_longer_needed"]
Assessment = Literal["partial", "sufficient", "late"]


def _fail(code="invalid_value"):
    raise ValidationError(code, code=code)


def _text(value, nullable=False):
    if value is None and nullable:
        return None
    if not isinstance(value, str) or not value.strip() or "\x00" in value:
        _fail()
    return value


def _reason(reason_kind, reason):
    if reason_kind not in ("registration_error", "no_longer_needed"):
        _fail()
    return {"kind": reason_kind, "text": _text(reason)}


def _id(pk):
    if type(pk) is not int or not 0 < pk < 2**63:
        raise Http404("not_visible")
    return pk


def _actor(actor):
    return get_user_model().objects.get(pk=actor.pk)


def _lock(work_id):
    return Work.objects.select_for_update(no_key=True, of=("self",)).get(pk=work_id)


def _work_anchor(work):
    lifecycle = (
        HistoryFact.objects.filter(
            work=work, kind__in=("FACT-01", "FACT-04", "FACT-05", "FACT-06")
        )
        .order_by("-id")
        .values_list("id", flat=True)
        .first()
    )
    if lifecycle is None:
        _fail("state_conflict")
    return {"state": work.state, "lifecycle": lifecycle}


def _request_control(request):
    fact = (
        HistoryFact.objects.filter(request=request)
        .filter(
            Q(kind__in=("FACT-13", "FACT-17", "FACT-18"))
            | Q(kind="FACT-15", payload__control_outcome__classification="sufficient")
        )
        .order_by("-id")
        .values("id", "kind")
        .first()
    )
    if (
        fact is None
        or {
            "FACT-13": "pending",
            "FACT-15": "fulfilled",
            "FACT-17": "cancelled",
            "FACT-18": "pending",
        }[fact["kind"]]
        != request.state
    ):
        _fail("state_conflict")
    return {"state": request.state, "control": fact["id"]}


def _request_anchor(work, request, op):
    result = _request_control(request)
    if op == "OP-17":
        result.update(
            due=request.due_date.isoformat(),
            due_fact=HistoryFact.objects.filter(
                request=request, kind__in=("FACT-13", "FACT-16")
            )
            .order_by("-id")
            .values_list("id", flat=True)
            .first(),
        )
    elif op == "OP-19":
        result["work"] = _work_anchor(work)
    return result


def _reminder_anchor(reminder, op):
    fact = (
        HistoryFact.objects.filter(
            reminder=reminder, kind__in=("FACT-19", "FACT-21", "FACT-22")
        )
        .order_by("-id")
        .values("id", "kind")
        .first()
    )
    if (
        fact is None
        or {"FACT-19": "active", "FACT-21": "handled", "FACT-22": "stopped"}[
            fact["kind"]
        ]
        != reminder.state
    ):
        _fail("state_conflict")
    result = {"state": reminder.state, "epoch": fact["id"]}
    if op == "OP-21":
        result.update(
            moment=reminder.attention_at.astimezone(UTC).isoformat(),
            moment_fact=HistoryFact.objects.filter(
                reminder=reminder, kind__in=("FACT-19", "FACT-20")
            )
            .order_by("-id")
            .values_list("id", flat=True)
            .first(),
        )
    return result


def _child_scope(model, pk):
    work_id = model.objects.filter(pk=_id(pk)).values_list("work_id", flat=True).first()
    if work_id is None:
        raise Http404("not_visible")
    kind = model._meta.db_table
    return access.Scope(work_ids=(work_id,), **{f"{kind}_id": pk}), {
        "work_id": work_id,
        f"{kind}_id": pk,
    }


@transaction.atomic
def expected_request(actor, request_id: int, operation: str, *, original_ids=()) -> str:
    if operation not in ("OP-16", "OP-17", "OP-18", "OP-19"):
        _fail()
    scope, receipt_scope = _child_scope(Request, request_id)
    access.require_scope(actor, scope, operation)
    work = _lock(receipt_scope["work_id"])
    ids = assignments.original_ids(original_ids)
    if ids and operation != "OP-16":
        _fail()
    documents = assignments.lock_originals(ids)
    access.require_scope(actor, scope, operation)
    request = Request.objects.get(pk=request_id, work=work)
    anchor = _request_anchor(work, request, operation)
    if ids:
        assignments.require_confirmed_originals(work, ids, documents)
        anchor["original_assertions"] = assignments.selection_anchor(work, ids)
    return attempts.sign_expected(actor.pk, operation, receipt_scope, anchor)


@transaction.atomic
def expected_reminder(actor, reminder_id: int, operation: str) -> str:
    if operation not in ("OP-21", "OP-22", "OP-23"):
        _fail()
    scope, receipt_scope = _child_scope(Reminder, reminder_id)
    access.require_scope(actor, scope, operation)
    work = _lock(receipt_scope["work_id"])
    access.require_scope(actor, scope, operation)
    reminder = Reminder.objects.get(pk=reminder_id, work=work)
    return attempts.sign_expected(
        actor.pk, operation, receipt_scope, _reminder_anchor(reminder, operation)
    )


def _begin(actor, op, protected, scope, intent, attempt):
    """Owner-local A→W protocol. No domain mutation or dispatch."""
    tok = attempts.decode_attempt(attempt, actor.pk, op, scope)
    locked = attempts.lock_attempt(
        actor_id=actor.pk,
        operation=op,
        canonical_intent=intent,
        token=tok,
        scope=scope,
        recorded_at=timezone.now(),
    )
    work = _lock(scope["work_id"])
    assignments.lock_originals(intent.get("original_ids", []))
    access.require_scope(actor, protected, op)
    ready = attempts.begin_or_reconcile(
        locked_attempt=locked,
        actor_id=actor.pk,
        operation=op,
        canonical_intent=intent,
        scope=scope,
    )
    return work, ready


def _authorize_child(actor, op, model, pk):
    protected, scope = _child_scope(model, pk)
    access.require_scope(actor, protected, op)
    return protected, scope


def _begin_child(actor, op, model, pk, authorized, values, attempt, expected=None):
    protected, scope = authorized
    anchor = None
    if op != "OP-15":
        anchor = attempts.decode_expected(expected, actor.pk, op, scope)
        values = {**values, "expected": anchor}
    work, ready = _begin(actor, op, protected, scope, values, attempt)
    child = model.objects.get(pk=pk, work=work)
    return work, child, ready, anchor


def _finish(ready, subject, facts):
    result = {
        "kind": "changed" if facts else "unchanged",
        "subject": {"kind": subject._meta.db_table, "id": subject.pk},
        "fact_ids": facts,
    }
    attempts.confirm(ready, result)
    return result


def _append(kind, subject, actor, now, payload, references=(), slots=()):
    return history.append(
        kind,
        subject,
        actor,
        now,
        payload,
        references=references,
        slots=slots,
        locked_scope={("work", subject.work_id)}
        | {("document", slot["document_id"]) for slot in slots},
    )


def _open(work):
    if work.state != "open":
        _fail("state_conflict")


def _pending(request):
    if request.state != "pending":
        _fail("state_conflict")


def _active(reminder):
    if reminder.state != "active":
        _fail("state_conflict")


def _actual(day, now):
    return dates.validate_fact_date(
        day, now.astimezone(dates.MOSCOW).date()
    ).isoformat()


def _check_effect_scope(work_id, locked_scope):
    if not connection.in_atomic_block or ("work", work_id) not in locked_scope:
        raise RuntimeError("obligation effect requires protected W")


def _stop_one_reminder(
    reminder, reason, causal_fact_or_none, locked_scope, actor, recorded_at
):
    """Single stopped writer, shared by explicit and causal paths; no receipt/commit here."""
    _check_effect_scope(reminder.work_id, locked_scope)
    _active(reminder)
    refs = (
        []
        if causal_fact_or_none is None
        else [{"role": "causal_closure", "target_fact_id": causal_fact_or_none}]
    )
    reminder.state = "stopped"
    reminder.save(update_fields=["state"])
    return _append("FACT-22", reminder, actor, recorded_at, {"reason": reason}, refs)


def _cancel_one_request(request, reason, parent_cause, locked_scope, actor, now):
    _check_effect_scope(request.work_id, locked_scope)
    _pending(request)
    request.state = "cancelled"
    request.save(update_fields=["state"])
    refs = (
        []
        if parent_cause is None
        else [{"role": "parent_cancellation", "target_fact_id": parent_cause}]
    )
    return _append(
        "FACT-17", request, actor, now, {"reason_kind_and_text": reason}, refs
    )


def stop_active_work_reminders(work, causal_fact, locked_scope, actor, recorded_at):
    _check_effect_scope(work.pk, locked_scope)
    expected = {"completed": "FACT-04", "cancelled": "FACT-05"}.get(work.state)
    if (
        expected is None
        or not HistoryFact.objects.filter(
            pk=causal_fact, work=work, kind=expected
        ).exists()
    ):
        _fail("invalid_causal_fact")
    reason = "Работа завершена" if expected == "FACT-04" else "Работа отменена"
    return tuple(
        _stop_one_reminder(row, reason, causal_fact, locked_scope, actor, recorded_at)
        for row in Reminder.objects.filter(work=work, state="active").order_by("pk")
    )


def cancel_pending_work_requests(
    work, causal_fact, reason_kind, reason, locked_scope, actor, recorded_at
):
    _check_effect_scope(work.pk, locked_scope)
    if (
        work.state != "cancelled"
        or not HistoryFact.objects.filter(
            pk=causal_fact, work=work, kind="FACT-05"
        ).exists()
    ):
        _fail("invalid_causal_fact")
    payload = _reason(reason_kind, reason)
    return tuple(
        _cancel_one_request(row, payload, causal_fact, locked_scope, actor, recorded_at)
        for row in Request.objects.filter(work=work, state="pending").order_by("pk")
    )


def _stop_linked_reminders(request, causal_fact, actor, now):
    expected = {"fulfilled": "FACT-15", "cancelled": "FACT-17"}.get(request.state)
    cause = HistoryFact.objects.filter(
        pk=causal_fact, request=request, kind=expected
    ).first()
    if cause is None or (
        expected == "FACT-15"
        and cause.payload["control_outcome"]["classification"] != "sufficient"
    ):
        _fail("invalid_causal_fact")
    reason = "Запрос исполнен" if expected == "FACT-15" else "Запрос отменён"
    scope = {("work", request.work_id)}
    return tuple(
        _stop_one_reminder(row, reason, causal_fact, scope, actor, now)
        for row in Reminder.objects.filter(
            work_id=request.work_id, request=request, state="active"
        ).order_by("pk")
    )


@transaction.atomic(durable=True)
def register_request(
    actor,
    work_id: int,
    subject: str,
    recipient: str,
    sent_date: date | str,
    due_date: date | str,
    original_ids: tuple[int, ...] | list[int] = (),
    *,
    attempt: str,
) -> attempts.ReceiptResult:
    op = "OP-14"
    protected = access.Scope(work_ids=(work_id,))
    access.require_scope(actor, protected, op)
    ids = assignments.original_ids(original_ids)
    subject, recipient = _text(subject), _text(recipient)
    sent, due = dates.calendar_date(sent_date), dates.calendar_date(due_date)
    scope = {"work_id": work_id}
    intent = {
        "subject": subject,
        "recipient": recipient,
        "sent_date": sent.isoformat(),
        "due_date": due.isoformat(),
        "original_ids": ids,
    }
    work, ready = _begin(actor, op, protected, scope, intent, attempt)
    if isinstance(ready, attempts.Confirmed):
        return ready.result
    now = timezone.now()
    slots = assignments.require_confirmed_originals(
        work, ids, assignments.lock_originals(ids), "contact_original"
    )
    _open(work)
    _work_anchor(work)
    sent_value = _actual(sent, now)
    request = Request.objects.create(
        work=work, subject=subject, recipient=recipient, due_date=due, state="pending"
    )
    fact = _append(
        "FACT-13",
        request,
        _actor(actor),
        now,
        {
            "subject_and_recipient": {"subject": subject, "recipient": recipient},
            "sent_date": sent_value,
            "initial_due_date": due.isoformat(),
        },
        slots=slots,
    )
    return _finish(ready, request, [fact])


@transaction.atomic(durable=True)
def record_contact(
    actor,
    request_id: int,
    contact_date: date | str,
    content: str,
    original_ids: tuple[int, ...] | list[int] = (),
    *,
    attempt: str,
) -> attempts.ReceiptResult:
    authorized = _authorize_child(actor, "OP-15", Request, request_id)
    ids = assignments.original_ids(original_ids)
    day = dates.calendar_date(contact_date)
    content = _text(content)
    work, request, ready, _ = _begin_child(
        actor,
        "OP-15",
        Request,
        request_id,
        authorized,
        {"contact_date": day.isoformat(), "content": content, "original_ids": ids},
        attempt,
    )
    if isinstance(ready, attempts.Confirmed):
        return ready.result
    now = timezone.now()
    slots = assignments.require_confirmed_originals(
        work, ids, assignments.lock_originals(ids), "contact_original"
    )
    _open(work)
    _pending(request)
    _request_control(request)
    fact = _append(
        "FACT-14",
        request,
        _actor(actor),
        now,
        {"contact_date": _actual(day, now), "content": content},
        slots=slots,
    )
    return _finish(ready, request, [fact])


@transaction.atomic(durable=True)
def record_response(
    actor,
    request_id: int,
    response_date: date | str,
    response_text: str | None,
    original_ids: tuple[int, ...] | list[int] = (),
    *,
    assessment: Assessment,
    expected: str,
    attempt: str,
) -> attempts.ReceiptResult:
    authorized = _authorize_child(actor, "OP-16", Request, request_id)
    ids = assignments.original_ids(original_ids)
    day = dates.calendar_date(response_date)
    response_text = _text(response_text, nullable=bool(ids))
    if assessment not in ("partial", "sufficient", "late"):
        _fail()
    work, request, ready, anchor = _begin_child(
        actor,
        "OP-16",
        Request,
        request_id,
        authorized,
        {
            "response_date": day.isoformat(),
            "response_text": response_text,
            "original_ids": ids,
            "assessment": assessment,
        },
        attempt,
        expected,
    )
    if isinstance(ready, attempts.Confirmed):
        return ready.result
    now = timezone.now()
    slots = assignments.require_confirmed_originals(
        work, ids, assignments.lock_originals(ids), "contact_original"
    )
    current = _request_anchor(work, request, "OP-16")
    if ids:
        current["original_assertions"] = assignments.selection_anchor(work, ids)
    attempts.require_expected(anchor, current)
    before = request.state
    if before == "pending":
        _open(work)
        if assessment == "late":
            _fail("state_conflict")
    elif assessment != "late":
        _fail("state_conflict")
    actual_date = _actual(day, now)
    actor_row = _actor(actor)
    if assessment == "sufficient":
        request.state = "fulfilled"
        request.save(update_fields=["state"])
    fact = _append(
        "FACT-15",
        request,
        actor_row,
        now,
        {
            "response_date": actual_date,
            "response_text": response_text,
            "control_outcome": {
                "classification": assessment,
                "before": before,
                "after": request.state,
            },
        },
        slots=slots,
    )
    stops = (
        _stop_linked_reminders(request, fact, actor_row, now)
        if assessment == "sufficient"
        else ()
    )
    return _finish(ready, request, [fact, *stops])


@transaction.atomic(durable=True)
def reschedule_request(
    actor,
    request_id: int,
    due_date: date | str,
    reason: str,
    *,
    expected: str,
    attempt: str,
) -> attempts.ReceiptResult:
    authorized = _authorize_child(actor, "OP-17", Request, request_id)
    due = dates.calendar_date(due_date)
    reason = _text(reason)
    work, request, ready, anchor = _begin_child(
        actor,
        "OP-17",
        Request,
        request_id,
        authorized,
        {"due_date": due.isoformat(), "reason": reason},
        attempt,
        expected,
    )
    if isinstance(ready, attempts.Confirmed):
        return ready.result
    now = timezone.now()
    attempts.require_expected(anchor, _request_anchor(work, request, "OP-17"))
    _open(work)
    _pending(request)
    if due == request.due_date:
        return _finish(ready, request, [])
    previous = request.due_date
    request.due_date = due
    request.save(update_fields=["due_date"])
    fact = _append(
        "FACT-16",
        request,
        _actor(actor),
        now,
        {
            "previous_due_date": previous.isoformat(),
            "new_due_date": due.isoformat(),
            "reason": reason,
        },
    )
    return _finish(ready, request, [fact])


@transaction.atomic(durable=True)
def cancel_request(
    actor,
    request_id: int,
    reason_kind: ReasonKind,
    reason: str,
    *,
    expected: str,
    attempt: str,
) -> attempts.ReceiptResult:
    authorized = _authorize_child(actor, "OP-18", Request, request_id)
    payload = _reason(reason_kind, reason)
    work, request, ready, anchor = _begin_child(
        actor, "OP-18", Request, request_id, authorized, payload, attempt, expected
    )
    if isinstance(ready, attempts.Confirmed):
        return ready.result
    now = timezone.now()
    attempts.require_expected(anchor, _request_anchor(work, request, "OP-18"))
    _open(work)
    actor_row = _actor(actor)
    fact = _cancel_one_request(
        request, payload, None, {("work", work.pk)}, actor_row, now
    )
    stops = _stop_linked_reminders(request, fact, actor_row, now)
    return _finish(ready, request, [fact, *stops])


@transaction.atomic(durable=True)
def correct_sufficiency(
    actor,
    request_id: int,
    sufficient_fact_id: int,
    reason: str,
    *,
    expected: str,
    attempt: str,
) -> attempts.ReceiptResult:
    authorized = _authorize_child(actor, "OP-19", Request, request_id)
    reason = _text(reason)
    _id(sufficient_fact_id)
    work, request, ready, anchor = _begin_child(
        actor,
        "OP-19",
        Request,
        request_id,
        authorized,
        {"sufficient_fact_id": sufficient_fact_id, "reason": reason},
        attempt,
        expected,
    )
    if isinstance(ready, attempts.Confirmed):
        return ready.result
    now = timezone.now()
    current = _request_anchor(work, request, "OP-19")
    attempts.require_expected(anchor, current)
    _open(work)
    if (
        request.state != "fulfilled"
        or current["control"] != sufficient_fact_id
        or HistoryReference.objects.filter(
            target_fact_id=sufficient_fact_id, role="corrected_sufficiency"
        ).exists()
    ):
        _fail("state_conflict")
    request.state = "pending"
    request.save(update_fields=["state"])
    fact = _append(
        "FACT-18",
        request,
        _actor(actor),
        now,
        {"reason": reason},
        [{"role": "corrected_sufficiency", "target_fact_id": sufficient_fact_id}],
    )
    return _finish(ready, request, [fact])


@transaction.atomic(durable=True)
def create_reminder(
    actor,
    work_id: int,
    request_id: int | None,
    attention_at: datetime,
    action_note: str | None = None,
    *,
    attempt: str,
) -> attempts.ReceiptResult:
    op = "OP-20"
    protected = access.Scope(work_ids=(work_id,), request_id=request_id)
    access.require_scope(actor, protected, op)
    instant = dates.validate_attention(attention_at).astimezone(UTC)
    action_note = _text(action_note, nullable=True)
    scope = {"work_id": work_id}
    intent = {
        "request_id": request_id,
        "attention_at": instant.isoformat(),
        "action_note": action_note,
    }
    work, ready = _begin(actor, op, protected, scope, intent, attempt)
    if isinstance(ready, attempts.Confirmed):
        return ready.result
    now = timezone.now()
    _open(work)
    _work_anchor(work)
    request = None
    if request_id is not None:
        request = Request.objects.get(pk=request_id, work=work)
        _pending(request)
        _request_control(request)
    reminder = Reminder.objects.create(
        work=work,
        request=request,
        attention_at=instant,
        action_note=action_note,
        state="active",
    )
    fact = _append(
        "FACT-19",
        reminder,
        _actor(actor),
        now,
        {
            "action_context": {"action_note": action_note, "work_id": work.pk},
            "initial_attention_at": instant.isoformat(),
            "request_identity_snapshot": {"id": request.pk, "label": request.subject}
            if request
            else None,
        },
    )
    return _finish(ready, reminder, [fact])


@transaction.atomic(durable=True)
def reschedule_reminder(
    actor,
    reminder_id: int,
    attention_at: datetime,
    reason: str,
    *,
    expected: str,
    attempt: str,
) -> attempts.ReceiptResult:
    authorized = _authorize_child(actor, "OP-21", Reminder, reminder_id)
    instant = dates.validate_attention(attention_at).astimezone(UTC)
    reason = _text(reason)
    work, reminder, ready, anchor = _begin_child(
        actor,
        "OP-21",
        Reminder,
        reminder_id,
        authorized,
        {"attention_at": instant.isoformat(), "reason": reason},
        attempt,
        expected,
    )
    if isinstance(ready, attempts.Confirmed):
        return ready.result
    now = timezone.now()
    attempts.require_expected(anchor, _reminder_anchor(reminder, "OP-21"))
    _open(work)
    _active(reminder)
    if instant == reminder.attention_at:
        return _finish(ready, reminder, [])
    previous = reminder.attention_at.astimezone(UTC)
    reminder.attention_at = instant
    reminder.save(update_fields=["attention_at"])
    fact = _append(
        "FACT-20",
        reminder,
        _actor(actor),
        now,
        {
            "previous_and_new_attention": {
                "previous": previous.isoformat(),
                "new": instant.isoformat(),
            },
            "reason": reason,
        },
    )
    return _finish(ready, reminder, [fact])


@transaction.atomic(durable=True)
def handle_reminder(
    actor,
    reminder_id: int,
    action: str,
    occurred: dates.TaggedOccurrence | None = None,
    *,
    expected: str,
    attempt: str,
) -> attempts.ReceiptResult:
    authorized = _authorize_child(actor, "OP-22", Reminder, reminder_id)
    action = _text(action)
    occurred = dates.canonical_occurrence(occurred)
    work, reminder, ready, anchor = _begin_child(
        actor,
        "OP-22",
        Reminder,
        reminder_id,
        authorized,
        {"action": action, "occurred": occurred},
        attempt,
        expected,
    )
    if isinstance(ready, attempts.Confirmed):
        return ready.result
    now = timezone.now()
    attempts.require_expected(anchor, _reminder_anchor(reminder, "OP-22"))
    _open(work)
    _active(reminder)
    occurred = dates.validate_occurrence(occurred, now)
    reminder.state = "handled"
    reminder.save(update_fields=["state"])
    fact = _append(
        "FACT-21",
        reminder,
        _actor(actor),
        now,
        {"action": action, "occurred": occurred},
    )
    return _finish(ready, reminder, [fact])


@transaction.atomic(durable=True)
def stop_reminder(
    actor, reminder_id: int, reason: str, *, expected: str, attempt: str
) -> attempts.ReceiptResult:
    authorized = _authorize_child(actor, "OP-23", Reminder, reminder_id)
    reason = _text(reason)
    work, reminder, ready, anchor = _begin_child(
        actor,
        "OP-23",
        Reminder,
        reminder_id,
        authorized,
        {"reason": reason},
        attempt,
        expected,
    )
    if isinstance(ready, attempts.Confirmed):
        return ready.result
    now = timezone.now()
    attempts.require_expected(anchor, _reminder_anchor(reminder, "OP-23"))
    _open(work)
    fact = _stop_one_reminder(
        reminder, reason, None, {("work", work.pk)}, _actor(actor), now
    )
    return _finish(ready, reminder, [fact])


def issue_form_attempt(actor, operation, scope):
    return attempts.issue_attempt(actor.pk, operation, scope)
