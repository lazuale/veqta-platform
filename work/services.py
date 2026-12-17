"""One transactional write path for each operation; no model signals."""

from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError, transaction
from django.utils import timezone
from psycopg.errors import UniqueViolation

from common.context import context_snapshot, lock_choices, locked_context, saved_reference
from common.errors import CommandConflict
from common.identifiers import normalized_identifier
from directories.models import Operation

from .models import (
    CancellationKind,
    DocumentRole,
    EventKind,
    Request,
    RequestStatus,
    Work,
    WorkEvent,
    WorkEventDocument,
    WorkIdentifier,
    WorkStatus,
)

User = get_user_model()
CONTEXT_KEYS = (
    "direction_id",
    "operation_id",
    "subject",
    "description",
    "period_start",
    "period_end",
    "assignee_id",
    "priority",
    "due_on",
)


def can_manage(actor, work):
    return actor.is_active and (work.assignee_id == actor.pk or actor.has_perm("work.manage_work"))


def check_command_key(
    key,
    *,
    message="Ключ операции уже использован для другого действия. Откройте актуальную карточку.",
):
    if WorkEvent.objects.filter(command_key=key).exists():
        raise CommandConflict(message)


def lock_actors(actor, assignee_id=None):
    ids = sorted({value for value in (actor.pk, assignee_id) if value is not None})
    users = {
        user.pk: user for user in User.objects.select_for_update().filter(pk__in=ids).order_by("pk")
    }
    current = users.get(actor.pk)
    if current is None or not current.is_active:
        raise PermissionDenied
    return current, users.get(assignee_id)


def check_assignee(target, assignee_id, previous_assignee=None):
    if assignee_id is not None and (
        target is None or (not target.is_active and assignee_id != previous_assignee)
    ):
        raise ValidationError("Ответственный недоступен.")


def locked_actor(actor, assignee_id=None, previous_assignee=None):
    current, target = lock_actors(actor, assignee_id)
    check_assignee(target, assignee_id, previous_assignee)
    return current


def lock_work_request(actor, work_id, request_id=None):
    """Lock parent, active actor and optional scoped Request in that order."""
    work = Work.objects.select_for_update().get(pk=work_id)
    actor = locked_actor(actor)
    request = None
    if request_id is not None:
        request = Request.objects.select_for_update().filter(pk=request_id, work=work).first()
        if request is None:
            raise ValidationError("Запрос не принадлежит этой работе.")
    return work, actor, request


def validate_context(data, work=None):
    locked_context(data, work)
    (operation,) = lock_choices(
        Operation,
        [data["operation_id"]],
        [work.operation_id] if work else (),
    )
    if operation.code == "other" and not data["subject"].strip():
        raise ValidationError("Уточните предмет работы.")


def snapshot(work):
    return {
        **context_snapshot(work),
        "operation": saved_reference(work.operation),
        "description": work.description,
        "assignee": saved_reference(work.assignee),
        "priority": work.priority,
        "due_on": work.due_on.isoformat() if work.due_on else None,
        "identifiers": list(work.identifiers.order_by("value").values_list("value", flat=True)),
    }


def apply_context(work, data):
    for name in CONTEXT_KEYS:
        setattr(work, name, data[name])
    work.save(update_fields=None if work.pk is None else (*CONTEXT_KEYS, "revision"))
    work.organizations.set(data["organizations"])
    work.sites.set(data["sites"])
    existing = set(work.identifiers.values_list("value", flat=True))
    wanted = set(data["identifiers"])
    work.identifiers.exclude(value__in=wanted).delete()
    WorkIdentifier.objects.bulk_create(
        [
            WorkIdentifier(work=work, value=value, normalized=normalized_identifier(value))
            for value in data["identifiers"]
            if value not in existing
        ]
    )


def event(
    work,
    actor,
    kind,
    *,
    key=None,
    text="",
    occurred_on=None,
    details=None,
    request=None,
    reminder=None,
    recorded_at=None,
):
    if details is not None and not isinstance(details, dict):
        raise TypeError("WorkEvent details must be a dict.")
    return WorkEvent.objects.create(
        work=work,
        actor=actor,
        kind=kind,
        command_key=key,
        text=text,
        request=request,
        occurred_on=occurred_on,
        details={} if details is None else details,
        reminder=reminder,
        recorded_at=recorded_at if recorded_at is not None else timezone.now(),
    )


