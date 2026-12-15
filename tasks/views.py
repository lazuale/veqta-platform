from urllib.parse import urlencode
from uuid import uuid4

from django.contrib.auth.decorators import login_required, permission_required
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.paginator import Paginator
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods, require_POST, require_safe

from .forms import (
    SummaryPeriodForm,
    TaskCommandForm,
    TaskEditForm,
    TaskFilterForm,
    TaskRegistrationForm,
)
from .models import Task, TaskEvent, TaskPriority, TaskStatus
from .queries import management_summary, registry_tasks, task_card, task_rows
from .services import (
    CARD_COMMANDS,
    TaskConflict,
    TaskStateConflict,
    apply_command,
    available_originals,
    can_change_due,
    can_manage,
    check_command,
    command_available,
    eligible_assignees,
    pending_registrations,
    register_task,
    result_originals,
)


def registry_query(request):
    allowed = {*TaskFilterForm.base_fields, "page"}
    params = {name: value for name, value in request.GET.items() if name in allowed}
    return "?" + urlencode(params) if any(params.values()) else ""


@never_cache
@login_required
@permission_required("tasks.view_task", raise_exception=True)
@require_safe
def index(request):
    now = timezone.now()
    form = TaskFilterForm(request.GET)
    tasks = (
        registry_tasks(form.cleaned_data, request.user, now=now) if form.is_valid() else Task.objects.none()
    )
    page = Paginator(tasks, 25).get_page(request.GET.get("page"))
    rows = task_rows(page, now)
    return render(
        request,
        "tasks/index.html",
        {
            "form": form,
            "page": page,
            "rows": rows,
            "registry_query": registry_query(request),
        },
    )


@never_cache
@login_required
@permission_required(("tasks.view_task", "tasks.change_task"), raise_exception=True)
@require_safe
def summary(request):
    now = timezone.now()
    today = timezone.localdate(now, timezone=timezone.get_default_timezone())
    defaults = {"date_from": today.replace(day=1), "date_to": today}
    form = SummaryPeriodForm(request.GET if "date_from" in request.GET or "date_to" in request.GET else defaults)
    period = (form.cleaned_data["date_from"], form.cleaned_data["date_to"]) if form.is_valid() else None
    data = management_summary(now, period=period)
    registry = reverse("tasks:index")

    def link(**filters):
        return registry + "?" + urlencode(filters)

    metrics = [
        {"label": label, "count": data["current"][key], "url": link(scope="flow", **filters)}
        for key, label, filters in (
            ("opened", "Открытые", {}),
            ("new", "Новые", {"state": TaskStatus.NEW}),
            ("in_progress", "В работе", {"state": TaskStatus.IN_PROGRESS}),
            ("waiting", "В ожидании", {"state": TaskStatus.WAITING}),
            ("overdue", "Просроченные", {"overdue": 1}),
            ("wait_due", "Истекло ожидание", {"wait_due": 1}),
            ("critical", "Критические", {"priority": TaskPriority.CRITICAL}),
            ("unassigned", "Без ответственного", {"unassigned": 1}),
        )
    ]
    movement = [
        {"label": label, "count": data["movement"][key],
         "url": link(**{f"{key}_from": period[0], f"{key}_to": period[1]})}
        for key, label in (("registered", "Поступило"), ("completed", "Завершалось"))
    ] if period is not None else []
    for row in data["assignees"]:
        row["url"] = link(scope="flow", assignee=row["assignee_id"]) if row["assignee_id"] else (
            link(scope="flow", unassigned=1)
        )
    for row in data["directions"]:
        row["url"] = link(scope="flow", direction=row["id"])
    return render(request, "tasks/summary.html", {
        "form": form, "metrics": metrics, "movement": movement, "as_of": now,
        "assignees": data["assignees"], "directions": data["directions"],
    })


