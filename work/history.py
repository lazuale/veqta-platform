"""One read-only interpretation of the saved WorkEvent facts."""

from common.history import (
    MISSING,
    UNKNOWN_HISTORY,
    history_changes,
    history_text,
    history_time,
    history_value,
)

from .models import CancellationKind, DocumentRole, EventKind, ReminderResolution, WorkStatus

CONTEXT_FIELDS = (
    "direction",
    "operation",
    "organizations",
    "sites",
    "period_start",
    "period_end",
    "subject",
    "description",
    "assignee",
    "priority",
    "due_on",
    "identifiers",
)
CHANGE_FIELDS = {
    EventKind.EDITED: CONTEXT_FIELDS,
    EventKind.ASSIGNED: ("assignee",),
    EventKind.REQUEST_DUE_CHANGED: ("Срок ответа",),
    EventKind.REQUEST_CORRECTED: ("Предмет", "Адресат"),
    EventKind.REMINDER_CHANGED: ("Контрольный момент", "Содержание"),
}
DOCUMENT_EVENTS = (
    EventKind.DOCUMENT_ATTACHED,
    EventKind.DOCUMENT_DETACHED,
    EventKind.DOCUMENT_HISTORICAL,
)


def prepare_event_history(event):
    """Prepare existing display facts, retaining valid parts of an incomplete record."""
    details = event.details if isinstance(event.details, dict) else {}
    fields = CHANGE_FIELDS.get(event.kind, ())
    event.display_changes, event.history_incomplete = history_changes(
        event.details, fields=fields, required=bool(fields)
    )
    if event.kind == EventKind.REGISTERED:
        context = details.get("context")
        event.history_context = {}
        if isinstance(context, dict):
            for field in CONTEXT_FIELDS:
                text, valid = history_value(field, context.get(field, MISSING))
                event.history_context[field] = text
                event.history_incomplete |= not valid
            start, end = context.get("period_start"), context.get("period_end")
            if (start is None) != (end is None):
                event.history_incomplete = True
            elif isinstance(start, str) and isinstance(end, str) and start > end:
                event.history_incomplete = True
        else:
            event.history_incomplete = True
    elif event.kind == EventKind.COMPLETED:
        originals = event.completion_originals
        snapshots = details.get("originals", {})
        event.history_incomplete |= (
            not isinstance(snapshots, dict)
            or set(snapshots) != {str(pk) for pk, _ in originals}
            or any(snapshot is None for _, snapshot in originals)
        )
    elif event.kind in (EventKind.CANCELLED, EventKind.REQUEST_CANCELLED):
        event.history_incomplete |= details.get("cancellation_kind") not in CancellationKind.values
        if event.kind == EventKind.REQUEST_CANCELLED:
            event.history_incomplete |= type(details.get("via_work")) is not bool
    elif event.kind == EventKind.REOPENED:
        event.history_incomplete |= details.get("previous_status") not in (
            WorkStatus.COMPLETED,
            WorkStatus.CANCELLED,
        )
    elif event.kind == EventKind.REMINDER_CREATED:
        event.history_remind_at, valid = history_time(details.get("remind_at"))
        event.history_incomplete |= not valid
    elif event.kind == EventKind.REMINDER_RESOLVED:
        resolution = details.get("resolution")
        if resolution in ReminderResolution.values:
            event.history_resolution = resolution
        else:
            event.history_incomplete = True
    elif event.kind in DOCUMENT_EVENTS:
        document = details.get("document")
        document = document if isinstance(document, dict) else {}
        event.history_filename, valid = history_text(document.get("filename"))
        event.history_incomplete |= not valid
        event.history_role, valid = history_text(details.get("role_display"))
        event.history_incomplete |= not valid or details.get("role") not in DocumentRole.values
        for field in ("number", "type", "subject"):
            _, valid = history_text(
                document.get(field), allow_empty=field in ("number", "subject")
            )
            event.history_incomplete |= not valid
        if event.kind == EventKind.DOCUMENT_DETACHED or "link_change" in details:
            link = details.get("link_change")
            event.history_link = []
            for side in ("old", "new"):
                value = link.get(side) if isinstance(link, dict) else None
                value = value if isinstance(value, dict) else {}
                work_id = value.get("work")
                if type(work_id) is not int or work_id <= 0:
                    work_id = UNKNOWN_HISTORY
                    event.history_incomplete = True
                display, valid = history_text(value.get("display"))
                event.history_incomplete |= not valid or value.get("role") not in DocumentRole.values
                event.history_link.append(f"работа №{work_id}, {display}")
