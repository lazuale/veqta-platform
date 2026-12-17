"""Coordinate durable manifests using the individual C06.1 publication commands."""

import logging
from datetime import date
from uuid import uuid5

from django.conf import settings
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.db.models import Q

from common.context import classifier_ids
from work import services as work_services
from work.models import DocumentRole, Work, WorkEvent

from . import services, storage
from .models import (
    ArchiveBatch,
    ArchiveKind,
    ArchiveOperation,
    ArchiveState,
    AttachmentReceipt,
    Document,
)

logger = logging.getLogger(__name__)


class ManifestConflict(services.ArchiveConflict):
    """An existing technical fact cannot prove this manifest row."""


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
                for name, value in data.items() if name != "includes_result"
            },
            **({"includes_result": True} if data.get("includes_result") else {}),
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
def begin(actor, key, work_id, work_data, items, *, result, completed_on, date_defaulted=False):
    previous = ArchiveBatch.objects.filter(pk=key).first()
    if previous:
        work_services.locked_actor(actor)
        if previous.actor_id != actor.pk:
            raise services.ArchiveConflict("Ключ регистрации уже использован для другого запроса.")
        completed_on = work_services.registration_date(previous.payload, completed_on, date_defaulted)
    elif date_defaulted and items:
        completed_on = work_services.registration_date(None, completed_on, True)
    digest = work_services.fingerprint({
        "work": work_id, "data": work_data, "items": sorted(items, key=lambda row: row["key"]),
        "result": result, "completed_on": completed_on,
        **({"date_defaulted": True} if date_defaulted else {}),
    })
    if previous:
        if previous.payload["fingerprint"] != digest:
            raise services.ArchiveConflict("Ключ регистрации уже использован для другого запроса.")
        return previous, previous.work
    selected = [item for item in items if item.get("includes_result")]
    if work_id is not None and (completed_on is not None or result):
        raise ValidationError("Завершите существующую работу из её карточки.")
    if selected and (work_id is not None or completed_on is None):
        raise ValidationError("Подтвердите, что работа уже выполнена, чтобы указать подтверждающие файлы.")
    if any(item["overrides"]["role"] != DocumentRole.RESULT for item in selected):
        raise ValidationError("Для подтверждающих файлов выберите назначение «Результат».")
    if completed_on is not None or result:
        work_services.validate_completion(result, completed_on, bool(selected))
    if work_id is None:
        if items and WorkEvent.objects.filter(command_key=key).exists():
            raise services.ArchiveConflict("Работа уже зарегистрирована по этому ключу без группы.")
        if not items:
            work = work_services.register(
                actor, key, work_data, result=result, completed_on=completed_on, date_defaulted=date_defaulted,
            )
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
    for item in manifest:
        item["operation_key"] = str(uuid5(key, f"{item['key']}:{item['attempt']}"))
    batch = ArchiveBatch.objects.create(
        id=key, actor=actor, work=work,
        payload={
            "fingerprint": digest, "items": manifest, "result": result,
            "completed_on": completed_on.isoformat() if completed_on else None,
            **({"default_completed_on": completed_on.isoformat()} if date_defaulted else {}),
        },
    )
    return batch, work


def authorize_item(work_id, actor_id, key, *, batch_id=None, mode, role, document_id=None):
    """Only a server-selected active row may use its reserved technical key."""
    batches = ArchiveBatch.objects.filter(
        Q(work_id=work_id, active=True)
        | Q(payload__items__contains=[{"operation_key": str(key)}])
    )
    matches = [
        (registration, item)
        for registration in batches for item in registration.payload.get("items", [])
        if publication_key(registration, item) == key
    ]
    if batch_id is None:
        if matches:
            raise ManifestConflict("Ключ принадлежит групповой регистрации.")
        return None
    if len(matches) != 1:
        raise ManifestConflict("Не подтверждена принадлежность ключа строке регистрации.")
    registration, item = matches[0]
    if (
        registration.pk != batch_id or registration.work_id != work_id or registration.actor_id != actor_id
        or not registration.active or item.get("discarded") or item["data"]["role"] != role
        or item.get("operation_key", str(key)) != str(key)
        or (mode == "reuse" and item.get("reuse_document_id") != document_id)
        or (mode == "publish" and item.get("reuse_document_id") is not None)
    ):
        raise ManifestConflict("Команда не соответствует намерению строки регистрации.")
    return item


