"""OP26/28: bounded native ORM reads with one authorized snapshot."""

from datetime import datetime

from django.core.exceptions import ValidationError
from django.db.models import Exists, OuterRef, Q, Subquery
from django.db.models.functions import TruncDate
from django.http import Http404

from . import access, dates
from .models import (
    Document,
    DocumentIdentifier,
    DocumentOrganization,
    DocumentSite,
    HistoryDocument,
    HistoryFact,
    HistoryReference,
    Reminder,
    Request,
    Work,
    WorkDocument,
    WorkIdentifier,
    WorkOrganization,
    WorkSite,
)

MODELS = {"work": Work, "document": Document, "request": Request, "reminder": Reminder}
INITIAL = {
    "work": "FACT-01",
    "document": "FACT-08",
    "request": "FACT-13",
    "reminder": "FACT-19",
}
CLOSURES = {
    "work": ["FACT-04", "FACT-05", "FACT-06"],
    "request": ["FACT-15", "FACT-17", "FACT-18"],
    "reminder": ["FACT-21", "FACT-22"],
}
STATES = {
    "work": ("open", "completed", "cancelled"),
    "request": ("pending", "fulfilled", "cancelled"),
    "reminder": ("active", "handled", "stopped"),
}


def _invalid():
    raise ValidationError("invalid_filter", code="invalid_filter")


def _pk(value):
    if type(value) is not int or not 0 < value < 2**63:
        _invalid()
    return value


def _context(kind, filters):
    if not isinstance(filters, dict):
        _invalid()
    query = MODELS[kind].objects.all()
    prefix = "work__" if kind in ("request", "reminder") else ""
    root = "document" if kind == "document" else "work"
    root_id = "work_id" if prefix else "pk"
    org, site = (
        (DocumentOrganization, DocumentSite)
        if kind == "document"
        else (WorkOrganization, WorkSite)
    )
    for name, value in filters.items():
        if name in (
            "direction_id",
            "assignee_id",
            "operation_kind_id",
            "priority",
        ) and (root == "work" or name == "direction_id"):
            if name == "priority":
                if value not in ("normal", "high", "critical"):
                    _invalid()
            elif value is None:
                if name != "assignee_id":
                    _invalid()
            else:
                _pk(value)
            query = query.filter(**{prefix + name: value})
        elif name == "document_kind_id" and kind == "document":
            query = query.filter(document_kind_id=_pk(value))
        elif name in ("organization_id", "site_id"):
            relation = org if name == "organization_id" else site
            query = query.filter(
                Exists(
                    relation.objects.filter(
                        **{root + "_id": OuterRef(root_id), name: _pk(value)}
                    )
                )
            )
        elif name == "state" and value in STATES.get(kind, ()):
            query = query.filter(state=value)
        elif name == "work_id" and prefix:
            query = query.filter(work_id=_pk(value))
        else:
            _invalid()
    return query


def _period(query, kind, semantic, period):
    if semantic is None and period is None:
        return query
    if not isinstance(period, (tuple, list)) or len(period) != 2:
        _invalid()
    start, end = map(dates.calendar_date, period)
    if start > end:
        _invalid()
    if semantic == "reporting":
        prefix = "work__" if kind in ("request", "reminder") else ""
        return query.filter(
            **{prefix + "period_start__lte": end, prefix + "period_end__gte": start}
        )
    if semantic == "document_date" and kind == "document":
        return query.filter(document_date__range=(start, end))
    if semantic == "due_date" and kind in ("work", "request"):
        return query.filter(due_date__range=(start, end))
    if semantic == "attention_date" and kind == "reminder":
        return query.annotate(
            calendar_attention=TruncDate("attention_at", tzinfo=dates.MOSCOW)
        ).filter(calendar_attention__range=(start, end))
    if semantic == "registration":
        return query.filter(
            Exists(
                HistoryFact.objects.filter(
                    kind=INITIAL[kind],
                    **{kind + "_id": OuterRef("pk")},
                )
                .annotate(
                    calendar_registration=TruncDate("recorded_at", tzinfo=dates.MOSCOW)
                )
                .filter(calendar_registration__range=(start, end))
            )
        )
    if semantic == "performed" and kind == "work":
        # Latest lifecycle transition, not any old result after reopening.
        latest = HistoryFact.objects.filter(
            work_id=OuterRef("pk"), kind__in=CLOSURES["work"]
        ).order_by("-id")
        return (
            query.filter(state="completed")
            .annotate(performed=Subquery(latest.values("payload__performed_date")[:1]))
            .filter(performed__gte=start.isoformat(), performed__lte=end.isoformat())
        )
    _invalid()


def _attention(kind, row, as_of):
    today = as_of.astimezone(dates.MOSCOW).date()
    if kind == "reminder":
        return (
            ("due" if row["attention_at"] <= as_of else "upcoming")
            if row["state"] == "active"
            else None
        )
    if kind not in ("work", "request") or row["state"] not in ("open", "pending"):
        return None
    due = row["due_date"]
    return (
        "no_due"
        if due is None
        else "overdue"
        if due < today
        else "today"
        if due == today
        else "upcoming"
    )


