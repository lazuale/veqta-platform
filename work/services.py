"""One transactional write path for each operation; no model signals."""

import hashlib
import json

from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError, transaction
from django.utils import timezone

from directories.models import Direction, Operation, Organization, Site

from .forms import normalized_identifier
from .models import CancellationKind, EventKind, Work, WorkEvent, WorkIdentifier, WorkStatus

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


def replay(actor, key, kind, digest, work_id=None):
    event = WorkEvent.objects.filter(command_key=key).first()
    if event is None:
        return None
    if (
        event.actor_id != actor.pk or event.kind != kind
        or (work_id is not None and event.work_id != work_id)
        or event.details.get("fingerprint") != digest
    ):
        raise ValidationError("Ключ операции уже использован для другого действия.")
    return event.work


def locked_actor(actor, assignee_id=None, previous_assignee=None):
    ids = sorted({value for value in (actor.pk, assignee_id) if value is not None})
    users = {
        user.pk: user for user in User.objects.select_for_update().filter(pk__in=ids).order_by("pk")
    }
    current = users.get(actor.pk)
    if current is None or not current.is_active:
        raise PermissionDenied
    if assignee_id is not None:
        target = users.get(assignee_id)
        if target is None or (not target.is_active and assignee_id != previous_assignee):
            raise ValidationError("Ответственный недоступен.")
    return current


def validate_context(data, work=None):
    for model, ids, previous in (
        (Direction, [data["direction_id"]], [work.direction_id] if work else []),
        (Operation, [data["operation_id"]], [work.operation_id] if work else []),
        (Organization, data["organizations"], list(work.organizations.values_list("pk", flat=True)) if work else []),
        (Site, data["sites"], list(work.sites.values_list("pk", flat=True)) if work else []),
    ):
        items = list(model.objects.select_for_update().filter(pk__in=ids).order_by("pk"))
        if len(items) != len(set(ids)) or any(
            not item.is_active and item.pk not in previous for item in items
        ):
            raise ValidationError("Выбранный реквизит справочника больше недоступен.")
        if model is Operation and items[0].code == "other" and not data["subject"].strip():
            raise ValidationError("Уточните предмет работы.")
    start, end = data["period_start"], data["period_end"]
    if (start is None) != (end is None) or (start and end and start > end):
        raise ValidationError("Некорректный период.")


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
    work.save()
    work.organizations.set(data["organizations"])
    work.sites.set(data["sites"])
    existing = set(work.identifiers.values_list("value", flat=True))
    wanted = set(data["identifiers"])
    work.identifiers.exclude(value__in=wanted).delete()
    WorkIdentifier.objects.bulk_create([
        WorkIdentifier(work=work, value=value, normalized=normalized_identifier(value))
        for value in data["identifiers"] if value not in existing
    ])


def event(work, actor, kind, *, key=None, digest=None, text="", occurred_on=None, details=None):
    details = dict(details or {})
    if key is not None:
        details["fingerprint"] = digest
    return WorkEvent.objects.create(
        work=work, actor=actor, kind=kind, command_key=key, text=text,
        occurred_on=occurred_on, details=details,
    )


def finish(work, actor, result, completed_on, *, key=None, digest=None):
    if not result.strip() or completed_on is None or completed_on > timezone.localdate():
        raise ValidationError("Укажите результат и действительную дату выполнения.")
    work.status = WorkStatus.COMPLETED
    work.completed_on = completed_on
    work.closed_at = timezone.now()
    work.closed_by = actor
    work.revision += 1
    work.save(update_fields=["status", "completed_on", "closed_at", "closed_by", "revision"])
    event(
        work, actor, EventKind.COMPLETED, key=key, digest=digest,
        text=result, occurred_on=completed_on,
    )


def register(actor, key, data, *, result="", completed_on=None):
    digest = fingerprint({"data": data, "result": result, "completed_on": completed_on})
    try:
        with transaction.atomic():
            actor = locked_actor(actor, data["assignee_id"])
            previous = replay(actor, key, EventKind.REGISTERED, digest)
            if previous:
                return previous
            validate_context(data)
            work = Work(created_by=actor)
            apply_context(work, data)
            event(work, actor, EventKind.REGISTERED, key=key, digest=digest,
                  details={"context": snapshot(work)})
            if completed_on is not None or result:
                finish(work, actor, result, completed_on)
            return work
    except IntegrityError:
        previous = replay(actor, key, EventKind.REGISTERED, digest)
        if previous:
            return previous
        raise


def check_revision(work, revision):
    if revision != work.revision:
        raise ValidationError("Работа была изменена. Откройте её заново перед сохранением.")


@transaction.atomic
def edit(actor, work_id, key, revision, data):
    work = Work.objects.select_for_update().get(pk=work_id)
    actor = locked_actor(actor, data["assignee_id"], work.assignee_id)
    digest = fingerprint({"revision": revision, "data": data})
    previous = replay(actor, key, EventKind.EDITED, digest, work_id)
    if previous:
        return previous
    if not can_manage(actor, work):
        raise PermissionDenied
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
    event(work, actor, EventKind.EDITED, key=key, digest=digest, details={"changes": changes})
    return work


@transaction.atomic
def act(actor, work_id, key, revision, kind, *, text="", completed_on=None, cancellation_kind=""):
    work = Work.objects.select_for_update().get(pk=work_id)
    actor = locked_actor(actor)
    digest = fingerprint({
        "revision": revision, "text": text, "completed_on": completed_on,
        "cancellation_kind": cancellation_kind,
    })
    previous = replay(actor, key, kind, digest, work_id)
    if previous:
        return previous
    if kind not in (EventKind.COMMENT, EventKind.ASSIGNED) and not can_manage(actor, work):
        raise PermissionDenied
    if kind != EventKind.COMMENT:
        check_revision(work, revision)
    if (
        kind in (EventKind.COMPLETED, EventKind.CANCELLED, EventKind.ASSIGNED)
        and work.status != WorkStatus.OPEN
    ):
        raise ValidationError("Работа уже закрыта.")
    if kind in (EventKind.COMMENT, EventKind.CANCELLED, EventKind.REOPENED) and not text.strip():
        raise ValidationError("Укажите содержание действия.")
    if kind == EventKind.COMPLETED:
        finish(work, actor, text, completed_on, key=key, digest=digest)
        return work
    details = {}
    if kind == EventKind.CANCELLED:
        if cancellation_kind not in CancellationKind.values:
            raise ValidationError("Укажите тип причины отмены.")
        work.status = WorkStatus.CANCELLED
        work.cancellation_kind = cancellation_kind
        work.closed_at = timezone.now()
        work.closed_by = actor
        details["cancellation_kind"] = cancellation_kind
    elif kind == EventKind.REOPENED:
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
        work.save()
    event(work, actor, kind, key=key, digest=digest, text=text, details=details)
    return work
