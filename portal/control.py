"""Management read projections at Work, Request, Reminder and WorkEvent grain."""

from datetime import datetime, time, timedelta

from django.contrib.auth import get_user_model
from django.core.paginator import Paginator
from django.db.models import BigIntegerField, BooleanField, Case, Count, F, Q, Value, When
from django.urls import reverse

from common.context import filter_context
from directories.models import Direction
from work.models import CancellationKind, EventKind, Priority, Work, WorkEvent

from .workspace import obligation_row, open_obligations, time_groups

CURRENT = {
    "work": {
        "open_work": "Открытые работы",
        "late_work": "Просроченные работы",
        "today_work": "Работы со сроком сегодня",
        "undated_work": "Работы без срока",
        "unassigned_work": "Работы без ответственного",
        "inactive_work": "Работы с неактивным ответственным",
        "critical_work": "Критические работы",
    },
    "request": {
        "waiting_request": "Ожидаемые ответы",
        "late_request": "Просроченные запросы",
        "today_request": "Запросы со сроком сегодня",
    },
    "reminder": {
        "active_reminder": "Активные напоминания",
        "due_reminder": "Наступившие напоминания",
    },
}
CURRENT_LABELS = {key: title for group in CURRENT.values() for key, title in group.items()}
DIRECTION_COLUMNS = (
    "open_work",
    "late_work",
    "critical_work",
    "waiting_request",
    "late_request",
    "due_reminder",
)
ASSIGNEE_COLUMNS = ("open_work", "late_work", "waiting_request", "late_request", "due_reminder")
MOVEMENT_LABELS = {
    "registered": "Регистрации",
    "completed": "Факты завершения",
    "cancelled_unnecessary": "Отмены по утрате необходимости",
    "cancelled_erroneous": "Отмены ошибочных регистраций",
    "cancelled_unknown": "Отмены с неизвестной причиной",
    "reopened": "Факты возобновления",
}
PRIMARY = {"open_work", "late_work", "late_request", "due_reminder"}
PAGE_SIZE = 25


def current_conditions(groups):
    return {
        "work": {
            "open_work": Q(),
            "late_work": groups["work"]["attention"],
            "today_work": groups["work"]["today"],
            "undated_work": groups["work"]["undated"],
            "unassigned_work": Q(assignee__isnull=True),
            "inactive_work": Q(assignee__is_active=False),
            "critical_work": Q(priority=Priority.CRITICAL),
        },
        "request": {
            "waiting_request": Q(),
            "late_request": groups["request"]["attention"],
            "today_request": groups["request"]["today"],
        },
        "reminder": {
            "active_reminder": Q(),
            "due_reminder": groups["reminder"]["attention"],
        },
    }


def movement_conditions():
    cancellation = Q(kind=EventKind.CANCELLED)
    return {
        "registered": Q(kind=EventKind.REGISTERED),
        "completed": Q(kind=EventKind.COMPLETED),
        "cancelled_unnecessary": cancellation
        & Q(details__cancellation_kind=CancellationKind.UNNECESSARY),
        "cancelled_erroneous": cancellation
        & Q(details__cancellation_kind=CancellationKind.ERRONEOUS),
        "cancelled_unknown": cancellation
        & (
            Q(details__cancellation_kind__isnull=True)
            | ~Q(details__cancellation_kind__in=CancellationKind.values)
        ),
        "reopened": Q(kind=EventKind.REOPENED),
    }


def filtered_works(data):
    works = filter_context(Work.objects.all(), data)
    if data["assignee"]:
        works = works.filter(assignee_id=int(data["assignee"]) or None)
    if data.get("by_direction") is not None:
        works = works.filter(direction_id=data["by_direction"])
    if data.get("by_assignee") is not None:
        works = works.filter(assignee_id=data["by_assignee"] or None)
    return works


def movement_source(data, works, zone):
    start = datetime.combine(data["start"], time.min, tzinfo=zone)
    after_end = datetime.combine(data["end"] + timedelta(days=1), time.min, tzinfo=zone)
    source = WorkEvent.objects.filter(
        recorded_at__gte=start,
        recorded_at__lt=after_end,
        kind__in=(
            EventKind.REGISTERED,
            EventKind.COMPLETED,
            EventKind.CANCELLED,
            EventKind.REOPENED,
        ),
    )
    if any(
        data.get(key) is not None and data.get(key) != ""
        for key in ("direction", "organization", "site", "assignee", "by_direction", "by_assignee")
    ):
        source = source.filter(work__in=works)
    return source


def grouped_current(sources, conditions):
    """Both dimensions and the totals share a single PostgreSQL statement snapshot."""
    projections = []
    metrics = [f"n_{key}" for key in CURRENT_LABELS]
    for dimension, identifier in (("direction", "direction_id"), ("assignee", "assignee_id")):
        for kind, source in sources.items():
            field = identifier if kind == "work" else f"work__{identifier}"
            counts = {
                f"n_{key}": Count("pk", filter=condition)
                for key, condition in conditions[kind].items()
            }
            projections.append(
                source.order_by()
                .annotate(member=F(field))
                .values("member")
                .annotate(
                    dimension=Value(dimension),
                    **{
                        column: counts[column]
                        if column in counts
                        else Value(0, output_field=BigIntegerField())
                        for column in metrics
                    },
                )
                .values_list("dimension", "member", *metrics)
            )

    dimensions = {"direction": {}, "assignee": {}}
    totals = dict.fromkeys(CURRENT_LABELS, 0)
    for dimension, member, *counts in projections[0].union(*projections[1:], all=True):
        group = dimensions[dimension].setdefault(member, dict.fromkeys(CURRENT_LABELS, 0))
        for key, count in zip(CURRENT_LABELS, counts, strict=True):
            group[key] += count
            if dimension == "direction":
                totals[key] += count
    return totals, dimensions


