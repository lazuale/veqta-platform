"""Read saved historical values without reconstructing missing facts."""

UNKNOWN_HISTORY = "Историческое значение не подтверждено"
MISSING = object()
REFERENCES = {"direction", "operation", "assignee", "document_type"}
REFERENCE_LISTS = {"organizations", "sites"}
TEXT_FIELDS = {
    "subject",
    "description",
    "number",
    "document_date",
    "period_start",
    "period_end",
    "due_on",
    "relative_path",
    "Предмет",
    "Адресат",
    "Срок ответа",
    "Контрольный момент",
    "Содержание",
}
HISTORY_FIELDS = REFERENCES | REFERENCE_LISTS | TEXT_FIELDS | {"identifiers", "priority"}


def history_text(value):
    if isinstance(value, str):
        return value or "—", True
    return UNKNOWN_HISTORY, False


def history_reference(value):
    if isinstance(value, dict):
        name = value.get("name")
        if isinstance(name, str) and name.strip():
            return name, True
    return UNKNOWN_HISTORY, False


def history_value(field, value):
    if value is None:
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
        if type(value) is int:
            return str(value), True
        return UNKNOWN_HISTORY, False
    return history_text(value)


def history_changes(details, *, fields=HISTORY_FIELDS, required=False):
    """Retain valid sides and fields even when another saved value is malformed."""
    if not isinstance(details, dict):
        return [], True
    if "changes" not in details:
        return [], required
    changes = details["changes"]
    if not isinstance(changes, dict):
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
