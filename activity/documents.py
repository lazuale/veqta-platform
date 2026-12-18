"""Document owner: short reservation/binding/finalization transactions, S03 storage."""

import re
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date
from typing import BinaryIO
from zoneinfo import ZoneInfo

from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone

from . import access, assignments, attempts, catalog, history, storage
from .models import (
    CommandAttempt,
    Document,
    DocumentIdentifier,
    DocumentOrganization,
    DocumentSite,
    HistoryFact,
    Work,
)

MOSCOW = ZoneInfo("Europe/Moscow")
SELECTED = {
    "direction": "direction",
    "document_kind": "document_kind",
    "organizations": "organization",
    "sites": "site",
}
RELATIONS = {
    "organizations": (DocumentOrganization, "organization_id"),
    "sites": (DocumentSite, "site_id"),
}
COLUMNS = {
    "direction": "direction_id",
    "document_kind": "document_kind_id",
    "context_note": "context_note",
    "number": "number",
    "document_date": "document_date",
}
DEFAULTS = {
    "context_note": None,
    "number": None,
    "document_date": None,
    "period": None,
    "organizations": [],
    "sites": [],
    "identifiers": [],
}


@dataclass(frozen=True)
class Upload:
    original_name: str
    size_bytes: int
    sha256: str
    stream: BinaryIO | None


def _fail(code="invalid_value"):
    raise ValidationError(code, code=code)


def _text(value, nullable=False):
    if nullable and value is None:
        return None
    if not isinstance(value, str) or not value.strip() or "\x00" in value:
        _fail()
    return value


def _day(value):
    if value is None:
        return None
    if type(value) is date:
        return value.isoformat()
    try:
        if isinstance(value, str) and date.fromisoformat(value).isoformat() == value:
            return value
    except ValueError:
        pass
    _fail()


def _normalize(values):
    if not isinstance(values, dict) or set(values) - (set(COLUMNS) | set(DEFAULTS)):
        _fail()
    result = {}
    for key, value in values.items():
        if key in ("direction", "document_kind"):
            assignments.original_ids([value])
        elif key in RELATIONS:
            value = assignments.original_ids(value)
        elif key == "identifiers":
            if not isinstance(value, (tuple, list)):
                _fail()
            pairs = set()
            for item in value:
                if not isinstance(item, dict) or set(item) != {"kind", "raw_value"}:
                    _fail()
                k, raw = item["kind"], _text(item["raw_value"])
                if (
                    k
                    not in (
                        None,
                        "waybill",
                        "memo",
                        "vin",
                        "plate",
                        "garage",
                        "inventory",
                        "serial",
                    )
                    or (k, raw) in pairs
                ):
                    _fail()
                pairs.add((k, raw))
            value = [
                {"kind": k, "raw_value": raw}
                for k, raw in sorted(pairs, key=lambda x: (x[0] or "", x[1]))
            ]
        elif key == "period" and value is not None:
            if not isinstance(value, dict) or set(value) != {"start", "end"}:
                _fail()
            start, end = _day(value["start"]), _day(value["end"])
            if not start or not end or start > end:
                _fail()
            value = {"start": start, "end": end}
        elif key == "document_date":
            value = _day(value)
        elif key in ("context_note", "number"):
            value = _text(value, True)
        result[key] = value
    return result


def _selected(new, old):
    return {
        kind: (
            set(new[field]) - set(old.get(field, []))
            if field in RELATIONS
            else {new[field]}
            if new[field] != old.get(field)
            else set()
        )
        for field, kind in SELECTED.items()
        if field in new
    }


def _values(doc):
    values = {key: getattr(doc, field) for key, field in COLUMNS.items()}
    values["document_date"] = _day(values["document_date"])
    values["period"] = (
        {"start": _day(doc.period_start), "end": _day(doc.period_end)}
        if doc.period_start
        else None
    )
    for key, (model, field) in RELATIONS.items():
        values[key] = list(
            model.objects.filter(document=doc)
            .order_by(field)
            .values_list(field, flat=True)
        )
    values["identifiers"] = _normalize(
        {
            "identifiers": list(
                DocumentIdentifier.objects.filter(document=doc).values(
                    "kind", "raw_value"
                )
            )
        }
    )["identifiers"]
    return values


def _snapshot(doc):
    snap = assignments.document_snapshot(doc)
    snap.pop("display_name")
    return snap


