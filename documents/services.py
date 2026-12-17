"""Publish original bytes outside short, independent PostgreSQL transactions."""

import logging
from contextlib import contextmanager
from datetime import date

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError, connection, transaction
from django.db.models import Value
from django.db.models.functions import Lower
from django.utils import timezone

from common.context import lock_choices, locked_context
from common.identifiers import normalized_identifier
from directories.models import DocumentType
from work import services as work_services
from work.models import (
    DocumentRole,
    EventKind,
    Work,
    WorkDocument,
    WorkEvent,
    WorkEventDocument,
    WorkStatus,
)

from . import storage
from .models import (
    ArchiveKind,
    ArchiveOperation,
    ArchiveState,
    AttachmentReceipt,
    Document,
    DocumentCorrectionReceipt,
    DocumentEvent,
    DocumentIdentifier,
)

logger = logging.getLogger(__name__)


class ArchiveConflict(ValidationError):
    pass


class DuplicateOriginal(ArchiveConflict):
    def __init__(self, documents):
        self.documents = documents
        super().__init__("В архиве есть оригинал с тем же содержимым.")


@contextmanager
def operation_lock(key):
    # A session lock survives the separate DB commits and is released on disconnect.
    # A 64-bit collision only makes an unrelated operation briefly busy.
    lock_id = int.from_bytes(key.bytes[:8], signed=True)
    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_try_advisory_lock(%s::bigint)", [lock_id])
        if not cursor.fetchone()[0]:
            raise ArchiveConflict("Регистрация уже выполняется. Повторите отправку позже.")
    try:
        yield
    finally:
        if connection.connection is not None:
            with connection.cursor() as cursor:
                cursor.execute("SELECT pg_advisory_unlock(%s::bigint)", [lock_id])


def check_work(work):
    if work.status != WorkStatus.OPEN:
        raise ArchiveConflict("Возобновите работу, чтобы прикрепить документ.")


def check_publication(work, note):
    if note is None:
        check_work(work)
    elif work.status == WorkStatus.OPEN:
        raise ArchiveConflict("Историческое дополнение доступно для закрытой работы.")


def historical_note(note):
    if note is not None:
        note = note.strip()
        if not note or len(note) > 2000:
            raise ValidationError("Укажите пояснение до 2000 символов.")
    return note


def check_role(role):
    if role not in DocumentRole.values:
        raise ValidationError("Выберите назначение документа.")


def checked_classifiers(data):
    check_role(data["role"])
    choices = locked_context(data)
    choices["document_type"] = lock_choices(DocumentType, [data["document_type_id"]])
    return choices


def linked_event(work, document, actor, kind, role, *, key=None, digest=None, text="", changes=None):
    writer = work_services.command_event if key is not None else work_services.event
    entry = writer(
        work, actor, kind, key=key, digest=digest, text=text,
        details={
            "role": role, "role_display": DocumentRole(role).label,
            "document": {
                "filename": document.original_filename, "number": document.number,
                "type": document.document_type.name, "subject": document.subject,
            },
            **({"link_change": changes} if changes else {}),
        },
    )
    WorkEventDocument.objects.create(event=entry, document=document)


def record_link(work, document, actor, role, *, note=None):
    WorkDocument.objects.create(work=work, document=document, role=role)
    linked_event(
        work, document, actor,
        EventKind.DOCUMENT_HISTORICAL if note is not None else EventKind.DOCUMENT_ATTACHED,
        role, text=note or "",
    )


def validate_existing(operation, actor, work_id, digest):
    if (
        operation.kind != ArchiveKind.PUBLISH or operation.actor_id != actor.pk or operation.work_id != work_id
        or operation.payload["fingerprint"] != digest
    ):
        raise ArchiveConflict("Ключ регистрации уже использован для другого запроса.")
    if operation.state == ArchiveState.ABORTED:
        raise ArchiveConflict("Эта регистрация прервана. Откройте новую форму и загрузите файл.")


def check_duplicates(data, sha256):
    if ArchiveOperation.objects.filter(kind=ArchiveKind.PUBLISH, state=ArchiveState.PENDING, sha256=sha256).exists():
        raise ArchiveConflict("Файл с тем же содержимым уже публикуется. Повторите попытку позже.")
    if not data["confirm_duplicate"]:
        matches = list(
            Document.objects.filter(sha256=sha256).select_related("document_type")
            .order_by("-registered_at", "-pk")[:10]
        )
        if matches:
            raise DuplicateOriginal(matches)