def is_unique_violation(exc, constraint):
    cause = exc.__cause__
    return isinstance(cause, UniqueViolation) and cause.diag.constraint_name == constraint


def command_event(work, actor, kind, *, key, **values):
    # All callers execute inside their subject transaction. A conflict aborts it.
    try:
        return event(work, actor, kind, key=key, **values)
    except IntegrityError as exc:
        if is_unique_violation(exc, "work_workevent_command_key_key"):
            raise CommandConflict("Ключ операции уже использован для другого действия.") from exc
        raise


def check_archive_idle(work):
    from documents.models import ArchiveOperation, ArchiveState

    if ArchiveOperation.objects.filter(
        work=work,
        state=ArchiveState.PENDING,
    ).exists():
        raise CommandConflict(
            "Сначала завершите регистрацию документов или выполните сверку архива."
        )


def result_originals(work):
    from documents.models import Document

    links = work.document_links.filter(role=DocumentRole.RESULT).values("document_id")
    return Document.objects.filter(pk__in=links)


def validate_completion(text, completed_on, has_documents):
    if completed_on is None or completed_on > timezone.localdate():
        raise ValidationError("Укажите действительную дату выполнения.")
    if not text.strip() and not has_documents:
        raise ValidationError("Укажите текст результата или выберите подтверждающий оригинал.")


def result_snapshot(document):
    context = [document.direction.name]
    context.extend(item.name for item in document.organizations.all())
    context.extend(item.name for item in document.sites.all())
    if document.period_start:
        context.append(f"{document.period_start:%d.%m.%Y}–{document.period_end:%d.%m.%Y}")
    return {
        "title": document.title,
        "filename": document.original_filename,
        "context": " · ".join(context),
    }


def finish(
    work, actor, result, completed_on, *, document_ids=(), initial_registration=False, key=None
):
    """Called within the transaction that locked Work and the current actor or created Work."""
    if not (initial_registration or can_manage(actor, work)):
        raise PermissionDenied
    if work.status != WorkStatus.OPEN:
        raise CommandConflict("Работа уже закрыта.")
    check_archive_idle(work)
    if work.requests.filter(status=RequestStatus.WAITING).exists():
        raise CommandConflict("Завершите или отмените запросы, по которым ожидается ответ.")
    result = result.strip()
    wanted = set(document_ids)
    validate_completion(result, completed_on, bool(wanted))
    documents = list(
        result_originals(work)
        .filter(pk__in=wanted)
        .order_by("pk")
        .select_for_update()
        .prefetch_related("document_type", "direction", "organizations", "sites")
    )
    if len(documents) != len(wanted):
        raise ValidationError(
            "Выберите зарегистрированные оригиналы этой работы с назначением «Результат»."
        )
    details = {}
    if documents:
        details["originals"] = {
            str(document.pk): result_snapshot(document) for document in documents
        }
    completed = command_event(
        work,
        actor,
        EventKind.COMPLETED,
        key=key,
        text=result,
        occurred_on=completed_on,
        details=details,
    )
    WorkEventDocument.objects.bulk_create(
        [WorkEventDocument(event=completed, document=document) for document in documents]
    )
    work.status = WorkStatus.COMPLETED
    work.completed_on = completed_on
    work.closed_at = completed.recorded_at
    work.closed_by = actor
    work.revision += 1
    work.save(update_fields=["status", "completed_on", "closed_at", "closed_by", "revision"])
    from .reminder_services import stop_active

    stop_active(work, actor, completed.recorded_at, "Работа завершена.")


@transaction.atomic
def register(actor, key, data, *, result="", completed_on=None):
    actor, target = lock_actors(actor, data["assignee_id"])
    check_command_key(
        key,
        message="Работа уже зарегистрирована или ключ операции использован. Откройте актуальную карточку.",
    )
    check_assignee(target, data["assignee_id"])
    validate_context(data)
    work = Work(created_by=actor)
    apply_context(work, data)
    command_event(work, actor, EventKind.REGISTERED, key=key, details={"context": snapshot(work)})
    if completed_on is not None or result:
        finish(work, actor, result, completed_on, initial_registration=True)
    return work