@never_cache
@login_required
@permission_required("tasks.view_task", raise_exception=True)
@require_http_methods(["GET", "HEAD", "POST"])
def register(request, *, source=None, source_revision=None):
    initial = {}
    if source is not None:
        initial = {
            "direction": source.direction_id,
            "organizations": list(source.organizations.all()),
            "period_start": source.period_start,
            "period_end": source.period_end,
        }
    form = TaskRegistrationForm(
        request.POST if request.method == "POST" else None,
        initial=initial, basis_revision=source_revision,
    )
    if source is not None and not form.is_bound:
        # Известные, но неактивные реквизиты видны; новая задача требует активных.
        for name, ids in (
            ("direction", [source.direction_id]),
            ("organizations", [organization.pk for organization in initial["organizations"]]),
        ):
            field = form.fields[name]
            field.queryset = field.queryset | field.queryset.model.objects.filter(pk__in=ids)
    if not form.is_bound and not request.user.has_perm("tasks.add_task"):
        raise PermissionDenied
    status = 400 if form.is_bound else 200
    if form.is_valid():
        try:
            task = register_task(
                actor=request.user, basis_document_id=source.pk if source is not None else None,
                **form.cleaned_data,
            )
        except TaskConflict as error:
            form.add_error(None, str(error))
            status = 409
        else:
            return redirect(reverse("tasks:detail", args=[task.pk]) + registry_query(request))
    elif form.is_bound and not request.user.has_perm("tasks.add_task"):
        raise PermissionDenied
    return render(
        request,
        "tasks/register.html",
        {
            "form": form,
            "source": source,
            "back_url": reverse("documents:detail", args=[source.pk]) if source is not None else (
                reverse("tasks:index") + registry_query(request)
            ),
            "show_result": form["status"].value() == TaskStatus.COMPLETED
            or bool(form["result"].errors or form["result_document_ids"].errors),
            "show_documents": request.user.has_perm("documents.view_document"),
            "show_wait": form["status"].value() == TaskStatus.WAITING or bool(form["wait_reason"].errors or form["wait_until"].errors),
            "show_context": any(
                form[name].value() or form[name].errors
                for name in ("organizations", "period_start", "period_end", "due_at")
            )
            or form["priority"].value() not in (TaskPriority.NORMAL, str(TaskPriority.NORMAL)),
        },
        status=status,
    )


def result_choices(task, number):
    originals = available_originals(result_originals(task)).values_list("pk", "title", "replaced_by_id")
    return Paginator(originals, 25).get_page(number)


def result_selection(form):
    field = form.fields["result_document_ids"]
    return field.clean(form["result_document_ids"].value())


def preview_completion(request, task, form):
    # Navigation and selection only: never call the command service here.
    if not request.user.has_perm("documents.view_document"):
        raise PermissionDenied
    kind = TaskEvent.Kind.COMPLETED
    try:
        check_command(request.user, task, kind)
    except TaskStateConflict as error:
        return _render_card(request, task, failed_kind=kind, failed_form=form, conflict=str(error))
    initial = {name: form[name].value() for name in form.fields}
    if "result_pick" in request.POST:
        try:
            ids = result_selection(form)
            picked, = form.fields["result_document_ids"].clean(request.POST["result_pick"])
        except (ValidationError, ValueError):
            form.add_error("result_document_ids", "Укажите корректные номера оригиналов.")
            return _render_card(request, task, failed_kind=kind, failed_form=form)
        if picked in ids:
            ids = [pk for pk in ids if pk != picked]
        elif available_originals(result_originals(task)).filter(pk=picked).exists():
            ids.append(picked)
        else:
            return _render_card(request, task, failed_kind=kind, failed_form=form,
                                conflict="Выберите доступный оригинал результата этой задачи.")
        initial["result_document_ids"] = ", ".join(map(str, ids))
    preview = TaskCommandForm(kind=kind, initial=initial, auto_id=f"id_{kind}_%s")
    return _render_card(request, task, failed_kind=kind, failed_form=preview, preview=True)


