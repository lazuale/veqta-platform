"""Correct document metadata without touching registered original bytes."""

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError, connection, transaction

from common.context import classifier_ids, lock_choices, locked_context
from common.identifiers import normalized_identifier
from directories.models import DocumentType
from work import services as work_services

from . import services
from .models import (
    ArchiveOperation,
    Document,
    DocumentEvent,
    DocumentEventKind,
    DocumentIdentifier,
)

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
        "identifiers": sorted(document.identifiers.values_list("value", flat=True)),
    }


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
    locked_context(data, document, include_previous=True)
    lock_choices(
        DocumentType, [data["document_type_id"]], [document.document_type_id], include_existing=True,
    )


def readable_values(document):
    def reference(item):
        return {"id": item.pk, "name": str(item)}

    return {
        **services.snapshot(current_values(document)),
        "direction": reference(document.direction),
        "document_type": reference(document.document_type),
        "organizations": [reference(item) for item in document.organizations.order_by("pk")],
        "sites": [reference(item) for item in document.sites.order_by("pk")],
    }


def apply(document, actor, key, data, reason):
    before = readable_values(document)
    for name in METADATA_FIELDS:
        setattr(document, name, data[name])
    document.revision += 1
    document.save(update_fields=(*METADATA_FIELDS, "revision"))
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
        kind=DocumentEventKind.METADATA_CHANGED,
        details={"changes": changes},
    )


@transaction.atomic
def correct(actor, document_id, key, revision, data, reason):
    reason = reason.strip()
    if not reason or len(reason) > 2000:
        raise ValidationError("Укажите причину исправления до 2000 символов.")
    data = {
        **data, "identifiers": sorted(set(data["identifiers"])),
        "organizations": sorted(set(data["organizations"])), "sites": sorted(set(data["sites"])),
    }
    # Preserve the existing shared publication/correction key namespace without
    # a session lock: the transaction releases this lock on commit or rollback.
    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_try_advisory_xact_lock(%s::bigint)", [int.from_bytes(key.bytes[:8], signed=True)])
        if not cursor.fetchone()[0]:
            raise services.ArchiveConflict("Ключ операции уже используется. Повторите попытку позже.")
    actor, document = locked_document(actor, document_id)
    check_revision(document, revision)
    if ArchiveOperation.objects.filter(pk=key).exists() or DocumentEvent.objects.filter(command_key=key).exists():
        raise services.ArchiveConflict("Ключ исправления уже использован для другого запроса.")
    checked_classifiers(document, data)
    if current_values(document) == data:
        return False
    try:
        apply(document, actor, key, data, reason)
    except IntegrityError as exc:
        if work_services.is_unique_violation(exc, "documents_documentevent_command_key_key"):
            raise services.ArchiveConflict("Ключ исправления уже использован для другого запроса.") from exc
        raise
    return True
