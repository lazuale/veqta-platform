"""Calendar dates and actual instants are different domain values."""

from datetime import date, datetime
from typing import Literal, TypedDict
from zoneinfo import ZoneInfo

from django.core.exceptions import ValidationError
from django.utils.timezone import is_aware

MOSCOW = ZoneInfo("Europe/Moscow")


class TaggedOccurrence(TypedDict):
    kind: Literal["date", "instant"]
    value: str


def validate_fact_date(value: date, moscow_today: date) -> date:
    if type(value) is not date or type(moscow_today) is not date:
        raise ValidationError("invalid_value", code="invalid_value")
    if value > moscow_today:
        raise ValidationError("future_fact", code="future_fact")
    return value


def validate_attention(value: datetime) -> datetime:
    if not isinstance(value, datetime) or not is_aware(value):
        raise ValidationError("invalid_instant", code="invalid_instant")
    return value


def validate_occurrence(
    value: TaggedOccurrence | None, recorded_at: datetime
) -> TaggedOccurrence | None:
    validate_attention(recorded_at)
    if value is None:
        return None
    if not isinstance(value, dict) or set(value) != {"kind", "value"}:
        raise ValidationError("invalid_value", code="invalid_value")
    raw = value["value"]
    if not isinstance(raw, str):
        raise ValidationError("invalid_value", code="invalid_value")
    try:
        if value["kind"] == "date":
            day = date.fromisoformat(raw)
            if day.isoformat() != raw:
                raise ValueError
            validate_fact_date(day, recorded_at.astimezone(MOSCOW).date())
        elif value["kind"] == "instant":
            moment = validate_attention(datetime.fromisoformat(raw))
            if moment > recorded_at:
                raise ValidationError("future_fact", code="future_fact")
        else:
            raise ValueError
    except ValueError as exc:
        raise ValidationError("invalid_value", code="invalid_value") from exc
    return value