def _write(doc, changes, old):
    fields = []
    for key, column in COLUMNS.items():
        if key in changes:
            setattr(doc, column, changes[key])
            fields.append(column)
    if "period" in changes:
        period = changes["period"]
        doc.period_start = period["start"] if period else None
        doc.period_end = period["end"] if period else None
        fields.extend(("period_start", "period_end"))
    if doc.pk is None:
        doc.save(force_insert=True)
    elif fields:
        doc.save(update_fields=fields)
    for key, (model, field) in RELATIONS.items():
        if key in changes:
            removed = set(old.get(key, ())) - set(changes[key])
            added = set(changes[key]) - set(old.get(key, ()))
            model.objects.filter(document=doc, **{field + "__in": removed}).delete()
            model.objects.bulk_create(
                [model(document=doc, **{field: pk}) for pk in sorted(added)]
            )
    if "identifiers" in changes:
        before = {(i["kind"], i["raw_value"]) for i in old.get("identifiers", ())}
        after = {(i["kind"], i["raw_value"]) for i in changes["identifiers"]}
        for kind, raw in before - after:
            DocumentIdentifier.objects.filter(
                document=doc, kind=kind, raw_value=raw
            ).delete()
        DocumentIdentifier.objects.bulk_create(
            [
                DocumentIdentifier(document=doc, **i)
                for i in changes["identifiers"]
                if (i["kind"], i["raw_value"]) not in before
            ]
        )


def _anchor(doc):
    return {
        "values": _values(doc),
        "fact": HistoryFact.objects.filter(
            document=doc, kind__in=("FACT-08", "FACT-09")
        )
        .order_by("-id")
        .values_list("id", flat=True)
        .first(),
    }


@transaction.atomic
def expected_document(actor, document_id):
    protected = access.Scope(document_id=document_id)
    access.require_scope(actor, protected, "OP-11")
    (doc,) = assignments.lock_originals([document_id])
    access.require_scope(actor, protected, "OP-11")
    return attempts.sign_expected(
        actor.pk, "OP-11", {"document_id": document_id}, _anchor(doc)
    )


def _ready(actor, op, scope, intent, locked):
    return attempts.begin_or_reconcile(
        locked_attempt=locked,
        actor_id=actor.pk,
        operation=op,
        canonical_intent=intent,
        scope=scope,
    )


def _finish(ready, doc, facts):
    result = {
        "kind": "changed" if facts else "unchanged",
        "subject": {"kind": "document", "id": doc.pk},
        "fact_ids": facts,
    }
    attempts.confirm(ready, result)
    return result


@transaction.atomic(durable=True)
def correct_document(actor, document_id, changes, reason, *, expected, attempt):
    op = "OP-11"
    protected = access.Scope(document_id=document_id)
    access.require_scope(actor, protected, op)
    scope = {"document_id": document_id}
    anchor = attempts.decode_expected(expected, actor.pk, op, scope)
    changes, reason = _normalize(changes), _text(reason)
    intent = {"changes": changes, "reason": reason, "expected": anchor}
    locked = attempts.lock_attempt(
        actor_id=actor.pk,
        operation=op,
        scope=scope,
        canonical_intent=intent,
        token=attempts.decode_attempt(attempt, actor.pk, op, scope),
        recorded_at=timezone.now(),
    )
    selected = catalog.lock_selections(_selected(changes, anchor["values"]))
    (doc,) = assignments.lock_originals([document_id])
    access.require_scope(actor, protected, op)
    ready = _ready(actor, op, scope, intent, locked)
    if isinstance(ready, attempts.Confirmed):
        return ready.result
    current = _anchor(doc)
    attempts.require_expected(anchor, current)
    catalog.require_active(selected)
    old = current["values"]
    actual = {k: v for k, v in changes.items() if old[k] != v}
    if not actual:
        return _finish(ready, doc, [])
    before = _snapshot(doc)
    _write(doc, actual, old)
    doc.refresh_from_db()
    after = _snapshot(doc)
    fact = history.append(
        "FACT-09",
        doc,
        actor,
        timezone.now(),
        {
            "changes": {k: {"before": before[k], "after": after[k]} for k in actual},
            "reason": reason,
        },
        locked_scope={("document", doc.pk)},
    )
    return _finish(ready, doc, [fact])


