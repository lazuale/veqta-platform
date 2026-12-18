"""Work owner: registration, context, assignment and lifecycle; no web ingress."""

from datetime import UTC, date, datetime
from typing import Literal, NotRequired, TypedDict

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone

from . import access, assignments, attempts, catalog, dates, history, obligations
from .models import (
    HistoryFact,
    HistoryReference,
    Request,
    Work,
    WorkIdentifier,
    WorkOrganization,
    WorkSite,
)


class IdentifierInput(TypedDict):
    kind: (
        Literal["waybill", "memo", "vin", "plate", "garage", "inventory", "serial"]
        | None
    )
    raw_value: str


class PeriodInput(TypedDict):
    start: date | str
    end: date | str


class WorkPatch(TypedDict, total=False):
    direction: int
    operation: int
    organizations: list[int]
    sites: list[int]
    identifiers: list[IdentifierInput]
    period: PeriodInput | None
    context_note: str | None
    description: str | None
    due_date: date | str | None
    priority: Literal["normal", "high", "critical"]


class RegistrationContext(TypedDict):
    direction: int
    operation: int
    organizations: NotRequired[list[int]]
    sites: NotRequired[list[int]]
    identifiers: NotRequired[list[IdentifierInput]]
    period: NotRequired[PeriodInput | None]
    context_note: NotRequired[str | None]


class _Omitted:
    pass


OMITTED = _Omitted()
CONTEXT = {
    "direction",
    "operation",
    "organizations",
    "sites",
    "period",
    "identifiers",
    "context_note",
}
SELECTED = {
    "direction": "direction",
    "operation": "operation_kind",
    "organizations": "organization",
    "sites": "site",
}
RELATIONS = {
    "organizations": (WorkOrganization, "organization_id"),
    "sites": (WorkSite, "site_id"),
}
COLUMNS = {
    "direction": "direction_id",
    "operation": "operation_kind_id",
    "context_note": "context_note",
    "description": "description",
    "due_date": "due_date",
    "priority": "priority",
}


def _fail(code="invalid_value"):
    raise ValidationError(code, code=code)


def _text(value, nullable=False):
    if value is None and nullable:
        return value
    if not isinstance(value, str) or not value.strip() or "\x00" in value:
        _fail()
    return value


def _id(value):
    if type(value) is not int or not 0 < value < 2**63:
        _fail()
    return value


def _ids(values):
    if not isinstance(values, (tuple, list)):
        _fail()
    ids = [_id(value) for value in values]
    if len(set(ids)) != len(ids):
        _fail()
    return sorted(ids)


def _day(value):
    if value is None:
        return None
    if type(value) is date:
        return value.isoformat()
    try:
        if date.fromisoformat(value).isoformat() == value:
            return value
    except ValueError, TypeError:
        pass
    _fail()


def _identifiers(values):
    if not isinstance(values, (tuple, list)):
        _fail()
    pairs = []
    for item in values:
        if not isinstance(item, dict) or set(item) != {"kind", "raw_value"}:
            _fail()
        kind, raw = item["kind"], _text(item["raw_value"])
        if kind not in (
            None,
            "waybill",
            "memo",
            "vin",
            "plate",
            "garage",
            "inventory",
            "serial",
        ):
            _fail()
        pairs.append((kind, raw))
    if len(set(pairs)) != len(pairs):
        _fail()
    return [
        {"kind": k, "raw_value": v}
        for k, v in sorted(pairs, key=lambda p: (p[0] or "", p[1]))
    ]


def _normalize(changes):
    if not isinstance(changes, dict) or not set(changes) <= CONTEXT | set(COLUMNS):
        _fail("forbidden_field")
    result = {}
    for key, value in changes.items():
        if key in ("direction", "operation"):
            value = _id(value)
        elif key in RELATIONS:
            value = _ids(value)
        elif key == "identifiers":
            value = _identifiers(value)
        elif key == "period" and value is not None:
            if not isinstance(value, dict) or set(value) != {"start", "end"}:
                _fail()
            start, end = _day(value["start"]), _day(value["end"])
            if start is None or end is None or start > end:
                _fail()
            value = {"start": start, "end": end}
        elif key == "due_date":
            value = _day(value)
        elif key == "priority":
            if value not in ("normal", "high", "critical"):
                _fail()
        elif key in ("context_note", "description"):
            value = _text(value, nullable=True)
        result[key] = value
    return result


