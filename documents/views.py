import logging
from uuid import UUID

from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.core.paginator import Paginator
from django.db.models import Exists, OuterRef, Q
from django.http import FileResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_http_methods, require_safe

from common.context import classifier_ids
from common.identifiers import normalized_identifier
from work.models import Work, WorkStatus

from . import services, storage
from .forms import ArchiveFilterForm, AttachForm, OriginalForm
from .models import ArchiveOperation, Document, DocumentIdentifier

logger = logging.getLogger(__name__)


def originals():
    return Document.objects.select_related("document_type", "direction").prefetch_related(
        "organizations", "sites",
    )


@login_required
@require_safe
def index(request, work_pk=None):
    work = get_object_or_404(Work, pk=work_pk) if work_pk is not None else None
    if work and work.status != WorkStatus.OPEN:
        return render(request, "documents/closed.html", {"work": work}, status=409)
    form = ArchiveFilterForm(request.GET)
    queryset = originals().order_by("-registered_at", "-pk")
    if form.is_valid():
        data = form.cleaned_data
        if data["direction"]:
            queryset = queryset.filter(direction=data["direction"])
        if data["document_type"]:
            queryset = queryset.filter(document_type=data["document_type"])
        if data["number"]:
            identifiers = DocumentIdentifier.objects.filter(
                document_id=OuterRef("pk"), normalized=normalized_identifier(data["number"]),
            )
            queryset = queryset.filter(Q(number__iexact=data["number"]) | Exists(identifiers))
    else:
        queryset = queryset.none()
    page = Paginator(queryset, 50).get_page(request.GET.get("page"))
    params = request.GET.copy()
    params.pop("page", None)
    return render(request, "documents/index.html", {
        "form": form, "page": page, "params": params.urlencode(), "work": work,
    })


@login_required
@require_http_methods(["GET", "POST"])
def register(request, work_pk):
    work = get_object_or_404(
        Work.objects.prefetch_related("organizations", "sites"), pk=work_pk,
    )
    post = request.method == "POST"
    if not post and work.status != WorkStatus.OPEN:
        return render(request, "documents/closed.html", {"work": work}, status=409)
    retained = None
    if post:
        try:
            key = UUID(request.POST.get("command_key", ""))
        except ValueError:
            pass
        else:
            operation = ArchiveOperation.objects.filter(
                pk=key, actor=request.user, work=work,
            ).select_related("document").first()
            if operation and operation.document_id:
                document = operation.document
                retained = {
                    "direction_id": document.direction_id,
                    "document_type_id": document.document_type_id,
                    "organizations": classifier_ids(document, "organizations"),
                    "sites": classifier_ids(document, "sites"),
                }
            elif operation:
                retained = operation.payload.get("data")
    form = OriginalForm(
        request.POST if post else None, request.FILES if post else None,
        work=work, retained=retained,
    )
    status = 200
    duplicates = []
    if post and form.is_valid():
        try:
            services.register(
                request.user, work.pk, form.cleaned_data["command_key"], form.payload(),
                form.cleaned_data["original"],
            )
        except services.DuplicateOriginal as exc:
            duplicates = exc.documents
            form.add_error(None, exc)
            status = 409
        except services.ArchiveConflict as exc:
            form.add_error(None, exc)
            status = 409
        except ValidationError as exc:
            form.add_error(None, exc)
            status = 400
        except (OSError, storage.ArchiveError):
            logger.exception("Archive registration interrupted for %s", form.cleaned_data["command_key"])
            form.add_error(None, "Архив не подтвердил публикацию. Повторите отправку с тем же файлом.")
            status = 503
        else:
            return redirect("work:detail", pk=work.pk)
    elif post:
        status = 400
    return render(request, "documents/register.html", {
        "work": work, "form": form, "duplicates": duplicates,
        "show_confirmation": duplicates or bool(request.POST.get("confirm_duplicate")),
    }, status=status)


@login_required
@require_http_methods(["GET", "POST"])
def attach(request, work_pk, pk):
    work = get_object_or_404(Work, pk=work_pk)
    document = get_object_or_404(originals(), pk=pk)
    post = request.method == "POST"
    if not post and work.status != WorkStatus.OPEN:
        return render(request, "documents/closed.html", {"work": work}, status=409)
    form = AttachForm(request.POST if post else None)
    status = 200
    if post and form.is_valid():
        try:
            services.attach(
                request.user, work.pk, document.pk,
                form.cleaned_data["command_key"], form.cleaned_data["role"],
            )
        except ValidationError as exc:
            form.add_error(None, exc)
            status = 409
        else:
            return redirect("work:detail", pk=work.pk)
    elif post:
        status = 400
    return render(request, "documents/attach.html", {
        "work": work, "document": document, "form": form,
    }, status=status)


@login_required
@require_safe
def detail(request, pk):
    document = get_object_or_404(originals().select_related("registered_by"), pk=pk)
    links = document.work_links.select_related("work", "work__direction", "work__operation").prefetch_related(
        "work__organizations", "work__sites",
    ).order_by("work_id", "role")
    return render(request, "documents/detail.html", {
        "document": document,
        "links": Paginator(links, 30).get_page(request.GET.get("page")),
    })


@login_required
@require_safe
def download(request, pk):
    document = get_object_or_404(Document, pk=pk)
    try:
        stream = storage.registered_file(document)
    except (OSError, storage.ArchiveError):
        logger.exception("Archive download unavailable for document %s", pk)
        return render(request, "documents/unavailable.html", {"document": document}, status=503)
    response = FileResponse(
        stream, as_attachment=True, filename=document.original_filename,
        content_type="application/octet-stream",
    )
    response["X-Content-Type-Options"] = "nosniff"
    response["Cache-Control"] = "private, no-store"
    return response