def expected_publication(batch_id, item):
    data = registration_data(item)
    data["original_filename"] = item["name"]
    return data, services.publication_fingerprint(
        data, item["size"], item["sha256"],
        batch_id=batch_id if "operation_key" in item else None,
    )


def publication_matches(batch, item, operation):
    data, digest = expected_publication(batch.pk, item)
    if (
        operation.kind != ArchiveKind.PUBLISH or operation.work_id != batch.work_id
        or operation.actor_id != batch.actor_id or operation.size_bytes != item["size"]
        or operation.sha256 != item["sha256"] or operation.payload.get("fingerprint") != digest
    ):
        return False
    if (
        operation.state in (ArchiveState.PENDING, ArchiveState.COMMITTED)
        and operation.payload.get("data") != services.snapshot(data)
    ):
        return False
    if operation.state in (ArchiveState.COMMITTED, ArchiveState.DONE):
        document = operation.document
        return document is not None and (
            document.size_bytes, document.sha256, document.original_filename, document.registered_by_id
        ) == (item["size"], item["sha256"], item["name"], batch.actor_id)
    return operation.state in (ArchiveState.PENDING, ArchiveState.ABORTED)


def item_result(batch, item, *, operation=None, receipt=None):
    conflict = ("conflict", None)
    if item.get("operator_conflict"):
        return conflict
    key = publication_key(batch, item)
    if item.get("operation_key", str(key)) != str(key):
        return conflict
    if operation is not None and not publication_matches(batch, item, operation):
        return conflict
    if receipt is not None:
        document = receipt.document
        if (
            receipt.work_id != batch.work_id or receipt.actor_id != batch.actor_id
            or receipt.role != item["data"]["role"]
            or (document.size_bytes, document.sha256) != (item["size"], item["sha256"])
            or (operation is not None and operation.state != ArchiveState.ABORTED)
            or item.get("discarded")
        ):
            return conflict
        selected = item.get("reuse_document_id")
        # Old completed manifests are historical; never infer a choice for an active one.
        if selected != receipt.document_id and (
            selected is not None or batch.active or "operation_key" in item
        ):
            return conflict
        return "reused", receipt.document_id
    if item.get("discarded"):
        if operation is not None and operation.state != ArchiveState.ABORTED:
            return conflict
        return "discarded", None
    if operation and operation.state in (ArchiveState.COMMITTED, ArchiveState.DONE):
        if item.get("reuse_document_id") is not None:
            return conflict
        return "registered", operation.document_id
    if operation and operation.state == ArchiveState.PENDING and item.get("reuse_document_id") is not None:
        return conflict
    return "pending", None


def item_states(batch, *, suggestions=False):
    items = batch.payload["items"]
    keys = [publication_key(batch, item) for item in items]
    # Do not hide conflicting evidence owned by another Work or actor.
    operations = ArchiveOperation.objects.select_related("document").in_bulk(keys)
    receipts = AttachmentReceipt.objects.select_related("document").in_bulk(keys)
    results = []
    for item, key in zip(items, keys, strict=True):
        operation = operations.get(key)
        state, document = item_result(batch, item, operation=operation, receipt=receipts.get(key))
        pending = operation is not None and operation.state == ArchiveState.PENDING
        matches = []
        if suggestions and state == "pending" and not pending:
            candidates = Document.objects.filter(sha256=item["sha256"], size_bytes=item["size"])
            if item.get("reuse_document_id") is not None:
                candidates = candidates.filter(pk=item["reuse_document_id"])
            matches = list(candidates.select_related("document_type").order_by("-registered_at", "-pk")[:10])
        results.append({
            **item, "state": state, "document_id": document, "matches": matches,
            "durable": pending and state == "pending",
        })
    return results


def result_ids(items):
    return sorted({
        item["document_id"] for item in items
        if item.get("includes_result") and item["state"] in ("registered", "reused")
    })