def _selected(new, old):
    selected = {}
    for field, kind in SELECTED.items():
        if field in new:
            n, o = new[field], old.get(field)
            selected[kind] = (
                set(n) - set(o or ())
                if field in RELATIONS
                else ({n} if n != o else set())
            )
    return selected


def _values(work):
    values = {key: getattr(work, field) for key, field in COLUMNS.items()}
    values["due_date"] = _day(values["due_date"])
    values["period"] = (
        {"start": _day(work.period_start), "end": _day(work.period_end)}
        if work.period_start
        else None
    )
    for key, (model, field) in RELATIONS.items():
        values[key] = list(
            model.objects.filter(work=work)
            .order_by(field)
            .values_list(field, flat=True)
        )
    values["identifiers"] = _identifiers(
        list(WorkIdentifier.objects.filter(work=work).values("kind", "raw_value"))
    )
    return values


def _snapshot(values):
    result = dict(values)
    for field, kind in SELECTED.items():
        model = access.CATALOG_MODELS[kind]
        if field in RELATIONS:
            result[field] = [
                {"id": r.pk, "label": r.label}
                for r in model.objects.filter(pk__in=values[field]).order_by("pk")
            ]
        else:
            row = model.objects.get(pk=values[field])
            result[field] = {"id": row.pk, "label": row.label}
    return result


def _user(pk, *, active=False):
    if pk is None:
        return None
    query = get_user_model().objects.filter(pk=_id(pk))
    if active:
        query = query.filter(is_active=True)
    row = query.first()
    if row is None:
        _fail("assignee_inactive")
    return row


def _identity(user):
    return (
        None
        if user is None
        else {"id": user.pk, "label": user.get_full_name() or user.get_username()}
    )


def _meaningful(values, work=None):
    if not any(
        values[k]
        for k in (
            "description",
            "context_note",
            "identifiers",
            "organizations",
            "sites",
            "period",
        )
    ):
        # An actually completed direct registration can have its sole description
        # in FACT04. Preserve that accepted subject across correction/reopen.
        if (
            work is not None
            and HistoryFact.objects.filter(
                work=work, kind="FACT-01", payload__initial_state="completed"
            ).exists()
            and HistoryFact.objects.filter(work=work, kind="FACT-04").exists()
        ):
            return
        _fail("invalid_context")


def _write_values(work, changes, old):
    fields = []
    for key, column in COLUMNS.items():
        if key in changes:
            setattr(work, column, changes[key])
            fields.append(column)
    if "period" in changes:
        period = changes["period"]
        work.period_start = period["start"] if period else None
        work.period_end = period["end"] if period else None
        fields.extend(("period_start", "period_end"))
    if work.pk is None:
        work.save(force_insert=True)
    elif fields:
        work.save(update_fields=fields)
    for key, (model, field) in RELATIONS.items():
        if key in changes:
            removed = set(old.get(key, ())) - set(changes[key])
            added = set(changes[key]) - set(old.get(key, ()))
            model.objects.filter(work=work, **{field + "__in": removed}).delete()
            model.objects.bulk_create(
                [model(work=work, **{field: pk}) for pk in sorted(added)]
            )
    if "identifiers" in changes:
        before = {(i["kind"], i["raw_value"]) for i in old.get("identifiers", ())}
        after = {(i["kind"], i["raw_value"]) for i in changes["identifiers"]}
        for kind, raw in before - after:
            WorkIdentifier.objects.filter(work=work, kind=kind, raw_value=raw).delete()
        WorkIdentifier.objects.bulk_create(
            [
                WorkIdentifier(work=work, **i)
                for i in changes["identifiers"]
                if (i["kind"], i["raw_value"]) not in before
            ]
        )


