"""The sole physical history append boundary; semantic owners decide effects."""

import re
from datetime import date, datetime
from typing import TypedDict
from zoneinfo import ZoneInfo

from django.core.exceptions import ValidationError
from django.db import connection, transaction
from django.utils.timezone import is_aware

from .models import (
    PATH_PATTERN,
    Document,
    HistoryDocument,
    HistoryFact,
    HistoryReference,
    Reminder,
    Request,
    WorkDocument,
)

IDENTITY = {"id": "id", "label": "text"}
IDENTIFIER_SET = [
    "set",
    {
        "kind": [
            "nullable",
            [
                "enum",
                ["waybill", "memo", "vin", "plate", "garage", "inventory", "serial"],
            ],
        ],
        "raw_value": "text",
    },
    ["kind", "raw_value"],
]
IDENTITY_SET = ["set", IDENTITY, ["id"]]
PERIOD = ["nullable", {"end": "date", "start": "date"}]
OCCURRENCE = [
    "nullable",
    {"kind": ["enum", ["date", "instant"]], "value": "occurrence"},
]
CONTEXT = {
    "context_note": ["nullable", "text"],
    "description": ["nullable", "text"],
    "direction": IDENTITY,
    "due_date": ["nullable", "date"],
    "identifiers": IDENTIFIER_SET,
    "operation": IDENTITY,
    "organizations": IDENTITY_SET,
    "period": PERIOD,
    "priority": ["enum", ["normal", "high", "critical"]],
    "sites": IDENTITY_SET,
}
ARCHIVE = {
    "context_note": ["nullable", "text"],
    "direction": IDENTITY,
    "document_date": ["nullable", "date"],
    "document_kind": IDENTITY,
    "identifiers": IDENTIFIER_SET,
    "number": ["nullable", "text"],
    "organizations": IDENTITY_SET,
    "original_name": "text",
    "period": PERIOD,
    "relative_path": "locator",
    "sha256": "sha256",
    "sites": IDENTITY_SET,
    "size_bytes": "nonnegative",
}

PAYLOAD_SCHEMAS = {
    "FACT-01": {
        "initial_assignee": ["nullable", IDENTITY],
        "initial_context": CONTEXT,
        "initial_state": ["enum", ["open", "completed"]],
    },
    "FACT-02": {"changes": ["changes", CONTEXT], "reason": ["nullable", "text"]},
    "FACT-03": {
        "new_assignee": ["nullable", IDENTITY],
        "previous_assignee": ["nullable", IDENTITY],
    },
    "FACT-04": {"performed_date": "date", "result_text": ["nullable", "text"]},
    "FACT-05": {
        "reason": "text",
        "reason_kind": ["enum", ["registration_error", "no_longer_needed"]],
    },
    "FACT-06": {"reason": "text"},
    "FACT-07": {"content": "text", "occurred": OCCURRENCE},
    "FACT-08": {"initial_archive_context": ARCHIVE},
    "FACT-09": {
        "changes": [
            "changes",
            {
                "context_note": ["nullable", "text"],
                "direction": IDENTITY,
                "document_date": ["nullable", "date"],
                "document_kind": IDENTITY,
                "identifiers": IDENTIFIER_SET,
                "number": ["nullable", "text"],
                "organizations": IDENTITY_SET,
                "period": PERIOD,
                "sites": IDENTITY_SET,
            },
        ],
        "reason": "text",
    },
    "FACT-10": {
        "meaning_and_occurred": {
            "meaning": ["enum", ["assignment", "actual_receipt_or_use"]],
            "occurred": OCCURRENCE,
        }
    },
    "FACT-11": {"reason": "text"},
    "FACT-12": {"description": ["nullable", "text"]},
    "FACT-13": {
        "initial_due_date": "date",
        "sent_date": "date",
        "subject_and_recipient": {"recipient": "text", "subject": "text"},
    },
    "FACT-14": {"contact_date": "date", "content": "text"},
    "FACT-15": {
        "control_outcome": {
            "after": ["enum", ["pending", "fulfilled", "cancelled"]],
            "before": ["enum", ["pending", "fulfilled", "cancelled"]],
            "classification": ["enum", ["partial", "sufficient", "late"]],
        },
        "response_date": "date",
        "response_text": ["nullable", "text"],
    },
    "FACT-16": {"new_due_date": "date", "previous_due_date": "date", "reason": "text"},
    "FACT-17": {
        "reason_kind_and_text": {
            "kind": ["enum", ["registration_error", "no_longer_needed"]],
            "text": "text",
        }
    },
    "FACT-18": {"reason": "text"},
    "FACT-19": {
        "action_context": {"action_note": ["nullable", "text"], "work_id": "id"},
        "initial_attention_at": "instant",
        "request_identity_snapshot": ["nullable", IDENTITY],
    },
    "FACT-20": {
        "previous_and_new_attention": {"new": "instant", "previous": "instant"},
        "reason": "text",
    },
    "FACT-21": {"action": "text", "occurred": OCCURRENCE},
    "FACT-22": {"reason": "text"},
    "FACT-23": {
        "changes": {
            "after": {
                "code": ["nullable", "text"],
                "is_active": "bool",
                "label": "text",
            },
            "before": [
                "nullable",
                {"code": ["nullable", "text"], "is_active": "bool", "label": "text"},
            ],
            "identity": {
                "id": "id",
                "kind": [
                    "enum",
                    [
                        "direction",
                        "operation_kind",
                        "document_kind",
                        "organization",
                        "site",
                    ],
                ],
            },
        }
    },
    "FACT-24": {"correction": "text", "reason": "text"},
    "history_document.snapshot": {
        "context_note": ["nullable", "text"],
        "direction": IDENTITY,
        "display_name": "text",
        "document_date": ["nullable", "date"],
        "document_kind": IDENTITY,
        "identifiers": IDENTIFIER_SET,
        "number": ["nullable", "text"],
        "organizations": IDENTITY_SET,
        "period": PERIOD,
        "sites": IDENTITY_SET,
    },
}

