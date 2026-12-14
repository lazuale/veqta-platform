from .models import Task


def registry_tasks(filters, actor):
    tasks = Task.objects.select_related("direction", "assignee")
    if query := filters.get("q"):
        tasks = tasks.filter(title__icontains=query)
    if state := filters.get("state"):
        tasks = tasks.filter(status=state)
    if direction := filters.get("direction"):
        tasks = tasks.filter(direction=direction)
    if filters.get("scope") == "mine":
        tasks = tasks.filter(assignee=actor)
    elif filters.get("scope") == "unassigned":
        tasks = tasks.filter(assignee__isnull=True)
    return tasks


def task_card():
    return Task.objects.select_related("direction", "assignee", "created_by").prefetch_related(
        "organizations"
    )
