from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.paginator import Paginator
from django.db.models import Q, Value
from django.http import Http404, HttpResponseNotAllowed, QueryDict
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_http_methods, require_safe

from common.context import filter_context
from common.errors import CommandConflict
from common.history import UNKNOWN_HISTORY, history_changes
from common.identifiers import identifier_condition, normalized_identifier
from common.navigation import before_fact, control_return, search_return, selected_id
from documents.forms import original_formset, selected_originals
from documents.models import ArchiveOperation, ArchiveState
from documents.publication import publish_originals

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
from .models import EventKind, RequestEntry, Work, WorkIdentifier, WorkStatus
from .queries import requests_with_sent
from .reminder_forms import ReminderActionForm


def works():
    return Work.objects.select_related(
        "direction", "operation", "assignee", "created_by"
    ).prefetch_related("organizations", "sites")


@login_required
@require_safe
def index(request):
    params = request.GET.copy()
    params.setdefault("status", "open")
    params.setdefault("scope", "all")
    form = WorkFilterForm(params)
    queryset = works().order_by("-created_at", "-pk")
    if form.is_valid():
        data = form.cleaned_data
        if data["status"] and data["status"] != "all":
            queryset = queryset.filter(status=data["status"])
        if data["scope"] == "mine":
            queryset = queryset.filter(assignee=request.user)
        elif data["scope"] == "unassigned":
            queryset = queryset.filter(assignee__isnull=True)
        queryset = filter_context(queryset, data)
        if data["identifier"]:
            queryset = queryset.filter(
                **identifier_condition(
                    WorkIdentifier,
                    "work",
                    [normalized_identifier(data["identifier"])],
                )
            )
    else:
        queryset = queryset.none()
    page = Paginator(queryset, 50).get_page(request.GET.get("page"))
    params.pop("page", None)
    return render(
        request,
        "work/index.html",
        {
            "form": form,
            "page": page,
            "params": params.urlencode(),
            "today": timezone.localdate(),
        },
        status=200 if form.is_valid() else 400,
    )


@login_required
@require_http_methods(["GET", "POST"])
def register(request):
    form = RegistrationForm(request.POST if request.method == "POST" else None, actor=request.user)
    originals = original_formset(request)
    status = 400 if request.method == "POST" else 200
    if request.method == "POST":
        form_valid, originals_valid = form.is_valid(), originals.is_valid()
        if form_valid and originals_valid:
            rows = selected_originals(originals)
            if rows and form.cleaned_data["already_completed"]:
                form.add_error(
                    "already_completed",
                    "Сначала зарегистрируйте оригиналы, затем явно завершите работу.",
                )
            else:
                try:
                    work = services.register(
                        request.user,
                        form.cleaned_data["command_key"],
                        form.payload(),
                        result=form.cleaned_data["result"],
                        completed_on=form.cleaned_data.get("completed_on"),
                    )
                except CommandConflict as exc:
                    form.add_error(None, exc)
                    status = 409
                except ValidationError as exc:
                    form.add_error(None, exc)
                else:
                    if rows:
                        return publish_originals(
                            request,
                            work,
                            rows,
                            context={
                                name: form.payload()[name]
                                for name in (
                                    "direction_id",
                                    "organizations",
                                    "sites",
                                    "period_start",
                                    "period_end",
                                    "subject",
                                )
                            },
                        )
                    return redirect("work:detail", pk=work.pk)
    return render(
        request,
        "work/form.html",
        {"form": form, "register": True, "originals": originals},
        status=status,
    )