# These are relational slots, not generic JSON references.
DOCUMENT_SLOTS = {
    "FACT-04": (("completion_original",), 0, None),
    "FACT-07": (("comment_original",), 0, None),
    "FACT-10": (("assignment_basis", "assignment_material", "assignment_result"), 1, 1),
    "FACT-12": (("previous_edition",), 1, 1),
    "FACT-13": (("contact_original",), 0, None),
    "FACT-14": (("contact_original",), 0, None),
    "FACT-15": (("contact_original",), 0, None),
}
REFERENCE_SLOTS = {
    "FACT-06": {"previous_closure": (1, 1, ("FACT-04", "FACT-05"))},
    "FACT-08": {"initial_assignment": (1, 1, ("FACT-10",))},
    "FACT-11": {
        "corrected_assignment": (1, 1, ("FACT-10",)),
        "replacement_assignment": (1, None, ("FACT-10",)),
    },
    "FACT-17": {"parent_cancellation": (0, 1, ("FACT-05",))},
    "FACT-18": {"corrected_sufficiency": (1, 1, ("FACT-15",))},
    "FACT-22": {"causal_closure": (0, 1, ("FACT-04", "FACT-05", "FACT-15", "FACT-17"))},
    "FACT-24": {"corrected_assertion": (1, 1, ("FACT-07",))},
}
CATALOGS = ("direction", "operation_kind", "document_kind", "organization", "site")


class DocumentSlot(TypedDict):
    document_id: int
    slot: str
    snapshot: dict


class FactReference(TypedDict):
    target_fact_id: int
    role: str


def _invalid():
    raise ValidationError("invalid_value", code="invalid_value")


def _identity(value):
    return value["id"] if value is not None else None


def _semantic(value):
    """Labels are snapshots, not changed identities; set ordering is not a change."""
    if isinstance(value, dict) and set(value) == {"id", "label"}:
        return value["id"]
    if isinstance(value, list):
        return frozenset(
            _identity(item) if "id" in item else (item["kind"], item["raw_value"])
            for item in value
        )
    return value


