"""Transactional archive corrections and recovery of confirmed physical links."""

import logging

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.utils import timezone

from common.context import CONTEXT_CLASSIFIERS, classifier_ids, lock_choices, locked_context
from common.identifiers import normalized_identifier
from directories.models import DocumentType
from work import services as work_services

from . import services, storage
from .models import (
    ArchiveKind,
    ArchiveOperation,
    ArchiveState,
    Document,
    DocumentCorrectionReceipt,
    DocumentEvent,
    DocumentEventKind,
    DocumentIdentifier,
)

logger = logging.getLogger(__name__)

METADATA_FIELDS = ("direction_id", "document_type_id", "subject", "number", "document_date",
                   "period_start", "period_end")


def can_correct(actor, document):
    return actor.is_active and (
        actor.pk == document.registered_by_id or actor.has_perm("documents.correct_document")
    )


def current_values(document):
    return {
        **{name: getattr(document, name) for name in METADATA_FIELDS},
        "organizations": sorted(classifier_ids(document, "organizations")),
        "sites": sorted(classifier_ids(document, "sites")),
        "identifiers": list(document.identifiers.order_by("value").values_list("value", flat=True)),
    }


def classifiers(data):
    return {
        name: list(model.objects.filter(pk__in=[data["direction_id"]] if name == "direction" else data[name])
                   .order_by("pk"))
        for name, model in CONTEXT_CLASSIFIERS
    } | {"document_type": [DocumentType.objects.get(pk=data["document_type_id"])]}


def proposed_path(document, key, data, choices):
    registered_on = timezone.localdate(document.registered_at)
    folders, _, _ = storage.archive_folders(data, choices, registered_on)
    old_folders = storage.archive_parts(document.relative_path)[:-1]
    if folders == old_folders and all(
        data[name] == getattr(document, name) for name in ("period_start", "period_end")
    ) and data["organizations"] == sorted(classifier_ids(document, "organizations")):
        raise ValidationError("Архивная принадлежность и размещение не изменились.")
    return storage.archive_path(
        key, {**data, "original_filename": document.original_filename}, choices, registered_on,
    )


def check_revision(document, revision):
    if document.revision != revision:
        raise services.ArchiveConflict("Реквизиты изменились. Откройте карточку заново.")


def locked_document(actor, document_id):
    actor = work_services.locked_actor(actor)
    document = Document.objects.select_for_update().get(pk=document_id)
    if not can_correct(actor, document):
        raise PermissionDenied
    return actor, document


def checked_classifiers(document, data):
    choices = locked_context(data, document, include_previous=True)
    choices["document_type"] = lock_choices(
        DocumentType, [data["document_type_id"]], [document.document_type_id], include_existing=True,
    )
    return choices


def readable_values(document):
    def reference(item):
        return {"id": item.pk, "name": str(item)}

    return {
        **services.snapshot(current_values(document)),
        "direction": reference(document.direction),
        "document_type": reference(document.document_type),
        "organizations": [reference(item) for item in document.organizations.order_by("pk")],
        "sites": [reference(item) for item in document.sites.order_by("pk")],
        "relative_path": document.relative_path,
    }


def apply(document, actor, key, data, reason, digest, *, target=None):
    before = readable_values(document)
    for name in METADATA_FIELDS:
        setattr(document, name, data[name])
    document.revision += 1
    fields = (*METADATA_FIELDS, "revision")
    if target is not None:
        document.relative_path = target
        fields += ("relative_path",)
    document.save(update_fields=fields)
    document.organizations.set(data["organizations"])
    document.sites.set(data["sites"])
    old = set(before["identifiers"])
    new = set(data["identifiers"])
    if old - new:
        document.identifiers.filter(value__in=old - new).delete()
    DocumentIdentifier.objects.bulk_create([
        DocumentIdentifier(document=document, value=value, normalized=normalized_identifier(value))
        for value in sorted(new - old)
    ])
    after = readable_values(document)
    changes = {
        name: {"old": value, "new": after[name]}
        for name, value in before.items()
        if name not in ("direction_id", "document_type_id") and value != after[name]
    }
    DocumentEvent.objects.create(
        document=document, actor=actor, command_key=key, text=reason,
        kind=DocumentEventKind.PATH_CHANGED if target else DocumentEventKind.METADATA_CHANGED,
        details={"changes": changes, "fingerprint": digest},
    )


def check_replay(record, actor, document_id, digest, expected):
    if (record.actor_id, record.document_id, expected) != (actor.pk, document_id, digest):
        raise services.ArchiveConflict("Ключ исправления уже использован для другого запроса.")


