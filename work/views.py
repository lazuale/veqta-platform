from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.paginator import Paginator
from django.http import Http404, HttpResponseNotAllowed
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_http_methods

from documents import batch
from documents.forms import batch_formset, selected_originals

from . import services
from .forms import (
    ActionForm,
    CancelForm,
    CommentForm,
    CompleteForm,
    EditForm,
    RegistrationForm,
    ReopenForm,
    WorkFilterForm,
)
from .models import EventKind, Work, WorkStatus


def works():
    return Work.objects.select_related("direction", "operation", "assignee", "created_by").prefetch_related(
        "organizations", "sites"
    )


@login_required
def index(request):
    form = WorkFilterForm(request.GET or {"status": "open", "scope": "all"})
    queryset = works().order_by("-created_at", "-pk")
    if form.is_valid():
        data = form.cleaned_data
        if data["status"] and data["status"] != "all":
            queryset = queryset.filter(status=data["status"])
        if data["scope"] == "mine":
            queryset = queryset.filter(assignee=request.user)
        elif data["scope"] == "unassigned":
            queryset = queryset.filter(assignee__isnull=True)
        if data["direction"]:
            queryset = queryset.filter(direction=data["direction"])
    else:
        queryset = queryset.none()
    page = Paginator(queryset, 50).get_page(request.GET.get("page"))
    params = request.GET.copy()
    params.pop("page", None)
    return render(request, "work/index.html", {
        "form": form, "page": page, "params": params.urlencode(), "today": timezone.localdate(),
    })


@login_required
@require_http_methods(["GET", "POST"])
def register(request):
    form = RegistrationForm(request.POST if request.method == "POST" else None, actor=request.user)
    originals = batch_formset(request)
    if request.method == "POST":
        form_valid, originals_valid = form.is_valid(), originals.is_valid()
        if form_valid and originals_valid:
            try:
                registration, work = batch.submit(
                    request.user, form.cleaned_data["command_key"], selected_originals(originals),
                    work_data=form.payload(), result=form.cleaned_data["result"],
                    completed_on=form.cleaned_data.get("completed_on"),
                )
            except ValidationError as exc:
                form.add_error(None, exc)
            else:
                if registration:
                    return redirect("documents:batch", key=registration.pk)
                return redirect("work:detail", pk=work.pk)
    return render(request, "work/form.html", {"form": form, "register": True, "originals": originals})


@login_required
def detail(request, pk):
    work = get_object_or_404(works(), pk=pk)
    manageable = services.can_manage(request.user, work)
    events = work.events.select_related("actor").prefetch_related("document_links").order_by("-recorded_at", "-pk")
    return render(request, "work/detail.html", {
        "work": work, "manageable": manageable,
        "archive_batch": work.archive_batches.filter(active=True).first(),
        "last_archive_batch": work.archive_batches.filter(actor=request.user).order_by("-created_at").first(),
        "document_links": work.document_links.select_related(
            "document", "document__document_type",
        ).order_by("-document__registered_at", "document_id", "role"),
        "events": Paginator(events, 30).get_page(request.GET.get("page")),
        "result": events.filter(kind=EventKind.COMPLETED).first() if work.status == WorkStatus.COMPLETED else None,
        "comment_form": CommentForm(work=work),
        "take_form": ActionForm(work=work),
        "today": timezone.localdate(),
    })


@login_required
@require_http_methods(["GET", "POST"])
def edit(request, pk):
    work = get_object_or_404(works(), pk=pk)
    # POST authority is rechecked after locking; an already committed retry may succeed.
    if request.method == "GET" and not services.can_manage(request.user, work):
        raise PermissionDenied
    form = EditForm(request.POST if request.method == "POST" else None, instance=work, actor=request.user)
    if request.method == "POST" and form.is_valid():
        try:
            services.edit(request.user, pk, form.cleaned_data["command_key"],
                          form.cleaned_data["revision"], form.payload())
        except ValidationError as exc:
            form.add_error(None, exc)
        else:
            return redirect("work:detail", pk=pk)
    return render(request, "work/form.html", {"form": form, "work": work})


ACTIONS = {
    "complete": (EventKind.COMPLETED, CompleteForm, "Завершение работы"),
    "cancel": (EventKind.CANCELLED, CancelForm, "Отмена работы"),
    "reopen": (EventKind.REOPENED, ReopenForm, "Возобновление работы"),
    "take": (EventKind.ASSIGNED, ActionForm, "Принять на себя"),
    "comment": (EventKind.COMMENT, CommentForm, "Комментарий"),
}


@login_required
@require_http_methods(["GET", "POST"])
def action(request, pk, action_name):
    work = get_object_or_404(works(), pk=pk)
    if action_name not in ACTIONS:
        raise Http404
    kind, form_class, title = ACTIONS[action_name]
    if request.method == "GET":
        if action_name in ("take", "comment"):
            return HttpResponseNotAllowed(["POST"])
        if not services.can_manage(request.user, work):
            raise PermissionDenied
    form_options = {"actor": request.user} if kind == EventKind.COMPLETED else {}
    form = form_class(request.POST if request.method == "POST" else None, work=work, **form_options)
    if request.method == "POST" and form.is_valid():
        data = form.cleaned_data
        try:
            services.act(
                request.user, pk, data["command_key"], data["revision"], kind,
                text=data.get("text", ""), completed_on=data.get("completed_on"),
                cancellation_kind=data.get("cancellation_kind", ""),
                document_ids=[document.pk for document in data.get("documents", ())],
            )
        except ValidationError as exc:
            form.add_error(None, exc)
        else:
            return redirect("work:detail", pk=pk)
    return render(request, "work/action.html", {
        "work": work, "form": form, "title": title, "completion": kind == EventKind.COMPLETED,
    })
