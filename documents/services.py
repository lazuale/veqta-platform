"""Publish original bytes outside short, independent PostgreSQL transactions."""

import logging
from contextlib import contextmanager

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import connection, transaction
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
    ArchiveOperation,
    ArchiveState,
    Document,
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


def linked_event(work, document, actor, kind, role, *, key=None, text="", changes=None):
    writer = work_services.command_event if key is not None else work_services.event
    entry = writer(
        work,
        actor,
        kind,
        key=key,
        text=text,
        details={
            "role": role,
            "role_display": DocumentRole(role).label,
            "document": {
                "filename": document.original_filename,
                "number": document.number,
                "type": document.document_type.name,
                "subject": document.subject,
            },
            **({"link_change": changes} if changes else {}),
        },
    )
    WorkEventDocument.objects.create(event=entry, document=document)


def bump_link_revision(work):
    work.revision += 1
    work.save(update_fields=["revision"])


def record_link(work, document, actor, role, *, note=None, key=None):
    WorkDocument.objects.create(work=work, document=document, role=role)
    linked_event(
        work,
        document,
        actor,
        EventKind.DOCUMENT_HISTORICAL if note is not None else EventKind.DOCUMENT_ATTACHED,
        role,
        text=note or "",
        key=key,
    )
    bump_link_revision(work)


def reject_used_key(operation, actor, work_id):
    if operation.actor_id != actor.pk or operation.work_id != work_id:
        raise ArchiveConflict("Ключ регистрации уже использован для другого запроса.")
    if operation.state == ArchiveState.PUBLISHED:
        raise ArchiveConflict("Оригинал уже зарегистрирован. Откройте актуальную карточку работы.")
    if operation.state == ArchiveState.PENDING:
        raise ArchiveConflict("Попытка не завершена. Требуется сверка архива.")
    raise ArchiveConflict("Попытка прекращена. Откройте новую форму и загрузите файл.")


def check_duplicates(data, sha256):
    if ArchiveOperation.objects.filter(state=ArchiveState.PENDING, sha256=sha256).exists():
        raise ArchiveConflict("Файл с тем же содержимым уже публикуется. Повторите попытку позже.")
    if not data["confirm_duplicate"]:
        matches = list(
            Document.objects.filter(sha256=sha256)
            .select_related("document_type")
            .order_by("-registered_at", "-pk")[:10]
        )
        if matches:
            raise DuplicateOriginal(matches)


def reserve_path(path):
    # Serialize both path reservation and the pending-SHA-256 check.
    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_advisory_xact_lock(%s, %s)", [867611, 1])
    path_key = Lower(Value(path))
    active = ArchiveOperation.objects.filter(state=ArchiveState.PENDING)
    if (
        Document.objects.alias(path_key=Lower("relative_path")).filter(path_key=path_key).exists()
        or active.alias(path_key=Lower("target_path")).filter(path_key=path_key).exists()
    ):
        raise ArchiveConflict("Архивный путь уже занят или зарезервирован.")


@transaction.atomic(durable=True)
def reserve(actor, work_id, key, data, size, sha256, *, note=None):
    work = Work.objects.select_for_update().get(pk=work_id)
    actor = work_services.locked_actor(actor)
    check_publication(work, note)
    choices = checked_classifiers(data)
    now = timezone.now()
    path = storage.archive_path(key, data, choices, timezone.localdate(now))
    reserve_path(path)
    check_duplicates(data, sha256)
    return ArchiveOperation.objects.create(
        id=key,
        work=work,
        actor=actor,
        created_at=now,
        target_path=path,
        size_bytes=size,
        sha256=sha256,
    )


@transaction.atomic(durable=True)
def commit_document(operation, data, *, note=None):
    work = Work.objects.select_for_update().get(pk=operation.work_id)
    actor = work_services.locked_actor(operation.actor)
    operation = ArchiveOperation.objects.select_for_update().get(pk=operation.pk)
    if operation.state != ArchiveState.PENDING:
        raise ArchiveConflict("Состояние регистрации изменилось.")
    check_publication(work, note)
    checked_classifiers(data)
    document = Document.objects.create(
        **{
            name: data[name]
            for name in (
                "direction_id",
                "period_start",
                "period_end",
                "subject",
                "document_type_id",
                "number",
                "document_date",
                "original_filename",
            )
        },
        registered_by=actor,
        registered_at=operation.created_at,
        relative_path=operation.target_path,
        size_bytes=operation.size_bytes,
        sha256=operation.sha256,
    )
    document.organizations.set(data["organizations"])
    document.sites.set(data["sites"])
    DocumentIdentifier.objects.bulk_create(
        [
            DocumentIdentifier(
                document=document, value=value, normalized=normalized_identifier(value)
            )
            for value in data["identifiers"]
        ]
    )
    record_link(work, document, actor, data["role"], note=note)
    operation.document = document
    operation.state = ArchiveState.PUBLISHED
    operation.finished_at = timezone.now()
    operation.save(update_fields=["document", "state", "finished_at"])
    return operation


