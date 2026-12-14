"""Композиция Tasks и Documents на уровне проекта; без прямых импортов между приложениями."""

from urllib.parse import urlencode
from uuid import UUID, uuid4, uuid5

from django import forms
from django.contrib.auth.decorators import login_required, permission_required
from django.core import signing
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.paginator import Paginator
from django.db import transaction
from django.http import Http404, QueryDict
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods

from documents.forms import (
    BATCH_MAX_FILES,
    BatchOriginalFormSet,
    DocumentFilterForm,
    DocumentMetadataForm,
    DocumentRegistrationForm,
)
from documents.models import Document, DocumentRegistration, OrganizationScope
from documents.queries import registry_documents
from documents.reclassification import pending_movements
from documents.registration import (
    RegistrationConflict,
    _abandon_registration,
    _cleanup_registration,
    _prepare_registration,
    _publish_registration,
)
from documents.storage import storage_roots, verify_original
from documents.views import (
    TICKET_MAX_AGE,
    _batch_response,
    _process_batch,
    _registration_response,
    _submit_original,
)
from tasks.models import DocumentRole, Task, TaskDocument, TaskDocumentRegistration, TaskEvent
from tasks.services import OPEN_STATUSES, TaskConflict, active_actor, can_complete


@transaction.atomic
def change_task_document(
    *, task_id, actor, kind, version, command_key, document_id, role, text="",
):
    """Сквозная транзакция: только связь и история, без файловых операций."""
    task = Task.objects.select_for_update().get(pk=task_id)
    actor = active_actor(actor, "tasks.view_task", "documents.view_document")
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
    initial = {} if task.additional_direction_id else {"direction": task.direction_id}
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


TASK_REGISTRATION_SALT = "tasks.document_registration"
TASK_BATCH_SALT = "tasks.document_batch"


class TaskOriginalForm(DocumentRegistrationForm):
    role = forms.ChoiceField(
        label="Назначение", choices=DocumentRole, initial=DocumentRole.BASIS,
        widget=forms.Select(attrs={"class": "form-select"}),
    )


class TaskBatchMetadataForm(DocumentMetadataForm):
    role = forms.ChoiceField(
        label="Назначение группы", choices=DocumentRole, initial=DocumentRole.BASIS,
        widget=forms.Select(attrs={"class": "form-select"}),
    )


def _batch_keys(context):
    if not context.get("batch_key"):
        return ()
    key = UUID(context["batch_key"])
    return tuple(uuid5(key, str(index)) for index in range(BATCH_MAX_FILES))


def _task_initial(task):
    initial = {
        "direction": None if task.additional_direction_id else task.direction_id,
        "period_start": task.period_start,
        "period_end": task.period_end,
    }
    organizations = list(task.organizations.all())
    if len(organizations) == 1:
        initial.update(organization_scope=OrganizationScope.ORGANIZATIONS, organizations=organizations)
    return initial


def prepare_task_original(*, actor, document, staged, context, organization_ids, confirmed_duplicate_ids):
    archive, staging = storage_roots()
    if staged.path.parent != staging or staged.path.is_symlink() or not staged.path.is_file():
        raise ValueError("Оригинал должен находиться в штатном staging.")
    verify_original(staged.path, staged)
    with transaction.atomic(durable=True):
        task = Task.objects.select_for_update().get(pk=context["task_id"])
        actor = active_actor(actor, "tasks.view_task", "documents.view_document", "documents.add_document")
        if task.deleted_at is not None or task.status not in OPEN_STATUSES:
            raise RegistrationConflict("Регистрация доступна только по открытой неудалённой задаче.")
        expected_version = context["version"]
        keys = _batch_keys(context)
        if keys:
            if UUID(staged.path.stem) not in keys:
                raise RegistrationConflict("Оригинал не относится к этой группе.")
            batch_intents = TaskDocumentRegistration.objects.filter(pk__in=keys)
            if batch_intents.exclude(
                task=task, task_version=context["version"], role=context["role"],
                registration__payload__registered_by_id=actor.pk,
            ).exists():
                raise RegistrationConflict("Назначение или контекст группы уже зафиксированы. Откройте новую форму.")
            expected_version += batch_intents.filter(registration__document__isnull=False).count()
        if task.version != expected_version or context["role"] not in DocumentRole.values:
            raise RegistrationConflict("Задача изменилась. Откройте актуальную карточку.")
        document.registered_by = actor
        registration = _prepare_registration(
            document, staged, organization_ids, archive_root=archive,
            confirmed_duplicates=tuple(sorted(set(confirmed_duplicate_ids))),
        )
        return TaskDocumentRegistration.objects.create(
            registration=registration, task=task, role=context["role"], task_version=context["version"],
        )


def finish_task_original(key, context=None, *, require_cleanup=False):
    """Восстанавливает документ, связь и историю одной транзакцией PostgreSQL."""
    archive, staging = storage_roots()
    intent = TaskDocumentRegistration.objects.filter(pk=key).first()
    if intent is None:
        raise RegistrationConflict("Идентификатор не относится к регистрации из задачи.")
    if context is not None:
        expected = {"task_id": intent.task_id, "version": intent.task_version, "role": intent.role}
        keys = _batch_keys(context)
        if any(context.get(name) != value for name, value in expected.items()) or (keys and key not in keys):
            raise RegistrationConflict("Идентификатор относится к другой задаче или назначению.")
    with transaction.atomic(durable=True):
        # Единый порядок: Task, затем намерение регистрации. Закрытие
        # задачи проверяет наличие незавершённых намерений под той же блокировкой.
        task = Task.objects.select_for_update().get(pk=intent.task_id)
        registration = DocumentRegistration.objects.select_for_update().get(pk=key)
        already_registered = registration.document_id is not None
        if already_registered:
            document = registration.document
        else:
            if task.deleted_at is not None or task.status not in OPEN_STATUSES:
                raise ValidationError("Нарушен контекст незавершённой регистрации задачи.")
            document = _publish_registration(registration, archive, staging)
            TaskDocument.objects.create(task=task, document=document, role=intent.role)
            TaskEvent.objects.create(
                task=task, actor_id=document.registered_by_id,
                kind=TaskEvent.Kind.DOCUMENT_ATTACHED,
                details={
                    "version": task.version, "document_id": document.pk, "role": intent.role,
                    "document_title": document.title, "document_sha256": document.sha256,
                    "registration_id": str(key),
                },
            )
            task.version += 1
            task.save(update_fields=["version"])
    _cleanup_registration(
        document, staging / f"{key.hex}.part", archive, already_registered=already_registered,
        require_cleanup=require_cleanup,
    )
    return document


