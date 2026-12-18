"""Fresh explicit Django permissions and contextual scope, never staff/superuser bypass."""

from contextlib import contextmanager
from dataclasses import dataclass

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.core import signing
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import connection, transaction
from django.db.models import Exists, OuterRef, Q
from django.http import Http404

from .models import (
    Direction,
    Document,
    DocumentKind,
    HistoryFact,
    OperationKind,
    Organization,
    Reminder,
    Request,
    Site,
    Work,
)

CATALOG_MODELS = {
    "direction": Direction,
    "operation_kind": OperationKind,
    "document_kind": DocumentKind,
    "organization": Organization,
    "site": Site,
}
WORK_OPS = frozenset(
    {
        "OP-03",
        "OP-04",
        "OP-05",
        "OP-06",
        "OP-07",
        "OP-08",
        "OP-09",
        "OP-10",
        "OP-12",
        "OP-13",
        "OP-14",
        "OP-20",
        "OP-25",
        "OP-29",
    }
)
REQUEST_OPS = frozenset({"OP-15", "OP-16", "OP-17", "OP-18", "OP-19"})
REMINDER_OPS = frozenset({"OP-21", "OP-22", "OP-23"})
MANAGED = frozenset(
    {"OP-03", "OP-06", "OP-07", "OP-08", "OP-12", "OP-17", "OP-18", "OP-19", "OP-25"}
)


@dataclass(frozen=True)
class Scope:
    """Server-resolved IDs, not user authorization evidence."""

    work_ids: tuple[int, ...] = ()
    document_id: int | None = None
    request_id: int | None = None
    reminder_id: int | None = None
    catalog_kind: str | None = None
    catalog_id: int | None = None


@dataclass(frozen=True)
class AuthorizedScope:
    actor_id: int
    operation: str
    scope: Scope
    may_manage: bool


def _explicit_permission(code):
    return Exists(
        Permission.objects.filter(
            Q(user=OuterRef("pk")) | Q(group__user=OuterRef("pk")),
            content_type__app_label="activity",
            content_type__model="work",
            codename=code,
        )
    )


def _scope_annotations(scope):
    annotations = {}
    for i, pk in enumerate(scope.work_ids):
        annotations[f"work_{i}"] = Exists(Work.objects.filter(pk=pk))
        annotations[f"unassigned_{i}"] = Exists(
            Work.objects.filter(pk=pk, assignee_id=None)
        )
        annotations[f"own_{i}"] = Exists(
            Work.objects.filter(pk=pk, assignee_id=OuterRef("pk"))
        )
    if scope.document_id is not None:
        annotations["document_visible"] = Exists(
            Document.objects.filter(pk=scope.document_id)
        )
        annotations["registrar"] = Exists(
            HistoryFact.objects.filter(
                kind="FACT-08", document_id=scope.document_id, actor_id=OuterRef("pk")
            )
        )
    if scope.request_id is not None:
        annotations["request_visible"] = Exists(
            Request.objects.filter(pk=scope.request_id, work_id__in=scope.work_ids)
        )
    if scope.reminder_id is not None:
        annotations["reminder_visible"] = Exists(
            Reminder.objects.filter(pk=scope.reminder_id, work_id__in=scope.work_ids)
        )
        annotations["creator"] = Exists(
            HistoryFact.objects.filter(
                kind="FACT-19", reminder_id=scope.reminder_id, actor_id=OuterRef("pk")
            )
        )
    if scope.catalog_id is not None:
        annotations["catalog_visible"] = Exists(
            CATALOG_MODELS[scope.catalog_kind].objects.filter(pk=scope.catalog_id)
        )
    return annotations


def _check_scope(scope, operation):
    ids = (
        *scope.work_ids,
        *(
            v
            for v in (
                scope.document_id,
                scope.request_id,
                scope.reminder_id,
                scope.catalog_id,
            )
            if v is not None
        ),
    )
    if any(type(pk) is not int or pk <= 0 or pk >= 2**63 for pk in ids):
        raise Http404("not_visible")
    if len(set(scope.work_ids)) != len(scope.work_ids):
        raise Http404("not_visible")
    if (
        scope.catalog_kind is not None
        and scope.catalog_kind not in CATALOG_MODELS
        or scope.catalog_id is not None
        and scope.catalog_kind is None
    ):
        raise Http404("not_visible")
    if operation in {"OP-01", "OP-02"} and scope != Scope():
        raise Http404("not_visible")
    if (
        operation in WORK_OPS | REQUEST_OPS | REMINDER_OPS
        and operation != "OP-12"
        and len(scope.work_ids) != 1
    ):
        raise Http404("not_visible")
    if operation in WORK_OPS | REQUEST_OPS | REMINDER_OPS and not scope.work_ids:
        raise Http404("not_visible")
    if (
        operation in REQUEST_OPS
        and scope.request_id is None
        or operation in REMINDER_OPS
        and scope.reminder_id is None
    ):
        raise Http404("not_visible")
    if operation in {"OP-10", "OP-11", "OP-12"} and scope.document_id is None:
        raise Http404("not_visible")
    if operation == "OP-24" and scope.catalog_kind is None:
        raise Http404("not_visible")


