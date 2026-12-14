"""Исправление классификации; не создаёт новый Document или оригинал."""

from datetime import date
from uuid import uuid4

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction

from directories.models import Organization

from .models import (
    Document,
    DocumentEvent,
    DocumentReclassification,
    DocumentRegistration,
    OrganizationScope,
)
from .registration import _reserve_path
from .storage import (
    StagedFile,
    link_archive_original,
    remove_previous_archive_link,
    storage_roots,
)

FIELDS = (
    "title", "document_type_id", "direction_id", "organization_scope",
    "document_date", "period_start", "period_end",
)
DATES = ("document_date", "period_start", "period_end")


class ReclassificationConflict(ValidationError):
    """Текущее состояние документа не допускает эту команду."""


def _snapshot(document):
    values = {name: getattr(document, name) for name in FIELDS}
    for name in DATES:
        if values[name] is not None:
            values[name] = values[name].isoformat()
    values["organization_ids"] = sorted(organization.pk for organization in document.organizations.all())
    return values


def classification_snapshot(document):
    """Снимок исходных реквизитов и фактического пути для защиты формы."""
    return {**_snapshot(document), "relative_path": document.relative_path}


def _assign(document, payload):
    for name in FIELDS:
        value = payload[name]
        if name in DATES and value is not None:
            value = date.fromisoformat(value)
        setattr(document, name, value)


def prepare_reclassification(
    *, actor, document_id, metadata: Document, organization_ids=(), expected_snapshot=None,
):
    """metadata — только проверенные предметные реквизиты; оригинал берём из БД."""
    if not actor.is_active or not actor.has_perms(("documents.view_document", "documents.change_document")):
        raise PermissionDenied
    archive, staging = storage_roots()
    organization_ids = sorted(set(organization_ids))
    with transaction.atomic(durable=True):
        document = Document.objects.select_for_update().get(pk=document_id)
        if DocumentReclassification.objects.filter(document=document, completed=False).exists():
            raise ReclassificationConflict("Предыдущее изменение классификации ещё не завершено.")
        if expected_snapshot is not None and classification_snapshot(document) != expected_snapshot:
            raise ReclassificationConflict("Документ уже изменён. Откройте актуальную карточку.")
        registration = DocumentRegistration.objects.filter(document=document).first()
        if registration is not None:
            staged = staging / f"{registration.pk.hex}.part"
            if staged.exists() or staged.is_symlink():
                raise ValidationError("Сначала завершите очистку первоначальной регистрации.")
        before = _snapshot(document)
        source = document.relative_path
        for name in FIELDS:
            setattr(document, name, getattr(metadata, name))
        if not document.direction.is_active or not document.document_type.is_active:
            raise ValidationError("Направление и вид документа должны быть активны.")
        organizations = list(Organization.objects.filter(pk__in=organization_ids, is_active=True))
        if len(organizations) != len(organization_ids) or (
            bool(organization_ids) != (document.organization_scope == OrganizationScope.ORGANIZATIONS)
        ):
            raise ValidationError("Укажите действующие организации или общую принадлежность.")
        payload = _snapshot(document)
        payload["organization_ids"] = organization_ids
        if before == payload:
            raise ValidationError("Реквизиты документа не изменились.")
        key = uuid4()
        document.relative_path = _reserve_path(
            document, key, organizations, archive, current_path=source,
        )
        document.full_clean()
        return DocumentReclassification.objects.create(
            pk=key, document_id=document.pk, actor=actor, source_path=source,
            target_path=document.relative_path, payload=payload,
        )


def finish_reclassification(key):
    """Повторяемое изменение реквизитов и отдельная очистка старой ссылки."""
    archive, _ = storage_roots()
    document_id = DocumentReclassification.objects.values_list("document_id", flat=True).get(pk=key)
    with transaction.atomic(durable=True):
        document = Document.objects.select_for_update().get(pk=document_id)
        operation = DocumentReclassification.objects.select_for_update().get(pk=key)
        if operation.completed:
            return document
        if not operation.applied:
            if document.relative_path != operation.source_path:
                raise ValidationError("Исходный путь изменился после резервирования.")
            before = _snapshot(document)
            _assign(document, operation.payload)
            document.relative_path = operation.target_path
            document.full_clean()
            metadata = StagedFile(archive / operation.source_path, document.size_bytes, document.sha256)
            link_archive_original(archive, operation.source_path, operation.target_path, metadata)
            document.save(update_fields=[*FIELDS, "relative_path"])
            document.organizations.set(operation.payload["organization_ids"])
            DocumentEvent.objects.create(
                document=document, actor=operation.actor, kind=DocumentEvent.Kind.RECLASSIFIED,
                details={
                    "operation": str(key),
                    "before": {**before, "relative_path": operation.source_path},
                    "after": {**operation.payload, "relative_path": operation.target_path},
                },
            )
            operation.applied = True
            operation.save(update_fields=["applied"])

    # Только после подтверждённого COMMIT. При ошибке операция остаётся
    # активной и резервирует оба пути до операторского повтора.
    with transaction.atomic(durable=True):
        document = Document.objects.select_for_update().get(pk=document_id)
        operation = DocumentReclassification.objects.select_for_update().get(pk=key)
        if not operation.completed:
            if not operation.applied or document.relative_path != operation.target_path:
                raise ValidationError("Новый путь не подтверждён в PostgreSQL.")
            metadata = StagedFile(archive / operation.target_path, document.size_bytes, document.sha256)
            remove_previous_archive_link(archive, operation.source_path, operation.target_path, metadata)
            operation.completed = True
            operation.save(update_fields=["completed"])
    return document
