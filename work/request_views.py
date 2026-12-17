from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.paginator import Paginator
from django.db.models import OuterRef, Subquery
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_http_methods, require_safe

from common.context import filter_context
from common.identifiers import identifier_condition, normalized_identifier

from . import request_services, services
from .models import (
    ContactKind,
    EventKind,
    Request,
    RequestEntry,
    RequestStatus,
    Work,
    WorkIdentifier,
    WorkStatus,
)
from .request_forms import (
    RequestCancelForm,
    RequestContactForm,
    RequestCorrectForm,
    RequestDueForm,
    RequestFilterForm,
    RequestRegisterForm,
    RequestReopenForm,
    RequestResponseForm,
)


def requests_with_sent(queryset):
    sent = RequestEntry.objects.filter(request_id=OuterRef("pk"), kind=ContactKind.SENT).order_by()
    return queryset.annotate(sent_on=Subquery(sent.values("occurred_on")[:1]))


def request_location(work_id, request_id, *, query=None, contact=None):
    return reverse(
        "work:detail",
        args=[work_id],
        query={**(query or {}), "request": request_id},
        fragment=f"contact-{contact}" if contact else f"request-{request_id}",
    )


@login_required
@require_safe
def index(request):
    today = timezone.localdate()
    form = RequestFilterForm(request.GET or {"status": RequestStatus.WAITING, "scope": "all"})
    queryset = requests_with_sent(
        Request.objects.select_related("work__direction", "work__assignee")
    ).order_by(
        "due_on",
        "pk",
    )
    if form.is_valid():
        values = form.cleaned_data
        status = values["status"] or RequestStatus.WAITING
        if status != "all":
            queryset = queryset.filter(status=status)
        if values["scope"] == "mine":
            queryset = queryset.filter(work__assignee=request.user)
        if values["due"]:
            queryset = queryset.filter(status=RequestStatus.WAITING)
            queryset = (
                queryset.filter(due_on__lt=today)
                if values["due"] == "overdue"
                else queryset.filter(due_on=today)
            )
        queryset = filter_context(queryset, values, parent="work")
        if values["identifier"]:
            queryset = queryset.filter(
                work__in=Work.objects.filter(
                    **identifier_condition(
                        WorkIdentifier,
                        "work",
                        [normalized_identifier(values["identifier"])],
                    )
                )
            )
    else:
        queryset = queryset.none()
    params = request.GET.copy()
    params.pop("page", None)
    return render(
        request,
        "work/request_index.html",
        {
            "form": form,
            "today": today,
            "page": Paginator(queryset, 50).get_page(request.GET.get("page")),
            "params": params.urlencode(),
        },
    )


@login_required
@require_http_methods(["GET", "POST"])
def register(request, pk):
    work = get_object_or_404(Work, pk=pk)
    post = request.method == "POST"
    form = RequestRegisterForm(request.POST if post else None, work=work)
    navigating = form.picker_navigation
    status = 200
    if (not post or navigating) and work.status != WorkStatus.OPEN:
        status = 409
    if post and not navigating:
        status = 400
        if form.is_valid():
            try:
                obligation = request_services.register(
                    request.user,
                    pk,
                    form.cleaned_data["command_key"],
                    **form.payload(),
                )
            except ValidationError as exc:
                form.add_error(None, exc)
                status = 409
            else:
                return redirect(request_location(pk, obligation.pk))
    return render(
        request,
        "work/request_action.html",
        {
            "work": work,
            "form": form,
            "title": "Зафиксировать исходящий запрос",
            "show_archive": True,
            "unavailable": "Зарегистрировать запрос можно в открытой работе."
            if (not post or navigating) and status == 409
            else "",
        },
        status=status,
    )


CONTACT_ACTIONS = {
    "repeat": (ContactKind.REPEATED, RequestContactForm, "Зафиксировать повторное обращение"),
    "respond": (ContactKind.RESPONSE, RequestResponseForm, "Зафиксировать ответ"),
}
CHANGE_ACTIONS = {
    "due": (EventKind.REQUEST_DUE_CHANGED, RequestDueForm, "Изменить срок ответа"),
    "cancel": (EventKind.REQUEST_CANCELLED, RequestCancelForm, "Отменить запрос"),
    "correct": (EventKind.REQUEST_CORRECTED, RequestCorrectForm, "Исправить реквизиты запроса"),
    "reopen": (EventKind.REQUEST_REOPENED, RequestReopenForm, "Возобновить контроль запроса"),
}


@login_required
@require_http_methods(["GET", "POST"])
def action(request, pk, request_pk, action_name):
    if action_name not in CONTACT_ACTIONS and action_name not in CHANGE_ACTIONS:
        raise Http404
    obligation = get_object_or_404(
        Request.objects.select_related("work"), pk=request_pk, work_id=pk
    )
    work = obligation.work
    post = request.method == "POST"
    contact = action_name in CONTACT_ACTIONS
    kind, form_class, title = (CONTACT_ACTIONS if contact else CHANGE_ACTIONS)[action_name]
    options = {"work": work} if contact else {"obligation": obligation}
    if action_name == "respond":
        options["obligation"] = obligation
    form = form_class(request.POST if post else None, **options)
    navigating = contact and form.picker_navigation
    status = 200
    unavailable = False
    if not post or navigating:
        if not contact and not services.can_manage(request.user, work):
            raise PermissionDenied
        if action_name in ("repeat", "due", "cancel"):
            unavailable = (
                work.status != WorkStatus.OPEN or obligation.status != RequestStatus.WAITING
            )
        elif action_name == "reopen":
            unavailable = (
                work.status != WorkStatus.OPEN or obligation.status != RequestStatus.FULFILLED
            )
        if unavailable:
            unavailable = "Действие недоступно в текущем состоянии запроса."
            status = 409
    else:
        status = 400
        if form.is_valid():
            try:
                command = request_services.contact if contact else request_services.change
                command(
                    request.user,
                    pk,
                    request_pk,
                    form.cleaned_data["command_key"],
                    kind=kind,
                    **form.payload(),
                )
            except ValidationError as exc:
                form.add_error(None, exc)
                status = 409
            else:
                return redirect(request_location(pk, request_pk))
    return render(
        request,
        "work/request_action.html",
        {
            "work": work,
            "obligation": obligation,
            "form": form,
            "title": title,
            "show_archive": contact,
            "unavailable": unavailable,
        },
        status=status,
    )
