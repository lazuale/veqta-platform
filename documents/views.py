import logging
from uuid import UUID

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.paginator import Paginator
from django.db import InterfaceError, OperationalError
from django.db.models import Q
from django.http import FileResponse, Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_http_methods, require_safe

from common.context import classifier_ids, filter_context
from common.identifiers import identifier_condition, normalized_identifier
from common.navigation import before_fact, search_return, selected_id
from work import services as work_services
from work.models import Work, WorkDocument, WorkStatus

from . import corrections, links, services, storage
from .forms import (
    ArchiveFilterForm,
    AttachForm,
    CorrectionForm,
    HistoricalAttachForm,
    HistoricalOriginalForm,
    LinkCorrectionForm,
    OriginalForm,
    original_formset,
    selected_originals,
    submitted_classifiers,
)
from .models import (
    ArchiveKind,
    ArchiveOperation,
    Document,
    DocumentCorrectionReceipt,
    DocumentEvent,
    DocumentIdentifier,
)

logger = logging.getLogger(__name__)


def originals():
    return Document.objects.select_related("document_type", "direction").prefetch_related(
        "organizations", "sites",
    )


@login_required
@require_safe
def index(request, work_pk=None, historical=False):
    work = get_object_or_404(Work, pk=work_pk) if work_pk is not None else None
    if work and (work.status == WorkStatus.OPEN) == historical:
        return render(request, "documents/closed.html", {"work": work, "historical": historical}, status=409)
    form = ArchiveFilterForm(request.GET)
    queryset = originals().order_by("-registered_at", "-pk")
    if form.is_valid():
        data = form.cleaned_data
        queryset = filter_context(queryset, data)
        if data["document_type"]:
            queryset = queryset.filter(document_type=data["document_type"])
        if data["number"]:
            queryset = queryset.filter(Q(number__iexact=data["number"]) | Q(**identifier_condition(
                DocumentIdentifier, "document", [normalized_identifier(data["number"])],
            )))
    else:
        queryset = queryset.none()
    page = Paginator(queryset, 50).get_page(request.GET.get("page"))
    params = request.GET.copy()
    params.pop("page", None)
    return render(request, "documents/index.html", {
        "form": form, "page": page, "params": params.urlencode(), "work": work, "historical": historical,
    })


@login_required
@require_http_methods(["GET", "POST"])
def register(request, work_pk, historical=False):
    work = get_object_or_404(
        Work.objects.prefetch_related("organizations", "sites"), pk=work_pk,
    )
    post = request.method == "POST"
    if not post and (work.status == WorkStatus.OPEN) == historical:
        return render(request, "documents/closed.html", {"work": work, "historical": historical}, status=409)
    retained = None
    if post:
        try:
            key = UUID(request.POST.get("command_key", ""))
        except ValueError:
            pass
        else:
            operation = ArchiveOperation.objects.filter(
                pk=key, actor=request.user, work=work, kind=ArchiveKind.PUBLISH,
            ).select_related("document").first()
            if operation:
                retained = operation.payload.get("data") or submitted_classifiers(request.POST)
    form_type = HistoricalOriginalForm if historical else OriginalForm
    form = form_type(
        request.POST if post else None, request.FILES if post else None,
        work=work, retained=retained,
    )
    status = 200
    duplicates = []
    if post and form.is_valid():
        try:
            services.register(
                request.user, work.pk, form.cleaned_data["command_key"], form.payload(),
                form.cleaned_data["original"], note=form.cleaned_data.get("note"),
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
        "work": work, "form": form, "duplicates": duplicates, "historical": historical,
        "show_confirmation": duplicates or bool(request.POST.get("confirm_duplicate")),
    }, status=status)


