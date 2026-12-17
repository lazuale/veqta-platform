from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.paginator import Paginator
from django.db.models import Q, Value
from django.http import Http404, HttpResponseNotAllowed, QueryDict
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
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
from .models import EventKind, RequestEntry, Work, WorkStatus
from .reminder_forms import ReminderActionForm
from .request_views import requests_with_sent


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


def timeline(work, events, number):
    contacts = RequestEntry.objects.filter(request__work=work)
    event_rows = events.order_by().annotate(source=Value("event")).values_list("recorded_at", "pk", "source")
    contact_rows = contacts.annotate(source=Value("contact")).values_list("recorded_at", "pk", "source")
    ordered = event_rows.union(contact_rows, all=True).order_by("-recorded_at", "source", "-pk")
    page = Paginator(ordered, 30).get_page(number)
    rows = list(page.object_list)
    items = {
        "event": events.in_bulk([pk for _, pk, source in rows if source == "event"]),
        "contact": contacts.select_related("actor", "request").prefetch_related("document_links__document").in_bulk(
            [pk for _, pk, source in rows if source == "contact"],
        ),
    }
    page.object_list = [(source, items[source][pk]) for _, pk, source in rows]
    return page


def selected_id(value):
    if not value.isascii() or not value.isdigit() or len(value) > 19 or int(value) >= 2**63:
        raise Http404
    return int(value)


@login_required
def detail(request, pk):
    work = get_object_or_404(works(), pk=pk)
    manageable = services.can_manage(request.user, work)
    now = timezone.now()
    events = work.events.select_related("actor", "request", "reminder").prefetch_related("document_links").order_by(
        "-recorded_at", "-pk",
    )
    reminders = work.reminders.filter(resolved_at__isnull=True).select_related("request").order_by("remind_at", "pk")
    reminder_pages = Paginator(reminders, 20)
    reminder_number = request.GET.get("reminders")
    if target := request.GET.get("reminder"):
        selected_reminder = get_object_or_404(reminders, pk=selected_id(target))
        earlier = reminders.filter(Q(remind_at__lt=selected_reminder.remind_at) | Q(
            remind_at=selected_reminder.remind_at, pk__lt=selected_reminder.pk,
        )).count()
        reminder_number = earlier // reminder_pages.per_page + 1
    reminder_page = reminder_pages.get_page(reminder_number)
    for reminder in reminder_page:
        reminder.manageable = manageable or reminder.created_by_id == request.user.pk
        reminder.done_form = ReminderActionForm(reminder=reminder, auto_id=f"reminder_done_{reminder.pk}_%s")
    obligations = requests_with_sent(work.requests.all()).order_by("due_on", "pk")
    selected = None
    if target := request.GET.get("request"):
        selected = get_object_or_404(obligations, pk=selected_id(target))
    request_page = Paginator(obligations, 20).get_page(request.GET.get("requests"))
    contacts = None
    if selected:
        contacts = Paginator(
            selected.entries.select_related("actor", "request").prefetch_related("document_links__document")
            .order_by("-recorded_at", "-pk"), 20,
        ).get_page(request.GET.get("contacts"))
    params = {}
    for parameter in ("page", "requests", "contacts", "reminders"):
        preserved = request.GET.copy()
        preserved.pop(parameter, None)
        if parameter == "reminders" and "reminder" in preserved:
            preserved.pop("reminder")
        params[parameter] = preserved.urlencode()
    workspace_url = None
    if "workspace" in request.GET:
        workspace_url = reverse("home", query=QueryDict(request.GET["workspace"]))
    return render(request, "work/detail.html", {
        "work": work, "manageable": manageable,
        "archive_batch": work.archive_batches.filter(active=True).first(),
        "last_archive_batch": work.archive_batches.filter(actor=request.user).order_by("-created_at").first(),
        "document_links": work.document_links.select_related(
            "document", "document__document_type",
        ).order_by("-document__registered_at", "document_id", "role"),
        "events": timeline(work, events, request.GET.get("page")),
        "result": events.filter(kind=EventKind.COMPLETED).first() if work.status == WorkStatus.COMPLETED else None,
        "comment_form": CommentForm(work=work),
        "take_form": ActionForm(work=work),
        "requests": request_page, "selected_request": selected, "request_contacts": contacts,
        "reminders": reminder_page, "now": now,
        "pagination_params": params, "today": timezone.localdate(now), "workspace_url": workspace_url,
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