def _date(value):
    try:
        parsed = date.fromisoformat(value)
        return parsed if parsed.isoformat() == value else None
    except ValueError, TypeError:
        return None


def _instant(value):
    try:
        parsed = datetime.fromisoformat(value)
        return parsed if is_aware(parsed) else None
    except ValueError, TypeError:
        return None


def _validate(schema, value):
    """Validate the exact frozen FACT value vocabulary, not arbitrary schemas."""
    if isinstance(schema, dict):
        if not isinstance(value, dict) or set(schema) != set(value):
            _invalid()
        for key, child in schema.items():
            _validate(child, value[key])
        if set(schema) == {"start", "end"} and value["start"] > value["end"]:
            _invalid()
        if set(schema) == {"kind", "value"}:
            _validate(value["kind"], value["value"])
        return
    if isinstance(schema, list):
        tag, child, *keys = schema
        if tag == "nullable":
            if value is not None:
                _validate(child, value)
        elif tag == "enum":
            if not isinstance(value, str) or value not in child:
                _invalid()
        elif tag == "set":
            if not isinstance(value, list):
                _invalid()
            for item in value:
                _validate(child, item)
            if len({tuple(item[k] for k in keys[0]) for item in value}) != len(value):
                _invalid()
        elif tag == "changes":
            if not isinstance(value, dict) or not value or not set(value) <= set(child):
                _invalid()
            for key, pair in value.items():
                _validate({"before": child[key], "after": child[key]}, pair)
                if _semantic(pair["before"]) == _semantic(pair["after"]):
                    _invalid()
        else:
            raise AssertionError(tag)
        return
    if schema == "text":
        valid = isinstance(value, str) and bool(value.strip()) and "\x00" not in value
    elif schema in ("id", "nonnegative"):
        valid = type(value) is int and (1 if schema == "id" else 0) <= value < 2**63
    elif schema == "bool":
        valid = type(value) is bool
    elif schema == "sha256":
        valid = isinstance(value, str) and re.fullmatch(r"[a-f0-9]{64}", value)
    elif schema == "locator":
        valid = (
            isinstance(value, str)
            and len(value) <= 240
            and re.fullmatch(PATH_PATTERN, value)
        )
    elif schema == "date":
        valid = _date(value)
    elif schema == "instant":
        valid = _instant(value)
    elif schema == "occurrence":
        valid = isinstance(value, str)
    else:
        raise AssertionError(schema)
    if not valid:
        _invalid()


def validate_payload(kind: str, payload: dict) -> None:
    if kind not in PAYLOAD_SCHEMAS or not kind.startswith("FACT-"):
        _invalid()
    _validate(PAYLOAD_SCHEMAS[kind], payload)
    if kind == "FACT-03" and _identity(payload["previous_assignee"]) == _identity(
        payload["new_assignee"]
    ):
        _invalid()
    if kind == "FACT-15":
        outcome = payload["control_outcome"]
        valid = {
            ("partial", "pending", "pending"),
            ("sufficient", "pending", "fulfilled"),
            ("late", "fulfilled", "fulfilled"),
            ("late", "cancelled", "cancelled"),
        }
        if (
            outcome["classification"],
            outcome["before"],
            outcome["after"],
        ) not in valid:
            _invalid()
    if kind == "FACT-16" and payload["previous_due_date"] == payload["new_due_date"]:
        _invalid()
    if kind == "FACT-20":
        pair = payload["previous_and_new_attention"]
        if _instant(pair["previous"]) == _instant(pair["new"]):
            _invalid()
    if kind == "FACT-23":
        change = payload["changes"]
        after, before = change["after"], change["before"]
        coded = change["identity"]["kind"] in CATALOGS[:3]
        if (coded != (after["code"] is not None)) or (
            before is not None and (before == after or before["code"] != after["code"])
        ):
            _invalid()


def _subject_fields(kind, subject):
    number = int(kind[5:])
    if number in (1, 2, 3, 4, 5, 6, 7, 10, 11, 24):
        expected = ("work",)
    elif number in (8, 9, 12):
        expected = ("document",)
    elif 13 <= number <= 18:
        expected = ("request",)
    elif 19 <= number <= 22:
        expected = ("reminder",)
    else:
        expected = CATALOGS
    name = subject._meta.db_table
    if name not in expected:
        _invalid()
    _validate("id", subject.pk)
    return {f"{name}_id": subject.pk}


