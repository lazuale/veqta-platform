"""Native HTML transport; one confirmed owner command per POST."""

from urllib.parse import urlencode

from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.db import OperationalError
from django.http import FileResponse, Http404, HttpResponseRedirect
from django.shortcuts import render
from django.urls import reverse
from django.utils import timezone
from django.utils.cache import patch_vary_headers
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods, require_safe

from . import (
    access,
    assignments,
    catalog,
    documents,
    forms,
    obligations,
    queries,
    search,
    work,
)

TITLES = {
    1: "Зарегистрировать работу",
    2: "Зарегистрировать выполненную работу",
    3: "Изменить контекст работы",
    4: "Назначить ответственного",
    5: "Добавить комментарий",
    6: "Завершить работу",
    7: "Отменить работу",
    8: "Возобновить работу",
    9: "Зарегистрировать оригинал",
    10: "Использовать существующий оригинал",
    11: "Исправить метаданные документа",
    12: "Исправить назначение оригинала",
    13: "Зарегистрировать редакцию",
    14: "Зарегистрировать запрос",
    15: "Зафиксировать контакт",
    16: "Зафиксировать ответ",
    17: "Перенести срок запроса",
    18: "Отменить запрос",
    19: "Исправить достаточность ответа",
    20: "Создать напоминание",
    21: "Перенести напоминание",
    22: "Отработать напоминание",
    23: "Прекратить напоминание",
    24: "Изменить справочник",
    25: "Исправить историческое утверждение",
}
LABELS = {
    "work": "Работы",
    "document": "Документы",
    "request": "Запросы",
    "reminder": "Напоминания",
    "direction": "Направления",
    "operation_kind": "Виды работ",
    "document_kind": "Виды документов",
    "organization": "Организации",
    "site": "Участки",
}
WORK_OPS = (3, 4, 5, 6, 7, 8, 9, 10, 13, 14, 20, 25)
REQUEST_OPS = (15, 16, 17, 18, 19)
REMINDER_OPS = (21, 22, 23)
SCOPED = (4, 6, 10, 12, 16, 24, 25, *REQUEST_OPS, *REMINDER_OPS)
EXPECTED = (3, 4, 6, 7, 8, 9, 11, 12, 13, 16, 17, 18, 19, 21, 22, 23, 25)
CONFLICTS = {
    "stale",
    "state_conflict",
    "assignee_inactive",
    "pending_requests",
    "attempt_conflict",
    "unrelated_original",
    "wrong_parent",
    "orphan_original",
    "publication_pending",
    "open_registration_required",
}
ERROR_LABELS = {
    "stale": "Данные изменились. Проверьте актуальную карточку перед новой операцией.",
    "state_conflict": "Операция недоступна в текущем состоянии.",
    "attempt_conflict": "Ключ операции не соответствует отправленным данным.",
    "pending_requests": "Есть незавершённые запросы.",
    "publication_pending": "Публикация ещё не подтверждена.",
    "open_registration_required": "Сначала зарегистрируйте открытую работу и оригиналы, затем завершите работу.",
    "outcome_unknown": "Результат не установлен. Не создавайте новую операцию; повторите ту же отправку.",
    "archive_unavailable": "Хранилище недоступно.",
    "invalid_filter": "Недопустимый фильтр.",
    "invalid_cursor": "Страница устарела или относится к другому запросу.",
}


def _render(request, template, ctx, status=200):
    response = render(request, "activity/" + template + ".html", ctx, status=status)
    patch_vary_headers(response, ["HX-Request"])
    return response


def _reason(exc):
    return getattr(exc, "code", None) or "invalid_value"


def _error(request, code, *, form=None, ctx=None):
    status = (
        503
        if code in ("archive_unavailable", "outcome_unknown")
        else 409
        if code in CONFLICTS
        else 400
    )
    info = ERROR_LABELS.get(code, "Проверьте значения полей и область действия.")
    if form is not None:
        form.add_error(None, info)
        return _render(
            request, "command", {**ctx, "form": form, "error_code": code}, status
        )
    return _render(request, "error", {"message": info, "error_code": code}, status)


def _op(op):
    return f"OP-{op:02d}"


