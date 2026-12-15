from django.db.models import Case, Count, DateTimeField, F, IntegerField, Q, Value, When
from django.db.models.functions import Least
from django.utils import timezone

from .models import Task, TaskStatus
from .services import OPEN_STATUSES

OPEN_TASKS = Q(deleted_at__isnull=True, status__in=OPEN_STATUSES)


def overdue_filter(now):
    return OPEN_TASKS & Q(due_at__lte=now)


def wait_due_filter(now):
    return OPEN_TASKS & Q(status=TaskStatus.WAITING, wait_until__lte=now)


def workspace_filters(actor, now):
    own_open = OPEN_TASKS & Q(assignee=actor)
    return {
        "attention": own_open & (Q(status=TaskStatus.NEW) | overdue_filter(now) | wait_due_filter(now)),
        "check": own_open & wait_due_filter(now),
        "overdue": own_open & overdue_filter(now),
        "unassigned": OPEN_TASKS & Q(assignee__isnull=True, status=TaskStatus.NEW),
        "mine_open": own_open,
        "flow": OPEN_TASKS,
        "mine": Q(assignee=actor),
    }


def workspace_counts(actor, now):
    filters = workspace_filters(actor, now)
    return Task.objects.filter(OPEN_TASKS).filter(
        Q(assignee=actor) | Q(assignee__isnull=True)
    ).aggregate(**{name: Count("pk", filter=filters[name]) for name in ("attention", "check", "overdue", "unassigned")})


def registry_tasks(filters, actor, *, now=None):
    now = now if now is not None else timezone.now()
    scope = filters.get("scope")
    tasks = Task.objects.select_related("direction", "additional_direction", "assignee").filter(
        deleted_at__isnull=scope != "deleted"
    )
    if query := filters.get("q"):
        tasks = tasks.filter(Q(title__icontains=query) | Q(description__icontains=query))
    if state := filters.get("state"):
        tasks = tasks.filter(status=state)
    if direction := filters.get("direction"):
        tasks = tasks.filter(Q(direction=direction) | Q(additional_direction=direction))
    for name in ("organization", "assignee", "priority"):
        if value := filters.get(name):
            tasks = tasks.filter(**{"organizations" if name == "organization" else name: value})
    if start := filters.get("date_from"):
        tasks = tasks.filter(period_end__gte=start)
    if end := filters.get("date_to"):
        tasks = tasks.filter(period_start__lte=end)
    for name, predicate in (
        ("overdue", overdue_filter(now)),
        ("wait_due", wait_due_filter(now)),
        ("unassigned", Q(assignee__isnull=True)),
    ):
        if filters.get(name) is not None:
            tasks = tasks.filter(predicate if filters[name] else ~predicate)
    if scope in (metric_filters := workspace_filters(actor, now)):
        tasks = tasks.filter(metric_filters[scope])
    if scope == "deleted":
        return tasks.order_by("-deleted_at", "-pk")
    return work_order(tasks, now)


def work_order(tasks, now):
    return tasks.alias(
        operational=Case(When(OPEN_TASKS, then=Value(0)), default=Value(1), output_field=IntegerField()),
        urgent=Case(
            When(overdue_filter(now) | wait_due_filter(now), then=Value(0)),
            default=Value(1), output_field=IntegerField(),
        ),
        work_priority=Case(When(OPEN_TASKS, then=F("priority")), default=Value(0), output_field=IntegerField()),
        nearest=Case(
            When(OPEN_TASKS, then=Least("due_at", "wait_until")),
            default=Value(None), output_field=DateTimeField(),
        ),
    ).order_by("operational", "urgent", "-work_priority", F("nearest").asc(nulls_last=True), "-created_at", "-pk")


def task_rows(tasks, now):
    return [{"task": task, "overdue": task.is_overdue(now), "wait_due": task.is_wait_due(now)} for task in tasks]


def task_card():
    return Task.objects.select_related("direction", "additional_direction", "assignee", "created_by").prefetch_related(
        "organizations"
    )