@login_required
@require_http_methods(["GET", "POST"])
def attach(request, work_pk, pk, historical=False):
    work = get_object_or_404(Work, pk=work_pk)
    document = get_object_or_404(originals(), pk=pk)
    post = request.method == "POST"
    if not post and (work.status == WorkStatus.OPEN) == historical:
        return render(request, "documents/closed.html", {"work": work, "historical": historical}, status=409)
    form_type = HistoricalAttachForm if historical else AttachForm
    form = form_type(request.POST if post else None, initial={"revision": work.revision})
    status = 200
    if post and form.is_valid():
        try:
            if historical:
                links.add_historical(
                    request.user, work.pk, document.pk,
                    form.cleaned_data["command_key"], form.cleaned_data["note"],
                )
            else:
                created = services.attach(
                    request.user, work.pk, document.pk,
                    form.cleaned_data["command_key"], form.cleaned_data["role"],
                    revision=form.cleaned_data["revision"],
                )
                if not created:
                    messages.info(request, "Этот оригинал уже прикреплён с выбранным назначением. Изменений нет.")
        except ValidationError as exc:
            form.add_error(None, exc)
            status = 409
        else:
            return redirect("work:detail", pk=work.pk)
    elif post:
        status = 400
    return render(request, "documents/attach.html", {
        "work": work, "document": document, "form": form, "historical": historical,
    }, status=status)


@login_required
@require_http_methods(["GET", "POST"])
def correct(request, pk):
    document = get_object_or_404(originals(), pk=pk)
    if not corrections.can_correct(request.user, document):
        raise PermissionDenied
    post = request.method == "POST"
    retained = None
    if post and request.POST.get("revision") != str(document.revision):
        try:
            key = UUID(request.POST.get("command_key", ""))
        except ValueError:
            pass
        else:
            owner = {"document": document, "actor": request.user}
            if (
                DocumentEvent.objects.filter(command_key=key, **owner).exists()
                or DocumentCorrectionReceipt.objects.filter(pk=key, **owner).exists()
                or document.archive_operations.filter(pk=key, kind=ArchiveKind.MOVE, actor=request.user).exists()
            ):
                retained = submitted_classifiers(request.POST)
    form = CorrectionForm(request.POST if post else None, document=document, retained=retained)
    target = None
    status = 400 if post else 200
    if post and form.is_valid():
        values = form.cleaned_data
        action = request.POST.get("action", "save")
        try:
            if action == "preview":
                corrections.check_revision(document, values["revision"])
                payload = form.payload()
                target = corrections.proposed_path(
                    document, values["command_key"], payload, corrections.classifiers(payload),
                )
                confirmed = request.POST.copy()
                confirmed["target_path"] = target
                form = CorrectionForm(confirmed, document=document)
                status = 200
            elif action in ("save", "move") and (action == "save" or values["target_path"]):
                corrections.correct(
                    request.user, pk, values["command_key"], values["revision"], form.payload(),
                    values["reason"], target=values["target_path"] if action == "move" else None,
                )
                return redirect("documents:detail", pk=pk)
            else:
                raise ValidationError("Выберите действие и проверьте целевое размещение.")
        except services.ArchiveConflict as exc:
            form.add_error(None, exc)
            status = 409
        except ValidationError as exc:
            form.add_error(None, exc)
            status = 400
        except storage.ArchiveCollision as exc:
            form.add_error(None, str(exc))
            target = values["target_path"]
            status = 409
        except (OSError, storage.ArchiveError):
            logger.exception("Archive correction interrupted for %s", values["command_key"])
            target = values["target_path"]
            form.add_error(None, "Архив не подтвердил перемещение. Повторите отправку после сверки.")
            status = 503
    return render(request, "documents/correct.html", {
        "document": document, "form": form, "target": target,
    }, status=status)


@login_required
@require_http_methods(["GET", "POST"])
def correct_link(request, work_pk, pk, link_pk):
    work = get_object_or_404(Work, pk=work_pk)
    document = get_object_or_404(originals(), pk=pk)
    if not work_services.can_manage(request.user, work):
        raise PermissionDenied
    post = request.method == "POST"
    current = WorkDocument.objects.filter(pk=link_pk, work=work, document=document).first()
    if not post and current is None:
        raise Http404
    form = LinkCorrectionForm(
        request.POST if post else None, initial={"target": work.pk, "role": current.role if current else ""},
    )
    status = 400 if post else 200
    if post and form.is_valid():
        values = form.cleaned_data
        try:
            links.correct_link(
                request.user, work.pk, pk, link_pk, values["target"], values["role"],
                values["command_key"], values["reason"],
            )
        except ValidationError as exc:
            form.add_error(None, exc)
            status = 409
        else:
            return redirect("work:detail", pk=work.pk)
    return render(request, "documents/correct_link.html", {
        "work": work, "document": document, "form": form,
    }, status=status)


