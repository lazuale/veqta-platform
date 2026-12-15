"""Фильтрация реестра архивных оригиналов и контекстного подбора."""

from django.db.models import CharField, Exists, Func, OuterRef, Q, Value
from django.db.models.functions import Substr

from .models import Document, DocumentMovement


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


# Служебные корни находятся вне рабочего archive; не допускаем их и как
# пользовательские корневые компоненты навигации.
PRIVATE_ROOTS = ("staging", "trash")


def archive_entries(path):
    """Два набора непосредственных потомков сохранённого каталога."""
    prefix = f"{path}/" if path else ""
    documents = Document.objects.filter(is_deleted=False)
    for name in PRIVATE_ROOTS:
        documents = documents.exclude(relative_path__istartswith=f"{name}/")
    if prefix:
        documents = documents.filter(relative_path__startswith=prefix)
    entries = documents.annotate(entry_name=Substr("relative_path", len(prefix) + 1))
    folders = (
        entries.filter(entry_name__contains="/")
        .annotate(folder_name=Func("entry_name", Value("/"), Value(1),
                                   function="SPLIT_PART", output_field=CharField()))
        .order_by("folder_name").values_list("folder_name", flat=True).distinct()
    )
    originals = (
        entries.exclude(entry_name__contains="/")
        .annotate(movement_pending=Exists(DocumentMovement.pending_for(OuterRef("pk"))))
        .order_by("entry_name", "pk")
    )
    return folders, originals
