"""Внутренний протокол регистрации. Не является пользовательским API."""

import logging
import stat
import unicodedata
from datetime import date
from pathlib import Path
from uuid import UUID

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import DatabaseError, connection, transaction
from django.db.models import Q, Value
from django.db.models.functions import Lower
from django.utils import timezone

from directories.models import Organization

from .models import (
    ArchivePolicy,
    Document,
    DocumentEvent,
    DocumentMovement,
    DocumentRegistration,
    OrganizationScope,
)
from .naming import build_archive_path
from .storage import (
    StagedFile,
    archive_original_path,
    archive_path_if_parent_exists,
    prepare_archive_directory,
    publish_staged_file,
    storage_roots,
    trash_root,
    verify_archive_original,
    verify_original,
)

logger = logging.getLogger(__name__)


class RegistrationConflict(ValidationError):
    """Контекст регистрации изменился."""


class DocumentRecoveryRequired(OSError):
    """Изменение зафиксировано, файловая часть требует проверки."""


class DuplicateOriginals(ValidationError):
    """Точное множество существующих оригиналов для решения сотрудника."""

    def __init__(self, document_ids):
        self.document_ids = tuple(document_ids)
        super().__init__("Найдены оригиналы с таким же SHA-256. Выберите существующий или подтвердите новый.")


def _check_duplicates(sha256: str, confirmed_ids: tuple[int, ...]) -> None:
    # Не уникальность хеша: сериализация принятия решения по одинаковым
    # байтам, в том числе в разных направлениях. Блокировка до COMMIT.
    lock_key = int.from_bytes(bytes.fromhex(sha256)[:8], "big", signed=True)
    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_advisory_xact_lock(%s::bigint)", [lock_key])
    # Сначала pending, потом Document: завершение переносит намерение
    # в зарегистрированный документ атомарно.
    if DocumentRegistration.objects.filter(
        document__isnull=True, abandoned_at__isnull=True, payload__sha256=sha256,
    ).exists():
        raise ValidationError(
            "Оригинал с таким SHA-256 ещё регистрируется. Повторите после завершения или восстановления."
        )
    matches = tuple(
        Document.objects.filter(sha256=sha256).order_by("pk").values_list("pk", flat=True)
    )
    if matches != confirmed_ids:
        raise DuplicateOriginals(matches)


def active_document_actor(actor, *permissions):
    """Актуальные штатные права при принятии нового намерения."""
    if not actor.is_authenticated:
        raise PermissionDenied
    current = get_user_model().objects.filter(pk=actor.pk, is_active=True).first()
    if current is None or not current.has_perms(permissions):
        raise PermissionDenied
    return current


def register_employee_original(
    *, actor, document: Document, staged: StagedFile,
    organization_ids=(), confirmed_duplicate_ids=(),
) -> Document:
    """Регистрация сотрудником; staging и реквизиты подготовлены сервером."""
    archive, staging = storage_roots()
    if staged.path.parent != staging or staged.path.is_symlink() or not staged.path.is_file():
        raise ValueError("Оригинал должен находиться в штатном staging.")
    verify_original(staged.path, staged)
    with transaction.atomic(durable=True):
        document.registered_by = active_document_actor(
            actor, "documents.view_document", "documents.add_document",
        )
        operation = _prepare_registration(
            document, staged, organization_ids, archive_root=archive,
            confirmed_duplicates=tuple(sorted(set(confirmed_duplicate_ids))),
        )
    return finish_registration(operation.pk, archive_root=archive, staging_root=staging)


def _path_taken(relative_path: str, archive_root: Path) -> bool:
    # Проверяем pending до Document: переход между ними атомарный.
    path = Lower(Value(relative_path))
    if DocumentMovement.objects.filter(completed=False).alias(
        source_ci=Lower("source_path"), target_ci=Lower("target_path"),
    ).filter(Q(source_ci=path) | Q(target_ci=path)).exists():
        return True
    if DocumentRegistration.objects.filter(document__isnull=True, abandoned_at__isnull=True).alias(
        path_ci=Lower("relative_path")
    ).filter(path_ci=path).exists():
        return True
    if Document.objects.alias(path_ci=Lower("relative_path")).filter(path_ci=path).exists():
        return True
    try:
        (archive_root / relative_path).lstat()
    except FileNotFoundError:
        return False
    return True


