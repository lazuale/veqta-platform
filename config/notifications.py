"""Композиция оболочки с предметной выборкой уведомлений Tasks."""

from tasks.notifications import available_notifications


def notification_context(request):
    actor = request.user
    allowed = actor.is_authenticated and actor.is_active and actor.has_perm("tasks.view_task")
    return {
        "notifications_available": allowed,
        "unread_notifications": available_notifications(actor).filter(read_at__isnull=True).count() if allowed else 0,
    }
