"""Correct current Work associations and record historical additions."""

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction

from work import services as work_services
from work.models import (
    DocumentRole,
    EventKind,
    RequestEntryDocument,
    Work,
    WorkDocument,
    WorkEventDocument,
)

from . import services
from .models import AttachmentReceipt, Document


def lock_document(document_id):
    return Document.objects.select_for_update(of=("self",)).select_related("document_type").get(
        pk=document_id,
    )


@transaction.atomic
def correct_link(actor, work_id, document_id, link_id, target_id, role, key, reason):
    services.check_role(role)
    reason = services.historical_note(reason)
    if reason is None:
        raise ValidationError("Укажите основание исправления.")
    works = {
        work.pk: work for work in Work.objects.select_for_update()
        .filter(pk__in=[work_id, target_id]).order_by("pk")
    }
    if work_id not in works or target_id not in works:
        raise ValidationError("Выбранная работа недоступна.")
    work, target = works[work_id], works[target_id]
    actor = work_services.locked_actor(actor)
    if any(not work_services.can_manage(actor, item) for item in works.values()):
        raise PermissionDenied
    digest = work_services.fingerprint({
        "link": link_id, "document": document_id, "target": target_id, "role": role, "reason": reason,
    })
    services.check_batch_key(work.pk, actor.pk, key, mode="link", role=role)
    if AttachmentReceipt.objects.filter(pk=key).exists():
        raise services.ArchiveConflict("Ключ уже использован для прикрепления.")
    if work_services.replay(actor, key, EventKind.DOCUMENT_DETACHED, digest, work_id):
        return
    document = lock_document(document_id)
    current = WorkDocument.objects.filter(work=work, document=document, pk=link_id).first()
    if current is None or (work_id == target_id and current.role == role):
        raise services.ArchiveConflict("Связь уже исправлена или назначение совпадает.")
    if work_id != target_id and not WorkDocument.objects.filter(work=work, document=document).exclude(
        pk=current.pk,
    ).exists() and (
        WorkEventDocument.objects.filter(
            event__work=work, document=document,
            event__kind__in=[EventKind.COMPLETED, EventKind.DOCUMENT_HISTORICAL],
        ).exists()
        or RequestEntryDocument.objects.filter(entry__request__work=work, document=document).exists()
    ):
        raise services.ArchiveConflict("Оригинал зафиксирован в истории этой работы.")

    changes = {
        "old": {"work": work.pk, "role": current.role, "display": current.get_role_display()},
        "new": {"work": target.pk, "role": role, "display": DocumentRole(role).label},
    }
    _, created = WorkDocument.objects.get_or_create(work=target, document=document, role=role)
    current.delete()
    services.linked_event(
        work, document, actor, EventKind.DOCUMENT_DETACHED, current.role,
        key=key, digest=digest, text=reason, changes=changes,
    )
    if target.pk != work.pk and created:
        services.linked_event(
            target, document, actor, EventKind.DOCUMENT_ATTACHED, role, text=reason, changes=changes,
        )


@transaction.atomic
def add_historical(actor, work_id, document_id, key, note):
    note = services.historical_note(note)
    if note is None:
        raise ValidationError("Укажите пояснение к дополнению.")
    work = Work.objects.select_for_update().get(pk=work_id)
    actor = work_services.locked_actor(actor)
    role = DocumentRole.MATERIAL
    digest = work_services.fingerprint({"document": document_id, "note": note})
    services.check_batch_key(work.pk, actor.pk, key, mode="historical", role=role)
    if AttachmentReceipt.objects.filter(pk=key).exists():
        raise services.ArchiveConflict("Ключ уже использован для прикрепления.")
    if work_services.replay(actor, key, EventKind.DOCUMENT_HISTORICAL, digest, work_id):
        return
    services.check_publication(work, note)
    document = lock_document(document_id)
    WorkDocument.objects.get_or_create(work=work, document=document, role=role)
    services.linked_event(
        work, document, actor, EventKind.DOCUMENT_HISTORICAL, role, key=key, digest=digest, text=note,
    )