def _latest(work, *kinds):
    return (
        HistoryFact.objects.filter(work=work, kind__in=kinds)
        .order_by("-id")
        .values_list("id", flat=True)
        .first()
    )


def _anchor(work, op, fact_id=None):
    if op == "OP-25":
        if not HistoryFact.objects.filter(
            work=work, pk=fact_id, kind="FACT-07"
        ).exists():
            _fail("invalid_assertion")
        latest = (
            HistoryReference.objects.filter(
                target_fact_id=fact_id,
                role="corrected_assertion",
                fact__kind="FACT-24",
                fact__work=work,
            )
            .order_by("-fact_id")
            .values_list("fact_id", flat=True)
            .first()
        )
        return {"fact": fact_id, "correction": latest}
    lifecycle = _latest(work, "FACT-01", "FACT-04", "FACT-05", "FACT-06")
    if lifecycle is None:
        _fail("state_conflict")
    anchor = {"state": work.state, "lifecycle": lifecycle}
    if op == "OP-03":
        anchor.update(context=_latest(work, "FACT-01", "FACT-02"), values=_values(work))
    elif op == "OP-04":
        anchor.update(
            assignment=_latest(work, "FACT-01", "FACT-03"), assignee=work.assignee_id
        )
    return anchor


def _lock(work_id):
    return Work.objects.select_for_update(no_key=True, of=("self",)).get(pk=work_id)


@transaction.atomic
def expected_work(
    actor, work_id, operation, *, assignee_id=None, fact_id=None, original_ids=()
):
    if operation not in ("OP-03", "OP-04", "OP-06", "OP-07", "OP-08", "OP-25"):
        _fail()
    scope = access.Scope(work_ids=(work_id,))
    access.require_scope(actor, scope, operation, assignee_id=assignee_id)
    work = _lock(work_id)
    ids = _ids(original_ids)
    if ids and operation != "OP-06":
        _fail()
    documents = assignments.lock_originals(ids)
    access.require_scope(actor, scope, operation, assignee_id=assignee_id)
    anchor = _anchor(work, operation, fact_id)
    if ids:
        assignments.require_confirmed_originals(work, ids, documents)
        anchor["original_assertions"] = assignments.selection_anchor(work, ids)
    return attempts.sign_expected(actor.pk, operation, {"work_id": work_id}, anchor)


def _start(actor, op, scope, intent, attempt, now):
    token = attempts.decode_attempt(attempt, actor.pk, op, scope)
    return attempts.lock_attempt(
        actor_id=actor.pk,
        operation=op,
        canonical_intent=intent,
        token=token,
        scope=scope,
        recorded_at=now,
    )


def _reconcile(actor, op, scope, intent, locked):
    return attempts.begin_or_reconcile(
        locked_attempt=locked,
        actor_id=actor.pk,
        operation=op,
        canonical_intent=intent,
        scope=scope,
    )


def _finish(ready, work, fact=None):
    result = {
        "kind": "changed" if fact else "unchanged",
        "subject": {"kind": "work", "id": work.pk},
        "fact_ids": [fact] if fact else [],
    }
    attempts.confirm(ready, result)
    return result


def _append(kind, work, actor, now, payload, *, slots=(), references=()):
    return history.append(
        kind,
        work,
        _user(actor.pk),
        now,
        payload,
        slots=slots,
        references=references,
        locked_scope={
            ("work", work.pk),
            *(("document", s["document_id"]) for s in slots),
        },
    )


def _create_work(actor, values, target, state, now):
    """Single same-owner creation primitive for OP01/02; no commit."""
    work = Work(state=state, assignee_id=target.pk if target else None)
    _write_values(work, values, {})
    fact = _append(
        "FACT-01",
        work,
        actor,
        now,
        {
            "initial_context": _snapshot(values),
            "initial_assignee": _identity(target),
            "initial_state": state,
        },
    )
    return work, fact