@transaction.atomic
def expected_registration(actor, work_id, operation="OP-09"):
    if operation not in ("OP-09", "OP-13"):
        _fail()
    protected = access.Scope(work_ids=(work_id,))
    access.require_scope(actor, protected, operation)
    work = Work.objects.select_for_update(no_key=True).get(pk=work_id)
    access.require_scope(actor, protected, operation)
    return attempts.sign_expected(
        actor.pk, operation, {"work_id": work_id}, assignments.lifecycle(work)
    )


def _path(token, context, name, now):
    if context["period"]:
        start, end = context["period"]["start"], context["period"]["end"]
        placement = end[:4] + ("/" + end[5:7] if start[:7] == end[:7] else "")
    else:
        day = context["document_date"] or now.astimezone(MOSCOW).date().isoformat()
        placement = day[:4] + "/" + day[5:7]
    suffix = name.rsplit(".", 1)[-1].lower() if "." in name else ""
    extension = "." + suffix if re.fullmatch("[a-z0-9]{1,10}", suffix) else ""
    return f"d-{context['direction']}/{placement}/k-{context['document_kind']}/{token.hex}{extension}"


def _require_registration_purpose(work, purpose):
    if work.state != "open" and purpose != "material":
        _fail("state_conflict")


def _eligible(actor, op, protected, anchor, purpose, *, lock=False):
    query = Work.objects
    if lock:
        query = query.select_for_update(no_key=True)
    work = query.get(pk=protected.work_ids[0])
    access.require_scope(actor, protected, op)
    attempts.require_expected(anchor, assignments.lifecycle(work))
    _require_registration_purpose(work, purpose)
    return work


def _reservation(row):
    return {
        "relative_path": row.relative_path,
        "size_bytes": row.size_bytes,
        "sha256": row.sha256,
        "stage_key": row.stage_key,
        "stage_identity": row.stage_identity,
    }


@transaction.atomic(durable=True)
def _reserve(
    actor, op, protected, scope, intent, token, reservation, anchor, *, resume
):
    if resume:
        row = CommandAttempt.objects.select_for_update().filter(pk=token).first()
        if row is None:
            raise storage.StorageUnknown("reservation missing")
        locked = attempts.LockedAttempt(token, False)
    else:
        locked = attempts.lock_attempt(
            actor_id=actor.pk,
            operation=op,
            scope=scope,
            canonical_intent=intent,
            token=token,
            recorded_at=timezone.now(),
            file_reservation=reservation,
        )
    access.require_scope(actor, protected, op)
    ready = _ready(actor, op, scope, intent, locked)
    if isinstance(ready, attempts.Confirmed):
        access.require_scope(
            actor, access.Scope(document_id=ready.result["subject"]["id"]), "OP-26"
        )
        return ready
    _eligible(actor, op, protected, anchor, intent["purpose"])
    catalog.require_active(catalog.lock_selections(_selected(intent["context"], {})))
    return _reservation(CommandAttempt.objects.get(pk=token))


@transaction.atomic(durable=True)
def _bind(actor, op, protected, scope, intent, token, anchor, sealed):
    locked = attempts.LockedAttempt(token, False)
    row = CommandAttempt.objects.select_for_update().get(pk=token)
    access.require_scope(actor, protected, op)
    ready = _ready(actor, op, scope, intent, locked)
    if isinstance(ready, attempts.Confirmed):
        access.require_scope(
            actor, access.Scope(document_id=ready.result["subject"]["id"]), "OP-26"
        )
        return ready
    _eligible(actor, op, protected, anchor, intent["purpose"])
    if row.stage_key is None:
        row.stage_key, row.stage_identity = sealed
        row.save(update_fields=["stage_key", "stage_identity"])
    return _reservation(row)


