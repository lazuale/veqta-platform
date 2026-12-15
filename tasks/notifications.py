"""Адресная доставка подтверждённых фактов Tasks."""

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.db.models import Exists, OuterRef, Q

from .models import Notification, TaskEvent

Kind = TaskEvent.Kind
Notice = Notification.Kind
DOCUMENT_EVENTS = (Kind.DOCUMENT_ATTACHED, Kind.DOCUMENT_DETACHED)


def management_recipients():
    """Явно выданные права, включая группы; is_superuser сам по себе недостаточен."""
    users = get_user_model().objects.filter(is_active=True)
    for codename in ("view_task", "change_task"):
        permissions = Permission.objects.filter(content_type__app_label="tasks", codename=codename).filter(
            Q(user=OuterRef("pk")) | Q(group__user=OuterRef("pk"))
        )
        users = users.filter(Exists(permissions))
    return users


def is_management(user_id):
    return management_recipients().filter(pk=user_id).exists()


def deliver_event(event):
    task = event.task
    if task.deleted_at is not None:
        return
    kind = event.kind
    recipients = set()
    notice_kind = Notice.EVENT
    if kind in (Kind.ASSIGNED, Kind.CLAIMED):
        recipients.update((event.previous_assignee_id, event.next_assignee_id))
    elif kind == Kind.COMPLETED:
        issuer = task.events.filter(kind=Kind.ASSIGNED, details__assigned_by_management=True).values_list(
            "actor_id", flat=True,
        ).first()
        if issuer and issuer != event.actor_id and is_management(issuer):
            Notification.objects.get_or_create(
                recipient_id=issuer, event=event, kind=Notice.COMMISSION_COMPLETED,
                defaults={"management_only": True},
            )
        return
    elif kind == Kind.EDITED:
        differences = event.details.get("differences", {})
        priority = differences.get("priority")
        if differences.keys() - {"priority"} or (priority and priority["after"] > priority["before"]):
            recipients.add(task.assignee_id)
    elif kind == Kind.WAITING:
        if (event.details.get("previous_wait_until"), event.details.get("previous_wait_reason")) != (
            event.details.get("wait_until"), event.text,
        ):
            recipients.add(task.assignee_id)
    elif kind in (*DOCUMENT_EVENTS, Kind.COMMENT, Kind.RESUMED, Kind.REOPENED, Kind.CANCELLED):
        recipients.add(task.assignee_id)
    recipients.difference_update({None, event.actor_id})
    if not recipients:
        return
    for recipient in get_user_model().objects.filter(pk__in=recipients, is_active=True):
        if not recipient.has_perm("tasks.view_task"):
            continue
        if kind in DOCUMENT_EVENTS and not recipient.has_perm("documents.view_document"):
            continue
        Notification.objects.get_or_create(recipient=recipient, event=event, kind=notice_kind)


def record_task_event(**fields):
    """Единственная запись штатного события; вызывается внутри предметной транзакции."""
    if fields["kind"] == Kind.ASSIGNED:
        actor_id = fields["actor"].pk
        fields["details"] = fields["details"] | {
            "assigned_by_management": actor_id != fields["next_assignee_id"] and is_management(actor_id),
        }
    event = TaskEvent.objects.create(**fields)
    deliver_event(event)
    return event


def available_notifications(actor):
    """Одна область видимости списка, счётчика и операций прочтения."""
    if not actor.is_authenticated or not actor.is_active or not actor.has_perm("tasks.view_task"):
        return Notification.objects.none()
    notices = Notification.objects.filter(recipient=actor, event__task__deleted_at__isnull=True)
    if not is_management(actor.pk):
        notices = notices.filter(management_only=False)
    if not actor.has_perm("documents.view_document"):
        notices = notices.exclude(event__kind__in=DOCUMENT_EVENTS)
    return notices