def snapshot(data):
    return {
        **data,
        **{
            name: data[name].isoformat() if data[name] is not None else None
            for name in ("period_start", "period_end", "document_date")
        },
    }


def reserve_path(path):
    # Source paths of committed moves stay reserved until cleanup is durable.
    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_advisory_xact_lock(%s, %s)", [867611, 1])
    path_key = Lower(Value(path))
    active = ArchiveOperation.objects.filter(state__in=[ArchiveState.PENDING, ArchiveState.COMMITTED])
    if (
        Document.objects.alias(path_key=Lower("relative_path")).filter(path_key=path_key).exists()
        or active.alias(path_key=Lower("target_path")).filter(path_key=path_key).exists()
        or active.filter(kind=ArchiveKind.MOVE).alias(
            path_key=Lower("source_path"),
        ).filter(path_key=path_key).exists()
    ):
        raise ArchiveConflict("Архивный путь уже занят или зарезервирован.")


def restore_dates(data):
    return {
        **data,
        **{
            name: date.fromisoformat(data[name]) if data[name] is not None else None
            for name in ("period_start", "period_end", "document_date")
        },
    }


@transaction.atomic(durable=True)
def reserve(actor, work_id, key, data, size, sha256, digest, *, note=None, batch_id=None):
    work = Work.objects.select_for_update().get(pk=work_id)
    actor = work_services.locked_actor(actor)
    check_batch_key(work_id, actor.pk, key, batch_id=batch_id, mode="publish", role=data["role"])
    check_publication(work, note)
    choices = checked_classifiers(data)
    now = timezone.now()
    path = storage.archive_path(key, data, choices, timezone.localdate(now))
    reserve_path(path)
    check_duplicates(data, sha256)
    return ArchiveOperation.objects.create(
        id=key, work=work, actor=actor, created_at=now, target_path=path,
        size_bytes=size, sha256=sha256, payload={
            "data": snapshot(data), "fingerprint": digest,
            **({"historical_note": note} if note is not None else {}),
        },
    )


@transaction.atomic(durable=True)
def commit_document(operation):
    work = Work.objects.select_for_update().get(pk=operation.work_id)
    actor = work_services.locked_actor(operation.actor)
    operation = ArchiveOperation.objects.select_for_update().get(pk=operation.pk)
    if operation.state != ArchiveState.PENDING:
        raise ArchiveConflict("Состояние регистрации изменилось.")
    note = operation.payload.get("historical_note")
    check_publication(work, note)
    data = restore_dates(operation.payload["data"])
    checked_classifiers(data)
    document = Document.objects.create(
        **{
            name: data[name] for name in (
                "direction_id", "period_start", "period_end", "subject",
                "document_type_id", "number", "document_date", "original_filename",
            )
        },
        registered_by=actor, registered_at=operation.created_at,
        relative_path=operation.target_path, size_bytes=operation.size_bytes, sha256=operation.sha256,
    )
    document.organizations.set(data["organizations"])
    document.sites.set(data["sites"])
    DocumentIdentifier.objects.bulk_create([
        DocumentIdentifier(document=document, value=value, normalized=normalized_identifier(value))
        for value in data["identifiers"]
    ])
    record_link(work, document, actor, data["role"], note=note)
    operation.document = document
    operation.state = ArchiveState.COMMITTED
    operation.save(update_fields=["document", "state"])
    return operation


def finish_operation(operation, archive, staging):
    if operation.state == ArchiveState.PENDING:
        with storage.published_original(archive, staging, operation):
            operation = commit_document(operation)
    if operation.state == ArchiveState.COMMITTED:
        storage.clean_staging(archive, staging, operation)
        ArchiveOperation.objects.filter(pk=operation.pk, state=ArchiveState.COMMITTED).update(
            state=ArchiveState.DONE, finished_at=timezone.now(), payload={
                "fingerprint": operation.payload["fingerprint"],
            },
        )
    return operation.document


def check_batch_key(work_id, actor_id, key, **options):
    from .batch import authorize_item

    return authorize_item(work_id, actor_id, key, **options)


def publication_fingerprint(data, size, sha256, *, note=None, batch_id=None):
    return work_services.fingerprint({
        "data": data, "size": size, "sha256": sha256,
        **({"historical_note": note} if note is not None else {}),
        **({"batch": str(batch_id)} if batch_id is not None else {}),
    })