@transaction.atomic(durable=True)
def begin(actor, document_id, key, revision, data, reason, digest, target):
    actor, document = locked_document(actor, document_id)
    operation = ArchiveOperation.objects.filter(pk=key).first()
    if operation:
        if operation.kind != ArchiveKind.MOVE:
            raise services.ArchiveConflict("Ключ уже использован для публикации.")
        check_replay(operation, actor, document_id, digest, operation.payload["fingerprint"])
        if operation.state == ArchiveState.ABORTED:
            raise services.ArchiveConflict("Перемещение прервано. Откройте форму заново.")
        return operation
    event = DocumentEvent.objects.filter(command_key=key).first()
    if event:
        check_replay(event, actor, document_id, digest, event.details["fingerprint"])
        return None
    receipt = DocumentCorrectionReceipt.objects.filter(pk=key).first()
    if receipt:
        check_replay(receipt, actor, document_id, digest, receipt.fingerprint)
        return None

    check_revision(document, revision)
    if document.archive_operations.filter(state__in=[ArchiveState.PENDING, ArchiveState.COMMITTED]).exists():
        raise services.ArchiveConflict("Сначала завершите сверку текущей архивной операции.")
    choices = checked_classifiers(document, data)
    if target is not None:
        if proposed_path(document, key, data, choices) != target:
            raise services.ArchiveConflict("Целевой путь изменился. Проверьте размещение заново.")
        services.reserve_path(target)
        return ArchiveOperation.objects.create(
            id=key, kind=ArchiveKind.MOVE, actor=actor, document=document,
            source_path=document.relative_path, target_path=target,
            sha256=document.sha256, size_bytes=document.size_bytes,
            payload={
                "revision": revision, "data": services.snapshot(data),
                "reason": reason, "fingerprint": digest,
            },
        )

    if current_values(document) == data:
        DocumentCorrectionReceipt.objects.create(
            id=key, document=document, actor=actor, fingerprint=digest,
        )
    else:
        apply(document, actor, key, data, reason, digest)
    return None


def confirm_source(operation, identity):
    # The per-operation session lock covers this check and the update.
    previous = operation.payload.get("source_identity")
    if previous is not None:
        if previous != identity:
            raise storage.ArchiveError("Исходный файл не соответствует намерению перемещения.")
        return
    operation.payload = {**operation.payload, "source_identity": identity}
    if not ArchiveOperation.objects.filter(pk=operation.pk, state=ArchiveState.PENDING).update(
        payload=operation.payload,
    ):
        raise services.ArchiveConflict("Состояние перемещения изменилось.")


@transaction.atomic(durable=True)
def commit_move(operation, identity):
    actor, document = locked_document(operation.actor, operation.document_id)
    operation = ArchiveOperation.objects.select_for_update().get(pk=operation.pk)
    if (
        operation.state != ArchiveState.PENDING or document.relative_path != operation.source_path
        or operation.payload.get("source_identity") != identity
    ):
        raise services.ArchiveConflict("Исходное размещение изменилось.")
    check_revision(document, operation.payload["revision"])
    data = services.restore_dates(operation.payload["data"])
    checked_classifiers(document, data)
    apply(
        document, actor, operation.pk, data, operation.payload["reason"],
        operation.payload["fingerprint"], target=operation.target_path,
    )
    operation.state = ArchiveState.COMMITTED
    operation.payload = {"identity": identity, "fingerprint": operation.payload["fingerprint"]}
    operation.save(update_fields=["state", "payload"])
    return operation


def finish_move(operation, archive):
    if operation.state == ArchiveState.PENDING:
        with storage.moved_original(
            archive, operation, source_ready=lambda identity: confirm_source(operation, identity),
        ) as identity:
            operation = commit_move(operation, identity)
    if operation.state == ArchiveState.COMMITTED:
        if not Document.objects.filter(pk=operation.document_id, relative_path=operation.target_path).exists():
            raise storage.ArchiveError("Архивный путь документа не соответствует перемещению.")
        storage.clean_previous_path(archive, operation)
        ArchiveOperation.objects.filter(pk=operation.pk, state=ArchiveState.COMMITTED).update(
            state=ArchiveState.DONE, finished_at=timezone.now(),
            payload={"fingerprint": operation.payload["fingerprint"]},
        )


def correct(actor, document_id, key, revision, data, reason, *, target=None):
    reason = reason.strip()
    if not reason or len(reason) > 2000:
        raise ValidationError("Укажите причину исправления до 2000 символов.")
    data = {
        **data, "identifiers": sorted(set(data["identifiers"])),
        "organizations": sorted(set(data["organizations"])), "sites": sorted(set(data["sites"])),
    }
    digest = work_services.fingerprint({
        "revision": revision, "data": data, "reason": reason, "target": target,
    })
    with services.operation_lock(key):
        operation = begin(actor, document_id, key, revision, data, reason, digest, target)
        if operation is None or operation.state == ArchiveState.DONE:
            return
        try:
            with storage.archive_directory() as archive:
                finish_move(operation, archive)
        except (OSError, storage.ArchiveError):
            if not ArchiveOperation.objects.filter(pk=key, state=ArchiveState.COMMITTED).exists():
                raise
            logger.exception("Archive move cleanup pending for %s", key)