DOCUMENT_HISTORY_LABELS = {
    "direction": "Направление", "document_type": "Вид документа", "subject": "Предмет",
    "number": "Номер", "document_date": "Дата документа", "period_start": "Начало периода",
    "period_end": "Конец периода", "organizations": "Организации", "sites": "Участки",
    "identifiers": "Поисковые идентификаторы", "relative_path": "Архивное размещение",
}


def history_value(value):
    if isinstance(value, dict):
        return value["name"]
    if isinstance(value, list):
        return ", ".join(history_value(item) for item in value)
    return value


@login_required
@require_safe
def detail(request, pk):
    document = get_object_or_404(originals().select_related("registered_by"), pk=pk)
    links = document.work_links.select_related("work", "work__direction", "work__operation").prefetch_related(
        "work__organizations", "work__sites",
    ).order_by("work_id", "role")
    events = document.events.select_related("actor").order_by("-recorded_at", "-pk")
    history_pages = Paginator(events, 20)
    number = request.GET.get("history")
    if target := request.GET.get("fact"):
        fact = get_object_or_404(events, pk=selected_id(target))
        number = before_fact(events, fact).count() // history_pages.per_page + 1
    history = history_pages.get_page(number)
    for entry in history:
        entry.display_changes = [
            (DOCUMENT_HISTORY_LABELS[name], history_value(change["old"]), history_value(change["new"]))
            for name, change in entry.details["changes"].items()
        ]
    work_links = Paginator(links, 30).get_page(request.GET.get("page"))
    for link in work_links:
        link.manageable = work_services.can_manage(request.user, link.work)
    params = request.GET.copy()
    params.pop("history", None)
    params.pop("fact", None)
    link_params = request.GET.copy()
    link_params.pop("page", None)
    return render(request, "documents/detail.html", {
        "document": document, "can_correct": corrections.can_correct(request.user, document),
        "links": work_links, "history": history, "history_params": params.urlencode(),
        "link_params": link_params.urlencode(), "search_url": search_return(request),
    })


@login_required
@require_safe
def download(request, pk):
    document = get_object_or_404(Document, pk=pk)
    try:
        try:
            stream = storage.registered_file(document)
        except (FileNotFoundError, storage.ArchiveError):
            previous_path = document.relative_path
            document.refresh_from_db(fields=["relative_path"])
            if document.relative_path == previous_path:
                raise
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


def publish_originals(request, work, rows, *, context=None):
    """Report only the outcome of this HTTP request; each publication commits independently."""
    inherited = context if context is not None else {
        "direction_id": work.direction_id,
        "organizations": classifier_ids(work, "organizations"),
        "sites": classifier_ids(work, "sites"),
        "period_start": work.period_start,
        "period_end": work.period_end,
        "subject": work.subject,
    }
    results = []
    uncertain = False
    for key, data, upload in rows:
        result = {"name": upload.name, "role": data["role"]}
        try:
            result["document"] = services.register(
                request.user, work.pk, key, {**inherited, **data}, upload,
            )
        except services.DuplicateOriginal as exc:
            result["duplicates"] = exc.documents
            result["error"] = "Выберите существующий оригинал или зарегистрируйте отдельный документ."
        except ValidationError as exc:
            result["error"] = " ".join(exc.messages)
        except (OSError, storage.ArchiveError, InterfaceError, OperationalError):
            logger.exception("Archive registration interrupted for %s", key)
            result["error"] = "Результат публикации не подтверждён. Проверьте карточку и обратитесь за сверкой архива."
            uncertain = True
        results.append(result)
    if all("document" in result for result in results):
        return redirect("work:detail", pk=work.pk)
    return render(request, "documents/upload_result.html", {"work": work, "results": results},
                  status=503 if uncertain else 409)


@login_required
@require_http_methods(["GET", "POST"])
def register_originals(request, work_pk):
    work = get_object_or_404(Work.objects.prefetch_related("organizations", "sites"), pk=work_pk)
    post = request.method == "POST"
    if work.status != WorkStatus.OPEN:
        return render(request, "documents/closed.html", {"work": work}, status=409)
    originals = original_formset(request)
    error = ""
    if post and originals.is_valid():
        rows = selected_originals(originals)
        if rows:
            return publish_originals(request, work, rows)
        error = "Выберите хотя бы один файл."
    return render(request, "documents/batch_register.html", {
        "work": work, "originals": originals, "error": error,
    }, status=400 if post else 200)
