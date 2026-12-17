"""One transactional write path for each operation; no model signals."""

import hashlib
import json
from datetime import date

from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError, transaction
from django.db.models import Q
from django.utils import timezone
from psycopg.errors import UniqueViolation

from common.context import lock_choices, locked_context
from common.identifiers import normalized_identifier
from directories.models import Operation

from .models import (
    CancellationKind,
    DocumentRole,
    EventKind,
    RequestStatus,
    Work,
    WorkEvent,
    WorkEventDocument,
    WorkIdentifier,
    WorkStatus,
)

User = get_user_model()
CONTEXT_KEYS = (
    "direction_id", "operation_id", "subject", "description", "period_start", "period_end",
    "assignee_id", "priority", "due_on",
)


def can_manage(actor, work):
    return actor.is_active and (
        work.assignee_id == actor.pk or actor.has_perm("work.manage_work")
    )


def fingerprint(data):
    return hashlib.sha256(
        json.dumps(data, sort_keys=True, ensure_ascii=False, default=str).encode()
    ).hexdigest()


def replay(actor, key, kind, digest, work_id=None, *, legacy_digest=None):
    event = WorkEvent.objects.filter(command_key=key).first()
    if event is None:
        return None
    if (
        event.actor_id != actor.pk or event.kind != kind
        or (work_id is not None and event.work_id != work_id)
        or (event.details.get("fingerprint") != digest
            and (legacy_digest is None or event.details.get("fingerprint") != legacy_digest))
    ):
        raise ValidationError("Ключ операции уже использован для другого действия.")
    return event.work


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


def validate_context(data, work=None):
    locked_context(data, work)
    operation, = lock_choices(
        Operation, [data["operation_id"]], [work.operation_id] if work else (),
    )
    if operation.code == "other" and not data["subject"].strip():
        raise ValidationError("Уточните предмет работы.")


