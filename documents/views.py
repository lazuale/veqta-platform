import hashlib
import logging
import os
import stat
import subprocess
from pathlib import Path
from urllib.parse import urlencode
from uuid import UUID, uuid4

from django.conf import settings
from django.contrib.auth.decorators import login_required, permission_required
from django.core import signing
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.paginator import Paginator
from django.db import DatabaseError, transaction
from django.forms.models import model_to_dict
from django.http import FileResponse, Http404, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods, require_safe

from .forms import (
    CONTEXT_FIELDS,
    BatchOriginalFormSet,
    DocumentFilterForm,
    DocumentLifecycleForm,
    DocumentMetadataForm,
    DocumentReclassificationForm,
    DocumentRegistrationForm,
    DocumentReplacementForm,
)
from .models import Document, DocumentMovement, DocumentRegistration
from .queries import PRIVATE_ROOTS, archive_entries, registry_documents
from .reclassification import (
    ReclassificationConflict,
    classification_snapshot,
    finish_reclassification,
    prepare_lifecycle_movement,
    prepare_reclassification,
    prepare_replacement,
)
from .registration import (
    DocumentRecoveryRequired,
    DuplicateOriginals,
    RegistrationConflict,
    batch_registration_keys,
    finish_registration,
    register_employee_original,
    registration_payload,
)
from .storage import StagedFile, archive_original_path, stage_upload, storage_roots, trash_root
from .validators import validate_archive_component


@never_cache
@login_required
@permission_required("documents.view_document", raise_exception=True)
@require_safe
def index(request, *, deleted=False):
    form = DocumentFilterForm(request.GET, can_view_tasks=request.user.has_perm("tasks.view_task"))
    documents = registry_documents(form, deleted=deleted)
    page = Paginator(documents, 25).get_page(request.GET.get("page"))
    return render(request, "documents/index.html", {
        "form": form, "page": page, "deleted": deleted,
        "registry_url": "documents:trash" if deleted else "documents:index",
    })


@never_cache
@login_required
@permission_required("documents.view_document", raise_exception=True)
@require_safe
def archive(request):
    path = request.GET.get("path", "")
    parts = path.split("/") if path else []
    try:
        if len(path) > 512 or (parts and parts[0].casefold() in PRIVATE_ROOTS):
            raise ValidationError("Недопустимый каталог.")
        for part in parts:
            validate_archive_component(part)
    except ValidationError as error:
        raise Http404("Недопустимый каталог архива.") from error

    folders, originals = archive_entries(path)
    folder_page = Paginator(folders, 25).get_page(request.GET.get("folders"))
    page = Paginator(originals, 25).get_page(request.GET.get("page"))
    if path and not (folder_page.paginator.count or page.paginator.count):
        raise Http404("Каталог зарегистрированных оригиналов не найден.")

    root_url = reverse("documents:archive")

    def folder_url(components):
        return root_url + "?" + urlencode({"path": "/".join(components)}) if components else root_url

    return render(request, "documents/archive.html", {
        "path": path,
        "breadcrumbs": [(part, folder_url(parts[:index + 1])) for index, part in enumerate(parts)],
        "parent_url": folder_url(parts[:-1]) if parts else "",
        "folder_page": folder_page,
        "folder_links": [(name, folder_url([*parts, name])) for name in folder_page],
        "page": page,
    })


@never_cache
@login_required
@permission_required("documents.view_document", raise_exception=True)
@require_safe
def detail(request, pk):
    document = get_object_or_404(
        Document.objects.select_related(
            "direction", "document_type", "registered_by", "replaced_by", "replaces"
        ).prefetch_related("organizations"),
        pk=pk,
    )
    pending = document.pending_movements().first()
    related_tasks = (
        Paginator(document.task_links.select_related("task").order_by("task_id", "role"), 25)
        .get_page(request.GET.get("tasks"))
        if request.user.has_perm("tasks.view_task") else ()
    )
    history = Paginator(document.events.select_related("actor"), 25).get_page(request.GET.get("history"))
    return render(request, "documents/detail.html", {
        "document": document, "pending": pending, "related_tasks": related_tasks,
        "history": history,
        "can_preview": bool(preview_type(document.original_filename)),
    })


