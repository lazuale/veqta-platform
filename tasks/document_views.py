"""Представления Tasks для выбора, регистрации и исключения оригиналов."""

from urllib.parse import urlencode
from uuid import UUID, uuid4

from django import forms
from django.contrib.auth.decorators import login_required, permission_required
from django.core import signing
from django.core.paginator import Paginator
from django.db import transaction
from django.http import Http404, HttpResponse, QueryDict
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods

from documents.forms import (
    BatchOriginalFormSet,
    DocumentFilterForm,
    DocumentMetadataForm,
    DocumentRegistrationForm,
)
from documents.models import Document, OrganizationScope
from documents.queries import registry_documents
from documents.views import (
    TICKET_MAX_AGE,
    batch_response,
    process_batch,
    registration_response,
    single_original,
    submit_original,
)

from .document_operations import change_task_document, finish_task_original, register_task_original
from .models import DocumentRole, Task, TaskDocument, TaskEvent
from .services import (
    TaskConflict,
    TaskStateConflict,
    available_originals,
    check_command,
    command_available,
)
from .views import register


@never_cache
@login_required
@permission_required(("tasks.view_task", "documents.view_document"), raise_exception=True)
@require_http_methods(["GET", "HEAD", "POST"])
def register_from_document(request, document_id):
    # Согласованный снимок реквизитов для формы; блокировка записи — в register_task.
    with transaction.atomic():
        documents = Document.objects.prefetch_related("organizations")
        if request.method != "POST":
            documents = documents.select_for_update()
        source = get_object_or_404(documents, pk=document_id)
        revision = source.events.order_by("-pk").values_list("pk", flat=True).first() or 0
        if request.method != "POST" and not available_originals(documents.filter(pk=document_id)).exists():
            return HttpResponse("Оригинал основания недоступен для новой задачи.", status=409)
    return register(request, source=source, source_revision=revision)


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
    if request.method == "GET" and not command_available(request.user, task, TaskEvent.Kind.DOCUMENT_ATTACHED):
        return redirect("tasks:detail", pk=pk)
    initial = {} if task.additional_direction_id else {"direction": task.direction_id}
    if task.period_start:
        initial.update(date_from=task.period_start, date_to=task.period_end)
    # При явном поиске контекст можно изменить или сбросить; не навязываем
    # одну организацию и не скрываем межорганизационные оригиналы.
    picker_query = request.GET if request.GET else QueryDict(urlencode(initial))
    filters = DocumentFilterForm(picker_query, can_view_tasks=True)
    page = Paginator(
        available_originals(registry_documents(filters)), 25,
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
    if role not in DocumentRole.values:
        raise Http404
    status = 200
    if request.method == "GET":
        try:
            check_command(request.user, task, TaskEvent.Kind.DOCUMENT_DETACHED)
        except TaskStateConflict:
            return redirect("tasks:detail", pk=pk)
        document = get_object_or_404(Document, pk=document_id)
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
    if request.method == "POST":
        status, response = _submit(request, task, form, TaskEvent.Kind.DOCUMENT_DETACHED)
        if response is not None:
            return response
        document = get_object_or_404(Document, pk=document_id)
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


@never_cache
@login_required
@permission_required(
    ("tasks.view_task", "documents.view_document", "documents.add_document"), raise_exception=True,
)
@require_http_methods(["GET", "POST"])
def register_original(request, pk):
    task = get_object_or_404(Task.objects.prefetch_related("organizations"), pk=pk)
    if request.method == "GET":
        if not command_available(request.user, task, TaskEvent.Kind.DOCUMENT_ATTACHED):
            return redirect("tasks:detail", pk=pk)
        initial = _task_initial(task)
        initial["registration_key"] = signing.dumps(
            {"actor": request.user.pk, "task_id": pk, "version": task.version, "key": uuid4().hex},
            salt=TASK_REGISTRATION_SALT,
        )
        form = TaskOriginalForm(initial=initial)
        return registration_response(request, form, task=task)
    form = TaskOriginalForm(request.POST, request.FILES)
    if not form.is_valid():
        return registration_response(request, form, task=task, status=400)
    if not single_original(request):
        form.add_error("original", "Выберите один оригинал.")
        return registration_response(request, form, task=task, status=400)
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
        return registration_response(request, form, task=task, status=400)
    result = submit_original(
        request.user, form, key, context=context, submit=register_task_original, resume=finish_task_original,
    )
    if result["status"] == 302:
        return redirect("tasks:detail", pk=pk)
    return registration_response(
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
        if not command_available(request.user, task, TaskEvent.Kind.DOCUMENT_ATTACHED):
            return redirect("tasks:detail", pk=pk)
        ticket = signing.dumps(
            {"actor": request.user.pk, "task_id": pk, "version": task.version, "key": uuid4().hex},
            salt=TASK_BATCH_SALT,
        )
        return batch_response(
            request, TaskBatchMetadataForm(initial=_task_initial(task)),
            BatchOriginalFormSet(), ticket, task=task,
        )
    ticket = request.POST.get("batch_ticket", "")
    common = TaskBatchMetadataForm(request.POST)
    originals = BatchOriginalFormSet(request.POST, request.FILES)
    if not common.is_valid() or not originals.is_valid():
        return batch_response(request, common, originals, ticket, task=task, status=400)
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
        return batch_response(request, common, originals, ticket, task=task, status=400)
    return process_batch(
        request, common, originals, ticket, batch_key, task=task, context=context,
        submit=register_task_original, resume=finish_task_original,
    )
