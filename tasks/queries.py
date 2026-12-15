from django.db.models import Case, Count, IntegerField, Q, Value, When
from django.db.models.functions import Least
from django.utils import timezone

from .models import Task, TaskStatus
from .services import OPEN_STATUSES


def workspace_filters(actor, now):
    own_open = Q(assignee=actor, status__in=OPEN_STATUSES)
    return {
        "attention": own_open & (
            Q(status=TaskStatus.NEW) | Q(due_at__lte=now) | Q(status=TaskStatus.WAITING, wait_until__lte=now)
        ),
        "check": own_open & Q(status=TaskStatus.WAITING, wait_until__lte=now),
        "overdue": own_open & Q(due_at__lte=now),
        "unassigned": Q(assignee__isnull=True, status=TaskStatus.NEW),
    }


def workspace_counts(actor, now):
    filters = workspace_filters(actor, now)
    return Task.objects.filter(deleted_at__isnull=True, status__in=OPEN_STATUSES).filter(
        Q(assignee=actor) | Q(assignee__isnull=True)
    ).aggregate(**{name: Count("pk", filter=condition) for name, condition in filters.items()})


def registry_tasks(filters, actor, *, now=None):
    now = now if now is not None else timezone.now()
    tasks = Task.objects.select_related("direction", "additional_direction", "assignee").filter(
        deleted_at__isnull=filters.get("scope") != "deleted"
    )
    if query := filters.get("q"):
        tasks = tasks.filter(title__icontains=query)
    if state := filters.get("state"):
        tasks = tasks.filter(status=state)
    if direction := filters.get("direction"):
        tasks = tasks.filter(Q(direction=direction) | Q(additional_direction=direction))
    scope = filters.get("scope")
    metric_filters = workspace_filters(actor, now)
    if scope in metric_filters:
        return tasks.filter(metric_filters[scope])
    if scope in {"mine", "mine_open"}:
        tasks = tasks.filter(assignee=actor)
    if scope in {"mine_open", "flow"}:
        tasks = tasks.filter(status__in=OPEN_STATUSES)
    return tasks


def work_order(tasks, now):
    return tasks.alias(
        urgent=Case(
            When(Q(due_at__lte=now) | Q(status=TaskStatus.WAITING, wait_until__lte=now), then=Value(0)),
            default=Value(1), output_field=IntegerField(),
        ),
        nearest=Least("due_at", "wait_until"),
    ).order_by("urgent", "-priority", "nearest", "-created_at", "-pk")


def task_rows(tasks, now):
    return [{"task": task, "overdue": task.is_overdue(now), "wait_due": task.is_wait_due(now)} for task in tasks]


def task_card():
    return Task.objects.select_related("direction", "additional_direction", "assignee", "created_by").prefetch_related(
        "organizations"
    )
