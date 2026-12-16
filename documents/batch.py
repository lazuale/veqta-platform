"""Coordinate durable manifests using the individual C06.1 publication commands."""

import logging
from datetime import date
from uuid import UUID, uuid5

from django.conf import settings
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction

from common.context import classifier_ids
from work import services as work_services
from work.models import EventKind, Work, WorkEvent

from . import services, storage
from .models import ArchiveBatch, ArchiveOperation, ArchiveState, AttachmentReceipt, Document

logger = logging.getLogger(__name__)


def publication_key(batch, item):
    return uuid5(batch.pk, f"{item['key']}:{item['attempt']}")


def prepare(originals):
    if len(originals) > settings.ARCHIVE_BATCH_MAX_FILES:
        raise ValidationError("Можно зарегистрировать до 20 файлов за один раз.")
    items, uploads = [], {}
    total = 0
    for key, data, upload in originals:
        size, digest = storage.inspect_upload(upload)
        total += size
        if total > settings.ARCHIVE_BATCH_MAX_BYTES:
            raise ValidationError("Суммарный размер оригиналов превышает 250 МиБ.")
        if str(key) in uploads:
            raise ValidationError("Две строки используют один ключ регистрации.")
        uploads[str(key)] = (upload, size, digest)
        items.append({
            "key": str(key), "name": upload.name, "size": size, "sha256": digest,
            "overrides": {
                name: value.isoformat() if isinstance(value, date) else value
                for name, value in data.items()
            },
        })
    return items, uploads


def context(work):
    return {
        "direction_id": work.direction_id,
        "organizations": classifier_ids(work, "organizations"),
        "sites": classifier_ids(work, "sites"),
        "period_start": work.period_start,
        "period_end": work.period_end,
        "subject": work.subject,
    }


@transaction.atomic(durable=True)
def begin(actor, key, work_id, work_data, items, *, result, completed_on):
    digest = work_services.fingerprint({
        "work": work_id, "data": work_data, "items": sorted(items, key=lambda row: row["key"]),
        "result": result, "completed_on": completed_on,
    })
    previous = ArchiveBatch.objects.filter(pk=key).first()
    if previous:
        work_services.locked_actor(actor)
        if previous.actor_id != actor.pk or previous.payload["fingerprint"] != digest:
            raise services.ArchiveConflict("Ключ регистрации уже использован для другого запроса.")
        return previous, previous.work
    if work_id is None:
        if items and WorkEvent.objects.filter(command_key=key).exists():
            raise services.ArchiveConflict("Работа уже зарегистрирована по этому ключу без группы.")
        if not items:
            work = work_services.register(actor, key, work_data, result=result, completed_on=completed_on)
            return None, work
        work = work_services.register(actor, key, work_data)
    else:
        if not items:
            raise ValidationError("Выберите хотя бы один файл.")
        work = Work.objects.select_for_update().get(pk=work_id)
        actor = work_services.locked_actor(actor)
        services.check_work(work)
        if work.archive_batches.filter(active=True).exists():
            raise services.ArchiveConflict("Сначала завершите текущую регистрацию документов.")

    inherited = {
        name: value.isoformat() if isinstance(value, date) else value
        for name, value in context(work).items()
    }
    manifest = [
        {
            **{name: value for name, value in item.items() if name != "overrides"},
            "data": {**inherited, **item["overrides"], "confirm_duplicate": False},
            "attempt": 0,
        }
        for item in items
    ]
    batch = ArchiveBatch.objects.create(
        id=key, actor=actor, work=work,
        payload={
            "fingerprint": digest, "items": manifest, "result": result,
            "completed_on": completed_on.isoformat() if completed_on else None,
        },
    )
    return batch, work


def item_result(item, *, operation=None, receipt=None):
    if item.get("discarded"):
        return "discarded", None
    if receipt is not None:
        return "reused", receipt.document_id
    if operation and operation.state in (ArchiveState.COMMITTED, ArchiveState.DONE):
        return "registered", operation.document_id
    return "pending", None


def item_states(batch, *, suggestions=False):
    items = batch.payload["items"]
    keys = [publication_key(batch, item) for item in items]
    operations = ArchiveOperation.objects.filter(work_id=batch.work_id, actor_id=batch.actor_id).in_bulk(keys)
    receipts = AttachmentReceipt.objects.filter(work_id=batch.work_id, actor_id=batch.actor_id).in_bulk(keys)
    results = []
    for item, key in zip(items, keys, strict=True):
        operation = operations.get(key)
        state, document = item_result(item, operation=operation, receipt=receipts.get(key))
        pending = operation is not None and operation.state == ArchiveState.PENDING
        matches = []
        if suggestions and state == "pending" and not pending:
            matches = list(
                Document.objects.filter(sha256=item["sha256"], size_bytes=item["size"])
                .select_related("document_type").order_by("-registered_at", "-pk")[:10]
            )
        results.append({
            **item, "state": state, "document_id": document, "matches": matches,
            "durable": pending,
        })
    return results