@transaction.atomic(durable=True)
def _finalize(actor, op, protected, scope, intent, token, anchor, proof):
    row = CommandAttempt.objects.select_for_update().get(pk=token)
    selected = catalog.lock_selections(_selected(intent["context"], {}))
    work = Work.objects.select_for_update(no_key=True).get(pk=scope["work_id"])
    predecessor_id = intent["previous_document_id"]
    predecessors = assignments.lock_originals(
        [predecessor_id] if predecessor_id else []
    )
    access.require_scope(actor, protected, op)
    ready = _ready(actor, op, scope, intent, attempts.LockedAttempt(token, False))
    if isinstance(ready, attempts.Confirmed):
        access.require_scope(
            actor, access.Scope(document_id=ready.result["subject"]["id"]), "OP-26"
        )
        return ready.result
    attempts.require_expected(anchor, assignments.lifecycle(work))
    _require_registration_purpose(work, intent["purpose"])
    catalog.require_active(selected)
    if proof != _reservation(row) or row.stage_key is None:
        raise storage.StorageUnknown("proof mismatch")
    if predecessor_id and (
        not predecessors
        or not HistoryFact.objects.filter(
            document_id=predecessor_id, kind="FACT-08"
        ).exists()
    ):
        _fail("invalid_original")
    doc = Document(
        original_name=intent["original_name"],
        relative_path=row.relative_path,
        size_bytes=row.size_bytes,
        sha256=row.sha256,
    )
    _write(doc, intent["context"], {})
    doc.refresh_from_db()
    locked_scope = {("work", work.pk), ("document", doc.pk)}
    now = timezone.now()
    first = assignments.establish_initial_assignment(
        work, doc, intent["purpose"], locked_scope, actor, now
    )
    registration = history.append(
        "FACT-08",
        doc,
        actor,
        now,
        {
            "initial_archive_context": {
                **_snapshot(doc),
                "original_name": doc.original_name,
                "relative_path": doc.relative_path,
                "size_bytes": doc.size_bytes,
                "sha256": doc.sha256,
            }
        },
        references=[{"role": "initial_assignment", "target_fact_id": first}],
        locked_scope=locked_scope,
    )
    facts = [first, registration]
    if predecessor_id:
        previous = predecessors[0]
        facts.append(
            history.append(
                "FACT-12",
                doc,
                actor,
                now,
                {"description": intent["description"]},
                slots=[
                    {
                        "document_id": previous.pk,
                        "slot": "previous_edition",
                        "snapshot": assignments.document_snapshot(previous),
                    }
                ],
                locked_scope=locked_scope | {("document", previous.pk)},
            )
        )
    return _finish(ready, doc, facts)


def _register(
    actor,
    op,
    work_id,
    upload,
    archive_context,
    purpose,
    *,
    attempt,
    expected,
    resource,
    previous_document_id=None,
    description=None,
    resume=False,
):
    protected = access.Scope(work_ids=(work_id,))
    access.require_scope(actor, protected, op)
    if previous_document_id is not None:
        access.require_scope(
            actor, access.Scope(document_id=previous_document_id), "OP-26"
        )
    if (
        previous_document_id is not None
        and not HistoryFact.objects.filter(
            document_id=previous_document_id, kind="FACT-08"
        ).exists()
    ):
        _fail("invalid_original")
    if type(resource) is not storage.LocalStorage:
        raise storage.StorageUnknown("resource not admitted")
    scope = {"work_id": work_id}
    token = attempts.decode_attempt(attempt, actor.pk, op, scope)
    anchor = attempts.decode_expected(expected, actor.pk, op, scope)
    context = {**DEFAULTS, **_normalize(archive_context)}
    if not {"direction", "document_kind"} <= set(context) or purpose not in (
        "basis",
        "material",
        "result",
    ):
        _fail()
    if (
        not isinstance(upload, Upload)
        or type(upload.size_bytes) is not int
        or not 0 <= upload.size_bytes < 2**63
        or not isinstance(upload.sha256, str)
        or not re.fullmatch("[0-9a-f]{64}", upload.sha256)
    ):
        _fail()
    name = _text(upload.original_name)
    description = _text(description, True)
    intent = {
        "context": context,
        "purpose": purpose,
        "original_name": name,
        "size_bytes": upload.size_bytes,
        "sha256": upload.sha256,
        "previous_document_id": previous_document_id,
        "description": description,
        "expected": anchor,
    }
    if upload.stream is not None:
        upload.stream.seek(0)
        if storage.measure(upload.stream) != (upload.size_bytes, upload.sha256):
            _fail("invalid_upload")
        upload.stream.seek(0)
    reservation = {
        "relative_path": _path(token, context, name, timezone.now()),
        "size_bytes": upload.size_bytes,
        "sha256": upload.sha256,
    }
    # No filesystem effects until durable reservation. Confirmed replay needs no resource.
    bound = _reserve(
        actor, op, protected, scope, intent, token, reservation, anchor, resume=resume
    )
    if isinstance(bound, attempts.Confirmed):
        return bound.result
    resource.verify_root()
    if bound["stage_key"] is None:
        if upload.stream is None:
            raise storage.StorageUnknown(
                "original ingress required for unbound reservation"
            )
        sealed = resource.seal(token, upload.stream, upload.size_bytes, upload.sha256)
        bound = _bind(actor, op, protected, scope, intent, token, anchor, sealed)
        if isinstance(bound, attempts.Confirmed):
            return bound.result
    _eligible(actor, op, protected, anchor, intent["purpose"])
    proof = resource.publish(
        token,
        bound["stage_key"],
        bound["stage_identity"],
        bound["relative_path"],
        bound["size_bytes"],
        bound["sha256"],
    )
    return _finalize(actor, op, protected, scope, intent, token, anchor, proof)