def require_scope(
    actor,
    subject_or_creation_scope: Scope,
    operation: str,
    *,
    assignee_id: int | None = None,
) -> AuthorizedScope:
    """One READ COMMITTED statement, including membership/permissions and contextual ownership.

    Repeat after owner root locks; authorization is linearized at that snapshot.
    Explicit native permission records avoid Django superuser's implicit has_perm bypass.
    """
    if not getattr(actor, "is_authenticated", False) or not actor.pk:
        raise Http404("not_visible")
    scope = subject_or_creation_scope
    _check_scope(scope, operation)
    annotations = _scope_annotations(scope)
    row = (
        get_user_model()
        .objects.filter(pk=actor.pk, is_active=True)
        .annotate(
            visible=_explicit_permission("view_work"),
            participate=_explicit_permission("participate_activity"),
            manage=_explicit_permission("manage_activity"),
            archive=_explicit_permission("correct_archive"),
            catalogs=_explicit_permission("manage_catalog"),
            control=_explicit_permission("read_control"),
            **annotations,
        )
        .values(
            "visible",
            "participate",
            "manage",
            "archive",
            "catalogs",
            "control",
            *annotations,
        )
        .first()
    )
    if (
        not row
        or not row["visible"]
        or any(
            not row[key]
            for key in annotations
            if key.startswith("work_") or key.endswith("_visible")
        )
    ):
        raise Http404("not_visible")
    if operation not in {"OP-26", "OP-27", "OP-28"} and not row["participate"]:
        raise PermissionDenied("forbidden")
    owns = bool(scope.work_ids) and all(
        row[f"own_{i}"] for i in range(len(scope.work_ids))
    )
    manages = row["manage"] or owns
    allowed = True
    if operation in MANAGED:
        allowed = manages
    elif operation == "OP-04":
        # Self-assignment is allowed only if unassigned, or already assigned to actor.
        # Takeover of another's assigned work is decided by owner under W.
        allowed = manages or (
            assignee_id == actor.pk
            and all(row[f"unassigned_{i}"] for i in range(len(scope.work_ids)))
        )
    elif operation == "OP-01" and assignee_id is not None and assignee_id != actor.pk:
        allowed = row["manage"]
    elif operation == "OP-11":
        allowed = row.get("registrar", False) or row["archive"]
    elif operation in {"OP-21", "OP-23"}:
        allowed = manages or row.get("creator", False)
    elif operation == "OP-24":
        allowed = row["catalogs"]
    elif operation == "OP-28":
        allowed = row["control"]
    elif operation not in {f"OP-{i:02}" for i in range(1, 30)}:
        allowed = False
    if not allowed:
        raise PermissionDenied("forbidden")
    return AuthorizedScope(actor.pk, operation, scope, manages)


@contextmanager
def read_snapshot(actor, operation):
    """Authorize inside a fresh read-only snapshot, not an outer writer transaction."""
    if operation not in {"OP-26", "OP-27", "OP-28"} or connection.in_atomic_block:
        raise RuntimeError("standalone read required")
    with transaction.atomic(durable=True):
        with connection.cursor() as cursor:
            cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        yield require_scope(actor, Scope(), operation)


def page_position(actor, operation, scope, limit, cursor):
    """Bind cursor to exact authorized query, page length and actor; no cross-GET snapshot."""
    if type(limit) is not int or not 1 <= limit <= 100:
        raise ValidationError("invalid_filter", code="invalid_filter")
    binding = [actor.pk, operation, scope, limit]
    if cursor is None:
        return binding, None
    try:
        if not isinstance(cursor, str) or len(cursor) > 4096:
            raise signing.BadSignature()
        value = signing.loads(cursor, salt="veqta.read.v1")
        if value[0] != binding:
            raise signing.BadSignature()
        return binding, value[1]
    except (signing.BadSignature, IndexError, TypeError, ValueError) as exc:
        raise ValidationError("invalid_cursor", code="invalid_cursor") from exc


def next_position(binding, position):
    return signing.dumps([binding, position], salt="veqta.read.v1", compress=True)