def _page(
    query, actor, operation, binding_scope, limit, cursor, *, history=False, fields=None
):
    binding, position = access.page_position(
        actor, operation, binding_scope, limit, cursor
    )
    if position is not None:
        if history:
            if not isinstance(position, list) or len(position) != 2:
                _invalid()
            moment = dates.validate_attention(datetime.fromisoformat(position[0]))
            pk = _pk(position[1])
            query = query.filter(
                Q(recorded_at__lt=moment) | Q(recorded_at=moment, pk__lt=pk)
            )
        else:
            query = query.filter(pk__lt=_pk(position))
    order = ("-recorded_at", "-pk") if history else ("-pk",)
    query = query.order_by(*order)
    values = query.values(*fields) if fields else query.values()
    rows = list(values[: limit + 1])
    more = len(rows) > limit
    rows = rows[:limit]
    next_cursor = None
    if more:
        last = rows[-1]
        next_cursor = access.next_position(
            binding,
            [last["recorded_at"].isoformat(), last["id"]] if history else last["id"],
        )
    return {"rows": rows, "has_more": more, "next_cursor": next_cursor}


def _subject_facts(kind, subject_id):
    return HistoryFact.objects.filter(**{kind + "_id": subject_id})


def _card(query, kind, subject_id, as_of):
    row = query.filter(pk=_pk(subject_id)).values().first()
    if row is None:
        raise Http404("not_visible")
    facts = _subject_facts(kind, subject_id)
    first = facts.filter(kind=INITIAL[kind]).values().first()
    transitions = facts.filter(kind__in=CLOSURES.get(kind, ()))
    if kind == "request":
        transitions = transitions.filter(
            ~Q(kind="FACT-15")
            | Q(payload__control_outcome__classification="sufficient")
        )
    latest = transitions.order_by("-id").values().first()
    effective = (
        latest
        if latest
        and (
            kind != "work"
            or row["state"] == "completed"
            and latest["kind"] == "FACT-04"
        )
        else None
    )
    row["attention"] = _attention(kind, row, as_of)
    # Result snapshot membership is paged independently, not all current documents.
    return {
        "subject": row,
        "initial": first,
        "latest_transition": latest,
        "effective_result_fact_id": effective["id"]
        if kind == "work" and effective
        else None,
    }


def _subcollection(kind, subject_id, collection):
    if collection == "history":
        return _subject_facts(kind, subject_id).annotate(
            is_erroneous=Exists(
                HistoryReference.objects.filter(
                    target_fact_id=OuterRef("pk"),
                    role__in=(
                        "corrected_assignment",
                        "corrected_assertion",
                        "corrected_sufficiency",
                    ),
                )
            )
        ), True
    if collection == "originals" and kind in ("work", "document"):
        return WorkDocument.objects.filter(**{kind + "_id": subject_id}), False
    if collection in ("identifiers", "organizations", "sites") and kind in (
        "work",
        "document",
    ):
        models = {
            "work": (WorkIdentifier, WorkOrganization, WorkSite),
            "document": (DocumentIdentifier, DocumentOrganization, DocumentSite),
        }
        return models[kind][
            ("identifiers", "organizations", "sites").index(collection)
        ].objects.filter(**{kind + "_id": subject_id}), False
    if collection in ("requests", "reminders") and kind == "work":
        model = Request if collection == "requests" else Reminder
        return model.objects.filter(work_id=subject_id), False
    _invalid()