def _reserve_path(document, key, organizations, archive_root, *, current_path=None):
    # Один административный каталог на направление; конкурентные регистрации
    # в нём сериализуются штатной блокировкой строки политики.
    try:
        policy = ArchivePolicy.objects.select_for_update().get(direction_id=document.direction_id)
    except ArchivePolicy.DoesNotExist as error:
        raise ValidationError("Не настроено архивное размещение направления.") from error
    names = [organization.name for organization in organizations]
    if len(names) == 1:
        target = unicodedata.normalize("NFC", names[0]).casefold()
        if sum(
            unicodedata.normalize("NFC", name).casefold() == target
            for name in Organization.objects.values_list("name", flat=True).iterator()
        ) != 1:
            raise ValidationError("Неоднозначное название организации в архиве.")
    for suffix in (None, key):
        relative = build_archive_path(
            document, names, direction_folder=policy.folder, monthly=policy.monthly,
            unc_root=settings.DOCUMENTS_UNC_ROOT, collision_key=suffix,
        )
        prepare_archive_directory(archive_root, relative)
        if relative == current_path or not _path_taken(relative, archive_root):
            return relative
    raise ValidationError("Не удалось зарезервировать имя оригинала.")


def prepare_archive_registration(
    document: Document, staged: StagedFile, organization_ids=()
) -> DocumentRegistration:
    """Вход прикладной регистрации: путь определяет сервер, не сотрудник."""
    archive, staging = storage_roots()
    if staged.path.parent != staging:
        raise ValueError("Оригинал должен находиться в штатном staging.")
    return prepare_registration(
        document, staged, organization_ids, archive_root=archive,
    )


def registration_payload(document: Document, staged: StagedFile, organization_ids) -> dict:
    """Единый снимок реквизитов для намерения и проверки повтора."""
    return {
        "title": document.title,
        "document_type_id": document.document_type_id,
        "direction_id": document.direction_id,
        "organization_scope": document.organization_scope,
        "document_date": document.document_date.isoformat() if document.document_date else None,
        "period_start": document.period_start.isoformat() if document.period_start else None,
        "period_end": document.period_end.isoformat() if document.period_end else None,
        "registered_by_id": document.registered_by_id,
        "original_filename": document.original_filename,
        "size_bytes": staged.size_bytes,
        "sha256": staged.sha256,
        "organization_ids": sorted(set(organization_ids)),
    }


def prepare_registration(
    document: Document, staged: StagedFile, organization_ids=(), *,
    archive_root: Path | None = None,
    confirmed_duplicates: tuple[int, ...] | None = None,
) -> DocumentRegistration:
    """Фиксирует намерение до появления файла в рабочем архиве."""
    with transaction.atomic(durable=True):
        return _prepare_registration(
            document, staged, organization_ids, archive_root=archive_root,
            confirmed_duplicates=confirmed_duplicates,
        )


def _prepare_registration(
    document, staged, organization_ids, *, archive_root, confirmed_duplicates,
):
    """Внутри уже открытой транзакции намерения."""
    if not document._state.adding or document.pk is not None:
        raise ValueError("Требуется новый документ.")
    key = UUID(staged.path.stem)
    if staged.path.name != f"{key.hex}.part":
        raise ValueError("Недопустимый идентификатор staging.")
    organization_ids = sorted(set(organization_ids))
    if bool(organization_ids) != (document.organization_scope == OrganizationScope.ORGANIZATIONS):
        raise ValidationError("Принадлежность документа не соответствует организациям.")

    document.size_bytes = staged.size_bytes
    document.sha256 = staged.sha256
    if not document.direction.is_active or not document.document_type.is_active:
        raise ValidationError("Направление и вид документа должны быть активны.")
    organizations = list(Organization.objects.filter(pk__in=organization_ids, is_active=True))
    if len(organizations) != len(organization_ids):
        raise ValidationError("Выберите действующие организации.")
    if confirmed_duplicates is not None:
        _check_duplicates(staged.sha256, confirmed_duplicates)
    if archive_root is not None:
        document.relative_path = _reserve_path(document, key, organizations, archive_root)
    document.full_clean()
    payload = registration_payload(document, staged, organization_ids)
    return DocumentRegistration.objects.create(
        pk=key, relative_path=document.relative_path, payload=payload
    )


def finish_registration(
    key: UUID, *, archive_root: Path, staging_root: Path, require_cleanup=False,
) -> Document:
    """Повторяемая публикация и регистрация; staging удаляется после COMMIT."""
    if not isinstance(key, UUID):
        raise TypeError("Требуется UUID регистрации.")
    if not staging_root.is_absolute():
        raise ValueError("Требуется абсолютный путь к staging.")
    staged_path = staging_root / f"{key.hex}.part"
    with transaction.atomic(durable=True):
        operation = DocumentRegistration.objects.select_for_update().get(pk=key)
        if hasattr(operation, "task_intent"):
            raise ValidationError("Завершите регистрацию через task_document_registrations --resume UUID.")
        if DocumentMovement.objects.filter(replacement_registration=operation).exists():
            # Связанный оригинал нельзя зарегистрировать отдельно от замены.
            raise ValidationError("Завершите связанную операцию перемещения оригинала.")
        already_registered = operation.document_id is not None
        if already_registered:
            document = operation.document
        else:
            document = _publish_registration(operation, archive_root, staging_root)
    _cleanup_registration(
        document, staged_path, archive_root, already_registered=already_registered,
        require_cleanup=require_cleanup,
    )
    return document