def _registration_values(
    context, *, description=None, due_date=None, priority="normal"
):
    if (
        not isinstance(context, dict)
        or not {"direction", "operation"} <= set(context) <= CONTEXT
    ):
        _fail("invalid_context")
    return _normalize(
        {
            "organizations": [],
            "sites": [],
            "period": None,
            "identifiers": [],
            "context_note": None,
            **context,
            "description": description,
            "due_date": due_date,
            "priority": priority,
        }
    )


@transaction.atomic(durable=True)
def register_work(
    actor,
    context: RegistrationContext,
    description: str | None = None,
    due_date: date | str | None = None,
    assignee: int | None | _Omitted = OMITTED,
    priority: Literal["normal", "high", "critical"] = "normal",
    basis_text: str | None = None,
    *,
    attempt: str,
) -> attempts.ReceiptResult:
    op = "OP-01"
    assignee_id = actor.pk if assignee is OMITTED else assignee
    access.require_scope(actor, access.Scope(), op, assignee_id=assignee_id)
    if (
        not isinstance(context, dict)
        or not {"direction", "operation"} <= set(context) <= CONTEXT
    ):
        _fail("invalid_context")
    basis = _text(basis_text, nullable=True)
    description = _text(description, nullable=True)
    combined = (
        description
        if basis is None
        else basis
        if description is None
        else description + "\nОснование: " + basis
    )
    values = _registration_values(
        context, description=combined, due_date=due_date, priority=priority
    )
    scope = {"kind": "creation"}
    intent = {
        "values": values,
        "assignee": assignee_id,
        "basis": basis,
        "description": description,
    }
    now = timezone.now()
    locked = _start(actor, op, scope, intent, attempt, now)
    selected = catalog.lock_selections(_selected(values, {}))
    access.require_scope(actor, access.Scope(), op, assignee_id=assignee_id)
    ready = _reconcile(actor, op, scope, intent, locked)
    if isinstance(ready, attempts.Confirmed):
        access.require_scope(
            actor, access.Scope(work_ids=(ready.result["subject"]["id"],)), "OP-26"
        )
        return ready.result
    now = timezone.now()
    catalog.require_active(selected)
    _meaningful(values)
    target = _user(assignee_id, active=True)
    work, fact = _create_work(actor, values, target, "open", now)
    return _finish(ready, work, fact)


@transaction.atomic(durable=True)
def change_work(
    actor,
    work_id: int,
    changes: WorkPatch,
    reason: str | None = None,
    *,
    expected: str,
    attempt: str,
) -> attempts.ReceiptResult:
    op = "OP-03"
    protected = access.Scope(work_ids=(work_id,))
    access.require_scope(actor, protected, op)
    scope = {"work_id": work_id}
    anchor = attempts.decode_expected(expected, actor.pk, op, scope)
    values = _normalize(changes)
    reason = _text(reason, nullable=True)
    intent = {"changes": values, "reason": reason, "expected": anchor}
    now = timezone.now()
    locked = _start(actor, op, scope, intent, attempt, now)
    selected = catalog.lock_selections(_selected(values, anchor["values"]))
    work = _lock(work_id)
    access.require_scope(actor, protected, op)
    ready = _reconcile(actor, op, scope, intent, locked)
    if isinstance(ready, attempts.Confirmed):
        return ready.result
    now = timezone.now()
    current = _anchor(work, op)
    attempts.require_expected(anchor, current)
    if work.state != "open":
        if set(values) & {"due_date", "priority"}:
            _fail("state_conflict")
        if reason is None:
            _fail("reason_required")
    catalog.require_active(selected)
    old = current["values"]
    new = {**old, **values}
    _meaningful(new, work)
    changed = {key: val for key, val in values.items() if old[key] != val}
    if not changed:
        return _finish(ready, work)
    before, after = _snapshot(old), _snapshot(new)
    _write_values(work, changed, old)
    fact = _append(
        "FACT-02",
        work,
        actor,
        now,
        {
            "changes": {k: {"before": before[k], "after": after[k]} for k in changed},
            "reason": reason,
        },
    )
    return _finish(ready, work, fact)