def _url(op, pk, params=None):
    p = reverse("activity:command", args=[op, pk])
    return p + ("?" + urlencode(params) if params else "")


def _owner(op):
    if op in (9, 11, 13):
        return documents
    if op in (10, 12):
        return assignments
    if op in (*REQUEST_OPS, *REMINDER_OPS, 14, 20):
        return obligations
    if op == 24:
        return catalog
    return work


def _scope(actor, op, pk, selected):
    """The URL is only a request for scope, never proof of authority."""
    operation = _op(op)
    if op in (1, 2):
        if pk:
            raise Http404()
        protected = access.Scope()
        receipt = {"kind": "creation"}
    elif op in WORK_OPS:
        doc = selected.get("document_id")
        protected = access.Scope(work_ids=(pk,), document_id=doc)
        receipt = {"work_id": pk}
        if op == 10:
            receipt["document_id"] = doc
    elif op in REQUEST_OPS:
        parent = selected.get("work_id")
        protected = access.Scope(work_ids=(parent,), request_id=pk)
        receipt = {"work_id": parent, "request_id": pk}
    elif op in REMINDER_OPS:
        parent = selected.get("work_id")
        protected = access.Scope(work_ids=(parent,), reminder_id=pk)
        receipt = {"work_id": parent, "reminder_id": pk}
    elif op == 11:
        protected = access.Scope(document_id=pk)
        receipt = {"document_id": pk}
    elif op == 12:
        return assignments.assignment_form_scope(
            actor, pk, sorted(selected["work_ids"])
        )
    elif op == 24:
        kind = selected["catalog_kind"]
        protected = access.Scope(catalog_kind=kind, catalog_id=pk or None)
        receipt = {"catalog_kind": kind, "catalog_id": pk or None}
    else:
        raise Http404()
    access.require_scope(
        actor, protected, operation, assignee_id=selected.get("target")
    )
    # The existing helper will validate selected originals and facts before signing.
    return receipt


def _expected(actor, op, pk, selected):
    operation = _op(op)
    if op in (3, 4, 6, 7, 8, 25):
        return work.expected_work(
            actor,
            pk,
            operation,
            assignee_id=selected.get("target"),
            fact_id=selected.get("fact_id"),
            original_ids=selected.get("original_ids", []),
        )
    if op in (9, 13):
        return documents.expected_registration(actor, pk, operation)
    if op == 11:
        return documents.expected_document(actor, pk)
    if op == 12:
        return assignments.expected_assignment(actor, pk, sorted(selected["work_ids"]))
    if op in (16, 17, 18, 19):
        return obligations.expected_request(
            actor, pk, operation, original_ids=selected.get("original_ids", [])
        )
    if op in REMINDER_OPS:
        return obligations.expected_reminder(actor, pk, operation)
    if op == 24 and pk:
        return catalog.expected_catalog(actor, selected["catalog_kind"], pk)
    return ""


