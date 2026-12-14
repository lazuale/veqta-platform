"""Фильтрация реестра архивных оригиналов и контекстного подбора."""

from django.db.models import Q

from .models import Document


def registry_documents(form, *, deleted=False):
    documents = Document.objects.filter(is_deleted=deleted).select_related(
        "direction", "document_type"
    ).prefetch_related("organizations")
    if form.is_valid():
        data = form.cleaned_data
        if data["q"]:
            documents = documents.filter(
                Q(title__icontains=data["q"]) | Q(original_filename__icontains=data["q"])
            )
        for field in ("direction", "document_type"):
            if data[field]:
                documents = documents.filter(**{field: data[field]})
        if data["organization"]:
            documents = documents.filter(organizations=data["organization"])
        if data["date_from"]:
            documents = documents.filter(
                Q(period_end__gte=data["date_from"])
                | Q(period_start__isnull=True, document_date__gte=data["date_from"])
            )
        if data["date_to"]:
            documents = documents.filter(
                Q(period_start__lte=data["date_to"])
                | Q(period_start__isnull=True, document_date__lte=data["date_to"])
            )
    else:
        documents = documents.none()
    return documents
