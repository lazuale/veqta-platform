"""Correct document metadata without touching registered original bytes."""

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError, transaction

from common.context import (
    classifier_ids,
    context_snapshot,
    lock_choices,
    locked_context,
    saved_reference,
)
from common.identifiers import normalized_identifier
from directories.models import DocumentType
from work import services as work_services

from . import services
from .models import (
    DocumentEvent,
    DocumentEventKind,
    DocumentIdentifier,
)

METADATA_FIELDS = (
    "direction_id",
    "document_type_id",
    "subject",
    "number",
    "document_date",
    "period_start",
    "period_end",
)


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
    document = services.lock_document(document_id)
    if not can_correct(actor, document):
        raise PermissionDenied
    return actor, document


def checked_classifiers(document, data):
    locked_context(data, document, include_previous=True)
    lock_choices(
        DocumentType,
        [data["document_type_id"]],
        [document.document_type_id],
        include_existing=True,
    )


def readable_values(document):
    return {
        **context_snapshot(document),
        "document_type": saved_reference(document.document_type),
        "number": document.number,
        "document_date": document.document_date.isoformat() if document.document_date else None,
        "identifiers": sorted(document.identifiers.values_list("value", flat=True)),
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
    DocumentIdentifier.objects.bulk_create(
        [
            DocumentIdentifier(
                document=document, value=value, normalized=normalized_identifier(value)
            )
            for value in sorted(new - old)
        ]
    )
    after = readable_values(document)
    changes = {
        name: {"old": value, "new": after[name]}
        for name, value in before.items()
        if name not in ("direction_id", "document_type_id") and value != after[name]
    }
    DocumentEvent.objects.create(
        document=document,
        actor=actor,
        command_key=key,
        text=reason,
        kind=DocumentEventKind.METADATA_CHANGED,
        details={"changes": changes},
    )


@transaction.atomic
def correct(actor, document_id, key, revision, data, reason):
    reason = reason.strip()
    if not reason or len(reason) > 2000:
        raise ValidationError("Укажите причину исправления до 2000 символов.")
    data = {
        **data,
        "identifiers": sorted(set(data["identifiers"])),
        "organizations": sorted(set(data["organizations"])),
        "sites": sorted(set(data["sites"])),
    }
    actor, document = locked_document(actor, document_id)
    check_revision(document, revision)
    if DocumentEvent.objects.filter(command_key=key).exists():
        raise services.ArchiveConflict("Ключ исправления уже использован для другого запроса.")
    checked_classifiers(document, data)
    if current_values(document) == data:
        return False
    try:
        apply(document, actor, key, data, reason)
    except IntegrityError as exc:
        if work_services.is_unique_violation(exc, "documents_documentevent_command_key_key"):
            raise services.ArchiveConflict(
                "Ключ исправления уже использован для другого запроса."
            ) from exc
        raise
    return True
