"""Изменение классификации, обратимое удаление и восстановление оригиналов."""

from datetime import date
from uuid import UUID, uuid4

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import DatabaseError, transaction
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
from .naming import replaced_archive_path
from .registration import (
    DocumentRecoveryRequired,
    _abandon_registration,
    _check_duplicates,
    _cleanup_registration,
    _path_taken,
    _prepare_registration,
    _publish_registration,
    _reserve_path,
    active_document_actor,
)
from .storage import (
    StagedFile,
    link_archive_original,
    remove_previous_archive_link,
    storage_roots,
    trash_root,
    verify_original,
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
        "is_deleted": document.is_deleted, "replaced_by_id": document.replaced_by_id,
        "last_event": document.events.order_by("-pk").values_list("pk", flat=True).first(),
    }


def _assign(document, payload):
    for name in FIELDS:
        value = payload[name]
        if name in DATES and value is not None:
            value = date.fromisoformat(value)
        setattr(document, name, value)


def pending_movements(document):
    return document.pending_movements()


def _check_movement(document, staging, expected_snapshot):
    if pending_movements(document).exists():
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
    archive, staging = storage_roots()
    organization_ids = sorted(set(organization_ids))
    with transaction.atomic(durable=True):
        document = Document.objects.select_for_update().get(pk=document_id)
        actor = active_document_actor(actor, "documents.view_document", "documents.change_document")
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
    if kind not in (DocumentMovement.Kind.DELETED, DocumentMovement.Kind.RESTORED):
        raise ValidationError("Недопустимое действие с документом.")
    reason = reason.strip()
    if not reason or len(reason) > 2000:
        raise ValidationError("Укажите причину (до 2000 символов).")
    archive, staging = storage_roots()
    trash = trash_root(archive)
    with transaction.atomic(durable=True):
        document = Document.objects.select_for_update().get(pk=document_id)
        actor = active_document_actor(actor, "documents.view_document", "documents.change_document")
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


def prepare_replacement(
    *, actor, document_id, metadata: Document, staged: StagedFile,
    reason, organization_ids=(), confirmed_duplicate_ids=(), expected_snapshot=None,
):
    """Намерения регистрации и замены создаются одной транзакцией."""
    reason = reason.strip()
    if not reason or len(reason) > 2000:
        raise ValidationError("Укажите причину (до 2000 символов).")
    archive, staging = storage_roots()
    if staged.path.parent != staging or staged.path.is_symlink() or not staged.path.is_file():
        raise ValueError("Оригинал должен находиться в штатном staging.")
    verify_original(staged.path, staged)
    with transaction.atomic(durable=True):
        document = Document.objects.select_for_update().get(pk=document_id)
        actor = active_document_actor(actor, "documents.view_document", "documents.add_document", "documents.change_document")
        _check_movement(document, staging, expected_snapshot)
        if document.is_deleted or document.replaced_by_id:
            raise ReclassificationConflict("Заменить можно только актуальный документ.")
        if document.sha256 == staged.sha256:
            raise ValidationError("Новый оригинал имеет то же содержимое.")
        target = replaced_archive_path(document.relative_path, settings.DOCUMENTS_UNC_ROOT)
        _check_duplicates(staged.sha256, tuple(sorted(set(confirmed_duplicate_ids))))
        # Политика исходного направления защищает резервирование префикса.
        # Оба направления блокируем в одинаковом порядке.
        list(ArchivePolicy.objects.select_for_update().filter(
            direction_id__in=[document.direction_id, metadata.direction_id],
        ).order_by("pk"))
        if _path_taken(target, archive):
            raise ValidationError("Имя заменённого оригинала занято. Требуется уточнение классификации.")
        metadata.registered_by = actor
        registration = _prepare_registration(
            metadata, staged, organization_ids, archive_root=archive,
            confirmed_duplicates=None,
        )
        return DocumentMovement.objects.create(
            pk=UUID(staged.path.stem), document=document, actor=actor,
            kind=DocumentMovement.Kind.REPLACED, reason=reason,
            source_path=document.relative_path, target_path=target,
            payload=_snapshot(document), replacement_registration=registration,
        )


def _movement_roots(operation, archive):
    if operation.source_deleted:
        return trash_root(archive), archive
    if operation.target_deleted:
        return archive, trash_root(archive)
    return archive, archive