def register(actor, work_id, key, data, upload, *, note=None):
    if not actor.is_active:
        raise PermissionDenied
    note = historical_note(note)
    if note is not None and data["role"] != DocumentRole.MATERIAL:
        raise ValidationError("Исторический оригинал регистрируется как материал.")
    with operation_lock(key):
        operation = ArchiveOperation.objects.filter(pk=key).first()
        if operation:
            reject_used_key(operation, actor, work_id)
        check_publication(Work.objects.only("status").get(pk=work_id), note)
        size, sha256 = storage.inspect_upload(upload)
        data = {**data, "original_filename": upload.name}
        check_duplicates(data, sha256)
        with storage.storage_roots() as (archive, staging):
            storage.stage_upload(staging, key.hex, upload, size, sha256)
            try:
                operation = reserve(actor, work_id, key, data, size, sha256, note=note)
            except ValidationError, PermissionDenied, storage.ArchiveError:
                storage.discard_staged(staging, key.hex, size, sha256)
                raise
            try:
                with storage.published_original(archive, staging, operation):
                    operation = commit_document(operation, data, note=note)
            except ValidationError, PermissionDenied:
                # The subject transaction has rolled back. Preserve the staged bytes.
                abort_operation(operation, archive, staging, "Предметная регистрация отклонена.")
                raise
            # A database/IO failure before the confirmed commit is deliberately
            # not caught here: reconcile under a fresh lock, never guess its outcome.
            try:
                storage.clean_staging(archive, staging, operation)
            except OSError, storage.ArchiveError:
                logger.exception("Archive cleanup pending for %s", operation.pk)
            return operation.document


@transaction.atomic
def attach(actor, work_id, document_id, key, role, *, revision):
    check_role(role)
    work = Work.objects.select_for_update().get(pk=work_id)
    actor = work_services.locked_actor(actor)
    check_work(work)
    work_services.check_revision(work, revision)
    if WorkEvent.objects.filter(command_key=key).exists():
        raise ArchiveConflict("Ключ операции уже использован для другого действия.")
    document = (
        Document.objects.select_for_update(of=("self",))
        .select_related("document_type")
        .get(
            pk=document_id,
        )
    )
    if WorkDocument.objects.filter(work=work, document=document, role=role).exists():
        return False
    record_link(work, document, actor, role, key=key)
    return True


def abort_operation(operation, archive, staging, reason):
    # Never unlink a path owned by a registered Document, even on inconsistent data.
    operation = ArchiveOperation.objects.get(pk=operation.pk)
    if (
        operation.state != ArchiveState.PENDING
        or Document.objects.alias(
            path_key=Lower("relative_path"),
        )
        .filter(path_key=Lower(Value(operation.target_path)))
        .exists()
    ):
        raise ArchiveConflict("Принадлежность незарегистрированного файла не подтверждена.")
    try:
        storage.withdraw_uncommitted_link(archive, staging, operation)
    except FileNotFoundError:
        if storage.archive_file_exists(archive, operation.target_path):
            raise storage.ArchiveError(
                "Оригинал есть, принадлежность операции не подтверждена."
            ) from None
    if not ArchiveOperation.objects.filter(pk=operation.pk, state=ArchiveState.PENDING).update(
        state=ArchiveState.ABORTED,
        finished_at=timezone.now(),
        reason=reason,
    ):
        raise ArchiveConflict("Состояние архивной операции изменилось.")
    return ArchiveState.ABORTED


def abort_pending(key, reason):
    with operation_lock(key):
        operation = ArchiveOperation.objects.get(pk=key)
        if operation.state == ArchiveState.ABORTED:
            return ArchiveState.ABORTED
        with storage.storage_roots() as (archive, staging):
            return abort_operation(operation, archive, staging, reason)


def cleanup_published(key):
    with operation_lock(key):
        operation = ArchiveOperation.objects.select_related("document").get(pk=key)
        document = operation.document
        if operation.state != ArchiveState.PUBLISHED or (
            document.relative_path,
            document.size_bytes,
            document.sha256,
        ) != (operation.target_path, operation.size_bytes, operation.sha256):
            raise ArchiveConflict("Публикация не подтверждена.")
        with storage.storage_roots() as (archive, staging):
            storage.clean_staging(archive, staging, operation)
