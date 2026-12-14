from django.db.models import Q
from django.utils import timezone

from .models import Task, TaskStatus


def registry_tasks(filters, actor):
    tasks = Task.objects.select_related("direction", "assignee").filter(
        deleted_at__isnull=filters.get("scope") != "deleted"
    )
    if query := filters.get("q"):
        tasks = tasks.filter(title__icontains=query)
    if state := filters.get("state"):
        tasks = tasks.filter(status=state)
    if direction := filters.get("direction"):
        tasks = tasks.filter(direction=direction)
    if filters.get("scope") == "mine":
        tasks = tasks.filter(assignee=actor)
    elif filters.get("scope") == "attention":
        now = timezone.now()
        tasks = tasks.filter(assignee=actor).exclude(status__in=[TaskStatus.COMPLETED, TaskStatus.CANCELLED]).filter(
            Q(status=TaskStatus.NEW) | Q(due_at__lte=now) | Q(status=TaskStatus.WAITING, wait_until__lte=now)
        )
    elif filters.get("scope") == "unassigned":
        tasks = tasks.filter(assignee__isnull=True, status=TaskStatus.NEW)
    return tasks


def task_card():
    return Task.objects.select_related("direction", "assignee", "created_by").prefetch_related(
        "organizations"
    )