def _work_id(subject):
    if subject._meta.db_table == "work":
        return subject.pk
    if isinstance(subject, (Request, Reminder)):
        return subject.work_id
    return None


def _validate_dates(kind, payload, recorded_at):
    today = recorded_at.astimezone(ZoneInfo("Europe/Moscow")).date()
    actual = {
        "FACT-04": "performed_date",
        "FACT-13": "sent_date",
        "FACT-14": "contact_date",
        "FACT-15": "response_date",
    }
    if kind in actual and _date(payload[actual[kind]]) > today:
        _invalid()
    occurred = payload.get("occurred") or payload.get("meaning_and_occurred", {}).get(
        "occurred"
    )
    if occurred and (
        occurred["kind"] == "date"
        and _date(occurred["value"]) > today
        or occurred["kind"] == "instant"
        and _instant(occurred["value"]) > recorded_at
    ):
        _invalid()


def _validate_documents(kind, subject, payload, slots, locked_scope):
    allowed, minimum, maximum = DOCUMENT_SLOTS.get(kind, ((), 0, 0))
    if len(slots) < minimum or maximum is not None and len(slots) > maximum:
        _invalid()
    seen = set()
    for slot in slots:
        if (
            set(slot) != {"document_id", "slot", "snapshot"}
            or slot["slot"] not in allowed
        ):
            _invalid()
        _validate("id", slot["document_id"])
        if ("document", slot["document_id"]) not in locked_scope:
            raise RuntimeError("history original missing from owner lock scope")
        if not Document.objects.filter(pk=slot["document_id"]).exists():
            _invalid()
        _validate(PAYLOAD_SCHEMAS["history_document.snapshot"], slot["snapshot"])
        key = (slot["document_id"], slot["slot"])
        if key in seen:
            _invalid()
        seen.add(key)
        if kind == "FACT-12" and slot["document_id"] == subject.pk:
            _invalid()
        if (
            kind in ("FACT-04", "FACT-07", "FACT-13", "FACT-14", "FACT-15")
            and not WorkDocument.objects.filter(
                work_id=_work_id(subject), document_id=slot["document_id"]
            ).exists()
        ):
            _invalid()
    if (
        kind in ("FACT-04", "FACT-15")
        and not slots
        and payload["result_text" if kind == "FACT-04" else "response_text"] is None
    ):
        _invalid()