def abandon_registration(key, reason, *, archive_root, staging_root):
    """Операторский отказ от обычной регистрации без сохранившихся файлов."""
    with transaction.atomic(durable=True):
        operation = DocumentRegistration.objects.select_for_update().get(pk=key)
        if hasattr(operation, "task_intent"):
            raise RegistrationConflict("Используйте task_document_registrations --abandon UUID.")
        _abandon_registration(operation, reason, archive_root, staging_root)


def _abandon_registration(operation, reason, archive_root, staging_root, *, replacement=None):
    """Только под блокировкой намерения; не удаляет и не перемещает файлы."""
    reason = reason.strip()
    if not reason or len(reason) > 2000:
        raise ValidationError("Укажите причину отказа (до 2000 символов).")
    if operation.document_id is not None or DocumentMovement.objects.filter(
        replacement_registration=operation,
    ).exclude(pk=replacement).exists():
        raise RegistrationConflict("Проведённую регистрацию или связанную замену нельзя отменить.")
    if operation.abandoned_at is not None:
        if operation.abandon_reason != reason:
            raise RegistrationConflict("Отказ уже зафиксирован с другой причиной.")
        return
    staged_path = archive_original_path(staging_root, f"{operation.pk.hex}.part")
    destination = archive_path_if_parent_exists(archive_root, operation.relative_path)
    for path in (staged_path, destination):
        if path is None:
            continue
        try:
            path.lstat()
        except FileNotFoundError:
            continue
        raise RegistrationConflict("Файл существует. Сначала сохраните и проверьте его; отказ запрещён.")
    operation.abandoned_at = timezone.now()
    operation.abandon_reason = reason
    operation.save(update_fields=["abandoned_at", "abandon_reason"])


def _publish_registration(operation, archive_root, staging_root):
    """Публикация нового документа внутри транзакции вызывающего сервиса."""
    if operation.abandoned_at is not None:
        raise RegistrationConflict("Регистрация прекращена оператором. Откройте новую форму.")
    staged_path = staging_root / f"{operation.pk.hex}.part"
    fields = operation.payload.copy()
    organization_ids = fields.pop("organization_ids")
    for name in ("document_date", "period_start", "period_end"):
        if fields[name] is not None:
            fields[name] = date.fromisoformat(fields[name])
    document = Document(relative_path=operation.relative_path, **fields)
    document.full_clean()
    staged = StagedFile(staged_path, document.size_bytes, document.sha256)
    publish_staged_file(staged, archive_root, operation.relative_path, resume=True)
    document.save(force_insert=True)
    document.organizations.set(organization_ids)
    DocumentEvent.objects.create(
        document=document, actor_id=document.registered_by_id,
        kind=DocumentEvent.Kind.REGISTERED,
    )
    operation.document = document
    operation.save(update_fields=["document"])
    return document


def _cleanup_registration(document, staged_path, archive_root, *, already_registered, require_cleanup=False):
    # При исключении COMMIT этот код не выполняется, даже если исход неизвестен.
    metadata = StagedFile(staged_path, document.size_bytes, document.sha256)
    recovery = "staging требует проверки"
    try:
        staged_path = archive_original_path(staged_path.parent, staged_path.name)
        try:
            staged_info = staged_path.lstat()
        except FileNotFoundError:
            if require_cleanup:
                recovery = "staging отсутствует, а оригинал не подтверждён"
                # После регистрации документ мог изменить каталог или оказаться в корзине.
                with transaction.atomic():
                    current = Document.objects.select_for_update().get(pk=document.pk)
                    root = trash_root(archive_root) if current.is_deleted else archive_root
                    verify_archive_original(root, current.relative_path, metadata)
            return
        destination = archive_original_path(archive_root, document.relative_path)
        if (
            not stat.S_ISREG(staged_info.st_mode)
            or not stat.S_ISREG(destination.lstat().st_mode)
            or not destination.samefile(staged_path)
        ):
            raise OSError("Staging не соответствует зарегистрированному оригиналу.")
        if already_registered:
            verify_original(destination, metadata)
        staged_path.unlink(missing_ok=True)
        if require_cleanup:
            try:
                staged_path.lstat()
            except FileNotFoundError:
                return
            raise OSError("Staging всё ещё существует.")
    except (OSError, ValueError, ValidationError, DatabaseError) as error:
        if require_cleanup:
            raise DocumentRecoveryRequired(f"Документ {document.pk} зарегистрирован, но {recovery}.") from error
        logger.warning("Staging регистрации %s требует повторной очистки", staged_path.stem, exc_info=True)
