"""Композиция рабочего центра на основе предметных выборок Tasks."""

from django.contrib.auth.decorators import login_required
from django.shortcuts import render
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_safe

from portal.views import home as applications
from tasks.queries import registry_tasks, task_rows, work_order, workspace_counts


@never_cache
@login_required
@require_safe
def home(request):
    actor = request.user
    if not actor.has_perm("tasks.view_task"):
        return applications(request)
    now = timezone.now()
    scope = "flow" if request.GET.get("scope") == "flow" else "mine_open"

    def registry(**filters):
        return registry_tasks(filters, actor, now=now)

    counts = workspace_counts(actor, now)
    metrics = [
        {"scope": name, "label": label, "count": counts[name]}
        for name, label in (
            ("attention", "Требует внимания"),
            ("check", "Истекло ожидание"),
            ("overdue", "Мои просроченные"),
            ("unassigned", "Без ответственного"),
        )
    ]
    return render(request, "tasks/workspace.html", {
        "portal_is_home": True,
        "scope": scope,
        "metrics": metrics,
        "rows": task_rows(work_order(registry(scope=scope), now)[:7], now),
        "waiting": task_rows(registry(scope="mine", state="waiting").order_by("wait_until", "pk")[:4], now),
        "available": registry(scope="unassigned")[:3],
        "today": timezone.localdate(now),
    })
