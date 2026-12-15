"""Временные уведомления из актуальных обязательств и неизменяемой истории."""

from collections import Counter

from django.contrib.auth import get_user_model
from django.db import transaction
from django.db.models import Case, F, Q, When
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from .models import TASK_EVENT_LOOKUP_KINDS, Notification, Task, TaskEvent, TaskPriority, TaskStatus
from .notifications import management_recipients
from .queries import due_soon_filter, overdue_filter, wait_due_filter

Kind = TaskEvent.Kind
Notice = Notification.Kind


def matches_instant(value, expected):
    if not isinstance(value, str):
        return False
    try:
        parsed = parse_datetime(value)
    except ValueError:
        return False
    return parsed is not None and timezone.is_aware(parsed) and parsed == expected


def due_anchor(task):
    events = task.events.filter(kind__in=TASK_EVENT_LOOKUP_KINDS)
    source = events.filter(
        Q(kind=Kind.REGISTERED) | Q(kind=Kind.EDITED, details__differences__has_key="due_at")
    ).first()
    if source is None:
        return None
    value = (source.details.get("differences", {}).get("due_at", {}).get("after")
             if source.kind == Kind.EDITED else source.details.get("due_at"))
    if not matches_instant(value, task.due_at):
        return None
    reopened = events.filter(kind=Kind.REOPENED, pk__gt=source.pk).values_list("pk", flat=True).first()
    return reopened or source.pk


def wait_anchor(task):
    events = task.events.filter(kind__in=TASK_EVENT_LOOKUP_KINDS)
    starts = Q(kind=Kind.REGISTERED, details__status=TaskStatus.WAITING) | Q(kind=Kind.WAITING)
    exits = (Kind.RESUMED, Kind.COMPLETED, Kind.CANCELLED, Kind.REOPENED)
    latest = events.filter(starts | Q(kind__in=exits)).first()
    if latest is None or latest.kind in exits or not matches_instant(latest.details.get("wait_until"), task.wait_until):
        return None
    anchor = events.filter(
        Q(kind=Kind.REGISTERED, details__status=TaskStatus.WAITING)
        | (Q(kind=Kind.WAITING) & (
            Q(details__previous_wait_until__isnull=True)
            | ~Q(details__previous_wait_until=F("details__wait_until"))
        ))
    ).first()
    if anchor is None or not matches_instant(anchor.details.get("wait_until"), task.wait_until):
        return None
    if events.filter(kind__in=exits, pk__gt=anchor.pk).exists():
        return None
    return anchor.pk


def deliver_time(anchor_id, kind, personal_id, managers, now, counts):
    recipients = set(managers)
    if personal_id is not None:
        recipients.add(personal_id)
    existing = {
        notice.recipient_id: notice
        for notice in Notification.objects.filter(
            event_id=anchor_id, kind=kind, recipient_id__in=recipients,
        ).only("pk", "recipient_id", "management_only").order_by()
    }
    for recipient_id in sorted(recipients):
        management_only = recipient_id != personal_id
        notice = existing.get(recipient_id)
        created = False
        if notice is None:
            notice, created = Notification.objects.get_or_create(
                recipient_id=recipient_id, event_id=anchor_id, kind=kind,
                defaults={"management_only": management_only, "created_at": now},
            )
        counts["created" if created else "existing"] += 1
        if not created and notice.management_only and not management_only:
            Notification.objects.filter(pk=notice.pk).update(management_only=False)
            counts["promoted"] += 1


def sync_time_notifications(now, *, report):
    """Только кандидаты; повторная проверка и короткая блокировка на одну Task."""
    upcoming = due_soon_filter(now)
    overdue = overdue_filter(now)
    wait_due = wait_due_filter(now)
    assigned = Q(assignee__isnull=False)
    critical = Q(priority=TaskPriority.CRITICAL)
    candidates = (upcoming & assigned) | ((overdue | wait_due) & (assigned | critical))
    counts = Counter(candidates=0, created=0, existing=0, promoted=0, skipped=0, inconsistent=0)
    last = 0
    while True:
        ids = list(Task.objects.filter(candidates, pk__gt=last).order_by("pk").values_list("pk", flat=True)[:200])
        if not ids:
            break
        last = ids[-1]
        for pk in ids:
            counts["candidates"] += 1
            with transaction.atomic():
                task = Task.objects.select_for_update().filter(candidates, pk=pk).annotate(
                    upcoming=Case(When(upcoming, then=True), default=False),
                    overdue=Case(When(overdue, then=True), default=False),
                    wait_due=Case(When(wait_due, then=True), default=False),
                ).first()
                if task is None:
                    counts["skipped"] += 1
                    continue
                personal_id = None
                if task.assignee_id:
                    recipient = get_user_model().objects.filter(pk=task.assignee_id, is_active=True).first()
                    if recipient and recipient.has_perm("tasks.view_task"):
                        personal_id = recipient.pk
                managers = (
                    list(management_recipients().values_list("pk", flat=True))
                    if task.priority == TaskPriority.CRITICAL and (task.overdue or task.wait_due) else []
                )
                obligations = []
                if task.upcoming and personal_id:
                    obligations.append((Notice.DUE_SOON, due_anchor, ()))
                if task.overdue and (personal_id or managers):
                    obligations.append((Notice.OVERDUE, due_anchor, managers))
                if task.wait_due and (personal_id or managers):
                    obligations.append((Notice.WAIT_DUE, wait_anchor, managers))
                if not obligations:
                    counts["skipped"] += 1
                for kind, find_anchor, audience in obligations:
                    anchor_id = find_anchor(task)
                    if anchor_id is None:
                        counts["inconsistent"] += 1
                        report(f"task={task.pk} kind={kind}: нет согласованного события-основания")
                        continue
                    deliver_time(anchor_id, kind, personal_id, audience, now, counts)
    return counts