@transaction.atomic(durable=True)
def assign_work(
    actor, work_id: int, assignee_id_or_none: int | None, *, expected: str, attempt: str
) -> attempts.ReceiptResult:
    op = "OP-04"
    target_id = assignee_id_or_none
    protected = access.Scope(work_ids=(work_id,))
    access.require_scope(actor, protected, op, assignee_id=target_id)
    scope = {"work_id": work_id}
    anchor = attempts.decode_expected(expected, actor.pk, op, scope)
    intent = {"assignee": target_id, "expected": anchor}
    now = timezone.now()
    locked = _start(actor, op, scope, intent, attempt, now)
    work = _lock(work_id)
    access.require_scope(actor, protected, op, assignee_id=target_id)
    ready = _reconcile(actor, op, scope, intent, locked)
    if isinstance(ready, attempts.Confirmed):
        return ready.result
    now = timezone.now()
    attempts.require_expected(anchor, _anchor(work, op))
    if work.state != "open":
        _fail("state_conflict")
    target = _user(target_id, active=True)
    if target_id == work.assignee_id:
        return _finish(ready, work)
    previous = _identity(_user(work.assignee_id))
    work.assignee_id = target_id
    work.save(update_fields=["assignee"])
    fact = _append(
        "FACT-03",
        work,
        actor,
        now,
        {"previous_assignee": previous, "new_assignee": _identity(target)},
    )
    return _finish(ready, work, fact)


@transaction.atomic(durable=True)
def add_work_note(
    actor,
    work_id: int,
    content: str,
    occurred: dates.TaggedOccurrence | None = None,
    original_ids: tuple[int, ...] | list[int] = (),
    *,
    attempt: str,
) -> attempts.ReceiptResult:
    op = "OP-05"
    protected = access.Scope(work_ids=(work_id,))
    access.require_scope(actor, protected, op)
    scope = {"work_id": work_id}
    content = _text(content)
    ids = _ids(original_ids)
    now = timezone.now()
    if occurred is not None:
        if (
            not isinstance(occurred, dict)
            or set(occurred) != {"kind", "value"}
            or not isinstance(occurred["value"], str)
        ):
            _fail()
        if occurred["kind"] == "instant":
            try:
                instant = dates.validate_attention(
                    datetime.fromisoformat(occurred["value"])
                )
            except ValueError as exc:
                raise ValidationError("invalid_value", code="invalid_value") from exc
            occurred = {"kind": "instant", "value": instant.astimezone(UTC).isoformat()}
        elif occurred["kind"] == "date":
            _day(occurred["value"])
        else:
            _fail()
    intent = {"content": content, "occurred": occurred, "original_ids": ids}
    locked = _start(actor, op, scope, intent, attempt, now)
    work = _lock(work_id)
    # Lock D before protected authorization; validate current membership only for a new effect.
    documents = assignments.lock_originals(ids)
    access.require_scope(actor, protected, op)
    ready = _reconcile(actor, op, scope, intent, locked)
    if isinstance(ready, attempts.Confirmed):
        return ready.result
    now = timezone.now()
    occurred = dates.validate_occurrence(occurred, now)
    slots = assignments.require_confirmed_originals(work, ids, documents)
    fact = _append(
        "FACT-07",
        work,
        actor,
        now,
        {"content": content, "occurred": occurred},
        slots=slots,
    )
    return _finish(ready, work, fact)


