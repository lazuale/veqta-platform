"""Assignment writer and protected original snapshots."""

from django.core.exceptions import ValidationError
from django.db import transaction
from django.http import Http404
from django.utils import timezone

from . import access, attempts, dates, history
from .models import (
    Document,
    DocumentIdentifier,
    DocumentOrganization,
    DocumentSite,
    HistoryDocument,
    HistoryFact,
    HistoryReference,
    Work,
    WorkDocument,
)


def _identity(value):
    return {"id": value.pk, "label": value.label}


def _day(value):
    return value.isoformat() if value is not None else None


def lock_originals(original_ids):
    documents = list(
        Document.objects.select_for_update(no_key=True, of=("self",))
        .filter(pk__in=original_ids)
        .order_by("pk")
    )
    return documents


def require_confirmed_originals(work, original_ids, documents, slot="comment_original"):
    if [doc.pk for doc in documents] != original_ids:
        raise ValidationError("invalid_original", code="invalid_original")
    slots = []
    for doc in documents:
        if not (
            WorkDocument.objects.filter(work=work, document=doc).exists()
            and HistoryFact.objects.filter(document=doc, kind="FACT-08").exists()
        ):
            raise ValidationError("invalid_original", code="invalid_original")
        snapshot = document_snapshot(doc)
        slots.append({"document_id": doc.pk, "slot": slot, "snapshot": snapshot})
    return slots


def document_snapshot(doc):
    snapshot = {
        "direction": _identity(doc.direction),
        "document_kind": _identity(doc.document_kind),
        "organizations": [
            _identity(r.organization)
            for r in DocumentOrganization.objects.filter(document=doc)
            .select_related("organization")
            .order_by("organization_id")
        ],
        "sites": [
            _identity(r.site)
            for r in DocumentSite.objects.filter(document=doc)
            .select_related("site")
            .order_by("site_id")
        ],
        "identifiers": list(
            DocumentIdentifier.objects.filter(document=doc)
            .order_by("kind", "raw_value")
            .values("kind", "raw_value")
        ),
        "period": {"start": _day(doc.period_start), "end": _day(doc.period_end)}
        if doc.period_start
        else None,
        "context_note": doc.context_note,
        "number": doc.number,
        "document_date": _day(doc.document_date),
        "display_name": doc.original_name,
    }
    return snapshot


def _fail(code="invalid_value"):
    raise ValidationError(code, code=code)


def original_ids(values):
    if (
        not isinstance(values, (tuple, list))
        or any(type(pk) is not int or not 0 < pk < 2**63 for pk in values)
        or len(set(values)) != len(values)
    ):
        _fail()
    return sorted(values)


def lifecycle(work):
    return {
        "state": work.state,
        "lifecycle": HistoryFact.objects.filter(
            work=work, kind__in=("FACT-01", "FACT-04", "FACT-05", "FACT-06")
        )
        .order_by("-id")
        .values_list("id", flat=True)
        .first(),
    }


def _works(ids):
    return list(
        Work.objects.select_for_update(no_key=True).filter(pk__in=ids).order_by("pk")
    )


def _purpose(purpose):
    if purpose not in ("basis", "material", "result"):
        _fail()
    return purpose


def _assignment(work, document, purpose, meaning, occurred, actor, now, locked_scope):
    WorkDocument.objects.get_or_create(work=work, document=document, purpose=purpose)
    return history.append(
        "FACT-10",
        work,
        actor,
        now,
        {"meaning_and_occurred": {"meaning": meaning, "occurred": occurred}},
        slots=[
            {
                "document_id": document.pk,
                "slot": "assignment_" + purpose,
                "snapshot": document_snapshot(document),
            }
        ],
        locked_scope=locked_scope,
    )


def establish_initial_assignment(
    work, document, purpose, locked_scope, actor, recorded_at
):
    # A newly received original after closure is a historical occurrence, not
    # a new active assignment or a replacement of the completion result.
    meaning = "assignment" if work.state == "open" else "actual_receipt_or_use"
    return _assignment(
        work, document, purpose, meaning, None, actor, recorded_at, locked_scope
    )


def _begin(actor, op, scope, intent, attempt):
    return attempts.lock_attempt(
        actor_id=actor.pk,
        operation=op,
        scope=scope,
        canonical_intent=intent,
        token=attempts.decode_attempt(attempt, actor.pk, op, scope),
        recorded_at=timezone.now(),
    )