def prepare_event_history(event):
    details = event.details if isinstance(event.details, dict) else {}
    required = event.kind in (
        EventKind.EDITED,
        EventKind.ASSIGNED,
        EventKind.REQUEST_DUE_CHANGED,
        EventKind.REQUEST_CORRECTED,
        EventKind.REMINDER_CHANGED,
    )
    event.display_changes, event.history_incomplete = history_changes(
        event.details, required=required
    )
    if event.kind == EventKind.REMINDER_CREATED:
        remind_at = details.get("remind_at")
        if isinstance(remind_at, str) and remind_at.strip():
            event.history_remind_at = remind_at
        else:
            event.history_incomplete = True
    if event.kind == EventKind.REMINDER_RESOLVED:
        resolution = details.get("resolution")
        if resolution in ("cancelled", "done"):
            event.history_resolution = resolution
        else:
            event.history_incomplete = True
    if event.kind == EventKind.DOCUMENT_DETACHED or "link_change" in details:
        link = details.get("link_change")
        values = []
        for side in ("old", "new"):
            value = link.get(side) if isinstance(link, dict) else None
            work_id = value.get("work") if isinstance(value, dict) else None
            display = value.get("display") if isinstance(value, dict) else None
            if type(work_id) is not int or work_id <= 0:
                work_id = UNKNOWN_HISTORY
                event.history_incomplete = True
            if not isinstance(display, str) or not display.strip():
                display = UNKNOWN_HISTORY
                event.history_incomplete = True
            values.append(f"работа №{work_id}, {display}")
        event.history_link = values
    if event.kind in (
        EventKind.DOCUMENT_ATTACHED,
        EventKind.DOCUMENT_DETACHED,
        EventKind.DOCUMENT_HISTORICAL,
    ):
        document = details.get("document")
        filename = document.get("filename") if isinstance(document, dict) else None
        role = details.get("role_display")
        if not isinstance(filename, str) or not filename.strip():
            event.history_incomplete = True
            filename = UNKNOWN_HISTORY
        if not isinstance(role, str) or not role.strip():
            event.history_incomplete = True
            role = UNKNOWN_HISTORY
        event.history_filename = filename
        event.history_role = role


def timeline(work, events, number, target=None):
    contacts = RequestEntry.objects.filter(request__work=work)
    event_rows = (
        events.order_by().annotate(source=Value("event")).values_list("recorded_at", "pk", "source")
    )
    contact_rows = contacts.annotate(source=Value("contact")).values_list(
        "recorded_at", "pk", "source"
    )
    ordered = event_rows.union(contact_rows, all=True).order_by("-recorded_at", "source", "-pk")
    paginator = Paginator(ordered, 30)
    if target:
        fact = get_object_or_404(events, pk=selected_id(target))
        earlier = (
            before_fact(events, fact).count()
            + contacts.filter(recorded_at__gte=fact.recorded_at).count()
        )
        number = earlier // paginator.per_page + 1
    page = paginator.get_page(number)
    rows = list(page.object_list)
    items = {
        "event": events.in_bulk([pk for _, pk, source in rows if source == "event"]),
        "contact": contacts.select_related("actor", "request")
        .prefetch_related("document_links__document")
        .in_bulk(
            [pk for _, pk, source in rows if source == "contact"],
        ),
    }
    for event in items["event"].values():
        prepare_event_history(event)
    page.object_list = [(source, items[source][pk]) for _, pk, source in rows]
    return page