def register(actor, work_id, key, data, upload, *, inspected=None, note=None, batch_id=None):
    if not actor.is_active:
        raise PermissionDenied
    note = historical_note(note)
    if note is not None and data["role"] != DocumentRole.MATERIAL:
        raise ValidationError("Исторический оригинал регистрируется как материал.")
    size, sha256 = inspected if inspected else storage.inspect_upload(upload)
    data = {**data, "original_filename": upload.name}
    with operation_lock(key):
        item = check_batch_key(work_id, actor.pk, key, batch_id=batch_id, mode="publish", role=data["role"])
        digest = publication_fingerprint(
            data, size, sha256, note=note,
            batch_id=batch_id if item is not None and "operation_key" in item else None,
        )
        if item is not None:
            from .batch import expected_publication

            _, expected = expected_publication(batch_id, item)
            if digest != expected:
                raise ArchiveConflict("Публикация не соответствует намерению строки регистрации.")
        if AttachmentReceipt.objects.filter(pk=key).exists():
            raise ArchiveConflict("Ключ уже использован для прикрепления.")
        operation = ArchiveOperation.objects.filter(pk=key).first()
        if operation:
            validate_existing(operation, actor, work_id, digest)
            if operation.state == ArchiveState.DONE:
                return operation.document
        else:
            if (
                DocumentEvent.objects.filter(command_key=key).exists()
                or DocumentCorrectionReceipt.objects.filter(pk=key).exists()
            ):
                raise ArchiveConflict("Ключ уже использован для исправления оригинала.")
            check_publication(Work.objects.only("status").get(pk=work_id), note)
            check_duplicates(data, sha256)
        with storage.storage_roots() as (archive, staging):
            if operation is None:
                created = storage.stage_upload(staging, key.hex, upload, size, sha256)
                try:
                    operation = reserve(
                        actor, work_id, key, data, size, sha256, digest, note=note, batch_id=batch_id,
                    )
                except (ValidationError, PermissionDenied):
                    if created:
                        storage.discard_staged(staging, key.hex, size, sha256)
                    raise
            try:
                return finish_operation(operation, archive, staging)
            except (OSError, storage.ArchiveError):
                # The business commit is final even when technical cleanup needs reconcile.
                committed = ArchiveOperation.objects.get(pk=operation.pk)
                if committed.state != ArchiveState.COMMITTED:
                    raise
                logger.exception("Archive cleanup pending for %s", operation.pk)
                return committed.document


def recover(key):
    with operation_lock(key):
        operation = ArchiveOperation.objects.get(pk=key)
        if operation.state in (ArchiveState.DONE, ArchiveState.ABORTED):
            return operation.state
        if operation.kind == ArchiveKind.MOVE:
            from .corrections import finish_move

            with storage.archive_directory() as archive:
                finish_move(operation, archive)
            return ArchiveState.DONE
        with storage.storage_roots() as (archive, staging):
            if operation.state == ArchiveState.PENDING:
                try:
                    with storage.open_regular(staging, key.hex):
                        pass
                except FileNotFoundError:
                    if storage.archive_file_exists(archive, operation.target_path):
                        raise storage.ArchiveError("Оригинал есть, принадлежность операции не подтверждена.")
                    return mark_aborted(operation, "Файл отсутствует в staging и в архиве.")
                if operation.payload.get("historical_note") is None and operation.work.status != WorkStatus.OPEN:
                    # C06.2 could close a Work while its single publication was still pending.
                    storage.withdraw_uncommitted_link(archive, staging, key.hex, operation)
                    return mark_aborted(
                        operation, "Работа уже закрыта. Исходный файл сохранён в staging для сверки.",
                    )
            finish_operation(operation, archive, staging)
            return ArchiveState.DONE


def attachment_replay(actor, work_id, document_id, key, role):
    receipt = AttachmentReceipt.objects.filter(pk=key).first()
    if receipt is not None:
        if (receipt.actor_id, receipt.work_id, receipt.document_id, receipt.role) != (
            actor.pk, work_id, document_id, role,
        ):
            raise ArchiveConflict("Ключ прикрепления уже использован для другого запроса.")
        return True
    digest = work_services.fingerprint({"document": document_id, "role": role})
    return work_services.replay(actor, key, EventKind.DOCUMENT_ATTACHED, digest, work_id)