@transaction.atomic(durable=True)
def finish(batch, actor, *, resolution=None):
    if resolution is None and not batch.active:
        return
    work = Work.objects.select_for_update().get(pk=batch.work_id)
    actor = work_services.locked_actor(actor)
    if resolution is not None:
        previous = batch.payload.get("completion_resolution")
        if previous is not None:
            if (previous["key"], previous["actor"], previous["fingerprint"]) == (
                str(resolution["key"]), actor.pk, resolution["fingerprint"],
            ):
                return
            raise services.ArchiveConflict("Решение о завершении этой регистрации уже зафиксировано.")
        if not batch.active:
            raise services.ArchiveConflict("Регистрация уже обработана.")
    services.check_work(work)
    items = item_states(batch)
    if any(item["state"] == "conflict" for item in items):
        raise ManifestConflict("Противоречивое подтверждение строки. Требуется операторская сверка.")
    if any(item["state"] == "pending" for item in items):
        if resolution is not None:
            raise services.ArchiveConflict("Сначала обработайте оставшиеся файлы.")
        return

    intended_date = batch.payload["completed_on"]
    if resolution is not None:
        if not intended_date:
            raise services.ArchiveConflict("Для этой регистрации завершение не запрашивалось.")
        work_services.check_revision(work, resolution["revision"])
        if resolution["mode"] == "withdraw" and actor.pk != batch.actor_id and not work_services.can_manage(actor, work):
            raise PermissionDenied

    # Release the batch guard within the same transaction as the outcome.
    ArchiveBatch.objects.filter(pk=batch.pk).update(active=False)
    if intended_date and (resolution is None or resolution["mode"] == "complete"):
        if resolution is None:
            text = batch.payload["result"]
            completed_on = date.fromisoformat(intended_date)
            originals = result_ids(items)
            key = digest = None
        else:
            text, completed_on = resolution["text"], resolution["completed_on"]
            originals = resolution["document_ids"]
            key, digest = resolution["key"], resolution["fingerprint"]
            if WorkEvent.objects.filter(command_key=key).exists():
                raise services.ArchiveConflict("Ключ завершения уже использован для другого действия.")
        work_services.finish(
            work, actor, text, completed_on, document_ids=originals,
            registration_key=batch.pk, key=key, digest=digest,
        )
    if resolution is not None:
        batch.payload = {
            **batch.payload,
            "completion_resolution": {
                "key": str(resolution["key"]), "actor": actor.pk,
                "fingerprint": resolution["fingerprint"], "mode": resolution["mode"],
            },
        }
        batch.save(update_fields=["payload"])
    batch.active = False


def try_finish(batch, actor):
    try:
        finish(batch, actor)
    except ManifestConflict:
        # Keep the active intent and show the conflict on the batch page.
        return
    except (ValidationError, PermissionDenied):
        if not batch.payload["completed_on"]:
            raise
        # The files are already durable. The remaining intent is resolved on the batch page.


def resolve(actor, key, command_key, revision, mode, *, text="", completed_on=None, document_ids=()):
    if mode not in ("complete", "withdraw"):
        raise ValidationError("Выберите способ завершения регистрации.")
    with services.operation_lock(key):
        batch = ArchiveBatch.objects.get(pk=key)
        resolution = {
            "mode": mode, "work_id": batch.work_id, "revision": revision,
            "text": text.strip(), "completed_on": completed_on, "document_ids": sorted(set(document_ids)),
        }
        digest = work_services.fingerprint(resolution)
        finish(batch, actor, resolution={**resolution, "key": command_key, "fingerprint": digest})


def registration_data(item):
    data = item["data"].copy()
    for name in ("period_start", "period_end", "document_date"):
        data[name] = date.fromisoformat(data[name]) if data.get(name) else None
    return data