def _execute(actor, op, pk, s, d, *, resume=False):
    """Explicit named adapter; no generic model writes or dynamic invocation."""
    a = {"attempt": d["attempt"]}
    e = {"expected": d["expected"], **a}
    if op == 1:
        return work.register_work(
            actor,
            forms.context(d),
            d["description"] or None,
            d["due_date"],
            d["assignee"],
            d["priority"],
            d["basis_text"] or None,
            **a,
        )
    if op == 2:
        return work.register_completed_work(
            actor, forms.context(d), d["performed_date"], d["result_text"], **a
        )
    if op == 3:
        return work.change_work(
            actor, pk, forms.context(d, patch=True), d["reason"] or None, **e
        )
    if op == 4:
        return work.assign_work(actor, pk, s["target"], **e)
    if op == 5:
        return work.add_work_note(
            actor, pk, d["content"], forms.occurrence(d), d["original_ids"], **a
        )
    if op == 6:
        return work.complete_work(
            actor,
            pk,
            d["performed_date"],
            d["result_text"] or None,
            s["original_ids"],
            **e,
        )
    if op == 7:
        return work.cancel_work(actor, pk, d["reason_kind"], d["reason"], **e)
    if op == 8:
        return work.reopen_work(
            actor, pk, d["reason"], expected_closure=d["expected"], **a
        )
    if op in (9, 13):
        try:
            resource = documents.local_resource()
        except documents.ArchiveUnavailable as exc:
            raise ValidationError(
                "archive_unavailable", code="archive_unavailable"
            ) from exc
        upload = documents.upload_from_stream(d["upload"])
        ctx = forms.context(d, document=True)
        previous = d.get("previous_document_id")
        description = d.get("description") or None
        if resume:
            return documents.reconcile_registration(
                actor,
                _op(op),
                pk,
                upload,
                ctx,
                d["purpose"],
                previous,
                description,
                resource=resource,
                **e,
            )
        if op == 9:
            return documents.register_original(
                actor, pk, upload, ctx, d["purpose"], resource=resource, **e
            )
        return documents.register_edition(
            actor,
            pk,
            upload,
            ctx,
            d["purpose"],
            previous,
            description,
            resource=resource,
            **e,
        )
    if op == 10:
        return assignments.use_original(
            actor,
            pk,
            s["document_id"],
            d["purpose"],
            d["use_meaning"],
            forms.occurrence(d),
            **a,
        )
    if op == 11:
        return documents.correct_document(
            actor, pk, forms.context(d, document=True, patch=True), d["reason"], **e
        )
    if op == 12:
        return assignments.correct_assignment(
            actor, pk, sorted(s["work_ids"]), d["replacement_targets"], d["reason"], **e
        )
    if op == 14:
        return obligations.register_request(
            actor,
            pk,
            d["subject"],
            d["recipient"],
            d["sent_date"],
            d["due_date"],
            d["original_ids"],
            **a,
        )
    if op == 15:
        return obligations.record_contact(
            actor, pk, d["contact_date"], d["content"], d["original_ids"], **a
        )
    if op == 16:
        return obligations.record_response(
            actor,
            pk,
            d["response_date"],
            d["response_text"] or None,
            s["original_ids"],
            assessment=d["assessment"],
            **e,
        )
    if op == 17:
        return obligations.reschedule_request(
            actor, pk, d["due_date"], d["reason"], **e
        )
    if op == 18:
        return obligations.cancel_request(actor, pk, d["reason_kind"], d["reason"], **e)
    if op == 19:
        return obligations.correct_sufficiency(
            actor, pk, d["sufficient_fact_id"], d["reason"], **e
        )
    if op == 20:
        return obligations.create_reminder(
            actor, pk, d["request_id"], d["attention_at"], d["action_note"] or None, **a
        )
    if op == 21:
        return obligations.reschedule_reminder(
            actor, pk, d["attention_at"], d["reason"], **e
        )
    if op == 22:
        return obligations.handle_reminder(
            actor, pk, d["action"], forms.occurrence(d), **e
        )
    if op == 23:
        return obligations.stop_reminder(actor, pk, d["reason"], **e)
    if op == 24:
        return catalog.change_catalog_value(
            actor,
            s["catalog_kind"],
            pk or None,
            d["action"],
            d["label"] or None,
            code=d["code"] or None,
            expected=d["expected"] or None,
            **a,
        )
    if op == 25:
        return work.correct_work_assertion(
            actor, pk, s["fact_id"], d["correction"], d["reason"], **e
        )
    raise Http404()


def _command_context(op, pk, params):
    return {
        "title": TITLES[op],
        "op": op,
        "pk": pk,
        "action": _url(op, pk, params),
        "resume_url": reverse("activity:reconcile", args=[op, pk])
        + ("?" + urlencode(params) if params else "")
        if op in (9, 13)
        else None,
        "catalog_links": [(k, LABELS[k]) for k in forms.CATALOGS],
    }


