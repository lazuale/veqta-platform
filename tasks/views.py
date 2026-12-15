from urllib.parse import urlencode
from uuid import UUID, uuid4

from django.contrib.auth.decorators import login_required, permission_required
from django.core.exceptions import PermissionDenied
from django.core.paginator import Paginator
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods, require_POST, require_safe

from .forms import TaskCommandForm, TaskEditForm, TaskFilterForm, TaskRegistrationForm
from .models import DocumentRole, Task, TaskEvent, TaskPriority, TaskStatus
from .queries import registry_tasks, task_card, task_rows
from .services import (
    OPEN_STATUSES,
    TaskConflict,
    apply_command,
    can_assign,
    can_change_due,
    can_claim,
    can_complete,
    can_edit,
    can_reopen,
    can_take,
    eligible_assignees,
    register_task,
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
    form = TaskFilterForm(request.GET)
    tasks = (
        registry_tasks(form.cleaned_data, request.user) if form.is_valid() else Task.objects.none()
    )
    page = Paginator(tasks, 25).get_page(request.GET.get("page"))
    now = timezone.now()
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
@permission_required(("tasks.view_task", "tasks.add_task"), raise_exception=True)
@require_http_methods(["GET", "HEAD", "POST"])
def register(request):
    form = TaskRegistrationForm(request.POST if request.method == "POST" else None)
    if form.is_valid():
        try:
            task = register_task(actor=request.user, **form.cleaned_data)
        except TaskConflict as error:
            form.add_error(None, str(error))
        else:
            return redirect(reverse("tasks:detail", args=[task.pk]) + registry_query(request))
    return render(
        request,
        "tasks/register.html",
        {
            "form": form,
            "back_url": reverse("tasks:index") + registry_query(request),
            "show_result": form["status"].value() == TaskStatus.COMPLETED or bool(form["result"].errors),
            "show_wait": form["status"].value() == TaskStatus.WAITING or bool(form["wait_reason"].errors or form["wait_until"].errors),
            "show_context": any(
                form[name].value() or form[name].errors
                for name in ("organizations", "period_start", "period_end", "due_at")
            )
            or form["priority"].value() not in (TaskPriority.NORMAL, str(TaskPriority.NORMAL)),
        },
        status=400 if form.is_bound else 200,
    )


def result_choices(task, actor, command_key=None):
    if not actor.has_perm("documents.view_document"):
        return []
    choices = {
        link.document_id: f"№ {link.document_id} — {link.document.title}"
        + (" (заменён)" if link.document.replaced_by_id else "")
        for link in task.document_links.filter(
            role=DocumentRole.RESULT, document__is_deleted=False,
        ).select_related("document").order_by("document_id")
    }
    # Повтор уже проведённого завершения может прийти после возобновления
    # и исключения прежней связи; разрешаем именно его исторический выбор.
    try:
        key = UUID(str(command_key))
    except (ValueError, TypeError):
        key = None
    if key:
        event = task.events.filter(
            kind=TaskEvent.Kind.COMPLETED, actor=actor, command_key=key,
        ).first()
        if event:
            for item in event.details.get("result_documents", []):
                choices.setdefault(item["document_id"], f'№ {item["document_id"]} — {item["title"]}')
    return list(choices.items())


def _render_card(request, task, *, failed_kind=None, failed_form=None, conflict=""):
    query = registry_query(request)

    def action(kind, available):
        if not available or (task.deleted_at and kind != TaskEvent.Kind.RESTORED):
            return None
        form = (
            failed_form
            if kind == failed_kind
            else TaskCommandForm(
                kind=kind,
                assignees=eligible_assignees(request.user, task) if kind == TaskEvent.Kind.ASSIGNED else None,
                initial={"version": task.version},
                result_choices=result_choices(task, request.user) if kind == TaskEvent.Kind.COMPLETED else (),
                auto_id=f"id_{kind}_%s",
            )
        )
        return {"form": form, "url": reverse("tasks:command", args=[task.pk, kind]) + query}

    take = action(TaskEvent.Kind.TAKEN, can_take(request.user, task))
    claim = action(TaskEvent.Kind.CLAIMED, can_claim(request.user, task))
    assign = action(TaskEvent.Kind.ASSIGNED, can_assign(request.user, task))
    complete = action(
        TaskEvent.Kind.COMPLETED,
        task.status in {TaskStatus.IN_PROGRESS, TaskStatus.WAITING} and can_complete(request.user, task),
    )
    wait = action(TaskEvent.Kind.WAITING, task.status in {TaskStatus.IN_PROGRESS, TaskStatus.WAITING} and can_complete(request.user, task))
    resume = action(TaskEvent.Kind.RESUMED, task.status == TaskStatus.WAITING and can_complete(request.user, task))
    comment = action(TaskEvent.Kind.COMMENT, True)
    manage = can_complete(request.user, task)
    first = task.events.filter(
        kind=TaskEvent.Kind.PRIMARY_COMPLETED,
        details__direction_id=task.direction_id,
        details__additional_direction_id=task.additional_direction_id,
    ).first() if task.additional_direction_id else None
    lifecycle = [
        (action(TaskEvent.Kind.PRIMARY_COMPLETED, manage and task.additional_direction_id is not None
                and task.status in {TaskStatus.IN_PROGRESS, TaskStatus.WAITING}),
         "Зафиксировать результат первой части", "Отдел продолжения указывается явно; ответственный не меняется."),
        (action(TaskEvent.Kind.CANCELLED, manage and task.status not in {TaskStatus.COMPLETED, TaskStatus.CANCELLED}), "Отменить задачу", "Работа больше не требуется."),
        (action(TaskEvent.Kind.REOPENED, can_reopen(request.user, task)), "Возобновить", "Вернуть завершённую задачу в работу."),
        (action(TaskEvent.Kind.DELETED, manage), "Удалить регистрацию", "Ошибочная или дублирующая регистрация; историю сохраним."),
        (action(TaskEvent.Kind.RESTORED, manage and task.deleted_at is not None), "Восстановить", "Вернуть задачу в реестр без изменения состояния."),
    ]
    lifecycle = [(item, label, explanation) for item, label, explanation in lifecycle if item is not None]
    visible_actions = (take, claim, assign, complete, wait, resume, comment, *(item for item, _, _ in lifecycle))
    unsaved_text = ""
    if (failed_form is not None and "text" in failed_form.fields
        and not any(item and item["form"] is failed_form for item in visible_actions)):
        unsaved_text = failed_form["text"].value()
    events = task.events.select_related("actor", "previous_assignee", "next_assignee")
    result = (
        events.filter(kind=TaskEvent.Kind.COMPLETED).first()
        if task.status == TaskStatus.COMPLETED
        else None
    )
    show_documents = request.user.has_perm("documents.view_document")
    can_attach = show_documents and task.deleted_at is None and task.status in OPEN_STATUSES
    document_links = (
        Paginator(task.document_links.select_related("document").order_by("role", "document_id"), 25)
        .get_page(request.GET.get("documents"))
        if show_documents else ()
    )
    status = 409 if conflict else 400 if failed_form is not None else 200
    return render(
        request,
        "tasks/detail.html",
        {
            "task": task,
            "edit_url": reverse("tasks:edit", args=[task.pk]) + query if can_edit(request.user, task) else "",
            "take": take,
            "claim": claim,
            "assign": assign,
            "complete": complete,
            "comment": comment,
            "lifecycle": lifecycle,
            "wait": wait,
            "resume": resume,
            "wait_due": task.is_wait_due(timezone.now()),
            "back_url": reverse("tasks:index") + query,
            "overdue": task.is_overdue(timezone.now()),
            "result": result,
            "primary_completion": first,
            "document_links": document_links,
            "show_documents": show_documents,
            "can_attach": can_attach,
            "can_register_document": can_attach and request.user.has_perm("documents.add_document"),
            "pending_document_registrations": (
                task.document_registrations.filter(
                     registration__document__isnull=True, registration__abandoned_at__isnull=True,
                 )
                if show_documents else ()
            ),
            "can_detach": can_attach and manage,
            "history": Paginator(events, 25).get_page(request.GET.get("history")),
            "conflict": conflict,
            "unsaved_text": unsaved_text,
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
    if kind not in {TaskEvent.Kind.TAKEN, TaskEvent.Kind.COMPLETED, TaskEvent.Kind.COMMENT,
                    TaskEvent.Kind.WAITING, TaskEvent.Kind.RESUMED,
                    TaskEvent.Kind.CLAIMED, TaskEvent.Kind.ASSIGNED,
                    TaskEvent.Kind.CANCELLED, TaskEvent.Kind.REOPENED,
                    TaskEvent.Kind.DELETED, TaskEvent.Kind.RESTORED, TaskEvent.Kind.PRIMARY_COMPLETED}:
        raise Http404
    # POST принимает идентификатор; окончательные права и активность проверяет сервис под блокировкой.
    task = get_object_or_404(task_card(), pk=pk)
    choices = result_choices(task, request.user, request.POST.get("command_key")) if kind == TaskEvent.Kind.COMPLETED else ()
    form = TaskCommandForm(kind=kind, data=request.POST, result_choices=choices, auto_id=f"id_{kind}_%s")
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
    if kind in {TaskEvent.Kind.COMPLETED, TaskEvent.Kind.WAITING, TaskEvent.Kind.RESUMED,
                TaskEvent.Kind.CANCELLED, TaskEvent.Kind.DELETED, TaskEvent.Kind.RESTORED,
                TaskEvent.Kind.PRIMARY_COMPLETED} and not can_complete(request.user, task):
        raise PermissionDenied
    if kind == TaskEvent.Kind.REOPENED and not can_reopen(request.user, task):
        raise PermissionDenied
    if kind == TaskEvent.Kind.ASSIGNED and not can_assign(request.user, task):
        raise PermissionDenied
    if conflict:
        data = request.POST.copy()
        data["version"] = task.version
        data["command_key"] = uuid4()
        assignees = eligible_assignees(request.user, task) if kind == TaskEvent.Kind.ASSIGNED else None
        form = TaskCommandForm(
            kind=kind, data=data, assignees=assignees,
            result_choices=result_choices(task, request.user) if kind == TaskEvent.Kind.COMPLETED else (),
            auto_id=f"id_{kind}_%s",
        )
    elif kind == TaskEvent.Kind.ASSIGNED:
        form = TaskCommandForm(kind=kind, data=request.POST, assignees=eligible_assignees(request.user, task),
                               auto_id=f"id_{kind}_%s")
    return _render_card(request, task, failed_kind=kind, failed_form=form, conflict=conflict)


@never_cache
@login_required
@permission_required("tasks.view_task", raise_exception=True)
@require_http_methods(["GET", "HEAD", "POST"])
def edit(request, pk):
    task = get_object_or_404(task_card(), pk=pk)
    if not can_edit(request.user, task):
        raise PermissionDenied
    form = TaskEditForm(
        request.POST if request.method == "POST" else None,
        instance=task,
        priority_only=not can_complete(request.user, task),
        protect_due=not can_change_due(request.user, task),
    )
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
    # При конфликте не заменяем версию незаметно: повторное редактирование с актуальной карточки.
    return render(request, "tasks/edit.html", {
        "form": form,
        "task": get_object_or_404(task_card(), pk=pk),
        "back_url": reverse("tasks:detail", args=[pk]) + registry_query(request),
    }, status=status)
