"""Bounded candidate rendering; the full eligible queryset remains the validation authority."""

from uuid import UUID

from django import forms
from django.conf import settings
from django.core.paginator import Paginator
from django.db.models import Q
from django.utils.functional import cached_property

from common.identifiers import identifier_condition, normalized_identifier

PAGE_SIZE = 25


class ResultOriginalField(forms.ModelMultipleChoiceField):
    def label_from_instance(self, document):
        return f"№{document.pk} · {document.title} · {document.original_filename}"


class OriginalPickerForm:
    @property
    def picker_navigation(self):
        return self.is_bound and "originals_page" in self.data

    @cached_property
    def replay_key(self):
        if self.is_bound:
            try:
                return UUID(str(self.data.get("command_key", "")))
            except ValueError:
                pass
        return None

    def configure_originals(self, originals, previous=None):
        self.current_originals = originals.select_related("document_type").order_by("pk")
        allowed = originals
        if previous is not None:
            allowed = allowed | originals.model.objects.filter(pk__in=previous)
        self.fields["documents"].queryset = allowed.select_related("document_type").order_by("pk")

    @cached_property
    def original_picker(self):
        from documents.models import DocumentIdentifier

        field = self.fields["documents"]
        values = self["documents"].value() or []
        selected_ids = set()
        invalid = []
        for value in dict.fromkeys(str(value) for value in values):
            try:
                pk = int(value)
                if not 0 < pk < 2**63:
                    raise ValueError
            except ValueError:
                invalid.append(value)
            else:
                selected_ids.add(pk)
        selected_documents = list(field.queryset.filter(pk__in=selected_ids)) if selected_ids else []
        selected = [{"pk": doc.pk, "label": field.label_from_instance(doc)} for doc in selected_documents]
        missing = selected_ids - {doc.pk for doc in selected_documents}
        selected.extend({"pk": value, "label": f"№{value} · недоступен"} for value in sorted(missing))
        selected.extend({"pk": value, "label": "Недопустимый идентификатор"} for value in invalid)

        query = self.data.get("originals_q", "").strip() if self.is_bound else ""
        number = self.data.get("originals_page", self.data.get("originals_current_page")) if self.is_bound else None
        candidates = self.current_originals
        query_error = ""
        if len(query) > 255:
            candidates = candidates.none()
            query_error = "Поисковая строка не должна превышать 255 символов."
        elif query:
            condition = (
                Q(subject__icontains=query) | Q(document_type__name__icontains=query)
                | Q(number__icontains=query) | Q(original_filename__icontains=query)
                | Q(**identifier_condition(DocumentIdentifier, "document", [normalized_identifier(query)]))
            )
            pk_text = query.removeprefix("№").strip()
            if pk_text.isascii() and pk_text.isdecimal() and len(pk_text) <= 19 and int(pk_text) < 2**63:
                condition |= Q(pk=int(pk_text))
            candidates = candidates.filter(condition)
        page = Paginator(candidates, PAGE_SIZE).get_page(number)
        rows = [
            {"pk": doc.pk, "label": field.label_from_instance(doc), "chosen": doc.pk in selected_ids}
            for doc in page
        ]
        return {
            "selected": selected, "candidates": rows, "page": page, "query": query,
            "query_error": query_error, "invalid_selection": bool(invalid or missing),
            "field_limit": settings.DATA_UPLOAD_MAX_NUMBER_FIELDS,
        }
