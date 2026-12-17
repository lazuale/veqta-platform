"""Read saved historical values; never reconstruct them from current records."""

from datetime import date, datetime

from work.models import Priority

UNKNOWN_HISTORY = "Историческое значение не подтверждено"
MISSING = object()
REFERENCES = {"direction", "operation", "assignee", "document_type"}
REFERENCE_LISTS = {"organizations", "sites"}
OPTIONAL_DATES = {"period_start", "period_end", "due_on", "document_date"}
EMPTY_TEXT = {"subject", "description", "number", "Содержание"}


def history_text(value, *, allow_empty=False):
    if isinstance(value, str) and (value.strip() or (allow_empty and value == "")):
        return value or "—", True
    return UNKNOWN_HISTORY, False


def history_reference(value):
    if isinstance(value, dict):
        name, valid = history_text(value.get("name"))
        pk = value.get("id")
        return name, valid and type(pk) is int and pk > 0
    return UNKNOWN_HISTORY, False


def history_date(value):
    if isinstance(value, str):
        try:
            if date.fromisoformat(value).isoformat() == value:
                return value, True
        except ValueError:
            pass
    return UNKNOWN_HISTORY, False


def history_time(value):
    if isinstance(value, str):
        try:
            if datetime.fromisoformat(value).utcoffset() is not None:
                return value, True
        except ValueError:
            pass
    return UNKNOWN_HISTORY, False


def history_value(field, value):
    if value is None and (field in OPTIONAL_DATES or field == "assignee"):
        return "—", True
    if field in REFERENCES:
        return history_reference(value)
    if field in REFERENCE_LISTS or field == "identifiers":
        if not isinstance(value, list):
            return UNKNOWN_HISTORY, False
        convert = history_reference if field in REFERENCE_LISTS else history_text
        values = [convert(item) for item in value]
        return ", ".join(text for text, _ in values) or "—", all(ok for _, ok in values)
    if field == "priority":
        if type(value) is int and value in Priority.values:
            return str(value), True
        return UNKNOWN_HISTORY, False
    if field in OPTIONAL_DATES or field == "Срок ответа":
        return history_date(value)
    if field == "Контрольный момент":
        return history_time(value)
    return history_text(value, allow_empty=field in EMPTY_TEXT)


def history_changes(details, *, fields, required=False):
    """Retain valid sides and fields even when another saved value is malformed."""
    if not isinstance(details, dict):
        return [], True
    if "changes" not in details:
        return [], required
    changes = details["changes"]
    if not isinstance(changes, dict) or (required and not changes):
        return [], True
    rows = []
    incomplete = False
    for field, change in changes.items():
        if field not in fields:
            incomplete = True
            continue
        if not isinstance(change, dict):
            rows.append((field, UNKNOWN_HISTORY, UNKNOWN_HISTORY))
            incomplete = True
            continue
        old, old_ok = history_value(field, change.get("old", MISSING))
        new, new_ok = history_value(field, change.get("new", MISSING))
        rows.append((field, old, new))
        incomplete |= not (old_ok and new_ok)
    return rows, incomplete
