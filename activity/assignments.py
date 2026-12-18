"""Read-only original resolution for owners already holding W, then acquire D."""

from django.core.exceptions import ValidationError

from .models import (
    Document,
    DocumentIdentifier,
    DocumentOrganization,
    DocumentSite,
    HistoryFact,
    WorkDocument,
)


def _identity(value):
    return {"id": value.pk, "label": value.label}


def _day(value):
    return value.isoformat() if value is not None else None


def lock_originals(original_ids):
    documents = list(
        Document.objects.select_for_update(no_key=True, of=("self",))
        .filter(pk__in=original_ids)
        .order_by("pk")
    )
    return documents


def require_confirmed_originals(work, original_ids, documents):
    if [doc.pk for doc in documents] != original_ids:
        raise ValidationError("invalid_original", code="invalid_original")
    slots = []
    for doc in documents:
        if not (
            WorkDocument.objects.filter(work=work, document=doc).exists()
            and HistoryFact.objects.filter(document=doc, kind="FACT-08").exists()
        ):
            raise ValidationError("invalid_original", code="invalid_original")
        snapshot = {
            "direction": _identity(doc.direction),
            "document_kind": _identity(doc.document_kind),
            "organizations": [
                _identity(r.organization)
                for r in DocumentOrganization.objects.filter(document=doc)
                .select_related("organization")
                .order_by("organization_id")
            ],
            "sites": [
                _identity(r.site)
                for r in DocumentSite.objects.filter(document=doc)
                .select_related("site")
                .order_by("site_id")
            ],
            "identifiers": list(
                DocumentIdentifier.objects.filter(document=doc)
                .order_by("kind", "raw_value")
                .values("kind", "raw_value")
            ),
            "period": {"start": _day(doc.period_start), "end": _day(doc.period_end)}
            if doc.period_start
            else None,
            "context_note": doc.context_note,
            "number": doc.number,
            "document_date": _day(doc.document_date),
            "display_name": doc.original_name,
        }
        slots.append(
            {"document_id": doc.pk, "slot": "comment_original", "snapshot": snapshot}
        )
    return slots


def require_text_only(original_ids):
    """Explicit S04 admission gate, not a document publication or assignment path."""
    if original_ids is not None and (
        not isinstance(original_ids, (list, tuple)) or original_ids
    ):
        raise ValidationError("original_path_hold", code="original_path_hold")
