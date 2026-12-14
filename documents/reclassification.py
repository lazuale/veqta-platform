"""Изменение классификации, обратимое удаление и восстановление оригиналов."""

from datetime import date
from uuid import uuid4

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction

from directories.models import Organization

from .models import (
    Document,
    DocumentEvent,
    DocumentMovement,
    DocumentRegistration,
    OrganizationScope,
)
from .registration import _path_taken, _reserve_path
from .storage import (
    StagedFile,
    link_archive_original,
    remove_previous_archive_link,
    storage_roots,
    trash_root,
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
    return {
        **_snapshot(document), "relative_path": document.relative_path,
        "is_deleted": document.is_deleted,
        "last_event": document.events.order_by("-pk").values_list("pk", flat=True).first(),
    }


def _assign(document, payload):
    for name in FIELDS:
        value = payload[name]
        if name in DATES and value is not None:
            value = date.fromisoformat(value)
        setattr(document, name, value)


def _check_movement(document, staging, expected_snapshot):
    if DocumentMovement.objects.filter(document=document, completed=False).exists():
        raise ReclassificationConflict("Предыдущее перемещение оригинала ещё не завершено.")
    if expected_snapshot is not None and classification_snapshot(document) != expected_snapshot:
        raise ReclassificationConflict("Документ уже изменён. Откройте актуальную карточку.")
    registration = DocumentRegistration.objects.filter(document=document).first()
    if registration is not None:
        staged = staging / f"{registration.pk.hex}.part"
        if staged.exists() or staged.is_symlink():
            raise ValidationError("Сначала завершите очистку первоначальной регистрации.")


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
        _check_movement(document, staging, expected_snapshot)
        if document.is_deleted:
            raise ReclassificationConflict("Сначала восстановите удалённый документ.")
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
        return DocumentMovement.objects.create(
            pk=key, document_id=document.pk, actor=actor, source_path=source,
            target_path=document.relative_path, payload=payload,
        )


def prepare_lifecycle_movement(*, actor, document_id, kind, reason, expected_snapshot=None):
    """Только обратимое удаление и восстановление; без изменения реквизитов."""
    if not actor.is_active or not actor.has_perms(("documents.view_document", "documents.change_document")):
        raise PermissionDenied
    if kind not in (DocumentMovement.Kind.DELETED, DocumentMovement.Kind.RESTORED):
        raise ValidationError("Недопустимое действие с документом.")
    reason = reason.strip()
    if not reason or len(reason) > 2000:
        raise ValidationError("Укажите причину (до 2000 символов).")
    archive, staging = storage_roots()
    trash = trash_root(archive)
    with transaction.atomic(durable=True):
        document = Document.objects.select_for_update().get(pk=document_id)
        _check_movement(document, staging, expected_snapshot)
        deleting = kind == DocumentMovement.Kind.DELETED
        if document.is_deleted == deleting:
            raise ReclassificationConflict("Документ уже находится в запрошенном состоянии.")
        source = document.relative_path
        key = uuid4()
        payload = _snapshot(document)
        if deleting:
            target = f"{key.hex}.original"
            if _path_taken(target, trash):
                raise ValidationError("Не удалось зарезервировать служебный путь.")
        else:
            target = _reserve_path(document, key, list(document.organizations.all()), archive)
        document.relative_path = target
        document.is_deleted = deleting
        document.full_clean()
        return DocumentMovement.objects.create(
            pk=key, document_id=document.pk, actor=actor, kind=kind, reason=reason,
            source_path=source, target_path=target, payload=payload,
        )


def _movement_roots(operation, archive):
    if operation.source_deleted:
        return trash_root(archive), archive
    if operation.target_deleted:
        return archive, trash_root(archive)
    return archive, archive


def finish_reclassification(key):
    """Единое завершение перемещения и отдельная очистка старой ссылки."""
    archive, _ = storage_roots()
    document_id = DocumentMovement.objects.values_list("document_id", flat=True).get(pk=key)
    with transaction.atomic(durable=True):
        document = Document.objects.select_for_update().get(pk=document_id)
        operation = DocumentMovement.objects.select_for_update().get(pk=key)
        if operation.completed:
            return document
        if not operation.applied:
            if document.relative_path != operation.source_path or document.is_deleted != operation.source_deleted:
                raise ValidationError("Исходный путь изменился после резервирования.")
            before = {**_snapshot(document), "is_deleted": document.is_deleted}
            _assign(document, operation.payload)
            document.is_deleted = operation.target_deleted
            document.relative_path = operation.target_path
            document.full_clean()
            source_root, target_root = _movement_roots(operation, archive)
            metadata = StagedFile(source_root / operation.source_path, document.size_bytes, document.sha256)
            link_archive_original(
                source_root, operation.source_path, operation.target_path, metadata, target_root=target_root,
            )
            document.save(update_fields=[*FIELDS, "relative_path", "is_deleted"])
            document.organizations.set(operation.payload["organization_ids"])
            DocumentEvent.objects.create(
                document=document, actor=operation.actor, kind=operation.kind, text=operation.reason,
                details={
                    "operation": str(key),
                    "before": {**before, "relative_path": operation.source_path},
                    "after": {
                        **operation.payload, "relative_path": operation.target_path,
                        "is_deleted": operation.target_deleted,
                    },
                },
            )
            operation.applied = True
            operation.save(update_fields=["applied"])

    # Только после подтверждённого COMMIT. При ошибке операция остаётся
    # активной и резервирует оба пути до операторского повтора.
    with transaction.atomic(durable=True):
        document = Document.objects.select_for_update().get(pk=document_id)
        operation = DocumentMovement.objects.select_for_update().get(pk=key)
        if not operation.completed:
            if (
                not operation.applied or document.relative_path != operation.target_path
                or document.is_deleted != operation.target_deleted
            ):
                raise ValidationError("Новый путь не подтверждён в PostgreSQL.")
            source_root, target_root = _movement_roots(operation, archive)
            metadata = StagedFile(target_root / operation.target_path, document.size_bytes, document.sha256)
            remove_previous_archive_link(
                source_root, operation.source_path, operation.target_path, metadata, target_root=target_root,
            )
            operation.completed = True
            operation.save(update_fields=["completed"])
    return document