def apply_item(batch, item, *, upload=None, inspected=None, reuse=None, discard=False, confirm=False):
    if upload is not None:
        size, sha256 = inspected if inspected else storage.inspect_upload(upload)
        if (upload.name, size, sha256) != (item["name"], item["size"], item["sha256"]):
            raise services.ArchiveConflict("Выберите исходный файл с прежними именем и содержимым.")
    key = publication_key(batch, item)
    operation = ArchiveOperation.objects.select_related("document").filter(pk=key).first()
    receipt = AttachmentReceipt.objects.select_related("document").filter(pk=key).first()
    state, document_id = item_result(batch, item, operation=operation, receipt=receipt)
    if state == "conflict":
        raise ManifestConflict("Противоречивое подтверждение строки. Требуется операторская сверка.")
    if state != "pending":
        if (discard and state != "discarded") or (reuse is not None and reuse != document_id):
            raise services.ArchiveConflict("По этому файлу уже принято другое решение.")
        return
    if discard:
        services.abandon_publication(batch.actor, batch.work_id, key)
        item["discarded"] = True
        return
    selected = item.get("reuse_document_id")
    if selected is not None:
        if reuse is not None and reuse != selected:
            raise ManifestConflict("Для строки уже выбран другой оригинал.")
        reuse = selected
    if reuse is not None:
        if operation and operation.state != ArchiveState.ABORTED:
            raise services.ArchiveConflict("Сначала выполните сверку начатой публикации.")
        candidate = Document.objects.filter(
            pk=reuse, sha256=item["sha256"], size_bytes=item["size"],
        ).first()
        if candidate is None:
            raise ValidationError("Выбранный оригинал не соответствует этому файлу.")
        item["reuse_document_id"] = candidate.pk
        batch.save(update_fields=["payload"])
        services.attach(batch.actor, batch.work_id, reuse, key, item["data"]["role"], batch_id=batch.pk)
        return
    if operation and operation.state == ArchiveState.PENDING:
        if services.recover(key) == ArchiveState.DONE:
            return
        operation.refresh_from_db()
    if upload is None:
        raise ValidationError("Выберите исходный файл повторно.")
    if operation and operation.state == ArchiveState.ABORTED:
        item["attempt"] += 1
        key = publication_key(batch, item)
        if "operation_key" in item:
            item["operation_key"] = str(key)
    if confirm:
        item["data"]["confirm_duplicate"] = True
    # Persist the decision before the individual operation can make it immutable.
    batch.save(update_fields=["payload"])
    services.register(
        batch.actor, batch.work_id, key, registration_data(item), upload, inspected=(size, sha256),
        batch_id=batch.pk,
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


def submit(actor, key, originals, *, work_id=None, work_data=None, result="", completed_on=None,
           date_defaulted=False):
    items, uploads = prepare(originals)
    with services.operation_lock(key):
        batch, work = begin(
            actor, key, work_id, work_data, items, result=result, completed_on=completed_on,
            date_defaulted=date_defaulted,
        )
        if batch and batch.active:
            for item in batch.payload["items"]:
                upload, size, sha256 = uploads[item["key"]]
                if not item.get("discarded"):
                    process_item(batch, item, upload=upload, inspected=(size, sha256))
            try_finish(batch, actor)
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
        try_finish(batch, actor)



def abort_pending(key, reason):
    """Release an active batch administratively without undoing completed rows."""
    with services.operation_lock(key):
        batch = ArchiveBatch.objects.get(pk=key)
        if not batch.active:
            if batch.payload.get("operator_abort"):
                return
            raise services.ArchiveConflict("Регистрация уже обработана.")
        states = item_states(batch)
        for item, status in zip(batch.payload["items"], states, strict=True):
            if status["state"] == "conflict":
                # Never withdraw or claim contradictory evidence. Its operation can be
                # reconciled separately; retain this diagnostic in the stopped manifest.
                item["operator_conflict"] = reason
                batch.save(update_fields=["payload"])
                continue
            if status["state"] != "pending":
                continue
            outcome = services.abort_pending(publication_key(batch, item), reason, batch=batch)
            if outcome in (None, ArchiveState.ABORTED):
                item["discarded"] = True
                item.pop("error", None)
                batch.save(update_fields=["payload"])
        with transaction.atomic(durable=True):
            Work.objects.select_for_update().get(pk=batch.work_id)
            batch.active = False
            batch.payload["operator_abort"] = reason
            batch.save(update_fields=["active", "payload"])
