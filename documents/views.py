import hashlib
import logging
import os
import stat
import subprocess
from uuid import UUID, uuid4

from django.contrib.auth.decorators import login_required, permission_required
from django.core import signing
from django.core.exceptions import ValidationError
from django.core.paginator import Paginator
from django.db import DatabaseError
from django.db.models import Q
from django.http import FileResponse, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods, require_safe

from .forms import DocumentFilterForm, DocumentRegistrationForm
from .models import Document, DocumentRegistration
from .registration import (
    DuplicateOriginals,
    finish_registration,
    register_employee_original,
    registration_payload,
)
from .storage import StagedFile, stage_upload, storage_roots
from .validators import validate_archive_path


@never_cache
@login_required
@permission_required("documents.view_document", raise_exception=True)
@require_safe
def index(request):
    form = DocumentFilterForm(request.GET)
    documents = Document.objects.select_related(
        "direction", "document_type"
    ).prefetch_related("organizations")
    if form.is_valid():
        data = form.cleaned_data
        if data["q"]:
            documents = documents.filter(
                Q(title__icontains=data["q"]) | Q(original_filename__icontains=data["q"])
            )
        for field in ("direction", "document_type"):
            if data[field]:
                documents = documents.filter(**{field: data[field]})
        if data["organization"]:
            documents = documents.filter(organizations=data["organization"])
        if data["date_from"]:
            documents = documents.filter(
                Q(period_end__gte=data["date_from"])
                | Q(period_start__isnull=True, document_date__gte=data["date_from"])
            )
        if data["date_to"]:
            documents = documents.filter(
                Q(period_start__lte=data["date_to"])
                | Q(period_start__isnull=True, document_date__lte=data["date_to"])
            )
    else:
        documents = documents.none()
    page = Paginator(documents, 25).get_page(request.GET.get("page"))
    return render(request, "documents/index.html", {"form": form, "page": page})


@never_cache
@login_required
@permission_required("documents.view_document", raise_exception=True)
@require_safe
def detail(request, pk):
    document = get_object_or_404(
        Document.objects.select_related(
            "direction", "document_type", "registered_by"
        ).prefetch_related("organizations", "events__actor"),
        pk=pk,
    )
    return render(request, "documents/detail.html", {"document": document})