def check_revision(work, revision):
    if revision != work.revision:
        raise CommandConflict("Работа была изменена. Откройте её заново перед сохранением.")


@transaction.atomic
def edit(actor, work_id, key, revision, data):
    work = Work.objects.select_for_update().get(pk=work_id)
    actor, target = lock_actors(actor, data["assignee_id"])
    if not can_manage(actor, work):
        raise PermissionDenied
    check_revision(work, revision)
    check_command_key(key)
    check_assignee(target, data["assignee_id"], work.assignee_id)
    if work.status != WorkStatus.OPEN and any(
        data[name] != getattr(work, name) for name in ("assignee_id", "priority", "due_on")
    ):
        raise CommandConflict("Возобновите работу перед изменением обязательств.")
    validate_context(data, work)
    before = snapshot(work)
    work.revision += 1
    apply_context(work, data)
    # FK objects and M:N are read from the committed candidate, not stale form instances.
    work.refresh_from_db()
    after = snapshot(work)
    changes = {
        name: {"old": value, "new": after[name]}
        for name, value in before.items()
        if value != after[name]
    }
    if not changes:
        transaction.set_rollback(True)
        return False
    command_event(work, actor, EventKind.EDITED, key=key, details={"changes": changes})
    return work


@transaction.atomic
def act(
    actor,
    work_id,
    key,
    revision,
    kind,
    *,
    text="",
    completed_on=None,
    cancellation_kind="",
    document_ids=(),
):
    work = Work.objects.select_for_update().get(pk=work_id)
    actor = locked_actor(actor)
    if kind not in (EventKind.COMMENT, EventKind.ASSIGNED) and not can_manage(actor, work):
        raise PermissionDenied
    check_command_key(key)
    if kind != EventKind.COMMENT:
        check_revision(work, revision)
    if kind in (EventKind.CANCELLED, EventKind.ASSIGNED) and work.status != WorkStatus.OPEN:
        raise CommandConflict("Работа уже закрыта.")
    if kind in (EventKind.COMMENT, EventKind.CANCELLED, EventKind.REOPENED) and not text.strip():
        raise ValidationError("Укажите содержание действия.")
    if kind == EventKind.COMPLETED:
        finish(work, actor, text, completed_on, document_ids=document_ids, key=key)
        return work
    details = {}
    if kind == EventKind.CANCELLED:
        check_archive_idle(work)
        if cancellation_kind not in CancellationKind.values:
            raise ValidationError("Укажите тип причины отмены.")
        work.status = WorkStatus.CANCELLED
        work.cancellation_kind = cancellation_kind
        work.closed_at = timezone.now()
        work.closed_by = actor
        from .reminder_services import stop_active
        from .request_services import cancel_waiting

        cancel_waiting(work, actor, cancellation_kind, text, work.closed_at)
        stop_active(work, actor, work.closed_at, "Работа отменена.")
        details["cancellation_kind"] = cancellation_kind
    elif kind == EventKind.REOPENED:
        check_archive_idle(work)
        if work.status == WorkStatus.OPEN:
            raise CommandConflict("Работа уже открыта.")
        details["previous_status"] = work.status
        work.status = WorkStatus.OPEN
        work.completed_on = work.closed_at = work.closed_by = None
        work.cancellation_kind = ""
    elif kind == EventKind.ASSIGNED:
        if work.assignee_id == actor.pk:
            return False
        details["changes"] = {
            "assignee": {
                "old": saved_reference(work.assignee),
                "new": saved_reference(actor),
            }
        }
        work.assignee = actor
    elif kind != EventKind.COMMENT:
        raise ValidationError("Неизвестное действие.")
    if kind != EventKind.COMMENT:
        work.revision += 1
        fields = (
            ("assignee_id", "revision")
            if kind == EventKind.ASSIGNED
            else (
                "status",
                "completed_on",
                "closed_at",
                "closed_by",
                "cancellation_kind",
                "revision",
            )
        )
        work.save(update_fields=fields)
    command_event(
        work,
        actor,
        kind,
        key=key,
        text=text,
        details=details,
        recorded_at=work.closed_at if kind == EventKind.CANCELLED else None,
    )
    return work
