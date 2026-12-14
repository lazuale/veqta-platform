"""Внутренний протокол регистрации. Не является пользовательским API."""

import logging
from datetime import date
from pathlib import Path
from uuid import UUID

from django.core.exceptions import ValidationError
from django.db import transaction

from directories.models import Organization

from .models import Document, DocumentEvent, DocumentRegistration, OrganizationScope
from .storage import StagedFile, publish_staged_file, verify_original

logger = logging.getLogger(__name__)


def prepare_registration(
    document: Document, staged: StagedFile, organization_ids=()
) -> DocumentRegistration:
    """Фиксирует намерение до появления файла в рабочем архиве."""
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
    with transaction.atomic(durable=True):
        document.full_clean()
        if not document.direction.is_active or not document.document_type.is_active:
            raise ValidationError("Направление и вид документа должны быть активны.")
        if Organization.objects.filter(pk__in=organization_ids, is_active=True).count() != len(
            organization_ids
        ):
            raise ValidationError("Выберите действующие организации.")
        payload = {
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
            "organization_ids": organization_ids,
        }
        return DocumentRegistration.objects.create(
            pk=key, relative_path=document.relative_path, payload=payload
        )


def finish_registration(
    key: UUID, *, archive_root: Path, staging_root: Path
) -> Document:
    """Повторяемая публикация и регистрация; staging удаляется после COMMIT."""
    if not isinstance(key, UUID):
        raise TypeError("Требуется UUID регистрации.")
    if not staging_root.is_absolute():
        raise ValueError("Требуется абсолютный путь к staging.")
    staged_path = staging_root / f"{key.hex}.part"
    with transaction.atomic(durable=True):
        operation = DocumentRegistration.objects.select_for_update().get(pk=key)
        already_registered = operation.document_id is not None
        if already_registered:
            document = operation.document
        else:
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
    # При исключении COMMIT этот код не выполняется, даже если исход неизвестен.
    try:
        if staged_path.exists() or staged_path.is_symlink():
            destination = archive_root / document.relative_path
            if (
                staged_path.is_symlink()
                or destination.is_symlink()
                or not destination.samefile(staged_path)
            ):
                raise OSError("Staging не соответствует зарегистрированному оригиналу.")
            if already_registered:
                verify_original(
                    destination, StagedFile(staged_path, document.size_bytes, document.sha256)
                )
            staged_path.unlink(missing_ok=True)
    except OSError:
        logger.warning("Staging регистрации %s требует повторной очистки", key, exc_info=True)
    return document