def finish(batch):
    if not batch.active or any(item["state"] == "pending" for item in item_states(batch)):
        return
    with transaction.atomic(durable=True):
        work = Work.objects.select_for_update().get(pk=batch.work_id)
        actor = work_services.locked_actor(batch.actor)
        services.check_work(work)
        batch.active = False
        batch.save(update_fields=["active"])
        if batch.payload["completed_on"]:
            work_services.finish(
                work, actor, batch.payload["result"], date.fromisoformat(batch.payload["completed_on"]),
            )


def registration_data(item):
    data = item["data"].copy()
    for name in ("period_start", "period_end", "document_date"):
        data[name] = date.fromisoformat(data[name]) if data.get(name) else None
    return data


def apply_item(batch, item, *, upload=None, inspected=None, reuse=None, discard=False, confirm=False):
    key = publication_key(batch, item)
    operation = ArchiveOperation.objects.filter(pk=key, work_id=batch.work_id, actor_id=batch.actor_id).first()
    receipt = AttachmentReceipt.objects.filter(pk=key, work_id=batch.work_id, actor_id=batch.actor_id).first()
    state, document_id = item_result(item, operation=operation, receipt=receipt)
    if state != "pending":
        if discard and state != "discarded" or reuse is not None and reuse != document_id:
            raise services.ArchiveConflict("По этому файлу уже принято другое решение.")
        return
    if discard:
        services.abandon_publication(batch.actor, batch.work_id, key)
        item["discarded"] = True
        return
    if reuse is not None:
        if operation and operation.state != ArchiveState.ABORTED:
            raise services.ArchiveConflict("Сначала выполните сверку начатой публикации.")
        candidate = Document.objects.filter(
            pk=reuse, sha256=item["sha256"], size_bytes=item["size"],
        ).first()
        if candidate is None:
            raise ValidationError("Выбранный оригинал не соответствует этому файлу.")
        services.attach(batch.actor, batch.work_id, reuse, key, item["data"]["role"])
        return
    if upload is not None:
        size, sha256 = inspected if inspected else storage.inspect_upload(upload)
        if (upload.name, size, sha256) != (item["name"], item["size"], item["sha256"]):
            raise services.ArchiveConflict("Выберите исходный файл с прежними именем и содержимым.")
    if operation and operation.state == ArchiveState.PENDING:
        if services.recover(key) == ArchiveState.DONE:
            return
        operation.refresh_from_db()
    if upload is None:
        raise ValidationError("Выберите исходный файл повторно.")
    if operation and operation.state == ArchiveState.ABORTED:
        item["attempt"] += 1
        key = publication_key(batch, item)
    if confirm:
        item["data"]["confirm_duplicate"] = True
    # Persist the decision before the individual operation can make it immutable.
    batch.save(update_fields=["payload"])
    services.register(
        batch.actor, batch.work_id, key, registration_data(item), upload, inspected=(size, sha256),
    )


def process_item(batch, item, **kwargs):
    try:
        apply_item(batch, item, **kwargs)
    except ValidationError as exc:
        item["error"] = " ".join(exc.messages)
    except (OSError, storage.ArchiveError):
        logger.exception("Archive batch %s item %s interrupted", batch.pk, item["key"])
        item["error"] = "Хранилище не подтвердило операцию. Повторите попытку после сверки."
    else:
        item.pop("error", None)
    if batch.active:
        batch.save(update_fields=["payload"])


def submit(actor, key, originals, *, work_id=None, work_data=None, result="", completed_on=None):
    items, uploads = prepare(originals)
    with services.operation_lock(key):
        batch, work = begin(
            actor, key, work_id, work_data, items, result=result, completed_on=completed_on,
        )
        if batch and batch.active:
            for item in batch.payload["items"]:
                upload, size, sha256 = uploads[item["key"]]
                if not item.get("discarded"):
                    process_item(batch, item, upload=upload, inspected=(size, sha256))
            finish(batch)
        return batch, work


def resume(actor, key, item_key=None, **kwargs):
    with services.operation_lock(key):
        batch = ArchiveBatch.objects.select_related("actor").get(pk=key)
        if batch.actor_id != actor.pk or not actor.is_active:
            raise PermissionDenied
        if item_key is not None:
            item = next((row for row in batch.payload["items"] if row["key"] == str(item_key)), None)
            if item is None:
                raise ValidationError("В регистрации нет файла с таким ключом.")
            if not batch.active:
                apply_item(batch, item, **kwargs)
                return
            process_item(batch, item, **kwargs)
        finish(batch)