def attach(actor, work_id, document_id, key, role, *, batch_id=None):
    check_role(role)
    with operation_lock(key):
        try:
            with transaction.atomic():
                work = Work.objects.select_for_update().get(pk=work_id)
                actor = work_services.locked_actor(actor)
                item = check_batch_key(
                    work_id, actor.pk, key, batch_id=batch_id, mode="reuse",
                    role=role, document_id=document_id,
                )
                operation = ArchiveOperation.objects.filter(pk=key).first()
                if operation is not None and (
                    batch_id is None or operation.state != ArchiveState.ABORTED
                    or operation.kind != ArchiveKind.PUBLISH or operation.work_id != work_id
                    or operation.actor_id != actor.pk
                ):
                    raise ArchiveConflict("Ключ уже использован для архивной операции.")
                if item is not None and not AttachmentReceipt.objects.filter(pk=key).exists():
                    if WorkEvent.objects.filter(command_key=key).exists():
                        raise ArchiveConflict("Ключ уже использован для другой команды.")
                elif attachment_replay(actor, work_id, document_id, key, role):
                    return
                check_work(work)
                document = Document.objects.select_for_update(of=("self",)).select_related("document_type").get(
                    pk=document_id,
                )
                if item is not None and (document.size_bytes, document.sha256) != (item["size"], item["sha256"]):
                    raise ArchiveConflict("Оригинал не соответствует намерению строки регистрации.")
                AttachmentReceipt.objects.create(
                    id=key, actor=actor, work=work, document=document, role=role,
                )
                if not WorkDocument.objects.filter(work=work, document=document, role=role).exists():
                    record_link(work, document, actor, role)
        except IntegrityError as exc:
            if not work_services.is_unique_violation(exc, "documents_attachmentreceipt_pkey"):
                raise
            if not attachment_replay(actor, work_id, document_id, key, role):
                raise


def abandon_publication(actor, work_id, key):
    """Release an unpublished batch item without touching an archive entry."""
    with operation_lock(key):
        operation = ArchiveOperation.objects.filter(pk=key).first()
        if operation is None:
            return
        if operation.kind != ArchiveKind.PUBLISH or operation.actor_id != actor.pk or operation.work_id != work_id:
            raise ArchiveConflict("Ключ регистрации уже используется другой операцией.")
        if operation.state == ArchiveState.ABORTED:
            return
        if operation.state != ArchiveState.PENDING:
            raise ArchiveConflict("Оригинал уже зарегистрирован.")
        with storage.storage_roots() as (archive, staging):
            if storage.archive_file_exists(archive, operation.target_path):
                raise ArchiveConflict(
                    "По архивному пути уже есть файл. Сначала выполните сверку публикации."
                )
            try:
                storage.discard_staged(staging, key.hex, operation.size_bytes, operation.sha256)
            except FileNotFoundError:
                pass
            mark_aborted(operation, "Пользователь подтвердил отказ от неопубликованного оригинала.")



def mark_aborted(operation, reason):
    if not ArchiveOperation.objects.filter(pk=operation.pk, state=ArchiveState.PENDING).update(
        state=ArchiveState.ABORTED, finished_at=timezone.now(), reason=reason,
        payload={"fingerprint": operation.payload["fingerprint"]},
    ):
        raise ArchiveConflict("Состояние архивной операции изменилось.")
    return ArchiveState.ABORTED


def abort_pending(key, reason, *, batch=None):
    """Stop an unpublished operation under its existing recovery lock."""
    with operation_lock(key):
        if batch is None:
            operation = ArchiveOperation.objects.get(pk=key)
        else:
            operation = ArchiveOperation.objects.filter(pk=key).first()
            if operation is None:
                return None
            if (operation.kind, operation.work_id, operation.actor_id) != (
                ArchiveKind.PUBLISH, batch.work_id, batch.actor_id,
            ):
                raise ArchiveConflict("Намерение не принадлежит этой регистрации.")
            if operation.state != ArchiveState.PENDING:
                return operation.state
        if operation.state == ArchiveState.ABORTED:
            return ArchiveState.ABORTED
        if operation.state != ArchiveState.PENDING:
            raise ArchiveConflict("Состоявшуюся архивную операцию нужно сверить.")
        if operation.kind == ArchiveKind.MOVE:
            if not Document.objects.filter(pk=operation.document_id, relative_path=operation.source_path).exists():
                raise storage.ArchiveError("Архивный путь документа не соответствует перемещению.")
            *folders, name = storage.archive_parts(operation.source_path)
            with storage.archive_directory() as archive, storage.directory(folders, parent=archive) as source:
                storage.withdraw_uncommitted_link(archive, source, name, operation, move=True)
        else:
            with storage.storage_roots() as (archive, staging):
                try:
                    storage.withdraw_uncommitted_link(archive, staging, key.hex, operation)
                except FileNotFoundError:
                    if storage.archive_file_exists(archive, operation.target_path):
                        raise storage.ArchiveError("Оригинал есть, принадлежность операции не подтверждена.") from None
        return mark_aborted(operation, reason)
