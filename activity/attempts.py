"""Technical receipt identity; authorization and domain decisions belong to owners."""

import hashlib
import json
from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import Literal, TypedDict
from uuid import UUID, uuid4

from django.core import signing
from django.core.exceptions import ValidationError
from django.db import IntegrityError, connection, transaction
from django.utils.timezone import is_aware

from .models import (
    CommandAttempt,
    Direction,
    Document,
    DocumentKind,
    HistoryDocument,
    HistoryFact,
    HistoryReference,
    OperationKind,
    Organization,
    Reminder,
    Request,
    Site,
    Work,
)

VERSION = 1
FILE_OPERATIONS = {"OP-09", "OP-13"}
NO_OP_OPERATIONS = {"OP-03", "OP-04", "OP-10", "OP-11", "OP-17", "OP-21", "OP-24"}
WORK_OPERATIONS = {
    "OP-03",
    "OP-04",
    "OP-05",
    "OP-06",
    "OP-07",
    "OP-08",
    "OP-09",
    "OP-10",
    "OP-13",
    "OP-14",
    "OP-20",
    "OP-25",
}
REQUEST_OPERATIONS = {"OP-15", "OP-16", "OP-17", "OP-18", "OP-19"}
REMINDER_OPERATIONS = {"OP-21", "OP-22", "OP-23"}
CATALOG_MODELS = {
    "direction": Direction,
    "operation_kind": OperationKind,
    "document_kind": DocumentKind,
    "organization": Organization,
    "site": Site,
}
SUBJECT_MODELS = {
    "work": Work,
    "document": Document,
    "request": Request,
    "reminder": Reminder,
    **CATALOG_MODELS,
}
RESULT_KIND = {
    **dict.fromkeys(
        (
            "OP-01",
            "OP-02",
            "OP-03",
            "OP-04",
            "OP-05",
            "OP-06",
            "OP-07",
            "OP-08",
            "OP-10",
            "OP-12",
            "OP-25",
        ),
        "work",
    ),
    **dict.fromkeys(("OP-09", "OP-11", "OP-13"), "document"),
    **dict.fromkeys(("OP-14", "OP-15", "OP-16", "OP-17", "OP-18", "OP-19"), "request"),
    **dict.fromkeys(("OP-20", "OP-21", "OP-22", "OP-23"), "reminder"),
}
EXPECTED_OPERATIONS = {
    "OP-09",
    "OP-13",
    "OP-03",
    "OP-04",
    "OP-06",
    "OP-07",
    "OP-08",
    "OP-11",
    "OP-12",
    "OP-16",
    "OP-17",
    "OP-18",
    "OP-19",
    "OP-21",
    "OP-22",
    "OP-23",
    "OP-24",
    "OP-25",
}


class AttemptConflict(ValidationError):
    def __init__(self):
        super().__init__("attempt_conflict", code="attempt_conflict")


class ReceiptIntegrityError(RuntimeError):
    """Stored technical truth is inconsistent; do not make a new token."""


class ResultSubject(TypedDict):
    kind: str
    id: int


class ReceiptResult(TypedDict):
    kind: Literal["changed", "unchanged"]
    subject: ResultSubject
    fact_ids: list[int]


@dataclass(frozen=True)
class LockedAttempt:
    token: UUID
    created: bool


@dataclass(frozen=True)
class ReadyAttempt:
    token: UUID


@dataclass(frozen=True)
class Confirmed:
    result: ReceiptResult


def _invalid():
    raise ValidationError("invalid_value", code="invalid_value")


def _positive_id(value):
    return type(value) is int and 0 < value < 2**63


