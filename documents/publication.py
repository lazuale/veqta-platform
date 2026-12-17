"""HTTP composition for independent original publications."""

import logging

from django.core.exceptions import ValidationError
from django.db import InterfaceError, OperationalError
from django.shortcuts import redirect, render

from common.errors import CommandConflict
from common.context import classifier_ids

from . import services, storage

# Preserve the existing archive view logging category.
logger = logging.getLogger("documents.views")


def publish_originals(request, work, rows, *, context=None):
    """Report only the outcome of this HTTP request; each publication commits independently."""
    inherited = (
        context
        if context is not None
        else {
            "direction_id": work.direction_id,
            "organizations": classifier_ids(work, "organizations"),
            "sites": classifier_ids(work, "sites"),
            "period_start": work.period_start,
            "period_end": work.period_end,
            "subject": work.subject,
        }
    )
    results = []
    status = 400
    for key, data, upload in rows:
        result = {"name": upload.name, "role": data["role"]}
        try:
            result["document"] = services.register(
                request.user,
                work.pk,
                key,
                {**inherited, **data},
                upload,
            )
        except services.DuplicateOriginal as exc:
            status = max(status, 409)
            result["duplicates"] = exc.documents
            result["error"] = (
                "Выберите существующий оригинал или зарегистрируйте отдельный документ."
            )
        except CommandConflict as exc:
            status = max(status, 409)
            result["error"] = " ".join(exc.messages)
        except ValidationError as exc:
            result["error"] = " ".join(exc.messages)
        except OSError, storage.ArchiveError, InterfaceError, OperationalError:
            logger.exception("Archive registration interrupted for %s", key)
            result["error"] = (
                "Результат публикации не подтверждён. Проверьте карточку и обратитесь за сверкой архива."
            )
            status = 503
        results.append(result)
    if all("document" in result for result in results):
        return redirect("work:detail", pk=work.pk)
    return render(
        request,
        "documents/upload_result.html",
        {"work": work, "results": results},
        status=status,
    )
