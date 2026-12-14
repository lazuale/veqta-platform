"""Композиция Tasks и Documents на уровне проекта; без прямых импортов между приложениями."""

from urllib.parse import urlencode
from uuid import uuid4

from django import forms
from django.contrib.auth.decorators import login_required, permission_required
from django.core.exceptions import PermissionDenied
from django.core.paginator import Paginator
from django.db import transaction
from django.http import Http404, QueryDict
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods

from documents.forms import DocumentFilterForm
from documents.models import Document
from documents.queries import registry_documents
from documents.reclassification import pending_movements
from tasks.models import DocumentRole, Task, TaskDocument, TaskEvent
from tasks.services import OPEN_STATUSES, TaskConflict, active_actor, can_complete


@transaction.atomic
def change_task_document(
    *, task_id, actor, kind, version, command_key, document_id, role, text="",
):
    """Сквозная транзакция: только связь и история, без файловых операций."""
    actor = active_actor(actor, "tasks.view_task", "documents.view_document")
    task = Task.objects.select_for_update().get(pk=task_id)
    text = text.strip()
    attaching = kind == TaskEvent.Kind.DOCUMENT_ATTACHED
    if (
        kind not in (TaskEvent.Kind.DOCUMENT_ATTACHED, TaskEvent.Kind.DOCUMENT_DETACHED)
        or not command_key or version < 1 or role not in DocumentRole.values
        or (attaching and text) or (not attaching and not text)
    ):
        raise TaskConflict("Недопустимое действие или отсутствует причина исключения.")
    details = {"version": version, "document_id": document_id, "role": role}
    previous = task.events.filter(actor=actor, command_key=command_key).first()
    if previous:
        if previous.kind != kind or previous.text != text or any(
            previous.details.get(key) != value for key, value in details.items()
        ):
            raise TaskConflict("Ключ действия уже использован с другими данными.")
        return task
    if task.deleted_at is not None or task.status not in OPEN_STATUSES:
        raise TaskConflict("Изменить связи можно только по открытой неудалённой задаче.")
    if not attaching and not can_complete(actor, task):
        raise PermissionDenied
    if task.version != version:
        raise TaskConflict("Задача изменилась. Проверьте её актуальное состояние.")
    # Блокируем тот же Document, что и операции архивного жизненного цикла.
    document = Document.objects.select_for_update().get(pk=document_id)
    link = TaskDocument.objects.filter(task=task, document=document, role=role)
    if attaching:
        if document.is_deleted or pending_movements(document).exists():
            raise TaskConflict("Оригинал удалён или его перемещение ещё не завершено.")
        if link.exists():
            raise TaskConflict("Документ уже прикреплён с этим назначением.")
        TaskDocument.objects.create(task=task, document=document, role=role)
    else:
        if not link.exists():
            raise TaskConflict("Связь уже отсутствует.")
        link.delete()
    task.version += 1
    task.save(update_fields=["version"])
    TaskEvent.objects.create(
        task=task, actor=actor, kind=kind, text=text, command_key=command_key,
        details=details | {
            "document_title": document.title,
            "document_sha256": document.sha256,
        },
    )
    return task


class LinkForm(forms.Form):
    version = forms.IntegerField(min_value=1, widget=forms.HiddenInput)
    command_key = forms.UUIDField(initial=uuid4, widget=forms.HiddenInput)
    document_id = forms.IntegerField(min_value=1, widget=forms.HiddenInput)
    role = forms.ChoiceField(
        label="Назначение", choices=DocumentRole, initial=DocumentRole.BASIS,
        widget=forms.Select(attrs={"class": "form-select"}),
    )
    text = forms.CharField(
        label="Причина исключения", max_length=2000, required=False,
        widget=forms.Textarea(attrs={"class": "form-control", "rows": 3}),
    )


def _submit(request, task, form, kind):
    if not form.is_valid():
        return 400, None
    try:
        change_task_document(task_id=task.pk, actor=request.user, kind=kind, **form.cleaned_data)
    except (Task.DoesNotExist, Document.DoesNotExist) as error:
        raise Http404 from error
    except TaskConflict as error:
        form.add_error(None, str(error))
        return 409, None
    return 302, redirect("tasks:detail", pk=task.pk)


@never_cache
@login_required
@permission_required(("tasks.view_task", "documents.view_document"), raise_exception=True)
@require_http_methods(["GET", "POST"])
def pick(request, pk):
    task = get_object_or_404(Task.objects.select_related("direction"), pk=pk)
    if request.method == "GET" and (task.deleted_at or task.status not in OPEN_STATUSES):
        return redirect("tasks:detail", pk=pk)
    initial = {"direction": task.direction_id}
    if task.period_start:
        initial.update(date_from=task.period_start, date_to=task.period_end)
    # При явном поиске контекст можно изменить или сбросить; не навязываем
    # одну организацию и не скрываем межорганизационные оригиналы.
    picker_query = request.GET if request.GET else QueryDict(urlencode(initial))
    filters = DocumentFilterForm(picker_query)
    page = Paginator(
        registry_documents(filters), 25,
    ).get_page(picker_query.get("page"))
    form = LinkForm(
        request.POST if request.method == "POST" else None,
        initial={"version": task.version},
    )
    status = 200
    if request.method == "POST":
        status, response = _submit(request, task, form, TaskEvent.Kind.DOCUMENT_ATTACHED)
        if response is not None:
            return response
    return render(request, "tasks/document_picker.html", {
        "task": task, "filters": filters, "page": page, "form": form,
        "picker_query": picker_query,
        "back_url": reverse("tasks:detail", args=[pk]),
    }, status=status)


@never_cache
@login_required
@permission_required(("tasks.view_task", "documents.view_document"), raise_exception=True)
@require_http_methods(["GET", "POST"])
def detach(request, pk, document_id, role):
    task = get_object_or_404(Task, pk=pk)
    if not can_complete(request.user, task):
        raise PermissionDenied
    if role not in DocumentRole.values:
        raise Http404
    document = get_object_or_404(Document, pk=document_id)
    if request.method == "GET":
        if task.deleted_at or task.status not in OPEN_STATUSES:
            return redirect("tasks:detail", pk=pk)
        get_object_or_404(TaskDocument, task=task, document=document, role=role)
        form = LinkForm(initial={
            "version": task.version, "document_id": document_id, "role": role,
        })
    else:
        # Идентичность исключаемой связи задаёт маршрут, не форма.
        data = request.POST.copy()
        data.update(document_id=document_id, role=role)
        form = LinkForm(data)
    form.fields["text"].required = True
    status = 200
    if request.method == "POST":
        status, response = _submit(request, task, form, TaskEvent.Kind.DOCUMENT_DETACHED)
        if response is not None:
            return response
    return render(request, "tasks/document_detach.html", {
        "task": task, "document": document, "role_label": DocumentRole(role).label,
        "form": form, "back_url": reverse("tasks:detail", args=[pk]),
    }, status=status)