def validate_scope(operation, scope):
    if not isinstance(scope, dict):
        _invalid()
    if operation in ("OP-01", "OP-02"):
        valid = scope == {"kind": "creation"}
    elif operation == "OP-24":
        valid = (
            set(scope) == {"catalog_kind", "catalog_id"}
            and scope["catalog_kind"] in CATALOG_MODELS
            and (scope["catalog_id"] is None or _positive_id(scope["catalog_id"]))
        )
    elif operation == "OP-12":
        valid = (
            set(scope) == {"source_fact_id", "document_id", "work_ids"}
            and _positive_id(scope["source_fact_id"])
            and _positive_id(scope["document_id"])
            and isinstance(scope["work_ids"], list)
            and bool(scope["work_ids"])
            and all(_positive_id(i) for i in scope["work_ids"])
            and scope["work_ids"] == sorted(set(scope["work_ids"]))
        )
    elif operation == "OP-11":
        valid = set(scope) == {"document_id"} and _positive_id(scope["document_id"])
    elif operation in REQUEST_OPERATIONS:
        valid = set(scope) == {"work_id", "request_id"} and all(
            _positive_id(v) for v in scope.values()
        )
    elif operation in REMINDER_OPERATIONS:
        valid = set(scope) == {"work_id", "reminder_id"} and all(
            _positive_id(v) for v in scope.values()
        )
    elif operation in WORK_OPERATIONS:
        keys = {"work_id", "document_id"} if operation == "OP-10" else {"work_id"}
        valid = set(scope) == keys and all(_positive_id(v) for v in scope.values())
    else:
        valid = False
    if not valid:
        _invalid()


def _normalize(value):
    if isinstance(value, datetime):
        if not is_aware(value):
            _invalid()
        return value.astimezone(UTC).isoformat()
    if type(value) is date:
        return value.isoformat()
    if isinstance(value, UUID):
        return str(value)
    if value is None or type(value) in (str, int, bool):
        if isinstance(value, str) and "\x00" in value:
            _invalid()
        return value
    if isinstance(value, dict) and all(type(k) is str for k in value):
        return {k: _normalize(v) for k, v in value.items()}
    if isinstance(value, (tuple, list)):
        return [_normalize(v) for v in value]
    if isinstance(value, (set, frozenset)):
        return sorted((_normalize(v) for v in value), key=_json)
    _invalid()


def _json(value):
    return json.dumps(
        value,
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
        allow_nan=False,
    )


def intent_digest(canonical_intent: dict) -> str:
    """Owner supplies canonical meaning, including decoded expected anchor and byte seal.

    Only explicitly typed sets are reordered; meaningful sequences and raw text survive.
    """
    if not isinstance(canonical_intent, dict):
        _invalid()
    return hashlib.sha256(
        _json({"version": VERSION, "intent": _normalize(canonical_intent)}).encode()
    ).hexdigest()


def issue_attempt(actor_id: int, operation: str, scope: dict) -> str:
    validate_scope(operation, scope)
    if not _positive_id(actor_id):
        _invalid()
    return signing.dumps(
        {
            "version": VERSION,
            "token": str(uuid4()),
            "actor_id": actor_id,
            "operation": operation,
            "scope": scope,
        },
        salt="veqta.attempt.v1",
    )


def decode_attempt(signed: str, actor_id: int, operation: str, scope: dict) -> UUID:
    validate_scope(operation, scope)
    try:
        data = signing.loads(signed, salt="veqta.attempt.v1")
        if (
            set(data) != {"version", "token", "actor_id", "operation", "scope"}
            or data["version"] != VERSION
            or data["actor_id"] != actor_id
            or data["operation"] != operation
            or data["scope"] != scope
        ):
            raise signing.BadSignature
        token = UUID(data["token"])
    except (signing.BadSignature, ValueError, TypeError, KeyError) as exc:
        raise AttemptConflict() from exc
    return token


def sign_expected(actor_id, operation, scope, anchor):
    """Anchor is the semantic expected version supplied by its owning operation."""
    validate_scope(operation, scope)
    if (
        not _positive_id(actor_id)
        or operation not in EXPECTED_OPERATIONS
        or not isinstance(anchor, dict)
        or not anchor
    ):
        _invalid()
    return signing.dumps(
        {
            "version": VERSION,
            "actor_id": actor_id,
            "operation": operation,
            "scope": scope,
            "anchor": _normalize(anchor),
        },
        salt="veqta.expected.v1",
    )


