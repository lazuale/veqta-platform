from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied, ValidationError
from django.http import Http404, HttpResponseNotAllowed
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.http import require_http_methods

from common.errors import CommandConflict

from . import reminder_services as commands
from .models import Reminder, ReminderResolution, Request, RequestStatus, Work, WorkStatus
from .reminder_forms import ReminderActionForm, ReminderScheduleForm, ReminderStopForm


def location(work, obligation=None):
    query = {"request": obligation.pk} if obligation is not None else None
    return reverse("work:detail", args=[work.pk], query=query, fragment="reminders-title")


@login_required
@require_http_methods(["GET", "POST"])
def register(request, pk, request_pk=None):
    work = get_object_or_404(Work, pk=pk)
    obligation = (
        None if request_pk is None else get_object_or_404(Request, pk=request_pk, work=work)
    )
    post = request.method == "POST"
    form = ReminderScheduleForm(request.POST if post else None)
    unavailable = not post and (
        work.status != WorkStatus.OPEN
        or (obligation is not None and obligation.status != RequestStatus.WAITING)
    )
    status = 409 if unavailable else 200
    if post:
        status = 400
        if form.is_valid():
            try:
                commands.create(
                    request.user,
                    pk,
                    form.cleaned_data["command_key"],
                    request_id=request_pk,
                    remind_at=form.cleaned_data["remind_at"],
                    text=form.cleaned_data["text"],
                )
            except CommandConflict as exc:
                form.add_error(None, exc)
                status = 409
            except ValidationError as exc:
                form.add_error(None, exc)
            else:
                return redirect(location(work, obligation))
    return render(
        request,
        "work/reminder_action.html",
        {
            "work": work,
            "obligation": obligation,
            "form": form,
            "title": "Добавить напоминание",
            "back": location(work, obligation),
            "unavailable": unavailable,
        },
        status=status,
    )


ACTIONS = {
    "change": (ReminderScheduleForm, "Перенести напоминание"),
    "done": (ReminderActionForm, "Выполнено"),
    "stop": (ReminderStopForm, "Прекратить напоминание"),
}


@login_required
@require_http_methods(["GET", "POST"])
def action(request, pk, reminder_pk, action_name):
    if action_name not in ACTIONS:
        raise Http404
    post = request.method == "POST"
    if not post and action_name == "done":
        return HttpResponseNotAllowed(["POST"])
    reminder = get_object_or_404(
        Reminder.objects.select_related("work", "request"), pk=reminder_pk, work_id=pk
    )
    work, obligation = reminder.work, reminder.request
    form_class, title = ACTIONS[action_name]
    if action_name != "done" and not commands.can_change(request.user, reminder, work):
        raise PermissionDenied
    form = form_class(request.POST if post else None, reminder=reminder)
    unavailable = not post and reminder.resolved_at is not None
    status = 409 if unavailable else 200
    if post:
        status = 400
        if form.is_valid():
            try:
                data = form.cleaned_data
                args = (request.user, pk, reminder_pk, data["command_key"])
                if action_name == "change":
                    if (
                        commands.change(
                            *args,
                            expected_at=data["expected_at"],
                            expected_text=data["expected_text"],
                            remind_at=data["remind_at"],
                            text=data["text"],
                        )
                        is False
                    ):
                        messages.info(request, "Напоминание не изменилось. Изменений нет.")
                else:
                    resolution = (
                        ReminderResolution.DONE
                        if action_name == "done"
                        else ReminderResolution.CANCELLED
                    )
                    commands.resolve(
                        *args,
                        expected_at=data["expected_at"],
                        expected_text=data["expected_text"],
                        resolution=resolution,
                        reason=data["reason"] if action_name == "stop" else "",
                    )
            except CommandConflict as exc:
                form.add_error(None, exc)
                status = 409
            except ValidationError as exc:
                form.add_error(None, exc)
            else:
                return redirect(location(work, obligation))
    return render(
        request,
        "work/reminder_action.html",
        {
            "work": work,
            "obligation": obligation,
            "reminder": reminder,
            "form": form,
            "title": title,
            "back": location(work, obligation),
            "unavailable": unavailable,
        },
        status=status,
    )