def _command(request, op, pk, resume=False):
    if op not in TITLES or resume and op not in (9, 13):
        raise Http404()
    actor = request.user
    # General visibility before parsing any client-controlled scope.
    access.require_scope(actor, access.Scope(), "OP-26")
    query = request.GET.copy()
    prepared = query.pop("prepare", None)
    scoped = forms.scope_form(op, query if prepared else None)
    if scoped.fields and not prepared:
        if request.method != "GET":
            raise Http404()
        return _render(
            request,
            "scope",
            {"title": TITLES[op], "form": scoped, "action": _url(op, pk)},
        )
    if scoped.fields and not scoped.is_valid():
        if request.method == "POST":
            return _error(request, "invalid_value")
        return _render(
            request,
            "scope",
            {"title": TITLES[op], "form": scoped, "action": _url(op, pk)},
            400,
        )
    if not scoped.fields and query:
        raise Http404()
    selected = scoped.cleaned_data if scoped.fields else {}
    try:
        receipt = _scope(actor, op, pk, selected)
    except ValidationError as exc:
        return _error(request, _reason(exc))
    ctx = _command_context(op, pk, request.GET.dict())
    if request.method == "GET":
        if resume:
            raise Http404()
        try:
            expected = _expected(actor, op, pk, selected)
        except ValidationError as exc:
            return _error(request, _reason(exc))
        attempt = _owner(op).issue_form_attempt(actor, _op(op), receipt)
        initial = {
            "attempt": attempt,
            "expected": expected,
            "assignee": actor.pk,
            "priority": "normal",
            "mode": "related",
            "action": "create" if not pk else "rename",
        }
        return _render(
            request,
            "command",
            {**ctx, "form": forms.command_form(op, initial=initial), "scope": selected},
        )
    # Authorization for registration with selected assignee precedes syntax errors.
    if op == 1:
        raw = request.POST.get("assignee", "")
        target = int(raw) if raw.isdecimal() and len(raw) <= 19 else None
        access.require_scope(actor, access.Scope(), "OP-01", assignee_id=target)
    form = forms.command_form(op, data=request.POST, files=request.FILES)
    if set(request.FILES) - set(form.fields):
        return _error(request, "forbidden_field", form=form, ctx=ctx)
    if not form.is_valid():
        return _render(
            request, "command", {**ctx, "form": form, "scope": selected}, 400
        )
    if (op in EXPECTED or op == 24 and pk) and not form.cleaned_data["expected"]:
        return _error(request, "invalid_value", form=form, ctx=ctx)
    try:
        result = _execute(actor, op, pk, selected, form.cleaned_data, resume=resume)
    except ValidationError as exc:
        return _error(request, _reason(exc), form=form, ctx=ctx)
    except documents.ArchiveUnavailable:
        return _error(request, "outcome_unknown", form=form, ctx=ctx)
    except OperationalError:
        return _error(request, "outcome_unknown", form=form, ctx=ctx)
    subject = result["subject"]
    if subject["kind"] in forms.CATALOGS:
        target = (
            reverse("activity:selector", args=[subject["kind"]])
            + "?selected="
            + str(subject["id"])
        )
    else:
        target = reverse("activity:card", args=[subject["kind"], subject["id"]])
    return HttpResponseRedirect(target)


@login_required
@never_cache
@require_http_methods(["GET", "POST"])
def command(request, op, pk):
    return _command(request, op, pk)


@login_required
@never_cache
@require_http_methods(["POST"])
def reconcile(request, op, pk):
    return _command(request, op, pk, resume=True)


def _pagination(request, out):
    if not out.get("next_cursor"):
        return None
    q = request.GET.copy()
    q["cursor"] = out["next_cursor"]
    q["as_of"] = out["as_of"].isoformat()
    return "?" + q.urlencode()


def _public_value(value):
    if isinstance(value, dict):
        return {
            k: _public_value(v)
            for k, v in value.items()
            if k
            not in ("relative_path", "sha256", "stage_key", "stage_identity", "token")
        }
    if isinstance(value, list):
        return [_public_value(v) for v in value]
    return value


def _table(request, title, kind, out, *, form=None, collection=None, subject_id=None):
    next_post = None
    if collection == "search" and request.method == "POST" and out.get("next_cursor"):
        q = request.POST.copy()
        q.pop("csrfmiddlewaretoken", None)
        q["cursor"] = out["next_cursor"]
        q["as_of"] = out["as_of"].isoformat()
        next_post = list(q.items())
    ctx = {
        "title": title,
        "kind": kind,
        "next_post": next_post,
        "out": out,
        "rows": _public_value(out["rows"]),
        "next_url": None if request.method == "POST" else _pagination(request, out),
        "form": form,
        "collection": collection,
        "subject_id": subject_id,
    }
    template = (
        "table"
        if request.headers.get("HX-Request") == "true"
        and request.headers.get("HX-Target") in ("results", "section#results")
        else "registry"
    )
    return _render(request, template, ctx)