def abandon_movement(key, reason):
    """Прекращает неприменённое намерение, сохраняя исходный оригинал."""
    reason = reason.strip()
    if not reason or len(reason) > 2000:
        raise ValidationError("Укажите причину отказа (до 2000 символов).")
    archive, staging = storage_roots()
    document_id = DocumentMovement.objects.values_list("document_id", flat=True).get(pk=key)
    with transaction.atomic(durable=True):
        document = Document.objects.select_for_update().get(pk=document_id)
        operation = DocumentMovement.objects.select_for_update().get(pk=key)
        if operation.applied:
            raise ReclassificationConflict("Прекратить можно только неприменённое перемещение.")
        if operation.kind != DocumentMovement.Kind.REPLACED:
            if operation.completed:
                if operation.abandon_reason != reason:
                    raise ReclassificationConflict("Отказ уже зафиксирован с другой причиной.")
                return
            if document.relative_path != operation.source_path or document.is_deleted != operation.source_deleted:
                raise ReclassificationConflict("Исходный документ изменился после резервирования.")
            source_root, target_root = _movement_roots(operation, archive)
            metadata = StagedFile(source_root / operation.source_path, document.size_bytes, document.sha256)
            # Обратная очистка: исходный путь остаётся действующим. Чужой
            # файл или повреждённый оригинал требуют отдельного разбора.
            remove_previous_archive_link(
                target_root, operation.target_path, operation.source_path, metadata, target_root=source_root,
            )
            operation.completed = True
            operation.abandoned_at = timezone.now()
            operation.abandon_reason = reason
            operation.save(update_fields=["completed", "abandoned_at", "abandon_reason"])
            return
        registration = DocumentRegistration.objects.select_for_update().get(
            pk=operation.replacement_registration_id,
        )
        if operation.completed:
            if registration.abandoned_at is None:
                raise ReclassificationConflict("Нарушено состояние прекращённой замены.")
            _abandon_registration(registration, reason, archive, staging, replacement=operation.pk)
            return
        if (
            document.is_deleted or document.replaced_by_id
            or document.relative_path != operation.source_path
        ):
            raise ReclassificationConflict("Исходный документ изменился после резервирования.")
        _abandon_registration(registration, reason, archive, staging, replacement=operation.pk)
        # При откате БД могла остаться дополнительная ссылка на старые
        # байты. Удалять её можно лишь после проверки исходного оригинала
        # и samefile; отсутствие ссылки тоже допустимо при повторе.
        metadata = StagedFile(archive / operation.source_path, document.size_bytes, document.sha256)
        remove_previous_archive_link(
            archive, operation.target_path, operation.source_path, metadata,
        )
        operation.completed = True
        operation.save(update_fields=["completed"])


def finish_reclassification(key):
    """Единое завершение перемещения и отдельная очистка старой ссылки."""
    archive, staging = storage_roots()
    document_id = DocumentMovement.objects.values_list("document_id", flat=True).get(pk=key)
    with transaction.atomic(durable=True):
        document = Document.objects.select_for_update().get(pk=document_id)
        operation = DocumentMovement.objects.select_for_update().get(pk=key)
        if operation.completed:
            if not operation.applied:
                raise ReclassificationConflict("Перемещение прекращено оператором. Откройте новую форму.")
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
            if operation.kind == DocumentMovement.Kind.REPLACED:
                registration = DocumentRegistration.objects.select_for_update().get(
                    pk=operation.replacement_registration_id,
                )
                if registration.document_id is not None:
                    raise ValidationError("Связанная регистрация уже проведена отдельно.")
                replacement = _publish_registration(registration, archive, staging)
                document.replaced_by = replacement
            document.save(update_fields=[*FIELDS, "relative_path", "is_deleted", "replaced_by"])
            document.organizations.set(operation.payload["organization_ids"])
            DocumentEvent.objects.create(
                document=document, actor=operation.actor, kind=operation.kind, text=operation.reason,
                details={
                    "operation": str(key),
                    "replacement_id": document.replaced_by_id,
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
    try:
        with transaction.atomic(durable=True):
            document = Document.objects.select_for_update().get(pk=document_id)
            operation = DocumentMovement.objects.select_for_update().get(pk=key)
            if operation.completed and not operation.applied:
                raise ReclassificationConflict("Перемещение прекращено оператором.")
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
                if operation.kind == DocumentMovement.Kind.REPLACED:
                    registration = operation.replacement_registration
                    staged_path = staging / f"{registration.pk.hex}.part"
                    _cleanup_registration(
                        registration.document, staged_path, archive, already_registered=True,
                        require_cleanup=True,
                    )
                operation.completed = True
                operation.save(update_fields=["completed"])
    except (DocumentRecoveryRequired, ReclassificationConflict):
        raise
    except (OSError, ValueError, ValidationError, DatabaseError) as error:
        raise DocumentRecoveryRequired(
            f"Изменение документа {document_id} зафиксировано. "
            f"Файловая очистка операции {key} требует проверки."
        ) from error
    return document