def _render_card(request, task, *, failed_kind=None, failed_form=None, conflict="", preview=False):
    query = registry_query(request)
    now = timezone.now()
    show_documents = request.user.has_perm("documents.view_document")
    pending = pending_registrations(task)
    has_pending = bool(pending) if show_documents else pending.exists()

    def available(kind):
        return command_available(request.user, task, kind, has_pending=has_pending)

    def action(kind):
        if not available(kind):
            return None
        form = (
            failed_form
            if kind == failed_kind
            else TaskCommandForm(
                kind=kind,
                initial={"version": task.version},
                auto_id=f"id_{kind}_%s",
            )
        )
        if kind == TaskEvent.Kind.ASSIGNED:
            form.fields["assignee"].queryset = eligible_assignees(request.user, task)
        elif kind == TaskEvent.Kind.PRIMARY_COMPLETED:
            field = form.fields["continuation_department"]
            field.queryset = field.queryset.filter(is_active=True)
        return {"form": form, "url": reverse("tasks:command", args=[task.pk, kind]) + query}

    take = action(TaskEvent.Kind.TAKEN)
    claim = action(TaskEvent.Kind.CLAIMED)
    assign = action(TaskEvent.Kind.ASSIGNED)
    complete = action(TaskEvent.Kind.COMPLETED)
    result_page = None
    selected_result_ids = set()
    if complete and show_documents:
        number = (request.POST.get("result_page", request.POST.get("result_page_number"))
                  if request.method == "POST" else request.GET.get("result_page"))
        result_page = result_choices(task, number)
        try:
            selected_result_ids = set(result_selection(complete["form"]))
        except ValidationError:
            pass  # The bound field displays its own validation errors.
    wait = action(TaskEvent.Kind.WAITING)
    resume = action(TaskEvent.Kind.RESUMED)
    comment = action(TaskEvent.Kind.COMMENT)
    first = task.events.filter(
        kind=TaskEvent.Kind.PRIMARY_COMPLETED,
        details__direction_id=task.direction_id,
        details__additional_direction_id=task.additional_direction_id,
    ).first() if task.additional_direction_id else None
    lifecycle = [
        (action(TaskEvent.Kind.PRIMARY_COMPLETED),
         "Зафиксировать результат первой части", "Отдел продолжения указывается явно; ответственный не меняется."),
        (action(TaskEvent.Kind.CANCELLED), "Отменить задачу", "Работа больше не требуется."),
        (action(TaskEvent.Kind.REOPENED), "Возобновить", "Вернуть завершённую задачу в работу."),
        (action(TaskEvent.Kind.DELETED), "Удалить регистрацию", "Ошибочная или дублирующая регистрация; историю сохраним."),
        (action(TaskEvent.Kind.RESTORED), "Восстановить", "Вернуть задачу в реестр без изменения состояния."),
    ]
    lifecycle = [(item, label, explanation) for item, label, explanation in lifecycle if item is not None]
    visible_actions = (take, claim, assign, complete, wait, resume, comment, *(item for item, _, _ in lifecycle))
    unsaved_text = ""
    unsaved_result_ids = ""
    if (failed_form is not None and "text" in failed_form.fields
        and not any(item and item["form"] is failed_form for item in visible_actions)):
        unsaved_text = failed_form["text"].value()
        if "result_document_ids" in failed_form.fields:
            unsaved_result_ids = failed_form["result_document_ids"].value()
    events = task.events.select_related("actor", "previous_assignee", "next_assignee")
    result = (
        events.filter(kind=TaskEvent.Kind.COMPLETED).first()
        if task.status == TaskStatus.COMPLETED
        else None
    )
    can_attach = available(TaskEvent.Kind.DOCUMENT_ATTACHED)
    document_links = (
        Paginator(task.document_links.select_related("document").order_by("role", "document_id"), 25)
        .get_page(request.GET.get("documents"))
        if show_documents else ()
    )
    status = 409 if conflict else 400 if failed_form is not None and not preview else 200
    return render(
        request,
        "tasks/detail.html",
        {
            "task": task,
            "edit_url": reverse("tasks:edit", args=[task.pk]) + query if available(TaskEvent.Kind.EDITED) else "",
            "take": take,
            "claim": claim,
            "assign": assign,
            "complete": complete,
            "result_page": result_page,
            "selected_result_ids": selected_result_ids,
            "comment": comment,
            "lifecycle": lifecycle,
            "wait": wait,
            "resume": resume,
            "wait_due": task.is_wait_due(now),
            "back_url": reverse("tasks:index") + query,
            "overdue": task.is_overdue(now),
            "result": result,
            "primary_completion": first,
            "document_links": document_links,
            "show_documents": show_documents,
            "can_attach": can_attach,
            "can_register_document": can_attach and request.user.has_perm("documents.add_document"),
            "pending_document_registrations": pending if show_documents else (),
            "can_detach": available(TaskEvent.Kind.DOCUMENT_DETACHED),
            "history": Paginator(events, 25).get_page(request.GET.get("history")),
            "conflict": conflict,
            "unsaved_text": unsaved_text,
            "unsaved_result_ids": unsaved_result_ids,
        },
        status=status,
    )