@transaction.atomic(durable=True)
def reopen_work(
    actor, work_id: int, reason: str, *, expected_closure: str, attempt: str
) -> attempts.ReceiptResult:
    op = "OP-08"
    protected = access.Scope(work_ids=(work_id,))
    access.require_scope(actor, protected, op)
    scope = {"work_id": work_id}
    anchor = attempts.decode_expected(expected_closure, actor.pk, op, scope)
    reason = _text(reason)
    intent = {"reason": reason, "expected": anchor}
    now = timezone.now()
    locked = _start(actor, op, scope, intent, attempt, now)
    work = _lock(work_id)
    access.require_scope(actor, protected, op)
    ready = _reconcile(actor, op, scope, intent, locked)
    if isinstance(ready, attempts.Confirmed):
        return ready.result
    now = timezone.now()
    attempts.require_expected(anchor, _anchor(work, op))
    expected_kind = {"completed": "FACT-04", "cancelled": "FACT-05"}.get(work.state)
    closure = anchor["lifecycle"]
    if (
        expected_kind is None
        or not HistoryFact.objects.filter(
            pk=closure, work=work, kind=expected_kind
        ).exists()
    ):
        _fail("state_conflict")
    work.state = "open"
    work.save(update_fields=["state"])
    fact = _append(
        "FACT-06",
        work,
        actor,
        now,
        {"reason": reason},
        references=[{"role": "previous_closure", "target_fact_id": closure}],
    )
    return _finish(ready, work, fact)


@transaction.atomic(durable=True)
def correct_work_assertion(
    actor,
    work_id: int,
    fact_id: int,
    correction: str,
    reason: str,
    *,
    expected: str,
    attempt: str,
) -> attempts.ReceiptResult:
    op = "OP-25"
    protected = access.Scope(work_ids=(work_id,))
    access.require_scope(actor, protected, op)
    scope = {"work_id": work_id}
    anchor = attempts.decode_expected(expected, actor.pk, op, scope)
    correction, reason = _text(correction), _text(reason)
    intent = {
        "fact": _id(fact_id),
        "correction": correction,
        "reason": reason,
        "expected": anchor,
    }
    now = timezone.now()
    locked = _start(actor, op, scope, intent, attempt, now)
    work = _lock(work_id)
    access.require_scope(actor, protected, op)
    ready = _reconcile(actor, op, scope, intent, locked)
    if isinstance(ready, attempts.Confirmed):
        return ready.result
    now = timezone.now()
    attempts.require_expected(anchor, _anchor(work, op, fact_id))
    fact = _append(
        "FACT-24",
        work,
        actor,
        now,
        {"correction": correction, "reason": reason},
        references=[{"role": "corrected_assertion", "target_fact_id": fact_id}],
    )
    return _finish(ready, work, fact)


def _finish_lifecycle(ready, work, facts):
    result = {
        "kind": "changed",
        "subject": {"kind": "work", "id": work.pk},
        "fact_ids": facts,
    }
    attempts.confirm(ready, result)
    return result


@transaction.atomic(durable=True)
def register_completed_work(
    actor,
    context: RegistrationContext,
    performed_date: date | str,
    result_text: str,
    originals: tuple[int, ...] | list[int] | None = None,
    *,
    attempt: str,
) -> attempts.ReceiptResult:
    op = "OP-02"
    access.require_scope(actor, access.Scope(), op)
    if originals:
        _fail("open_registration_required")
    if originals is not None:
        _ids(originals)
    result_text = _text(result_text)
    performed = dates.calendar_date(performed_date)
    values = _registration_values(context)
    scope = {"kind": "creation"}
    intent = {
        "values": values,
        "performed_date": performed.isoformat(),
        "result_text": result_text,
        "originals": [],
    }
    locked = _start(actor, op, scope, intent, attempt, timezone.now())
    selected = catalog.lock_selections(_selected(values, {}))
    access.require_scope(actor, access.Scope(), op)
    ready = _reconcile(actor, op, scope, intent, locked)
    if isinstance(ready, attempts.Confirmed):
        access.require_scope(
            actor, access.Scope(work_ids=(ready.result["subject"]["id"],)), "OP-26"
        )
        return ready.result
    now = timezone.now()
    catalog.require_active(selected)
    dates.validate_fact_date(performed, now.astimezone(dates.MOSCOW).date())
    # The actual result provides the independent subject meaning even if context has no extra fields.
    work, registered = _create_work(
        actor, values, _user(actor.pk, active=True), "completed", now
    )
    completed = _append(
        "FACT-04",
        work,
        actor,
        now,
        {"performed_date": performed.isoformat(), "result_text": result_text},
    )
    return _finish_lifecycle(ready, work, [registered, completed])