def decode_expected(signed, actor_id, operation, scope):
    validate_scope(operation, scope)
    try:
        data = signing.loads(signed, salt="veqta.expected.v1")
        if (
            set(data) != {"version", "actor_id", "operation", "scope", "anchor"}
            or data["version"] != VERSION
            or data["actor_id"] != actor_id
            or data["operation"] != operation
            or data["scope"] != scope
            or operation not in EXPECTED_OPERATIONS
            or not isinstance(data["anchor"], dict)
            or not data["anchor"]
        ):
            raise signing.BadSignature
    except (signing.BadSignature, ValueError, TypeError, KeyError) as exc:
        raise ValidationError("stale", code="stale") from exc
    return data["anchor"]


def require_expected(expected: dict, current: dict):
    if expected != _normalize(current):
        raise ValidationError("stale", code="stale")


def _atomic():
    if not connection.in_atomic_block:
        raise RuntimeError("attempt requires owner transaction")


def lock_attempt(
    *,
    actor_id,
    operation,
    canonical_intent,
    token,
    scope,
    recorded_at,
    file_reservation=None,
) -> LockedAttempt:
    """Acquire A first. Caller performed early auth; this returns no stored result.

    Caller then acquires C/W/D and *reauthorizes* before begin_or_reconcile.
    Only exact native token PK conflicts are recovered in an inner savepoint.
    """
    _atomic()
    validate_scope(operation, scope)
    if (
        not isinstance(token, UUID)
        or not _positive_id(actor_id)
        or not is_aware(recorded_at)
    ):
        _invalid()
    if operation in FILE_OPERATIONS:
        if not isinstance(file_reservation, dict) or set(file_reservation) != {
            "relative_path",
            "size_bytes",
            "sha256",
        }:
            _invalid()
        files = {"work_id": scope["work_id"], **file_reservation}
    else:
        if file_reservation is not None:
            _invalid()
        files = {}
    digest = intent_digest(canonical_intent)
    existing = CommandAttempt.objects.select_for_update().filter(pk=token).first()
    if existing is not None:
        return LockedAttempt(token, False)
    try:
        with transaction.atomic():
            CommandAttempt.objects.create(
                token=token,
                actor_id=actor_id,
                operation=operation,
                intent_digest=digest,
                scope=scope,
                status="pending",
                created_at=recorded_at,
                **files,
            )
    except IntegrityError as exc:
        # Other unique constraints, shape or FK failures are not same-token retries.
        if (
            exc.__cause__.sqlstate != "23505"
            or exc.__cause__.diag.constraint_name != "command_attempt_pkey"
        ):
            raise
        CommandAttempt.objects.select_for_update().get(pk=token)
        return LockedAttempt(token, False)
    return LockedAttempt(token, True)


def begin_or_reconcile(
    *,
    locked_attempt: LockedAttempt,
    actor_id: int,
    operation: str,
    canonical_intent: dict,
    scope: dict,
) -> ReadyAttempt | Confirmed:
    """After fresh auth of exact request/result scope, before freshness/business guards."""
    _atomic()
    validate_scope(operation, scope)
    row = CommandAttempt.objects.select_for_update().get(pk=locked_attempt.token)
    if (row.actor_id, row.operation, row.intent_digest, row.scope) != (
        actor_id,
        operation,
        intent_digest(canonical_intent),
        scope,
    ):
        raise AttemptConflict()
    if row.status == "confirmed":
        try:
            validate_result(operation, scope, row.result)
            _validate_file_receipt(row, row.result)
        except ValidationError as exc:
            raise ReceiptIntegrityError("invalid stored receipt") from exc
        return Confirmed(row.result)
    if row.status == "abandoned":
        raise AttemptConflict()
    if not locked_attempt.created and operation not in FILE_OPERATIONS:
        raise ReceiptIntegrityError("committed ordinary pending receipt")
    return ReadyAttempt(locked_attempt.token)