@never_cache
@login_required
@permission_required("documents.view_document", raise_exception=True)
@require_safe
def download(request, pk):
    document = get_object_or_404(Document, pk=pk)
    try:
        archive, _ = storage_roots()
        validate_archive_path(document.relative_path)
        path = archive / document.relative_path
        if path.resolve(strict=True) != path or not path.is_file():
            raise ValueError("Invalid original path")
        file = path.open("rb")
        try:
            info = os.fstat(file.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_size != document.size_bytes:
                raise ValueError("Invalid original size or type")
            return FileResponse(
                file, as_attachment=True, filename=path.name,
                content_type="application/octet-stream",
            )
        except BaseException:
            file.close()
            raise
    except (OSError, ValueError, ValidationError, subprocess.SubprocessError):
        return HttpResponse(
            "Оригинал временно недоступен. Обратитесь к администратору.",
            status=503, content_type="text/plain; charset=utf-8",
        )


logger = logging.getLogger(__name__)
REGISTRATION_SALT = "documents.registration"
CONFIRMATION_SALT = "documents.duplicate"
TICKET_MAX_AGE = 3600


def _registration_response(request, form, *, duplicates=(), confirmation="", status=200):
    return render(request, "documents/register.html", {
        "form": form, "duplicates": duplicates, "confirmation": confirmation,
    }, status=status)


@never_cache
@login_required
@permission_required(("documents.view_document", "documents.add_document"), raise_exception=True)
@require_http_methods(["GET", "POST"])
def register(request):
    if request.method == "GET":
        ticket = signing.dumps(
            {"actor": request.user.pk, "key": uuid4().hex}, salt=REGISTRATION_SALT,
        )
        form = DocumentRegistrationForm(initial={"registration_key": ticket})
        return _registration_response(request, form)

    form = DocumentRegistrationForm(request.POST, request.FILES)
    if not form.is_valid():
        return _registration_response(request, form, status=400)
    if len(request.FILES.getlist("original")) != 1:
        form.add_error("original", "Выберите один оригинал.")
        return _registration_response(request, form, status=400)
    data = form.cleaned_data
    try:
        ticket = signing.loads(
            data["registration_key"], salt=REGISTRATION_SALT, max_age=TICKET_MAX_AGE,
        )
        if ticket["actor"] != request.user.pk:
            raise signing.BadSignature("Wrong actor")
        key = UUID(ticket["key"])
    except (signing.BadSignature, KeyError, TypeError, ValueError):
        form.add_error(None, "Форма устарела. Откройте новую регистрацию.")
        return _registration_response(request, form, status=400)

    original = data["original"]
    content = original.read()
    document = form.save(commit=False)
    document.registered_by = request.user
    document.original_filename = original.name
    organization_ids = [organization.pk for organization in data["organizations"]]
    try:
        archive, staging = storage_roots()
        staged = StagedFile(
            staging / f"{key.hex}.part", len(content), hashlib.sha256(content).hexdigest(),
        )
        payload = registration_payload(document, staged, organization_ids)
        confirmed = ()
        if data["confirmation"]:
            try:
                decision = signing.loads(
                    data["confirmation"], salt=CONFIRMATION_SALT, max_age=TICKET_MAX_AGE,
                )
                if decision["key"] != key.hex or decision["payload"] != payload:
                    raise signing.BadSignature("Wrong original or metadata")
                confirmed = tuple(decision["ids"])
            except (signing.BadSignature, KeyError, TypeError, ValueError):
                form.add_error(None, "Файл или реквизиты изменились. Начните новую регистрацию.")
                return _registration_response(request, form, status=400)

        existing = DocumentRegistration.objects.filter(pk=key).first()
        if existing is not None:
            if existing.payload != payload:
                form.add_error(None, "Этот идентификатор уже использован для другой регистрации.")
                return _registration_response(request, form, status=409)
            result = finish_registration(key, archive_root=archive, staging_root=staging)
            return redirect("documents:detail", pk=result.pk)

        try:
            staged = stage_upload(staging, [content], key=key)
        except FileExistsError:
            form.add_error(None, f"Операция {key} уже выполняется или требует проверки.")
            return _registration_response(request, form, status=409)

        # Первый запрос мог завершить COMMIT и очистить staging между
        # начальным SELECT и нашим эксклюзивным созданием файла.
        existing = DocumentRegistration.objects.filter(pk=key).first()
        if existing is not None:
            if existing.document_id is None:
                form.add_error(None, f"Операция {key} требует операторской проверки.")
                return _registration_response(request, form, status=409)
            staged.path.unlink()
            if existing.payload != payload:
                form.add_error(None, "Этот идентификатор уже использован для другой регистрации.")
                return _registration_response(request, form, status=409)
            return redirect("documents:detail", pk=existing.document_id)

        try:
            result = register_employee_original(
                actor=request.user, document=document, staged=staged,
                organization_ids=organization_ids, confirmed_duplicate_ids=confirmed,
            )
        except DuplicateOriginals as conflict:
            # Это исключение возникает до создания намерения. Только наш
            # эксклюзивно созданный staging можно удалить без риска COMMIT.
            staged.path.unlink()
            confirmation = signing.dumps(
                {"key": key.hex, "payload": payload, "ids": conflict.document_ids},
                salt=CONFIRMATION_SALT,
            )
            duplicates = Document.objects.filter(pk__in=conflict.document_ids)
            return _registration_response(
                request, form, duplicates=duplicates, confirmation=confirmation, status=409,
            )
        except ValidationError:
            # При обычном отказе до намерения разрешаем исправить форму.
            # При наличии намерения или ошибке БД не удаляем staging.
            if not DocumentRegistration.objects.filter(pk=key).exists():
                staged.path.unlink()
            raise
        return redirect("documents:detail", pk=result.pk)
    except ValidationError as error:
        form.add_error(None, error.messages)
        return _registration_response(request, form, status=400)
    except (OSError, ValueError, DatabaseError, subprocess.SubprocessError):
        logger.exception("HTTP-регистрация %s не завершена", key)
        form.add_error(
            None, f"Регистрация {key} не завершена. Повторите эту форму или обратитесь к администратору.",
        )
        return _registration_response(request, form, status=503)
