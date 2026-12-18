"""Catalog owner and ordered shared selection locks."""

import re
from typing import Literal

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.db import IntegrityError, connection, transaction
from django.utils import timezone

from . import access, attempts, history
from .models import HistoryFact


def _invalid(code="invalid_value"):
    raise ValidationError(code, code=code)


def lock_selections(selected):
    """C: FOR SHARE conflicts with label/active changes, unlike FOR KEY SHARE."""
    rows = {}
    for kind, model in access.CATALOG_MODELS.items():
        ids = sorted(selected.get(kind, ()))
        if not ids:
            continue
        table = connection.ops.quote_name(model._meta.db_table)
        with connection.cursor() as cursor:
            cursor.execute(
                f"SELECT id FROM {table} WHERE id = ANY(%s) ORDER BY id FOR SHARE",
                [ids],
            )
            found = [row[0] for row in cursor.fetchall()]
        if found != ids:
            _invalid()
        rows[kind] = list(model.objects.filter(pk__in=ids))
    return rows


def require_active(rows):
    if any(not value.is_active for values in rows.values() for value in values):
        _invalid("invalid_context")


def _value(row):
    return {
        "label": row.label,
        "is_active": row.is_active,
        "code": getattr(row, "code", None),
    }


def _anchor(kind, row):
    return {
        "value": _value(row),
        "fact": HistoryFact.objects.filter(kind="FACT-23", **{kind: row})
        .order_by("-id")
        .values_list("id", flat=True)
        .first(),
    }


@transaction.atomic
def expected_catalog(actor, catalog_kind, value_id):
    scope = access.Scope(catalog_kind=catalog_kind, catalog_id=value_id)
    access.require_scope(actor, scope, "OP-24")
    row = (
        access.CATALOG_MODELS[catalog_kind]
        .objects.select_for_update(no_key=True)
        .get(pk=value_id)
    )
    access.require_scope(actor, scope, "OP-24")
    return attempts.sign_expected(
        actor.pk,
        "OP-24",
        {"catalog_kind": catalog_kind, "catalog_id": value_id},
        _anchor(catalog_kind, row),
    )


@transaction.atomic(durable=True)
def change_catalog_value(
    actor,
    catalog_kind: Literal[
        "direction", "operation_kind", "document_kind", "organization", "site"
    ],
    value_id: int | None,
    action: Literal["create", "rename", "deactivate"],
    label: str | None = None,
    *,
    code: str | None = None,
    expected: str | None = None,
    attempt: str,
) -> attempts.ReceiptResult:
    op = "OP-24"
    scope = access.Scope(catalog_kind=catalog_kind, catalog_id=value_id)
    access.require_scope(actor, scope, op)
    receipt_scope = {"catalog_kind": catalog_kind, "catalog_id": value_id}
    token = attempts.decode_attempt(attempt, actor.pk, op, receipt_scope)
    created = action == "create"
    if action not in ("create", "rename", "deactivate") or created != (
        value_id is None
    ):
        _invalid()
    if action in ("create", "rename"):
        if not isinstance(label, str) or not label.strip() or "\x00" in label:
            _invalid()
    elif label is not None:
        _invalid()
    model = access.CATALOG_MODELS[catalog_kind]
    coded = catalog_kind in ("direction", "operation_kind", "document_kind")
    if created and coded:
        if not isinstance(code, str) or not re.fullmatch(r"[A-Za-z0-9_]+", code):
            _invalid()
    elif code is not None:
        _invalid()
    anchor = None
    if not created:
        anchor = attempts.decode_expected(expected, actor.pk, op, receipt_scope)
    elif expected is not None:
        _invalid()
    intent = {"action": action, "label": label, "code": code, "expected": anchor}
    now = timezone.now()
    locked = attempts.lock_attempt(
        actor_id=actor.pk,
        operation=op,
        canonical_intent=intent,
        token=token,
        scope=receipt_scope,
        recorded_at=now,
    )
    row = (
        None
        if created
        else model.objects.select_for_update(no_key=True).get(pk=value_id)
    )
    access.require_scope(actor, scope, op)
    ready = attempts.begin_or_reconcile(
        locked_attempt=locked,
        actor_id=actor.pk,
        operation=op,
        canonical_intent=intent,
        scope=receipt_scope,
    )
    if isinstance(ready, attempts.Confirmed):
        access.require_scope(
            actor,
            access.Scope(
                catalog_kind=catalog_kind, catalog_id=ready.result["subject"]["id"]
            ),
            op,
        )
        return ready.result
    now = timezone.now()
    before = None
    if created:
        fields = {"label": label, "is_active": True}
        if coded:
            fields["code"] = code
        try:
            with transaction.atomic():
                row = model.objects.create(**fields)
        except IntegrityError as exc:
            if exc.__cause__.diag.constraint_name != f"{catalog_kind}_code_unique":
                raise
            raise ValidationError("invalid_value", code="invalid_value") from exc
    else:
        attempts.require_expected(anchor, _anchor(catalog_kind, row))
        before = _value(row)
        if action == "rename":
            if row.label != label:
                row.label = label
                row.save(update_fields=["label"])
        elif row.is_active:
            row.is_active = False
            row.save(update_fields=["is_active"])
    after = _value(row)
    facts = []
    if before != after:
        facts.append(
            history.append(
                "FACT-23",
                row,
                get_user_model().objects.get(pk=actor.pk),
                now,
                {
                    "changes": {
                        "identity": {"kind": catalog_kind, "id": row.pk},
                        "before": before,
                        "after": after,
                    }
                },
                locked_scope={(catalog_kind, row.pk)},
            )
        )
    result = {
        "kind": "changed" if facts else "unchanged",
        "subject": {"kind": catalog_kind, "id": row.pk},
        "fact_ids": facts,
    }
    attempts.confirm(ready, result)
    return result


def issue_form_attempt(actor, operation, scope):
    return attempts.issue_attempt(actor.pk, operation, scope)