def _validate_references(kind, subject, references, locked_scope):
    rules = REFERENCE_SLOTS.get(kind, {})
    targets = {}
    seen = set()
    for ref in references:
        if set(ref) != {"target_fact_id", "role"} or ref["role"] not in rules:
            _invalid()
        _validate("id", ref["target_fact_id"])
        if ref["target_fact_id"] in seen:
            _invalid()
        seen.add(ref["target_fact_id"])
        target = HistoryFact.objects.filter(pk=ref["target_fact_id"]).first()
        if target is None or target.kind not in rules[ref["role"]][2]:
            _invalid()
        targets.setdefault(ref["role"], []).append(target)
    for role, (minimum, maximum, _) in rules.items():
        count = len(targets.get(role, ()))
        if count < minimum or maximum is not None and count > maximum:
            _invalid()
    for role, facts in targets.items():
        for fact in facts:
            if (
                role in ("previous_closure", "corrected_assertion")
                and fact.work_id != subject.pk
            ):
                _invalid()
            if role == "corrected_sufficiency" and (
                fact.request_id != subject.pk
                or fact.payload["control_outcome"]["classification"] != "sufficient"
            ):
                _invalid()
            if role in ("parent_cancellation", "causal_closure"):
                if fact.work_id is not None and fact.work_id != _work_id(subject):
                    _invalid()
                if fact.request_id is not None and (
                    not isinstance(subject, Reminder)
                    or subject.request_id != fact.request_id
                ):
                    _invalid()
    if kind == "FACT-06":
        target = targets["previous_closure"][0]
        latest = (
            HistoryFact.objects.filter(
                work_id=subject.pk, kind__in=("FACT-04", "FACT-05")
            )
            .order_by("-id")
            .values_list("id", flat=True)
            .first()
        )
        if (
            latest != target.pk
            or HistoryReference.objects.filter(
                role="previous_closure", target_fact=target
            ).exists()
        ):
            _invalid()
    if kind == "FACT-18":
        target = targets["corrected_sufficiency"][0]
        if HistoryReference.objects.filter(
            role="corrected_sufficiency", target_fact=target
        ).exists():
            _invalid()
    if kind == "FACT-08":
        first = targets["initial_assignment"][0]
        if ("work", first.work_id) not in locked_scope:
            raise RuntimeError("initial assignment work missing from owner lock scope")
        if not HistoryDocument.objects.filter(
            fact=first, document_id=subject.pk, slot__startswith="assignment_"
        ).exists():
            _invalid()
    if kind == "FACT-11":
        source = targets["corrected_assignment"][0]
        if source.work_id != subject.pk:
            _invalid()
        doc = (
            HistoryDocument.objects.filter(fact=source, slot__startswith="assignment_")
            .values_list("document_id", flat=True)
            .first()
        )
        if doc is None:
            _invalid()
        if ("document", doc) not in locked_scope:
            raise RuntimeError("corrected original missing from owner lock scope")
        for target in [source, *targets["replacement_assignment"]]:
            if ("work", target.work_id) not in locked_scope:
                raise RuntimeError("assignment work missing from owner lock scope")
            if (
                not HistoryDocument.objects.filter(
                    fact=target, document_id=doc, slot__startswith="assignment_"
                ).exists()
                or HistoryReference.objects.filter(
                    role="corrected_assignment", target_fact=target
                ).exists()
            ):
                _invalid()


def append(
    kind,
    typed_subject,
    actor,
    recorded_at,
    typed_payload,
    slots=(),
    references=(),
    *,
    locked_scope,
):
    """No commit: caller has locked C/W/D roots, and decided business meaning.

    locked_scope identifies actual protected roots (not a lock acquisition or auth token).
    A nested savepoint rolls back the entire envelope and children if any insert fails.
    """
    if not connection.in_atomic_block:
        raise RuntimeError("history requires owner transaction")
    validate_payload(kind, typed_payload)
    if not isinstance(recorded_at, datetime) or not is_aware(recorded_at):
        _invalid()
    fields = _subject_fields(kind, typed_subject)
    root = (
        ("work", _work_id(typed_subject))
        if _work_id(typed_subject)
        else (typed_subject._meta.db_table, typed_subject.pk)
    )
    if root not in locked_scope:
        raise RuntimeError("history root missing from owner lock scope")
    _validate("id", actor.pk)
    label = actor.get_full_name() or actor.get_username()
    _validate("text", label)
    _validate_dates(kind, typed_payload, recorded_at)
    _validate_documents(kind, typed_subject, typed_payload, slots, locked_scope)
    _validate_references(kind, typed_subject, references, locked_scope)
    if kind == "FACT-19":
        snapshot = typed_payload["request_identity_snapshot"]
        if (
            typed_payload["action_context"]["work_id"] != typed_subject.work_id
            or _identity(snapshot) != typed_subject.request_id
        ):
            _invalid()
    if kind == "FACT-23":
        identity = typed_payload["changes"]["identity"]
        if (identity["kind"], identity["id"]) != root:
            _invalid()
    with transaction.atomic():
        fact = HistoryFact.objects.create(
            kind=kind,
            actor_id=actor.pk,
            actor_label=label,
            recorded_at=recorded_at,
            payload=typed_payload,
            **fields,
        )
        HistoryDocument.objects.bulk_create(
            [HistoryDocument(fact=fact, **slot) for slot in slots]
        )
        HistoryReference.objects.bulk_create(
            [HistoryReference(fact=fact, **ref) for ref in references]
        )
    return fact.pk