def _reconcile(actor, op, scope, intent, locked):
    return attempts.begin_or_reconcile(
        locked_attempt=locked,
        actor_id=actor.pk,
        operation=op,
        canonical_intent=intent,
        scope=scope,
    )


def _finish(ready, work, facts):
    result = {
        "kind": "changed" if facts else "unchanged",
        "subject": {"kind": "work", "id": work.pk},
        "fact_ids": facts,
    }
    attempts.confirm(ready, result)
    return result


@transaction.atomic(durable=True)
def use_original(
    actor, work_id, document_id, purpose, use_meaning, occurred=None, *, attempt
):
    op = "OP-10"
    protected = access.Scope(work_ids=(work_id,), document_id=document_id)
    access.require_scope(actor, protected, op)
    _purpose(purpose)
    if use_meaning not in ("assignment", "actual_receipt_or_use"):
        _fail()
    occurred = dates.canonical_occurrence(occurred)
    scope = {"work_id": work_id, "document_id": document_id}
    intent = {"purpose": purpose, "meaning": use_meaning, "occurred": occurred}
    locked = _begin(actor, op, scope, intent, attempt)
    (work,) = _works([work_id])
    (document,) = lock_originals([document_id])
    access.require_scope(actor, protected, op)
    ready = _reconcile(actor, op, scope, intent, locked)
    if isinstance(ready, attempts.Confirmed):
        return ready.result
    now = timezone.now()
    dates.validate_occurrence(occurred, now)
    if not HistoryFact.objects.filter(document=document, kind="FACT-08").exists():
        _fail("invalid_original")
    if work.state != "open" and use_meaning != "actual_receipt_or_use":
        _fail("state_conflict")
    if use_meaning == "assignment" and occurred is not None:
        _fail()
    if (
        use_meaning == "assignment"
        and WorkDocument.objects.filter(
            work=work, document=document, purpose=purpose
        ).exists()
    ):
        return _finish(ready, work, [])
    fact = _assignment(
        work,
        document,
        purpose,
        use_meaning,
        occurred,
        actor,
        now,
        {("work", work_id), ("document", document_id)},
    )
    return _finish(ready, work, [fact])


def _effective(document_id):
    return HistoryDocument.objects.filter(
        document_id=document_id, fact__kind="FACT-10", slot__startswith="assignment_"
    ).exclude(
        fact_id__in=HistoryReference.objects.filter(role="corrected_assignment").values(
            "target_fact_id"
        )
    )


def selection_anchor(work, ids):
    """Exact effective assertion IDs, not a mutable blanket Work version."""
    return list(
        HistoryDocument.objects.filter(
            document_id__in=ids,
            fact__kind="FACT-10",
            fact__work=work,
            slot__startswith="assignment_",
        )
        .exclude(
            fact_id__in=HistoryReference.objects.filter(
                role="corrected_assignment"
            ).values("target_fact_id")
        )
        .order_by("document_id", "fact_id")
        .values_list("fact_id", flat=True)
    )


def _correction_scope(actor, source_fact_id, work_ids):
    access.require_scope(actor, access.Scope(work_ids=tuple(work_ids)), "OP-26")
    original_ids([source_fact_id])
    source = (
        HistoryDocument.objects.filter(
            fact_id=source_fact_id, fact__kind="FACT-10", slot__startswith="assignment_"
        )
        .select_related("fact")
        .first()
    )
    if source is None or source.fact.work_id not in work_ids:
        raise Http404("not_visible")
    scope = {
        "source_fact_id": source_fact_id,
        "document_id": source.document_id,
        "work_ids": work_ids,
    }
    return (
        source,
        scope,
        access.Scope(work_ids=tuple(work_ids), document_id=source.document_id),
    )


def _correction_anchor(source, works):
    return {
        "works": {str(w.pk): lifecycle(w) for w in works},
        "effective": list(
            _effective(source.document_id)
            .filter(fact__work_id__in=[w.pk for w in works])
            .order_by("fact_id")
            .values_list("fact_id", flat=True)
        ),
    }