def abandon_task_original(key, reason):
    """Снимает блокировку задачи, сохраняя техническую историю намерения."""
    archive, staging = storage_roots()
    intent = TaskDocumentRegistration.objects.filter(pk=key).first()
    if intent is None:
        raise RegistrationConflict("Идентификатор не относится к регистрации из задачи.")
    with transaction.atomic(durable=True):
        Task.objects.select_for_update().get(pk=intent.task_id)
        registration = DocumentRegistration.objects.select_for_update().get(pk=key)
        _abandon_registration(registration, reason, archive, staging)


def register_task_original(**kwargs):
    intent = prepare_task_original(**kwargs)
    return finish_task_original(intent.pk)


@never_cache
@login_required
@permission_required(
    ("tasks.view_task", "documents.view_document", "documents.add_document"), raise_exception=True,
)
@require_http_methods(["GET", "POST"])
def register_original(request, pk):
    task = get_object_or_404(Task.objects.prefetch_related("organizations"), pk=pk)
    if request.method == "GET":
        if task.deleted_at is not None or task.status not in OPEN_STATUSES:
            return redirect("tasks:detail", pk=pk)
        initial = _task_initial(task)
        initial["registration_key"] = signing.dumps(
            {"actor": request.user.pk, "task_id": pk, "version": task.version, "key": uuid4().hex},
            salt=TASK_REGISTRATION_SALT,
        )
        form = TaskOriginalForm(initial=initial)
        return _registration_response(request, form, task=task)
    form = TaskOriginalForm(request.POST, request.FILES)
    if not form.is_valid():
        return _registration_response(request, form, task=task, status=400)
    if len(request.FILES.getlist("original")) != 1:
        form.add_error("original", "Выберите один оригинал.")
        return _registration_response(request, form, task=task, status=400)
    try:
        ticket = signing.loads(
            form.cleaned_data["registration_key"], salt=TASK_REGISTRATION_SALT, max_age=TICKET_MAX_AGE,
        )
        if ticket["actor"] != request.user.pk or ticket["task_id"] != pk:
            raise signing.BadSignature("Wrong task or actor")
        key = UUID(ticket["key"])
        context = {"task_id": pk, "version": ticket["version"], "role": form.cleaned_data["role"]}
    except (signing.BadSignature, KeyError, TypeError, ValueError):
        form.add_error(None, "Форма устарела. Откройте актуальную карточку.")
        return _registration_response(request, form, task=task, status=400)
    result = _submit_original(
        request.user, form, key, context=context, submit=register_task_original, resume=finish_task_original,
    )
    if result["status"] == 302:
        return redirect("tasks:detail", pk=pk)
    return _registration_response(
        request, form, task=task, duplicates=result.get("duplicates", ()),
        confirmation=result.get("confirmation", ""), status=result["status"],
    )


@never_cache
@login_required
@permission_required(
    ("tasks.view_task", "documents.view_document", "documents.add_document"), raise_exception=True,
)
@require_http_methods(["GET", "POST"])
def register_originals(request, pk):
    task = get_object_or_404(Task.objects.prefetch_related("organizations"), pk=pk)
    if request.method == "GET":
        if task.deleted_at is not None or task.status not in OPEN_STATUSES:
            return redirect("tasks:detail", pk=pk)
        ticket = signing.dumps(
            {"actor": request.user.pk, "task_id": pk, "version": task.version, "key": uuid4().hex},
            salt=TASK_BATCH_SALT,
        )
        return _batch_response(
            request, TaskBatchMetadataForm(initial=_task_initial(task)),
            BatchOriginalFormSet(), ticket, task=task,
        )
    ticket = request.POST.get("batch_ticket", "")
    common = TaskBatchMetadataForm(request.POST)
    originals = BatchOriginalFormSet(request.POST, request.FILES)
    if not common.is_valid() or not originals.is_valid():
        return _batch_response(request, common, originals, ticket, task=task, status=400)
    try:
        batch = signing.loads(ticket, salt=TASK_BATCH_SALT, max_age=TICKET_MAX_AGE)
        if batch["actor"] != request.user.pk or batch["task_id"] != pk:
            raise signing.BadSignature("Wrong task or actor")
        batch_key = UUID(batch["key"])
        context = {
            "task_id": pk, "version": batch["version"],
            "role": common.cleaned_data["role"], "batch_key": batch_key.hex,
        }
    except (signing.BadSignature, KeyError, TypeError, ValueError):
        common.add_error(None, "Форма устарела. Откройте актуальную карточку.")
        return _batch_response(request, common, originals, ticket, task=task, status=400)
    return _process_batch(
        request, common, originals, ticket, batch_key, task=task, context=context,
        submit=register_task_original, resume=finish_task_original,
    )
