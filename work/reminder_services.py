"""Record control actions under the parent lock used by work and request closure."""

from datetime import UTC

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError, transaction
from django.utils import timezone

from . import services
from .models import (
    EventKind,
    Reminder,
    ReminderResolution,
    Request,
    RequestStatus,
    Work,
    WorkStatus,
)


def can_change(actor, reminder, work):
    return actor.is_active and (reminder.created_by_id == actor.pk or services.can_manage(actor, work))


def check_parents(work, request):
    if work.status != WorkStatus.OPEN:
        raise ValidationError("Напоминания обрабатываются в открытой работе.")
    if request is not None and request.status != RequestStatus.WAITING:
        raise ValidationError("По этому запросу уже не ожидается ответ.")


def lock_parents(actor, work_id, request_id):
    work = Work.objects.select_for_update().get(pk=work_id)
    actor = services.locked_actor(actor)
    request = None
    if request_id is not None:
        request = Request.objects.select_for_update().filter(pk=request_id, work=work).first()
        if request is None:
            raise ValidationError("Запрос не принадлежит этой работе.")
    return work, actor, request


def schedule(remind_at, text):
    if remind_at is None or timezone.is_naive(remind_at):
        raise ValidationError("Укажите дату и время контрольного действия.")
    text = text.strip()
    if len(text) > 255:
        raise ValidationError("Содержание напоминания должно быть не длиннее 255 символов.")
    return remind_at.astimezone(UTC), text


def write_event(work, reminder, actor, kind, now, *, key=None, digest=None, text="", details=None):
    try:
        with transaction.atomic():
            return services.event(
                work, actor, kind, reminder=reminder, recorded_at=now,
                key=key, digest=digest, text=text, details=details,
            )
    except IntegrityError as exc:
        if key is not None and services.is_unique_violation(exc, "work_workevent_command_key_key"):
            raise ValidationError("Ключ операции уже использован.") from None
        raise


@transaction.atomic
def create(actor, work_id, key, *, remind_at, text="", request_id=None):
    work, actor, request = lock_parents(actor, work_id, request_id)
    remind_at, text = schedule(remind_at, text)
    kind = EventKind.REMINDER_CREATED
    digest = services.fingerprint({"request": request_id, "remind_at": remind_at, "text": text})
    if services.replay(actor, key, kind, digest, work_id):
        return Reminder.objects.get(events__command_key=key)
    check_parents(work, request)
    now = timezone.now()
    reminder = Reminder.objects.create(
        work=work, request=request, remind_at=remind_at, text=text, created_by=actor, created_at=now,
    )
    write_event(work, reminder, actor, kind, now, key=key, digest=digest, text=text, details={
        "remind_at": timezone.localtime(remind_at).isoformat(),
    })
    return reminder


def lock_reminder(actor, work_id, reminder_id):
    # The first read finds only immutable parent IDs. The locked read sees the current schedule.
    request_id = Reminder.objects.values_list("request_id", flat=True).get(pk=reminder_id, work_id=work_id)
    work, actor, request = lock_parents(actor, work_id, request_id)
    reminder = Reminder.objects.select_for_update().get(pk=reminder_id, work=work)
    return work, actor, request, reminder


def check_current(work, request, reminder, expected_at, expected_text):
    check_parents(work, request)
    if reminder.resolved_at is not None:
        raise ValidationError("Напоминание уже обработано.")
    if reminder.remind_at != expected_at or reminder.text != expected_text:
        raise ValidationError("Напоминание изменилось. Откройте актуальную форму.")


@transaction.atomic
def change(actor, work_id, reminder_id, key, *, expected_at, expected_text, remind_at, text):
    work, actor, request, reminder = lock_reminder(actor, work_id, reminder_id)
    expected_at, expected_text = schedule(expected_at, expected_text)
    remind_at, text = schedule(remind_at, text)
    kind = EventKind.REMINDER_CHANGED
    digest = services.fingerprint({
        "reminder": reminder_id, "expected_at": expected_at, "expected_text": expected_text,
        "remind_at": remind_at, "text": text,
    })
    if services.replay(actor, key, kind, digest, work_id):
        return reminder
    if not can_change(actor, reminder, work):
        raise PermissionDenied
    check_current(work, request, reminder, expected_at, expected_text)
    changes = {}
    if remind_at != reminder.remind_at:
        changes["Контрольный момент"] = {
            "old": timezone.localtime(reminder.remind_at).isoformat(), "new": timezone.localtime(remind_at).isoformat(),
        }
    if text != reminder.text:
        changes["Содержание"] = {"old": reminder.text, "new": text}
    if not changes:
        raise ValidationError("Время и содержание напоминания не изменились.")
    reminder.remind_at, reminder.text = remind_at, text
    reminder.save(update_fields=["remind_at", "text"])
    write_event(work, reminder, actor, kind, timezone.now(), key=key, digest=digest, details={"changes": changes})
    return reminder


def record_resolution(work, reminder, actor, now, resolution, reason, *, key=None, digest=None):
    reminder.resolution, reminder.resolved_at, reminder.resolved_by = resolution, now, actor
    reminder.save(update_fields=["resolution", "resolved_at", "resolved_by"])
    write_event(
        work, reminder, actor, EventKind.REMINDER_RESOLVED, now, key=key, digest=digest, text=reason,
        details={"resolution": resolution},
    )


@transaction.atomic
def resolve(actor, work_id, reminder_id, key, *, expected_at, expected_text, resolution, reason=""):
    work, actor, request, reminder = lock_reminder(actor, work_id, reminder_id)
    expected_at, expected_text = schedule(expected_at, expected_text)
    reason = reason.strip()
    kind = EventKind.REMINDER_RESOLVED
    digest = services.fingerprint({
        "reminder": reminder_id, "expected_at": expected_at, "expected_text": expected_text,
        "resolution": resolution, "reason": reason,
    })
    if services.replay(actor, key, kind, digest, work_id):
        return reminder
    if resolution not in ReminderResolution.values:
        raise ValidationError("Выберите способ обработки напоминания.")
    if resolution == ReminderResolution.CANCELLED:
        if not can_change(actor, reminder, work):
            raise PermissionDenied
        if not reason:
            raise ValidationError("Укажите причину прекращения напоминания.")
    check_current(work, request, reminder, expected_at, expected_text)
    record_resolution(work, reminder, actor, timezone.now(), resolution, reason, key=key, digest=digest)
    return reminder


def stop_active(work, actor, now, reason, *, request=None):
    """Stop only unresolved reminders under the caller's existing Work lock."""
    reminders = work.reminders.filter(resolved_at__isnull=True)
    if request is not None:
        reminders = reminders.filter(request=request)
    for reminder in reminders.select_for_update().order_by("pk"):
        record_resolution(work, reminder, actor, now, ReminderResolution.CANCELLED, reason)