@transaction.atomic(durable=True)
def complete_work(
    actor,
    work_id: int,
    performed_date: date | str,
    result_text: str | None,
    original_ids: tuple[int, ...] | list[int] = (),
    *,
    expected: str,
    attempt: str,
) -> attempts.ReceiptResult:
    op = "OP-06"
    protected = access.Scope(work_ids=(work_id,))
    access.require_scope(actor, protected, op)
    ids = _ids(original_ids)
    performed = dates.calendar_date(performed_date)
    result_text = _text(result_text, nullable=bool(ids))
    scope = {"work_id": work_id}
    anchor = attempts.decode_expected(expected, actor.pk, op, scope)
    intent = {
        "performed_date": performed.isoformat(),
        "result_text": result_text,
        "original_ids": ids,
        "expected": anchor,
    }
    locked = _start(actor, op, scope, intent, attempt, timezone.now())
    work = _lock(work_id)
    documents = assignments.lock_originals(ids)
    access.require_scope(actor, protected, op)
    ready = _reconcile(actor, op, scope, intent, locked)
    if isinstance(ready, attempts.Confirmed):
        return ready.result
    now = timezone.now()
    current = _anchor(work, op)
    if ids:
        assignments.require_confirmed_originals(work, ids, documents)
        current["original_assertions"] = assignments.selection_anchor(work, ids)
    attempts.require_expected(anchor, current)
    if work.state != "open":
        _fail("state_conflict")
    dates.validate_fact_date(performed, now.astimezone(dates.MOSCOW).date())
    slots = assignments.require_confirmed_originals(
        work, ids, documents, "completion_original"
    )
    if Request.objects.filter(work=work, state="pending").exists():
        _fail("pending_requests")
    work.state = "completed"
    work.save(update_fields=["state"])
    fact = _append(
        "FACT-04",
        work,
        actor,
        now,
        {"performed_date": performed.isoformat(), "result_text": result_text},
        slots=slots,
    )
    stops = obligations.stop_active_work_reminders(
        work, fact, {("work", work.pk)}, _user(actor.pk), now
    )
    return _finish_lifecycle(ready, work, [fact, *stops])


@transaction.atomic(durable=True)
def cancel_work(
    actor,
    work_id: int,
    reason_kind: Literal["registration_error", "no_longer_needed"],
    reason: str,
    *,
    expected: str,
    attempt: str,
) -> attempts.ReceiptResult:
    op = "OP-07"
    protected = access.Scope(work_ids=(work_id,))
    access.require_scope(actor, protected, op)
    reason = _text(reason)
    if reason_kind not in ("registration_error", "no_longer_needed"):
        _fail()
    scope = {"work_id": work_id}
    anchor = attempts.decode_expected(expected, actor.pk, op, scope)
    intent = {"reason_kind": reason_kind, "reason": reason, "expected": anchor}
    locked = _start(actor, op, scope, intent, attempt, timezone.now())
    work = _lock(work_id)
    access.require_scope(actor, protected, op)
    ready = _reconcile(actor, op, scope, intent, locked)
    if isinstance(ready, attempts.Confirmed):
        return ready.result
    now = timezone.now()
    attempts.require_expected(anchor, _anchor(work, op))
    if work.state != "open":
        _fail("state_conflict")
    work.state = "cancelled"
    work.save(update_fields=["state"])
    fact = _append(
        "FACT-05", work, actor, now, {"reason_kind": reason_kind, "reason": reason}
    )
    locked_scope = {("work", work.pk)}
    actor_row = _user(actor.pk)
    cancellations = obligations.cancel_pending_work_requests(
        work, fact, reason_kind, reason, locked_scope, actor_row, now
    )
    stops = obligations.stop_active_work_reminders(
        work, fact, locked_scope, actor_row, now
    )
    return _finish_lifecycle(ready, work, [fact, *cancellations, *stops])


def issue_form_attempt(actor, operation, scope):
    """Web preparation only: sign the authorized scope; no database reservation."""
    return attempts.issue_attempt(actor.pk, operation, scope)