@never_cache
@login_required
@permission_required("tasks.view_task", raise_exception=True)
@require_safe
def detail(request, pk):
    return _render_card(request, get_object_or_404(task_card(), pk=pk))


@never_cache
@login_required
@permission_required("tasks.view_task", raise_exception=True)
@require_POST
def command(request, pk, kind):
    if kind not in CARD_COMMANDS:
        raise Http404
    # POST разбирает реквизиты. Принятый повтор и новую команду различает сервис.
    form = TaskCommandForm(kind=kind, data=request.POST, auto_id=f"id_{kind}_%s")
    if kind == TaskEvent.Kind.COMPLETED and ("result_page" in request.POST or "result_pick" in request.POST):
        return preview_completion(request, get_object_or_404(task_card(), pk=pk), form)
    conflict = ""
    if form.is_valid():
        try:
            task = apply_command(task_id=pk, actor=request.user, kind=kind, **form.cleaned_data)
        except Task.DoesNotExist as error:
            raise Http404 from error
        except TaskConflict as error:
            conflict = str(error)
        else:
            return redirect(reverse("tasks:detail", args=[task.pk]) + registry_query(request))
    task = get_object_or_404(task_card(), pk=pk)
    if conflict:
        data = request.POST.copy()
        data["version"] = task.version
        data["command_key"] = uuid4()
        form = TaskCommandForm(kind=kind, data=data, auto_id=f"id_{kind}_%s")
    return _render_card(request, task, failed_kind=kind, failed_form=form, conflict=conflict)


@never_cache
@login_required
@permission_required("tasks.view_task", raise_exception=True)
@require_http_methods(["GET", "HEAD", "POST"])
def edit(request, pk):
    if request.method == "POST":
        form = TaskEditForm(request.POST)
    else:
        task = get_object_or_404(task_card(), pk=pk)
        try:
            check_command(request.user, task, TaskEvent.Kind.EDITED)
        except TaskStateConflict as error:
            return _render_card(request, task, conflict=str(error))
        form = TaskEditForm(instance=task, priority_only=not can_manage(request.user, task))
    status = 400 if form.is_bound else 200
    if form.is_valid():
        try:
            apply_command(task_id=pk, actor=request.user, kind=TaskEvent.Kind.EDITED, **form.command_data())
        except Task.DoesNotExist as error:
            raise Http404 from error
        except TaskConflict as error:
            form.add_error(None, str(error))
            status = 409
        else:
            return redirect(reverse("tasks:detail", args=[pk]) + registry_query(request))
    if form.is_bound:
        task = get_object_or_404(task_card(), pk=pk)
        if status == 409 and not command_available(request.user, task, TaskEvent.Kind.EDITED):
            return _render_card(request, task, conflict=str(form.non_field_errors()[0]))
    if "due_at" in form.fields and not can_change_due(request.user, task):
        form.show_protected_due(task.due_at)
    # При конфликте не заменяем версию незаметно: повторное редактирование с актуальной карточки.
    return render(request, "tasks/edit.html", {
        "form": form,
        "task": task,
        "back_url": reverse("tasks:detail", args=[pk]) + registry_query(request),
    }, status=status)