@login_required
@require_safe
def detail(request, pk):
    work = get_object_or_404(works(), pk=pk)
    manageable = services.can_manage(request.user, work)
    now = timezone.now()
    events = (
        work.events.select_related("actor", "request", "reminder")
        .prefetch_related("document_links")
        .order_by(
            "-recorded_at",
            "-pk",
        )
    )
    reminders = (
        work.reminders.filter(resolved_at__isnull=True)
        .select_related("request")
        .order_by("remind_at", "pk")
    )
    reminder_pages = Paginator(reminders, 20)
    reminder_number = request.GET.get("reminders")
    if target := request.GET.get("reminder"):
        selected_reminder = get_object_or_404(reminders, pk=selected_id(target))
        earlier = reminders.filter(
            Q(remind_at__lt=selected_reminder.remind_at)
            | Q(
                remind_at=selected_reminder.remind_at,
                pk__lt=selected_reminder.pk,
            )
        ).count()
        reminder_number = earlier // reminder_pages.per_page + 1
    reminder_page = reminder_pages.get_page(reminder_number)
    for reminder in reminder_page:
        reminder.manageable = manageable or reminder.created_by_id == request.user.pk
        reminder.done_form = ReminderActionForm(
            reminder=reminder, auto_id=f"reminder_done_{reminder.pk}_%s"
        )
    obligations = requests_with_sent(work.requests.all()).order_by("due_on", "pk")
    selected = None
    if target := request.GET.get("request"):
        selected = get_object_or_404(obligations, pk=selected_id(target))
    request_page = Paginator(obligations, 20).get_page(request.GET.get("requests"))
    contacts = None
    if selected:
        entries = selected.entries.select_related("actor", "request").prefetch_related(
            "document_links__document"
        )
        contact_pages = Paginator(entries.order_by("-recorded_at", "-pk"), 20)
        contact_number = request.GET.get("contacts")
        if target := request.GET.get("contact"):
            fact = get_object_or_404(entries, pk=selected_id(target))
            contact_number = before_fact(entries, fact).count() // contact_pages.per_page + 1
        contacts = contact_pages.get_page(contact_number)
    params = {}
    for parameter in ("page", "requests", "contacts", "reminders", "documents"):
        preserved = request.GET.copy()
        preserved.pop(parameter, None)
        target_key = {"page": "fact", "contacts": "contact", "reminders": "reminder"}.get(parameter)
        if target_key and target_key in preserved:
            preserved.pop(target_key)
        params[parameter] = preserved.urlencode()
    workspace_url = None
    if "workspace" in request.GET:
        workspace_url = reverse("home", query=QueryDict(request.GET["workspace"]))
    return render(
        request,
        "work/detail.html",
        {
            "work": work,
            "manageable": manageable,
            "pending_original": ArchiveOperation.objects.filter(
                work=work,
                state=ArchiveState.PENDING,
            ).exists(),
            "document_links": Paginator(
                work.document_links.select_related(
                    "document",
                    "document__document_type",
                ).order_by("-document__registered_at", "document_id", "role", "pk"),
                30,
            ).get_page(
                request.GET.get("documents"),
            ),
            "events": timeline(work, events, request.GET.get("page"), request.GET.get("fact")),
            "result": events.filter(
                kind=EventKind.COMPLETED,
                recorded_at=work.closed_at,
                actor_id=work.closed_by_id,
                occurred_on=work.completed_on,
            ).first()
            if work.status == WorkStatus.COMPLETED
            else None,
            "comment_form": CommentForm(work=work),
            "take_form": ActionForm(work=work),
            "requests": request_page,
            "selected_request": selected,
            "request_contacts": contacts,
            "reminders": reminder_page,
            "now": now,
            "pagination_params": params,
            "today": timezone.localdate(now),
            "workspace_url": workspace_url,
            "search_url": search_return(request),
            "control_url": control_return(request),
        },
    )


@login_required
@require_http_methods(["GET", "POST"])
def edit(request, pk):
    work = get_object_or_404(works(), pk=pk)
    if not services.can_manage(request.user, work):
        raise PermissionDenied
    form = EditForm(
        request.POST if request.method == "POST" else None, instance=work, actor=request.user
    )
    status = 400 if request.method == "POST" else 200
    if request.method == "POST" and form.is_valid():
        try:
            changed = services.edit(
                request.user,
                pk,
                form.cleaned_data["command_key"],
                form.cleaned_data["revision"],
                form.payload(),
            )
        except CommandConflict as exc:
            form.add_error(None, exc)
            status = 409
        except ValidationError as exc:
            form.add_error(None, exc)
        else:
            if changed is False:
                messages.info(request, "Реквизиты не изменились. Изменений нет.")
            return redirect("work:detail", pk=pk)
    return render(request, "work/form.html", {"form": form, "work": work}, status=status)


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
    form = form_class(request.POST if request.method == "POST" else None, work=work)
    navigating = kind == EventKind.COMPLETED and form.picker_navigation
    if kind not in (EventKind.COMMENT, EventKind.ASSIGNED) and not services.can_manage(
        request.user, work
    ):
        raise PermissionDenied
    status = 400 if request.method == "POST" and not navigating else 200
    if request.method == "POST" and not navigating and form.is_valid():
        data = form.cleaned_data
        try:
            changed = services.act(
                request.user,
                pk,
                data["command_key"],
                data["revision"],
                kind,
                text=data.get("text", ""),
                completed_on=data.get("completed_on"),
                cancellation_kind=data.get("cancellation_kind", ""),
                document_ids=[document.pk for document in data.get("documents", ())],
            )
        except CommandConflict as exc:
            form.add_error(None, exc)
            status = 409
        except ValidationError as exc:
            form.add_error(None, exc)
        else:
            if changed is False:
                messages.info(request, "Вы уже ответственный. Изменений нет.")
            return redirect("work:detail", pk=pk)
    return render(
        request,
        "work/action.html",
        {
            "work": work,
            "form": form,
            "title": title,
            "completion": kind == EventKind.COMPLETED,
        },
        status=status,
    )