def validate_result(operation, scope, result):
    if not isinstance(result, dict) or set(result) != {"kind", "subject", "fact_ids"}:
        _invalid()
    subject = result["subject"]
    facts = result["fact_ids"]
    if (
        not isinstance(subject, dict)
        or set(subject) != {"kind", "id"}
        or not _positive_id(subject["id"])
        or not isinstance(facts, list)
        or not all(_positive_id(f) for f in facts)
        or len(set(facts)) != len(facts)
    ):
        _invalid()
    kind = scope["catalog_kind"] if operation == "OP-24" else RESULT_KIND.get(operation)
    if subject["kind"] != kind:
        _invalid()
    if result["kind"] == "unchanged":
        if (
            operation not in NO_OP_OPERATIONS
            or facts
            or (operation == "OP-24" and scope["catalog_id"] is None)
        ):
            _invalid()
    elif result["kind"] != "changed" or not facts:
        _invalid()
    pk = subject["id"]
    existing = scope.get(f"{kind}_id")
    if operation == "OP-24":
        existing = scope["catalog_id"]
    if existing is not None and pk != existing:
        _invalid()
    model = SUBJECT_MODELS[kind]
    query = model.objects.filter(pk=pk)
    if kind in ("request", "reminder") and "work_id" in scope:
        query = query.filter(work_id=scope["work_id"])
    if not query.exists():
        _invalid()
    primary = {
        "OP-01": "FACT-01",
        "OP-02": "FACT-01",
        "OP-03": "FACT-02",
        "OP-04": "FACT-03",
        "OP-05": "FACT-07",
        "OP-06": "FACT-04",
        "OP-07": "FACT-05",
        "OP-08": "FACT-06",
        "OP-09": "FACT-08",
        "OP-10": "FACT-10",
        "OP-11": "FACT-09",
        "OP-12": "FACT-11",
        "OP-13": "FACT-08",
        "OP-14": "FACT-13",
        "OP-15": "FACT-14",
        "OP-16": "FACT-15",
        "OP-17": "FACT-16",
        "OP-18": "FACT-17",
        "OP-19": "FACT-18",
        "OP-20": "FACT-19",
        "OP-21": "FACT-20",
        "OP-22": "FACT-21",
        "OP-23": "FACT-22",
        "OP-24": "FACT-23",
        "OP-25": "FACT-24",
    }[operation]
    auxiliary = {
        "OP-02": {"FACT-04"},
        "OP-06": {"FACT-22"},
        "OP-07": {"FACT-17", "FACT-22"},
        "OP-09": {"FACT-10"},
        "OP-12": {"FACT-10"},
        "OP-13": {"FACT-10", "FACT-12"},
        "OP-16": {"FACT-22"},
        "OP-18": {"FACT-22"},
    }.get(operation, set())
    if (
        facts
        and HistoryFact.objects.filter(pk__in=facts)
        .exclude(kind__in={primary, *auxiliary})
        .exists()
    ):
        _invalid()
    if facts and HistoryFact.objects.filter(pk__in=facts).count() != len(facts):
        _invalid()
    if (
        facts
        and not HistoryFact.objects.filter(
            pk__in=facts, kind=primary, **{f"{kind}_id": pk}
        ).exists()
    ):
        _invalid()
    if facts and operation in {
        "OP-02",
        "OP-06",
        "OP-07",
        "OP-14",
        "OP-15",
        "OP-16",
        "OP-17",
        "OP-18",
        "OP-19",
        "OP-20",
        "OP-21",
        "OP-22",
        "OP-23",
    }:
        _validate_lifecycle_result(operation, kind, pk, facts, primary)


