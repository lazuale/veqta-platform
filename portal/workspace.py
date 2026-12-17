from datetime import datetime, time, timedelta

from django.core.paginator import Paginator
from django.db.models import Case, Count, DateTimeField, F, Q, Value, When
from django.db.models.functions import Cast, TruncDate
from django.urls import reverse
from django.utils import timezone

from work.models import Reminder, Request, RequestStatus, Work, WorkStatus
from work.request_views import request_location

from .forms import GROUPS, RECORD_TYPES

PAGE_SIZE = 30


def workspace_page(actor, filters, now, number, return_params):
    zone = timezone.get_default_timezone()
    today = timezone.localdate(now, zone)
    midnight = datetime.combine(today + timedelta(days=1), time.min, tzinfo=zone)
    works = Work.objects.filter(status=WorkStatus.OPEN)
    if filters["scope"] == "mine":
        works = works.filter(assignee=actor)
    elif filters["unassigned"]:
        works = works.filter(assignee__isnull=True)
    if direction := filters["direction"]:
        works = works.filter(direction=direction)

    sources = {
        "work": works,
        "request": Request.objects.filter(work__in=works, status=RequestStatus.WAITING),
        "reminder": Reminder.objects.filter(work__in=works, resolved_at__isnull=True),
    }
    calendar = {"attention": Q(due_on__lt=today), "today": Q(due_on=today), "upcoming": Q(due_on__gt=today)}
    groups = {
        "work": {**calendar, "undated": Q(due_on__isnull=True)},
        "request": calendar,
        "reminder": {
            "attention": Q(remind_at__lte=now), "today": Q(remind_at__gt=now, remind_at__lt=midnight),
            "upcoming": Q(remind_at__gte=midnight),
        },
    }
    counts = dict.fromkeys(GROUPS, 0)
    totals = dict.fromkeys(RECORD_TYPES, 0)
    selected_sources = {}
    projections = []
    selected = filters["group"]
    for kind, source in sources.items():
        if filters["kind"] and filters["kind"] != kind:
            continue
        conditions = groups[kind]
        subtotals = source.aggregate(**{key: Count("pk", filter=condition) for key, condition in conditions.items()})
        totals[kind] = sum(subtotals.values())
        for key, count in subtotals.items():
            counts[key] += count
        if selected and selected not in conditions:
            continue
        if selected:
            source = source.filter(conditions[selected])
        selected_sources[kind] = source
        projections.append(project(source, kind, conditions, zone))

    ordered = []
    if projections:
        combined = projections[0].union(*projections[1:], all=True) if len(projections) > 1 else projections[0]
        ordered = combined.order_by("bucket", "sort_day", "sort_moment", "-weight", "source", "pk")
    paginator = Paginator(ordered, PAGE_SIZE)
    # The facet aggregates already provide the exact count for this page's filter.
    paginator.count = counts[selected] if selected else sum(counts.values())
    page = paginator.get_page(number)
    page.object_list = load_page(list(page.object_list), works, selected_sources, return_params)
    return page, counts, totals, today


def project(source, kind, groups, zone):
    return source.order_by().annotate(
        bucket=Case(*(When(groups[key], then=Value(index)) for index, key in enumerate(GROUPS) if key in groups)),
        sort_day=TruncDate("remind_at", tzinfo=zone) if kind == "reminder" else F("due_on"),
        sort_moment=F("remind_at") if kind == "reminder" else Cast(Value(None), DateTimeField()),
        weight=F("priority" if kind == "work" else "work__priority"),
        source=Value(kind),
        parent=F("pk" if kind == "work" else "work_id"),
    ).values_list("bucket", "sort_day", "sort_moment", "weight", "source", "pk", "parent")


def load_page(rows, works, sources, return_params):
    parents = works.select_related("direction", "operation", "assignee").prefetch_related(
        "organizations", "sites",
    ).in_bulk({parent for *_, parent in rows})
    items = {"work": parents}
    for kind in ("request", "reminder"):
        ids = [pk for _, _, _, _, source, pk, _ in rows if source == kind]
        if ids:
            queryset = sources[kind]
            items[kind] = (queryset.select_related("request") if kind == "reminder" else queryset).in_bulk(ids)

    results = []
    query = {"workspace": return_params}
    for bucket, day, moment, _, kind, pk, parent in rows:
        work, item = parents.get(parent), items[kind].get(pk)
        if work is None or item is None:
            continue  # Closed or reassigned between the projection and hydration.
        if kind == "request":
            url = request_location(parent, pk, query=query)
            title = item.subject
        elif kind == "reminder":
            url = reverse("work:detail", args=[parent], query={**query, "reminder": pk}, fragment=f"reminder-{pk}")
            title = item.text or ("Контроль ответа" if item.request_id else f"Контроль по работе №{parent}")
        else:
            url = reverse("work:detail", args=[parent], query=query)
            title = work.title
        results.append({
            "key": f"{kind}-{pk}", "kind": kind, "label": RECORD_TYPES[kind], "group": tuple(GROUPS)[bucket],
            "day": day, "moment": moment, "work": work, "item": item, "url": url, "title": title,
        })
    return results