def facts_url(params, metric, **extras):
    return reverse("control_facts", query={**params, "metric": metric, **extras})


def directory_rows(dimension, groups, names, columns, params):
    for identifier, (name, active) in names:
        if identifier in groups:
            values = groups[identifier]
            yield {
                "name": name,
                "active": active,
                "cells": [
                    {
                        "count": values[key],
                        "label": CURRENT_LABELS[key],
                        "url": facts_url(params, key, **{f"by_{dimension}": identifier or 0}),
                    }
                    for key in columns
                ],
            }


def summary(data, now, today, zone, params, people, number):
    works = filtered_works(data)
    conditions = current_conditions(time_groups(now, today, zone))
    totals, dimensions = grouped_current(open_obligations(works), conditions)
    movement = movement_source(data, works, zone).aggregate(
        **{key: Count("pk", filter=condition) for key, condition in movement_conditions().items()},
    )
    directions = Direction.objects.filter(pk__in=dimensions["direction"]).values_list(
        "pk", "name", "is_active"
    )
    direction_names = [
        (pk, (name, active)) for pk, name, active in directions.order_by("name", "pk")
    ]
    assignees = [
        (pk or None, (name, not dimensions["assignee"][pk or None]["inactive_work"]))
        for pk, (name, _) in people.items()
        if (pk or None) in dimensions["assignee"]
    ]
    missing = set(dimensions["assignee"]) - {pk for pk, _ in assignees}
    if missing:
        for person in get_user_model().objects.filter(pk__in=missing):
            assignees.append(
                (
                    person.pk,
                    (
                        person.get_full_name() or person.username,
                        not dimensions["assignee"][person.pk]["inactive_work"],
                    ),
                )
            )
        assignees.sort(key=lambda row: (row[0] is None, row[1][0].casefold(), row[0] or 0))

    def indicators(labels, counts):
        return [
            {
                "key": key,
                "title": title,
                "count": counts[key],
                "url": facts_url(params, key),
                "primary": key in PRIMARY,
            }
            for key, title in labels.items()
        ]

    return {
        "indicators": [indicators(group, totals) for group in CURRENT.values()],
        "movement": indicators(MOVEMENT_LABELS, movement),
        "directions": list(
            directory_rows(
                "direction", dimensions["direction"], direction_names, DIRECTION_COLUMNS, params
            )
        ),
        "assignees": Paginator(
            list(
                directory_rows(
                    "assignee", dimensions["assignee"], assignees, ASSIGNEE_COLUMNS, params
                )
            ),
            15,
        ).get_page(number),
        "direction_columns": [CURRENT_LABELS[key] for key in DIRECTION_COLUMNS],
        "assignee_columns": [CURRENT_LABELS[key] for key in ASSIGNEE_COLUMNS],
    }


def fact_page(metric, data, now, today, zone, number, return_params):
    works = filtered_works(data)
    query = {"control": return_params}
    if metric in MOVEMENT_LABELS:
        events = (
            movement_source(data, works, zone)
            .filter(movement_conditions()[metric])
            .select_related(
                "work",
                "work__direction",
                "actor",
            )
            .defer("details", "text")
            .order_by("-recorded_at", "-pk")
        )
        page = Paginator(events, PAGE_SIZE).get_page(number)
        page.object_list = [
            {
                "item": fact,
                "url": reverse(
                    "work:detail",
                    args=[fact.work_id],
                    query={**query, "fact": fact.pk},
                    fragment=f"work-event-{fact.pk}",
                ),
            }
            for fact in page
        ]
        return MOVEMENT_LABELS[metric], "movement", page

    kind = next(kind for kind, group in CURRENT.items() if metric in group)
    groups = time_groups(now, today, zone)
    condition = current_conditions(groups)[kind][metric]
    queryset = (
        open_obligations(works)[kind]
        .filter(condition)
        .annotate(
            needs_attention=Case(
                When(groups[kind]["attention"], then=Value(True)),
                default=Value(False),
                output_field=BooleanField(),
            ),
        )
    )
    if kind == "work":
        queryset = queryset.select_related("direction", "operation", "assignee").prefetch_related(
            "organizations",
            "sites",
        )
    else:
        queryset = queryset.select_related("work", "work__direction", "work__assignee")
    if kind == "reminder":
        queryset = queryset.select_related("request").order_by("remind_at", "pk")
    else:
        queryset = queryset.order_by(F("due_on").asc(nulls_last=True), "pk")

    page = Paginator(queryset, PAGE_SIZE).get_page(number)
    page.object_list = [
        obligation_row(
            kind,
            item if kind == "work" else item.work,
            item,
            "attention" if item.needs_attention else "",
            None if kind == "reminder" else item.due_on,
            item.remind_at if kind == "reminder" else None,
            query,
        )
        for item in page
    ]
    return CURRENT_LABELS[metric], kind, page