def _validate_file_receipt(row, result):
    if row.operation not in FILE_OPERATIONS:
        return
    if row.stage_key is None or row.stage_identity is None:
        _invalid()
    pk = result["subject"]["id"]
    if not Document.objects.filter(
        pk=pk,
        relative_path=row.relative_path,
        size_bytes=row.size_bytes,
        sha256=row.sha256,
    ).exists():
        _invalid()
    facts = list(HistoryFact.objects.filter(pk__in=result["fact_ids"]))
    registrations = [f for f in facts if f.kind == "FACT-08"]
    assignments = [f for f in facts if f.kind == "FACT-10"]
    editions = [f for f in facts if f.kind == "FACT-12"]
    if (
        len(registrations) != 1
        or len(assignments) != 1
        or len(editions) > 1
        or (row.operation == "OP-09" and editions)
    ):
        _invalid()
    reg, assignment = registrations[0], assignments[0]
    if (
        reg.document_id != pk
        or assignment.work_id != row.work_id
        or any(f.actor_id != row.actor_id for f in facts)
        or any(f.document_id != pk for f in editions)
        or not HistoryReference.objects.filter(
            fact=reg, role="initial_assignment", target_fact=assignment
        ).exists()
        or not HistoryDocument.objects.filter(
            fact=assignment, document_id=pk, slot__startswith="assignment_"
        ).exists()
    ):
        _invalid()


def _validate_lifecycle_result(operation, kind, pk, facts, primary):
    """S04 result proof uses immutable facts and references, never later current state."""
    rows = list(HistoryFact.objects.filter(pk__in=facts).order_by("id"))
    if (
        not rows
        or rows[0].kind != primary
        or getattr(rows[0], f"{kind}_id") != pk
        or [row.pk for row in rows] != facts
    ):
        _invalid()
    first, *children = rows
    if operation == "OP-02":
        if (
            len(children) != 1
            or children[0].kind != "FACT-04"
            or children[0].work_id != pk
            or first.payload["initial_state"] != "completed"
        ):
            _invalid()
        return
    if (
        operation == "OP-16"
        and children
        and first.payload["control_outcome"]["classification"] != "sufficient"
    ):
        _invalid()
    seen = set()
    for child in children:
        if operation == "OP-07" and child.kind == "FACT-17":
            key = ("request", child.request_id)
            valid = Request.objects.filter(pk=child.request_id, work_id=pk).exists()
            role = "parent_cancellation"
        elif (
            operation in ("OP-06", "OP-07", "OP-16", "OP-18")
            and child.kind == "FACT-22"
        ):
            key = ("reminder", child.reminder_id)
            scope = {"work_id": pk} if kind == "work" else {"request_id": pk}
            valid = Reminder.objects.filter(pk=child.reminder_id, **scope).exists()
            role = "causal_closure"
        else:
            _invalid()
        if (
            not valid
            or key in seen
            or not HistoryReference.objects.filter(
                fact=child, target_fact=first, role=role
            ).exists()
        ):
            _invalid()
        seen.add(key)


def confirm(locked_attempt: ReadyAttempt, typed_result: ReceiptResult) -> None:
    """Conditional pending -> confirmed in the caller's success unit; no commit."""
    _atomic()
    if not isinstance(locked_attempt, ReadyAttempt):
        raise TypeError("attempt requires protected reconciliation")
    row = CommandAttempt.objects.select_for_update().get(pk=locked_attempt.token)
    if row.status != "pending":
        raise AttemptConflict()
    validate_scope(row.operation, row.scope)
    if row.operation in FILE_OPERATIONS and row.stage_key is None:
        raise AttemptConflict()
    validate_result(row.operation, row.scope, typed_result)
    _validate_file_receipt(row, typed_result)
    if (
        CommandAttempt.objects.filter(pk=row.pk, status="pending").update(
            status="confirmed", result=typed_result
        )
        != 1
    ):
        raise AttemptConflict()