def _filters(d):
    return {
        k: v
        for k, v in d.items()
        if k.endswith("_id") and v is not None or k == "state" and v
    }


def _period(d):
    return [d["start"], d["end"]] if d.get("start") or d.get("end") else None


@login_required
@never_cache
@require_safe
def registry(request, kind="work"):
    access.require_scope(request.user, access.Scope(), "OP-26")
    if kind not in forms.SUBJECTS:
        raise Http404()
    form = forms.filter_form(kind, request.GET)
    if not form.is_valid():
        return _render(
            request,
            "registry",
            {"title": LABELS[kind], "kind": kind, "form": form},
            400,
        )
    d = form.cleaned_data
    try:
        out = queries.read_activity(
            actor=request.user,
            kind=kind,
            as_of=d["as_of"] or timezone.now(),
            filters=_filters(d),
            period_semantics=d["period_semantics"] or None,
            period=_period(d),
            limit=d["limit"] or 25,
            cursor=d["cursor"] or None,
        )
    except ValidationError as exc:
        return _error(request, _reason(exc))
    return _table(request, LABELS[kind], kind, out, form=form)


def _links(kind, pk, row):
    if kind == "work":
        return [(TITLES[i], _url(i, pk)) for i in WORK_OPS if i != 25]
    if kind == "document":
        return [(TITLES[11], _url(11, pk))]
    seq = REQUEST_OPS if kind == "request" else REMINDER_OPS
    return [
        (
            TITLES[i],
            _url(i, pk, {"prepare": 1, "work_id": row["work_id"]})
            if i != 16
            else _url(i, pk),
        )
        for i in seq
    ]


@login_required
@never_cache
@require_safe
def card(request, kind, pk):
    if kind not in forms.SUBJECTS:
        raise Http404()
    if request.GET:
        raise Http404()
    try:
        out = queries.read_activity(
            actor=request.user,
            kind=kind,
            subject_id=pk,
            collection="card",
            as_of=timezone.now(),
        )
    except ValidationError as exc:
        return _error(request, _reason(exc))
    row = out["subject"]
    col = ["history"]
    if kind in ("work", "document"):
        col += ["identifiers", "organizations", "sites", "originals"]
    if kind == "work":
        col += ["requests", "reminders"]
    return _render(
        request,
        "card",
        {
            "title": LABELS[kind] + " №" + str(pk),
            "kind": kind,
            "pk": pk,
            "out": _public_value(out),
            "row": _public_value(row),
            "actions": _links(kind, pk, row),
            "collections": col,
        },
    )


@login_required
@never_cache
@require_safe
def collection(request, kind, pk, name):
    access.require_scope(request.user, access.Scope(), "OP-26")
    if kind not in forms.SUBJECTS:
        raise Http404()
    form = forms.ExplicitForm(request.GET)
    from django import forms as native

    form.fields = {
        "cursor": native.CharField(required=False, max_length=8192),
        "as_of": native.DateTimeField(required=False),
        "limit": native.IntegerField(required=False, min_value=1, max_value=100),
        "fact_id": forms.pk(required=False),
    }
    if not form.is_valid():
        return _error(request, "invalid_filter")
    d = form.cleaned_data
    try:
        out = queries.read_activity(
            actor=request.user,
            kind=kind,
            subject_id=pk,
            collection=name,
            as_of=d["as_of"] or timezone.now(),
            limit=d["limit"] or 25,
            cursor=d["cursor"] or None,
            fact_id=d["fact_id"],
        )
    except ValidationError as exc:
        return _error(request, _reason(exc))
    return _table(
        request,
        LABELS[kind] + " №" + str(pk) + " · " + name,
        kind,
        out,
        collection=name,
        subject_id=pk,
    )