def read_activity(
    *,
    actor,
    kind,
    as_of,
    filters=None,
    subject_id=None,
    collection="registry",
    limit=25,
    cursor=None,
    period_semantics=None,
    period=None,
    fact_id=None,
    selected_ids=(),
):
    """Registry/card, independently paged history, slots, relations and catalog selectors."""
    with access.read_snapshot(actor, "OP-26"):
        as_of = dates.validate_attention(as_of)
        filters = {} if filters is None else filters
        if not isinstance(selected_ids, (list, tuple)):
            _invalid()
        access.page_position(actor, "OP-26", [], limit, None)
        for selected_id in selected_ids:
            _pk(selected_id)
        scope = [
            kind,
            filters,
            subject_id,
            collection,
            as_of.isoformat(),
            period_semantics,
            list(map(str, period)) if period else None,
            fact_id,
            list(selected_ids),
        ]
        if collection == "selector":
            if (
                kind not in access.CATALOG_MODELS
                or filters
                or subject_id is not None
                or period is not None
                or period_semantics is not None
                or fact_id is not None
            ):
                _invalid()
            if (
                not isinstance(selected_ids, (tuple, list))
                or len(selected_ids) > 100
                or len(set(selected_ids)) != len(selected_ids)
            ):
                _invalid()
            model = access.CATALOG_MODELS[kind]
            selected = list(
                model.objects.filter(pk__in=[_pk(x) for x in selected_ids])
                .order_by("pk")
                .values()
            )
            if len(selected) != len(selected_ids):
                _invalid()
            return {
                **_page(
                    model.objects.filter(is_active=True),
                    actor,
                    "OP-26",
                    scope,
                    limit,
                    cursor,
                ),
                "selected": selected,
                "as_of": as_of,
            }
        if kind not in MODELS or selected_ids:
            _invalid()
        query = _period(_context(kind, filters), kind, period_semantics, period)
        if collection == "registry" and subject_id is None and fact_id is None:
            out = _page(query, actor, "OP-26", scope, limit, cursor)
            for row in out["rows"]:
                row["attention"] = _attention(kind, row, as_of)
            return {**out, "as_of": as_of, "grain": kind}
        if not query.filter(pk=_pk(subject_id)).exists():
            raise Http404("not_visible")
        if collection == "card" and fact_id is None and cursor is None:
            return {**_card(query, kind, subject_id, as_of), "as_of": as_of}
        if collection in ("fact_documents", "fact_references"):
            if not _subject_facts(kind, subject_id).filter(pk=_pk(fact_id)).exists():
                raise Http404("not_visible")
            related = (
                HistoryDocument if collection == "fact_documents" else HistoryReference
            )
            query = related.objects.filter(fact_id=fact_id)
            return {
                **_page(query, actor, "OP-26", scope, limit, cursor),
                "as_of": as_of,
            }
        if fact_id is not None:
            _invalid()
        query, history = _subcollection(kind, subject_id, collection)
        return {
            **_page(query, actor, "OP-26", scope, limit, cursor, history=history),
            "as_of": as_of,
        }


METRICS = {
    "work_open": ("work", "open"),
    "work_overdue": ("work", "open"),
    "work_today": ("work", "open"),
    "work_upcoming": ("work", "open"),
    "work_no_due": ("work", "open"),
    "work_unassigned": ("work", "open"),
    "work_completed": ("work", "completed"),
    "work_cancelled": ("work", "cancelled"),
    "work_registration_error": ("work", "cancelled"),
    "request_pending": ("request", "pending"),
    "request_overdue": ("request", "pending"),
    "request_today": ("request", "pending"),
    "request_upcoming": ("request", "pending"),
    "request_fulfilled": ("request", "fulfilled"),
    "request_cancelled": ("request", "cancelled"),
    "request_registration_error": ("request", "cancelled"),
    "reminder_active": ("reminder", "active"),
    "reminder_due": ("reminder", "active"),
    "reminder_upcoming": ("reminder", "active"),
    "reminder_handled": ("reminder", "handled"),
    "reminder_stopped": ("reminder", "stopped"),
}


def read_control(
    *,
    actor,
    metric,
    as_of,
    filters=None,
    period_semantics=None,
    period=None,
    limit=25,
    cursor=None,
):
    with access.read_snapshot(actor, "OP-28"):
        as_of = dates.validate_attention(as_of)
        if metric not in METRICS:
            _invalid()
        kind, state = METRICS[metric]
        filters = {} if filters is None else filters
        query = _period(_context(kind, filters), kind, period_semantics, period).filter(
            state=state
        )
        today = as_of.astimezone(dates.MOSCOW).date()
        if metric.endswith("_overdue"):
            query = query.filter(due_date__lt=today)
        elif metric.endswith("_today"):
            query = query.filter(due_date=today)
        elif metric.endswith("_upcoming"):
            query = query.filter(
                **(
                    {"attention_at__gt": as_of}
                    if kind == "reminder"
                    else {"due_date__gt": today}
                )
            )
        elif metric == "work_no_due":
            query = query.filter(due_date__isnull=True)
        elif metric == "work_unassigned":
            query = query.filter(assignee_id__isnull=True)
        elif metric == "reminder_due":
            query = query.filter(attention_at__lte=as_of)
        elif metric in (
            "work_registration_error",
            "work_cancelled",
            "request_registration_error",
            "request_cancelled",
        ):
            latest = HistoryFact.objects.filter(
                kind="FACT-05" if kind == "work" else "FACT-17",
                **{kind + "_id": OuterRef("pk")},
            ).order_by("-id")
            field = (
                "payload__reason_kind"
                if kind == "work"
                else "payload__reason_kind_and_text__kind"
            )
            query = query.annotate(reason=Subquery(latest.values(field)[:1])).filter(
                reason="registration_error"
                if metric.endswith("_error")
                else "no_longer_needed"
            )
        scope = [
            metric,
            filters,
            as_of.isoformat(),
            period_semantics,
            list(map(str, period)) if period else None,
        ]
        count = query.count()
        return {
            **_page(query, actor, "OP-28", scope, limit, cursor),
            "count": count,
            "grain": kind,
            "as_of": as_of,
        }
