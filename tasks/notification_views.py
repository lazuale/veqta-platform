from django.contrib.auth.decorators import login_required, permission_required
from django.core.paginator import Paginator
from django.http import Http404
from django.shortcuts import redirect, render
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_POST, require_safe

from .notifications import available_notifications


@never_cache
@login_required
@permission_required("tasks.view_task", raise_exception=True)
@require_safe
def index(request):
    notices = available_notifications(request.user).select_related("event__task")
    page = Paginator(notices, 25).get_page(request.GET.get("page"))
    return render(request, "tasks/notifications.html", {"page": page})


@never_cache
@login_required
@permission_required("tasks.view_task", raise_exception=True)
@require_POST
def read(request, pk):
    notices = available_notifications(request.user).filter(pk=pk)
    if not notices.filter(read_at__isnull=True).update(read_at=timezone.now()) and not notices.exists():
        raise Http404
    return redirect("tasks:notifications")


@never_cache
@login_required
@permission_required("tasks.view_task", raise_exception=True)
@require_POST
def read_all(request):
    available_notifications(request.user).filter(read_at__isnull=True).update(read_at=timezone.now())
    return redirect("tasks:notifications")