def snapshot(work):
    def reference(item):
        return {"id": item.pk, "name": str(item)} if item is not None else None

    return {
        "direction": reference(work.direction),
        "operation": reference(work.operation),
        "organizations": [reference(item) for item in work.organizations.order_by("pk")],
        "sites": [reference(item) for item in work.sites.order_by("pk")],
        "period_start": str(work.period_start) if work.period_start else None,
        "period_end": str(work.period_end) if work.period_end else None,
        "subject": work.subject,
        "description": work.description,
        "assignee": reference(work.assignee),
        "priority": work.priority,
        "due_on": str(work.due_on) if work.due_on else None,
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
    WorkIdentifier.objects.bulk_create([
        WorkIdentifier(work=work, value=value, normalized=normalized_identifier(value))
        for value in data["identifiers"] if value not in existing
    ])


def event(
    work, actor, kind, *, key=None, digest=None, text="", occurred_on=None, details=None,
    request=None, reminder=None, recorded_at=None,
):
    details = dict(details or {})
    if key is not None:
        details["fingerprint"] = digest
    return WorkEvent.objects.create(
        work=work, actor=actor, kind=kind, command_key=key, text=text, request=request,
        occurred_on=occurred_on, details=details, reminder=reminder,
        recorded_at=recorded_at if recorded_at is not None else timezone.now(),
    )


def is_unique_violation(exc, constraint):
    cause = exc.__cause__
    return isinstance(cause, UniqueViolation) and cause.diag.constraint_name == constraint


def command_event(work, actor, kind, *, key, digest, text="", occurred_on=None, details=None):
    try:
        with transaction.atomic():
            return event(work, actor, kind, key=key, digest=digest, text=text,
                         occurred_on=occurred_on, details=details)
    except IntegrityError as exc:
        if is_unique_violation(exc, "work_workevent_command_key_key"):
            raise ValidationError("Ключ операции уже использован для другого действия.") from exc
        raise


def check_archive_idle(work):
    from documents.models import ArchiveKind, ArchiveOperation, ArchiveState

    if work.archive_batches.filter(active=True).exists() or ArchiveOperation.objects.filter(
        kind=ArchiveKind.PUBLISH, work=work, state=ArchiveState.PENDING,
    ).exists():
        raise ValidationError("Сначала завершите регистрацию документов или выполните сверку архива.")


def can_finish(actor, work, registration_key=None):
    if can_manage(actor, work):
        return True
    if not actor.is_active or registration_key is None:
        return False
    # The initial registration may record a completed fact even with a different assignee.
    registration = work.events.filter(
        kind=EventKind.REGISTERED, command_key=registration_key, actor=actor,
    ).first()
    if registration is None:
        return False
    assignee = registration.details["context"]["assignee"]
    return work.assignee_id == (assignee["id"] if assignee else None) and not work.events.filter(
        Q(kind=EventKind.ASSIGNED) | Q(kind=EventKind.EDITED, details__changes__has_key="assignee"),
    ).exists()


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
    return {"title": document.title, "filename": document.original_filename, "context": " · ".join(context)}


def finish(work, actor, result, completed_on, *, document_ids=(), registration_key=None, key=None, digest=None):
    """Called within the transaction that locked Work and the current actor or created Work."""
    if not can_finish(actor, work, registration_key):
        raise PermissionDenied
    if work.status != WorkStatus.OPEN:
        raise ValidationError("Работа уже закрыта.")
    check_archive_idle(work)
    if work.requests.filter(status=RequestStatus.WAITING).exists():
        raise ValidationError("Завершите или отмените запросы, по которым ожидается ответ.")
    result = result.strip()
    wanted = set(document_ids)
    validate_completion(result, completed_on, bool(wanted))
    documents = list(
        result_originals(work).filter(pk__in=wanted).order_by("pk")
        .select_for_update().prefetch_related("document_type", "direction", "organizations", "sites")
    )
    if len(documents) != len(wanted):
        raise ValidationError("Выберите зарегистрированные оригиналы этой работы с назначением «Результат».")
    details = {}
    if documents:
        details["originals"] = {
            str(document.pk): result_snapshot(document) for document in documents
        }
    completed = command_event(
        work, actor, EventKind.COMPLETED, key=key, digest=digest,
        text=result, occurred_on=completed_on, details=details,
    )
    WorkEventDocument.objects.bulk_create([
        WorkEventDocument(event=completed, document=document) for document in documents
    ])
    work.status = WorkStatus.COMPLETED
    work.completed_on = completed_on
    work.closed_at = completed.recorded_at
    work.closed_by = actor
    work.revision += 1
    work.save(update_fields=["status", "completed_on", "closed_at", "closed_by", "revision"])
    from .reminder_services import stop_active

    stop_active(work, actor, completed.recorded_at, "Работа завершена.")



def registration_date(previous, completed_on, date_defaulted):
    if not date_defaulted:
        return completed_on
    if previous is not None:
        original = previous.get("default_completed_on")
        if original is None:
            raise ValidationError("Первоначальный способ выбора даты не подтверждён. Укажите исходную дату.")
        return date.fromisoformat(original)
    return completed_on or timezone.localdate()


def register(actor, key, data, *, result="", completed_on=None, date_defaulted=False):
    try:
        with transaction.atomic():
            actor, target = lock_actors(actor, data["assignee_id"])
            anchor = WorkEvent.objects.filter(
                command_key=key, actor=actor, kind=EventKind.REGISTERED,
            ).first() if date_defaulted else None
            completed_on = registration_date(
                anchor.details if anchor else None, completed_on, date_defaulted,
            )
            digest = fingerprint({
                "data": data, "result": result, "completed_on": completed_on,
                **({"date_defaulted": True} if date_defaulted else {}),
            })
            previous = replay(actor, key, EventKind.REGISTERED, digest)
            if previous:
                return previous
            check_assignee(target, data["assignee_id"])
            validate_context(data)
            work = Work(created_by=actor)
            apply_context(work, data)
            event(work, actor, EventKind.REGISTERED, key=key, digest=digest,
                  details={
                      "context": snapshot(work),
                      **({"default_completed_on": completed_on.isoformat()} if date_defaulted else {}),
                  })
            if completed_on is not None or result:
                finish(work, actor, result, completed_on, registration_key=key)
            return work
    except IntegrityError as exc:
        if not is_unique_violation(exc, "work_workevent_command_key_key"):
            raise
        with transaction.atomic():
            actor = locked_actor(actor)
            previous = replay(actor, key, EventKind.REGISTERED, digest)
            if previous:
                return previous
        raise


def check_revision(work, revision):
    if revision != work.revision:
        raise ValidationError("Работа была изменена. Откройте её заново перед сохранением.")


@transaction.atomic
def edit(actor, work_id, key, revision, data, *, obligations_omitted=False):
    work = Work.objects.select_for_update().get(pk=work_id)
    actor, target = lock_actors(actor, data["assignee_id"])
    digest = fingerprint({"revision": revision, "data": data})
    previous = replay(actor, key, EventKind.EDITED, digest, work_id)
    if previous:
        return previous
    if not can_manage(actor, work):
        raise PermissionDenied
    check_assignee(target, data["assignee_id"], work.assignee_id)
    check_revision(work, revision)
    if work.status != WorkStatus.OPEN and any(
        data[name] != getattr(work, name) for name in ("assignee_id", "priority", "due_on")
    ):
        raise ValidationError("Возобновите работу перед изменением обязательств.")
    validate_context(data, work)
    before = snapshot(work)
    work.revision += 1
    apply_context(work, data)
    # FK objects and M:N are read from the committed candidate, not stale form instances.
    work.refresh_from_db()
    after = snapshot(work)
    changes = {
        name: {"old": value, "new": after[name]}
        for name, value in before.items() if value != after[name]
    }
    if not changes:
        raise ValidationError("Реквизиты не изменены.")
    command_event(work, actor, EventKind.EDITED, key=key, digest=digest, details={
        "changes": changes,
        "command_obligations": {
            "assignee_id": data["assignee_id"], "priority": data["priority"], "omitted": obligations_omitted,
            "due_on": data["due_on"].isoformat() if data["due_on"] else None,
        },
    })
    return work


@transaction.atomic
def act(
    actor, work_id, key, revision, kind, *, text="", completed_on=None, cancellation_kind="", document_ids=(),
):
    work = Work.objects.select_for_update().get(pk=work_id)
    actor = locked_actor(actor)
    parameters = {
        "revision": revision, "text": text, "completed_on": completed_on,
        "cancellation_kind": cancellation_kind,
    }
    legacy_digest = None
    if kind == EventKind.COMPLETED:
        if not document_ids:
            legacy_digest = fingerprint(parameters)
        parameters.update(work=work_id, text=text.strip(), document_ids=sorted(set(document_ids)))
    digest = fingerprint(parameters)
    previous = replay(actor, key, kind, digest, work_id, legacy_digest=legacy_digest)
    if previous:
        return previous
    if kind not in (EventKind.COMMENT, EventKind.ASSIGNED) and not can_manage(actor, work):
        raise PermissionDenied
    if kind != EventKind.COMMENT:
        check_revision(work, revision)
    if (
        kind in (EventKind.CANCELLED, EventKind.ASSIGNED)
        and work.status != WorkStatus.OPEN
    ):
        raise ValidationError("Работа уже закрыта.")
    if kind in (EventKind.COMMENT, EventKind.CANCELLED, EventKind.REOPENED) and not text.strip():
        raise ValidationError("Укажите содержание действия.")
    if kind == EventKind.COMPLETED:
        finish(work, actor, text, completed_on, document_ids=document_ids, key=key, digest=digest)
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
            raise ValidationError("Работа уже открыта.")
        details["previous_status"] = work.status
        work.status = WorkStatus.OPEN
        work.completed_on = work.closed_at = work.closed_by = None
        work.cancellation_kind = ""
    elif kind == EventKind.ASSIGNED:
        if work.assignee_id == actor.pk:
            raise ValidationError("Вы уже ответственный.")
        details["changes"] = {
            "assignee": {"old": snapshot(work)["assignee"], "new": {"id": actor.pk, "name": str(actor)}}
        }
        work.assignee = actor
    elif kind != EventKind.COMMENT:
        raise ValidationError("Неизвестное действие.")
    if kind != EventKind.COMMENT:
        work.revision += 1
        fields = (
            ("assignee_id", "revision") if kind == EventKind.ASSIGNED else
            ("status", "completed_on", "closed_at", "closed_by", "cancellation_kind", "revision")
        )
        work.save(update_fields=fields)
    command_event(work, actor, kind, key=key, digest=digest, text=text, details=details)
    return work
