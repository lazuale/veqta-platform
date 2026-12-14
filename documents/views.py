import os
import stat
import subprocess

from django.contrib.auth.decorators import login_required, permission_required
from django.core.exceptions import ValidationError
from django.core.paginator import Paginator
from django.db.models import Q
from django.http import FileResponse, HttpResponse
from django.shortcuts import get_object_or_404, render
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_safe

from .forms import DocumentFilterForm
from .models import Document
from .storage import storage_roots
from .validators import validate_archive_path


@never_cache
@login_required
@permission_required("documents.view_document", raise_exception=True)
@require_safe
def index(request):
    form = DocumentFilterForm(request.GET)
    documents = Document.objects.select_related(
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
    page = Paginator(documents, 25).get_page(request.GET.get("page"))
    return render(request, "documents/index.html", {"form": form, "page": page})


@never_cache
@login_required
@permission_required("documents.view_document", raise_exception=True)
@require_safe
def detail(request, pk):
    document = get_object_or_404(
        Document.objects.select_related(
            "direction", "document_type", "registered_by"
        ).prefetch_related("organizations", "events__actor"),
        pk=pk,
    )
    return render(request, "documents/detail.html", {"document": document})


@never_cache
@login_required
@permission_required("documents.view_document", raise_exception=True)
@require_safe
def download(request, pk):
    document = get_object_or_404(Document, pk=pk)
    try:
        archive, _ = storage_roots()
        validate_archive_path(document.relative_path)
        path = archive / document.relative_path
        if path.resolve(strict=True) != path or not path.is_file():
            raise ValueError("Invalid original path")
        file = path.open("rb")
        try:
            info = os.fstat(file.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_size != document.size_bytes:
                raise ValueError("Invalid original size or type")
            return FileResponse(
                file, as_attachment=True, filename=path.name,
                content_type="application/octet-stream",
            )
        except BaseException:
            file.close()
            raise
    except (OSError, ValueError, ValidationError, subprocess.SubprocessError):
        return HttpResponse(
            "Оригинал временно недоступен. Обратитесь к администратору.",
            status=503, content_type="text/plain; charset=utf-8",
        )