@login_required
@never_cache
@require_safe
def selector(request, kind):
    access.require_scope(request.user, access.Scope(), "OP-26")
    if kind not in forms.CATALOGS:
        raise Http404()
    from django import forms as native

    form = forms.ExplicitForm(request.GET)
    form.fields = {
        "selected": forms.IdList(required=False, label="Выбранные ID"),
        "cursor": native.CharField(
            required=False, max_length=8192, widget=native.HiddenInput
        ),
        "as_of": native.DateTimeField(required=False, widget=native.HiddenInput),
    }
    form.style()
    if not form.is_valid():
        return _error(request, "invalid_filter")
    d = form.cleaned_data
    try:
        out = queries.read_activity(
            actor=request.user,
            kind=kind,
            collection="selector",
            selected_ids=d["selected"],
            as_of=d["as_of"] or timezone.now(),
            cursor=d["cursor"] or None,
        )
    except ValidationError as exc:
        return _error(request, _reason(exc))
    return _table(request, LABELS[kind], kind, out, form=form, collection="selector")


@login_required
@never_cache
@require_http_methods(["GET", "POST"])
def search_page(request, kind):
    access.require_scope(request.user, access.Scope(), "OP-27")
    if kind not in (*forms.SUBJECTS, *forms.CATALOGS):
        raise Http404()
    submitted = request.POST if request.method == "POST" else request.GET
    form = forms.filter_form(kind, submitted if submitted else None, search=True)
    form.initial["mode"] = "related"
    if not submitted and request.method == "GET":
        return _render(
            request,
            "registry",
            {
                "title": "Поиск · " + LABELS[kind],
                "kind": kind,
                "form": form,
                "search": True,
            },
        )
    if not form.is_valid():
        return _render(
            request,
            "registry",
            {
                "title": "Поиск · " + LABELS[kind],
                "kind": kind,
                "form": form,
                "search": True,
            },
            400,
        )
    d = form.cleaned_data
    try:
        out = search.search_activity(
            actor=request.user,
            kind=kind,
            typed_terms=d["typed_terms"],
            text=d["text"] or None,
            filters=_filters(d),
            mode=d["mode"],
            limit=d["limit"] or 25,
            cursor=d["cursor"] or None,
            as_of=d["as_of"] or timezone.now(),
        )
    except ValidationError as exc:
        return _error(request, _reason(exc))
    return _table(
        request, "Поиск · " + LABELS[kind], kind, out, form=form, collection="search"
    )


@login_required
@never_cache
@require_safe
def control(request, kind):
    access.require_scope(request.user, access.Scope(), "OP-28")
    if kind not in ("work", "request", "reminder"):
        raise Http404()
    metrics = [k for k, v in queries.METRICS.items() if v[0] == kind]
    q = request.GET.copy()
    if not q:
        q["metric"] = metrics[0]
    form = forms.filter_form(kind, q, control=True, metrics=metrics)
    if not form.is_valid():
        return _render(
            request,
            "registry",
            {"title": "Контроль · " + LABELS[kind], "kind": kind, "form": form},
            400,
        )
    d = form.cleaned_data
    try:
        out = queries.read_control(
            actor=request.user,
            metric=d["metric"],
            as_of=d["as_of"] or timezone.now(),
            filters=_filters(d),
            period_semantics=d["period_semantics"] or None,
            period=_period(d),
            limit=d["limit"] or 25,
            cursor=d["cursor"] or None,
        )
    except ValidationError as exc:
        return _error(request, _reason(exc))
    return _table(
        request,
        "Контроль · " + LABELS[kind],
        kind,
        out,
        form=form,
        collection="control",
    )


@login_required
@never_cache
@require_safe
def original(request, pk):
    access.require_scope(request.user, access.Scope(document_id=pk), "OP-26")
    try:
        resource = documents.local_resource()
        stream, filename = documents.original_descriptor(
            request.user, pk, resource=resource
        )
    except documents.ArchiveUnavailable:
        return _error(request, "archive_unavailable")
    response = FileResponse(
        stream,
        as_attachment=True,
        filename=filename,
        content_type="application/octet-stream",
    )
    response["X-Content-Type-Options"] = "nosniff"
    return response