@transaction.atomic
def expected_assignment(actor, source_fact_id, work_ids):
    source, scope, protected = _correction_scope(
        actor, source_fact_id, original_ids(work_ids)
    )
    access.require_scope(actor, protected, "OP-12")
    works = _works(scope["work_ids"])
    lock_originals([source.document_id])
    access.require_scope(actor, protected, "OP-12")
    return attempts.sign_expected(
        actor.pk, "OP-12", scope, _correction_anchor(source, works)
    )


@transaction.atomic(durable=True)
def correct_assignment(
    actor, source_fact_id, work_ids, replacement_targets, reason, *, expected, attempt
):
    op = "OP-12"
    source, scope, protected = _correction_scope(
        actor, source_fact_id, original_ids(work_ids)
    )
    access.require_scope(actor, protected, op)
    if not isinstance(reason, str) or not reason.strip() or "\x00" in reason:
        _fail()
    if not isinstance(replacement_targets, (list, tuple)) or not replacement_targets:
        _fail()
    targets = []
    for target in replacement_targets:
        if not isinstance(target, dict) or set(target) not in (
            {"fact_id"},
            {"work_id", "purpose"},
        ):
            _fail()
        if "fact_id" in target:
            original_ids([target["fact_id"]])
        else:
            if target["work_id"] not in scope["work_ids"]:
                _fail()
            _purpose(target["purpose"])
        if target in targets:
            _fail()
        targets.append(target)
    targets.sort(
        key=lambda t: (t.get("fact_id", 0), t.get("work_id", 0), t.get("purpose", ""))
    )
    anchor = attempts.decode_expected(expected, actor.pk, op, scope)
    intent = {"targets": targets, "reason": reason, "expected": anchor}
    locked = _begin(actor, op, scope, intent, attempt)
    works = _works(scope["work_ids"])
    (document,) = lock_originals([source.document_id])
    access.require_scope(actor, protected, op)
    ready = _reconcile(actor, op, scope, intent, locked)
    if isinstance(ready, attempts.Confirmed):
        return ready.result
    attempts.require_expected(anchor, _correction_anchor(source, works))
    effective = _effective(document.pk)
    if (
        not effective.filter(fact_id=source_fact_id).exists()
        or source.fact.payload["meaning_and_occurred"]["meaning"] != "assignment"
    ):
        _fail("invalid_assertion")
    locked_scope = {("work", w.pk) for w in works} | {("document", document.pk)}
    by_id = {w.pk: w for w in works}
    now = timezone.now()
    created, replacements = [], []
    for target in targets:
        if "fact_id" in target:
            existing = (
                effective.filter(fact_id=target["fact_id"], fact__work_id__in=by_id)
                .exclude(fact_id=source_fact_id)
                .first()
            )
            if existing is None:
                _fail("invalid_assertion")
            replacements.append(existing.fact_id)
        else:
            w = by_id[target["work_id"]]
            if w.state != "open" or (
                w.pk == source.fact.work_id
                and "assignment_" + target["purpose"] == source.slot
            ):
                _fail("invalid_assertion")
            fact = _assignment(
                w,
                document,
                target["purpose"],
                "assignment",
                None,
                actor,
                now,
                locked_scope,
            )
            created.append(fact)
            replacements.append(fact)
    fact = history.append(
        "FACT-11",
        by_id[source.fact.work_id],
        actor,
        now,
        {"reason": reason},
        references=[
            {"role": "corrected_assignment", "target_fact_id": source_fact_id},
            *[
                {"role": "replacement_assignment", "target_fact_id": f}
                for f in replacements
            ],
        ],
        locked_scope=locked_scope,
    )
    keys = {
        (w, slot.removeprefix("assignment_"))
        for w, slot in effective.values_list("fact__work_id", "slot")
    }
    if not keys:
        _fail("invalid_assertion")
    for row in WorkDocument.objects.filter(document=document, work_id__in=by_id):
        if (row.work_id, row.purpose) not in keys:
            row.delete()
    return _finish(ready, by_id[source.fact.work_id], [*created, fact])


def assignment_form_scope(actor, source_fact_id, work_ids):
    _, scope, protected = _correction_scope(
        actor, source_fact_id, original_ids(work_ids)
    )
    access.require_scope(actor, protected, "OP-12")
    return scope


def issue_form_attempt(actor, operation, scope):
    return attempts.issue_attempt(actor.pk, operation, scope)