PREVIEW_TYPES = {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png"}
ORIGINAL_CSP = "sandbox; default-src 'none'; frame-ancestors 'none'; form-action 'none'; base-uri 'none'"


def preview_type(filename):
    return PREVIEW_TYPES.get(Path(filename).suffix.casefold())


def verified_preview_type(file, document, path):
    """Ограниченная проверка формата, не антивирус и не декодирование."""
    content_type = preview_type(document.original_filename)
    if not content_type or content_type != preview_type(path.name):
        return None
    header = file.read(16)
    if content_type == "image/png":
        if document.size_bytes < 45 or header != b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR":
            return None
        trailer = b"\x00\x00\x00\x00IEND\xaeB\x60\x82"
    else:
        if document.size_bytes < 5 or not header.startswith(b"\xff\xd8\xff"):
            return None
        trailer = b"\xff\xd9"
    file.seek(-len(trailer), os.SEEK_END)
    matches = file.read(len(trailer)) == trailer
    file.seek(0)
    return content_type if matches else None


@never_cache
@login_required
@permission_required("documents.view_document", raise_exception=True)
@require_safe
def download(request, pk):
    # Держим блокировку только до открытия оригинала, не на время скачивания.
    # Иначе устаревший путь после перемещения может указывать на другой файл.
    try:
        with transaction.atomic():
            documents = Document.objects.select_for_update()
            if request.GET.get("historical") != "1":
                documents = documents.filter(is_deleted=False)
            document = get_object_or_404(documents, pk=pk)
            archive, _ = storage_roots()
            root = trash_root(archive) if document.is_deleted else archive
            path = archive_original_path(root, document.relative_path)
            if path.resolve(strict=True) != path or not path.is_file():
                raise ValueError("Invalid original path")
            file = path.open("rb")
            try:
                info = os.fstat(file.fileno())
                if not stat.S_ISREG(info.st_mode) or info.st_size != document.size_bytes:
                    raise ValueError("Invalid original size or type")
                preview = request.GET.get("preview") == "1"
                content_type = "application/octet-stream"
                if preview:
                    content_type = verified_preview_type(file, document, path)
                    if content_type is None:
                        file.close()
                        return HttpResponse(
                            "Просмотр этого оригинала недоступен. Используйте скачивание.",
                            status=415, content_type="text/plain; charset=utf-8",
                        )
                return FileResponse(
                    file, as_attachment=not preview,
                    filename=document.original_filename if document.is_deleted else path.name,
                    content_type=content_type,
                    headers={
                        "Content-Security-Policy": ORIGINAL_CSP,
                        "Cross-Origin-Resource-Policy": "same-origin",
                        "Referrer-Policy": "no-referrer",
                    },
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
RECLASSIFICATION_SALT = "documents.reclassification"
REPLACEMENT_SALT = "documents.replacement"
LIFECYCLE_SALT = "documents.lifecycle"
TICKET_MAX_AGE = 3600


def single_original(request):
    return set(request.FILES) == {"original"} and len(request.FILES.getlist("original")) == 1


def registration_response(request, form, *, duplicates=(), confirmation="", status=200, source=None, task=None):
    return render(request, "documents/register.html", {
        "form": form, "duplicates": duplicates, "confirmation": confirmation, "source": source, "task": task,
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
        return registration_response(request, form)

    form = DocumentRegistrationForm(request.POST, request.FILES)
    if not form.is_valid():
        return registration_response(request, form, status=400)
    if not single_original(request):
        form.add_error("original", "Выберите один оригинал.")
        return registration_response(request, form, status=400)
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
        return registration_response(request, form, status=400)

    result = submit_original(request.user, form, key)
    if result["status"] == 302:
        return redirect("documents:detail", pk=result["document_id"])
    return registration_response(
        request, form, duplicates=result.get("duplicates", ()),
        confirmation=result.get("confirmation", ""), status=result["status"],
    )


def _resume_original(existing, payload, replacement, form, *, context=None, resume=None):
    if existing.abandoned_at is not None:
        form.add_error(None, "Регистрация прекращена оператором. Откройте новую форму.")
        return {"status": 409}
    if existing.payload != payload:
        form.add_error(None, "Этот идентификатор уже использован для другой регистрации.")
        return {"status": 409}
    if resume is not None:
        result = resume(existing.pk, context)
        return {"status": 302, "document_id": result.pk}
    if replacement is None:
        result = finish_registration(existing.pk)
        return {"status": 302, "document_id": result.pk}
    movement = DocumentMovement.objects.filter(replacement_registration=existing).first()
    if (
        movement is None or movement.document_id != replacement["document_id"]
        or movement.reason != replacement["reason"] or movement.actor_id != payload["registered_by_id"]
    ):
        form.add_error(None, "Идентификатор относится к другой операции.")
        return {"status": 409}
    finish_reclassification(movement.pk)
    existing.refresh_from_db(fields=["document"])
    return {"status": 302, "document_id": existing.document_id}


def submit_original(actor, form, key, *, replacement=None, context=None, submit=None, resume=None):
    """Единственный HTTP-протокол одного оригинала, включая повтор и дубликаты."""
    data = form.cleaned_data
    original = data["original"]
    document = form.save(commit=False)
    document.registered_by = actor
    document.original_filename = original.name
    organization_ids = [organization.pk for organization in data["organizations"]]
    intent_exists = False
    try:
        _, staging = storage_roots()
        digest = hashlib.sha256()
        size = 0
        for chunk in original.chunks():
            digest.update(chunk)
            size += len(chunk)
        expected = StagedFile(staging / f"{key.hex}.part", size, digest.hexdigest())
        payload = registration_payload(document, expected, organization_ids)
        confirmed = ()
        if data["confirmation"]:
            try:
                decision = signing.loads(
                    data["confirmation"], salt=CONFIRMATION_SALT, max_age=TICKET_MAX_AGE,
                )
                if (
                    decision["key"] != key.hex or decision["payload"] != payload
                    or decision.get("replacement") != replacement
                    or decision.get("context") != context
                ):
                    raise signing.BadSignature("Wrong original or metadata")
                confirmed = tuple(decision["ids"])
            except (signing.BadSignature, KeyError, TypeError, ValueError):
                form.add_error(None, "Файл или реквизиты изменились. Начните новую регистрацию.")
                return {"status": 400}

        existing = DocumentRegistration.objects.filter(pk=key).first()
        if existing is not None:
            intent_exists = True
            return _resume_original(
                existing, payload, replacement, form, context=context, resume=resume,
            )

        try:
            staged = stage_upload(staging, original.chunks(), key=key)
        except FileExistsError:
            form.add_error(None, f"Операция {key} уже выполняется или требует проверки.")
            return {"status": 409}

        # Первый запрос мог завершить COMMIT и очистить staging между
        # начальным SELECT и нашим эксклюзивным созданием файла.
        existing = DocumentRegistration.objects.filter(pk=key).first()
        if existing is not None:
            intent_exists = True
            if existing.abandoned_at is not None:
                staged.path.unlink()
                form.add_error(None, "Регистрация прекращена оператором. Откройте новую форму.")
                return {"status": 409}
            if existing.document_id is None:
                form.add_error(None, f"Операция {key} требует операторской проверки.")
                return {"status": 409}
            staged.path.unlink()
            return _resume_original(
                existing, payload, replacement, form, context=context, resume=resume,
            )

        if staged != expected:
            staged.path.unlink()
            raise OSError("Содержимое загрузки изменилось при записи.")

        try:
            if submit is not None:
                result = submit(
                    actor=actor, document=document, staged=staged, context=context,
                    organization_ids=organization_ids, confirmed_duplicate_ids=confirmed,
                )
            elif replacement is None:
                result = register_employee_original(
                    actor=actor, document=document, staged=staged,
                    organization_ids=organization_ids, confirmed_duplicate_ids=confirmed,
                )
            else:
                movement = prepare_replacement(
                    actor=actor, metadata=document, staged=staged,
                    organization_ids=organization_ids, confirmed_duplicate_ids=confirmed,
                    **replacement,
                )
                result = finish_reclassification(movement.pk).replaced_by
        except DuplicateOriginals as conflict:
            # Это исключение возникает до создания намерения. Только наш
            # эксклюзивно созданный staging можно удалить без риска COMMIT.
            staged.path.unlink()
            confirmation = signing.dumps(
                {
                    "key": key.hex, "payload": payload, "ids": conflict.document_ids,
                    "replacement": replacement, "context": context,
                },
                salt=CONFIRMATION_SALT,
            )
            duplicates = Document.objects.filter(pk__in=conflict.document_ids)
            return {"status": 409, "duplicates": duplicates, "confirmation": confirmation}
        except (PermissionDenied, ValidationError):
            # При обычном отказе до намерения разрешаем исправить форму.
            # При наличии намерения или ошибке БД не удаляем staging.
            intent_exists = DocumentRegistration.objects.filter(pk=key).exists()
            if not intent_exists:
                staged.path.unlink()
            raise
        return {"status": 302, "document_id": result.pk}
    except (ReclassificationConflict, RegistrationConflict) as error:
        form.add_error(None, error.messages)
        return {"status": 409}
    except ValidationError as error:
        if not intent_exists:
            form.add_error(None, error.messages)
            return {"status": 400}
        logger.exception("Намерение регистрации %s требует восстановления", key)
        form.add_error(None, f"Намерение {key} принято. Завершение регистрации требует проверки.")
        return {"status": 503}
    except DocumentRecoveryRequired as error:
        logger.exception("Файловая часть регистрации %s требует проверки", key)
        form.add_error(None, str(error))
        return {"status": 503}
    except (OSError, ValueError, DatabaseError, subprocess.SubprocessError):
        logger.exception("Итог HTTP-регистрации %s требует проверки", key)
        form.add_error(
            None, f"Итог регистрации {key} не подтверждён. Повторите эту форму или обратитесь к администратору.",
        )
        return {"status": 503}


BATCH_SALT = "documents.batch"


def batch_response(request, common, originals, ticket, *, status=200, task=None):
    return render(request, "documents/register_batch.html", {
        "common": common, "originals": originals, "ticket": ticket, "task": task,
        "batch_max_files": settings.DOCUMENTS_MAX_BATCH_FILES,
        "batch_max_mib": settings.DOCUMENTS_MAX_BATCH_BYTES // 1024**2,
        "original_max_mib": settings.DOCUMENTS_MAX_ORIGINAL_BYTES // 1024**2,
    }, status=status)


@never_cache
@login_required
@permission_required(("documents.view_document", "documents.add_document"), raise_exception=True)
@require_http_methods(["GET", "POST"])
def register_batch(request):
    if request.method == "GET":
        ticket = signing.dumps(
            {"actor": request.user.pk, "key": uuid4().hex}, salt=BATCH_SALT,
        )
        return batch_response(request, DocumentMetadataForm(), BatchOriginalFormSet(), ticket)

    ticket = request.POST.get("batch_ticket", "")
    common = DocumentMetadataForm(request.POST)
    originals = BatchOriginalFormSet(request.POST, request.FILES)
    if not common.is_valid() or not originals.is_valid():
        return batch_response(request, common, originals, ticket, status=400)
    try:
        batch = signing.loads(ticket, salt=BATCH_SALT, max_age=TICKET_MAX_AGE)
        if batch["actor"] != request.user.pk:
            raise signing.BadSignature("Wrong actor")
        batch_key = UUID(batch["key"])
    except (signing.BadSignature, KeyError, TypeError, ValueError):
        common.add_error(None, "Форма устарела. Откройте новую регистрацию группы.")
        return batch_response(request, common, originals, ticket, status=400)

    return process_batch(request, common, originals, ticket, batch_key)


def process_batch(
    request, common, originals, ticket, batch_key, *, task=None, context=None, submit=None, resume=None,
):
    """Общий пакетный сценарий после проверки формы и подписанного билета."""
    def respond(status):
        return batch_response(request, common, originals, ticket, status=status, task=task)

    selected = []
    for index, row in enumerate(originals):
        original = row.cleaned_data.get("original")
        if len(request.FILES.getlist(row.add_prefix("original"))) > 1:
            row.add_error("original", "В каждой позиции допустим один файл.")
            return respond(400)
        if original:
            selected.append((index, row, original))
    if set(request.FILES) != {row.add_prefix("original") for _, row, _ in selected}:
        common.add_error(None, "Файлы допустимы только в выбранных позициях группы.")
        return respond(400)
    if (
        not selected or len(selected) > settings.DOCUMENTS_MAX_BATCH_FILES
        or sum(original.size for _, _, original in selected) > settings.DOCUMENTS_MAX_BATCH_BYTES
    ):
        common.add_error(None, "Выберите файлы в пределах количества и суммарного размера группы.")
        return respond(400)

    keys = batch_registration_keys(batch_key)
    prepared = []
    # Проверяем все выбранные реквизиты до первой записи.
    for index, row, original in selected:
        data = request.POST.copy()
        for name in ("title", "document_type"):
            if row.cleaned_data.get(name):
                data.setlist(name, request.POST.getlist(row.add_prefix(name)))
        if row.cleaned_data.get("separate_context"):
            for name in CONTEXT_FIELDS:
                data.setlist(name, request.POST.getlist(row.add_prefix(name)))
        data["registration_key"] = ticket
        data["confirmation"] = row.cleaned_data.get("confirmation", "")
        form = DocumentRegistrationForm(data, {"original": original})
        if not form.is_valid():
            for field, errors in form.errors.items():
                label = form.fields[field].label if field in form.fields else ""
                row.add_error(None, [f"{label or ''}: {error}" for error in errors])
        prepared.append((row, form, keys[index]))
    if any(row.errors for row, _, _ in prepared):
        return respond(400)

    # Пустые позиции могут уже быть зарегистрированы при предыдущем POST.
    for index, row in enumerate(originals):
        if not row.cleaned_data.get("original"):
            existing = DocumentRegistration.objects.filter(
                pk=keys[index], document__isnull=False,
                payload__registered_by_id=request.user.pk,
            ).first()
            if existing is not None:
                row.result = {"status": 302, "document_id": existing.document_id}

    status = 200
    for row, form, key in prepared:
        row.result = submit_original(
            request.user, form, key, context=context, submit=submit, resume=resume,
        )
        if row.result["status"] != 302:
            status = max(status, row.result["status"])
            for errors in form.errors.values():
                row.add_error(None, list(errors))
    return respond(status)


def _movement_failure(form, error, *, operation, document_id):
    if isinstance(error, ValidationError) and operation is None:
        form.add_error(None, error.messages)
        return 400
    logger.exception("Операция с оригиналом документа %s требует проверки", document_id)
    if isinstance(error, DocumentRecoveryRequired):
        message = str(error)
    elif operation is not None:
        message = f"Итог операции {operation.pk} не подтверждён. Обратитесь к администратору."
    else:
        message = "Изменение не подтверждено. Проверьте карточку документа или обратитесь к администратору."
    form.add_error(None, message)
    return 503


@never_cache
@login_required
@permission_required(("documents.view_document", "documents.change_document"), raise_exception=True)
@require_http_methods(["GET", "POST"])
def reclassify(request, pk):
    document = get_object_or_404(
        Document.objects.select_related("direction", "document_type").prefetch_related("organizations"),
        pk=pk,
    )
    if request.method == "GET":
        if document.is_deleted or document.pending_movements().exists():
            return redirect("documents:detail", pk=pk)
        version = signing.dumps(
            {"actor": request.user.pk, "document": pk, "snapshot": classification_snapshot(document)},
            salt=RECLASSIFICATION_SALT,
        )
        form = DocumentReclassificationForm(instance=document, initial={"version": version})
        return render(request, "documents/reclassify.html", {"document": document, "form": form})

    form = DocumentReclassificationForm(request.POST)

    def rejected(status):
        return render(request, "documents/reclassify.html", {
            "document": document, "form": form,
        }, status=status)

    if not form.is_valid():
        return rejected(400)
    try:
        version = signing.loads(
            form.cleaned_data["version"], salt=RECLASSIFICATION_SALT, max_age=TICKET_MAX_AGE,
        )
        if version["actor"] != request.user.pk or version["document"] != pk:
            raise signing.BadSignature("Wrong document or actor")
        expected = version["snapshot"]
    except (signing.BadSignature, KeyError, TypeError, ValueError):
        form.add_error(None, "Форма устарела. Откройте актуальную карточку.")
        return rejected(400)

    operation = None
    try:
        operation = prepare_reclassification(
            actor=request.user, document_id=pk, metadata=form.save(commit=False),
            organization_ids=[org.pk for org in form.cleaned_data["organizations"]],
            expected_snapshot=expected,
        )
        finish_reclassification(operation.pk)
    except ReclassificationConflict as error:
        form.add_error(None, error.messages)
        return rejected(409)
    except (ValidationError, OSError, ValueError, DatabaseError, subprocess.SubprocessError) as error:
        return rejected(_movement_failure(form, error, operation=operation, document_id=pk))
    return redirect("documents:detail", pk=pk)


@never_cache
@login_required
@permission_required(("documents.view_document", "documents.change_document"), raise_exception=True)
@require_http_methods(["GET", "POST"])
def lifecycle(request, pk, *, kind):
    document = get_object_or_404(
        Document.objects.prefetch_related("organizations"), pk=pk,
    )
    deleting = kind == DocumentMovement.Kind.DELETED
    if request.method == "GET":
        if (
            document.is_deleted == deleting or document.pending_movements().exists()
        ):
            return redirect("documents:detail", pk=pk)
        version = signing.dumps(
            {
                "actor": request.user.pk, "document": pk, "kind": kind,
                "snapshot": classification_snapshot(document),
            },
            salt=LIFECYCLE_SALT,
        )
        form = DocumentLifecycleForm(initial={"version": version})
    else:
        form = DocumentLifecycleForm(request.POST)

    def response(status=200):
        return render(request, "documents/lifecycle.html", {
            "document": document, "form": form, "deleting": deleting,
        }, status=status)

    if request.method == "GET":
        return response()
    if not form.is_valid():
        return response(400)
    try:
        version = signing.loads(
            form.cleaned_data["version"], salt=LIFECYCLE_SALT, max_age=TICKET_MAX_AGE,
        )
        if (
            version["actor"] != request.user.pk or version["document"] != pk
            or version["kind"] != kind
        ):
            raise signing.BadSignature("Wrong document, actor or action")
        expected = version["snapshot"]
    except (signing.BadSignature, KeyError, TypeError, ValueError):
        form.add_error(None, "Форма устарела. Откройте актуальную карточку.")
        return response(400)

    operation = None
    try:
        operation = prepare_lifecycle_movement(
            actor=request.user, document_id=pk, kind=kind,
            reason=form.cleaned_data["reason"], expected_snapshot=expected,
        )
        finish_reclassification(operation.pk)
    except ReclassificationConflict as error:
        form.add_error(None, error.messages)
        return response(409)
    except (ValidationError, OSError, ValueError, DatabaseError, subprocess.SubprocessError) as error:
        return response(_movement_failure(form, error, operation=operation, document_id=pk))
    return redirect("documents:detail", pk=pk)


@never_cache
@login_required
@permission_required(
    ("documents.view_document", "documents.add_document", "documents.change_document"), raise_exception=True,
)
@require_http_methods(["GET", "POST"])
def replace_original(request, pk):
    source = get_object_or_404(
        Document.objects.prefetch_related("organizations"), pk=pk,
    )
    if request.method == "GET":
        if source.is_deleted or source.replaced_by_id or source.pending_movements().exists():
            return redirect("documents:detail", pk=pk)
        ticket = signing.dumps(
            {
                "actor": request.user.pk, "document": pk, "key": uuid4().hex,
                "snapshot": classification_snapshot(source),
            },
            salt=REPLACEMENT_SALT,
        )
        initial = model_to_dict(source, fields=DocumentMetadataForm.Meta.fields)
        form = DocumentReplacementForm(initial={**initial, "registration_key": ticket})
        return registration_response(request, form, source=source)

    form = DocumentReplacementForm(request.POST, request.FILES)
    if not form.is_valid():
        return registration_response(request, form, source=source, status=400)
    if not single_original(request):
        form.add_error("original", "Выберите один исправленный оригинал.")
        return registration_response(request, form, source=source, status=400)
    try:
        ticket = signing.loads(
            form.cleaned_data["registration_key"], salt=REPLACEMENT_SALT, max_age=TICKET_MAX_AGE,
        )
        if ticket["actor"] != request.user.pk or ticket["document"] != pk:
            raise signing.BadSignature("Wrong document or actor")
        key = UUID(ticket["key"])
        replacement = {
            "document_id": pk, "reason": form.cleaned_data["reason"],
            "expected_snapshot": ticket["snapshot"],
        }
    except (signing.BadSignature, KeyError, TypeError, ValueError):
        form.add_error(None, "Форма устарела. Откройте актуальную карточку.")
        return registration_response(request, form, source=source, status=400)

    result = submit_original(request.user, form, key, replacement=replacement)
    if result["status"] == 302:
        return redirect("documents:detail", pk=result["document_id"])
    return registration_response(
        request, form, source=source, duplicates=result.get("duplicates", ()),
        confirmation=result.get("confirmation", ""), status=result["status"],
    )