def register_original(
    actor, work_id, upload, archive_context, purpose, *, attempt, expected, resource
):
    return _register(
        actor,
        "OP-09",
        work_id,
        upload,
        archive_context,
        purpose,
        attempt=attempt,
        expected=expected,
        resource=resource,
    )


def register_edition(
    actor,
    work_id,
    new_upload,
    archive_context,
    purpose,
    previous_document_id=None,
    description=None,
    *,
    attempt,
    expected,
    resource,
):
    return _register(
        actor,
        "OP-13",
        work_id,
        new_upload,
        archive_context,
        purpose,
        previous_document_id=previous_document_id,
        description=description,
        attempt=attempt,
        expected=expected,
        resource=resource,
    )


def reconcile_registration(
    actor,
    operation,
    work_id,
    upload,
    archive_context,
    purpose,
    previous_document_id=None,
    description=None,
    *,
    attempt,
    expected,
    resource,
):
    if (
        operation not in ("OP-09", "OP-13")
        or operation == "OP-09"
        and (previous_document_id is not None or description is not None)
    ):
        _fail()
    return _register(
        actor,
        operation,
        work_id,
        upload,
        archive_context,
        purpose,
        previous_document_id=previous_document_id,
        description=description,
        attempt=attempt,
        expected=expected,
        resource=resource,
        resume=True,
    )


@contextmanager
def read_original(actor, document_id, *, resource):
    """OP26 bytes: authorize confirmed identity, then release DB snapshot before I/O."""
    with access.read_snapshot(actor, "OP-26"):
        access.require_scope(actor, access.Scope(document_id=document_id), "OP-26")
        doc = Document.objects.get(pk=document_id)
        row = CommandAttempt.objects.filter(
            relative_path=doc.relative_path,
            status="confirmed",
            result__subject__id=doc.pk,
            result__subject__kind="document",
            size_bytes=doc.size_bytes,
            sha256=doc.sha256,
        ).first()
        if (
            row is None
            or not HistoryFact.objects.filter(document=doc, kind="FACT-08").exists()
        ):
            raise storage.StorageUnknown("unconfirmed original")
    if type(resource) is not storage.LocalStorage:
        raise storage.StorageUnknown("resource not admitted")
    with resource.open_confirmed(
        doc.relative_path, doc.size_bytes, doc.sha256, row.stage_identity
    ) as stream:
        yield stream


# HTTP adapter receives only the owner's typed upload and admitted synthetic resource.
ArchiveUnavailable = storage.StorageUnknown


def issue_form_attempt(actor, operation, scope):
    return attempts.issue_attempt(actor.pk, operation, scope)


def local_resource():
    import os

    root = os.environ.get("VEQTA_LOCAL_STORAGE_ROOT")
    if not root:
        raise ArchiveUnavailable("archive unavailable")
    try:
        return storage.LocalStorage(root)
    except OSError as exc:
        raise ArchiveUnavailable("archive unavailable") from exc


def upload_from_stream(stream):
    stream.seek(0)
    size, sha = storage.measure(stream)
    stream.seek(0)
    return Upload(stream.name, size, sha, stream)


def original_descriptor(actor, document_id, *, resource):
    import os

    with read_original(actor, document_id, resource=resource) as stream:
        name = Document.objects.values_list("original_name", flat=True).get(
            pk=document_id
        )
        filename = name.replace("\\", "/").rsplit("/", 1)[-1]
        if not filename or any(ord(char) < 32 for char in filename):
            filename = f"original-{document_id}"
        return os.fdopen(os.dup(stream.fileno()), "rb"), filename
