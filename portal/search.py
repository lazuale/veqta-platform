"""Read-only search projections over the registered records and their saved history."""

from django.core.paginator import Paginator
from django.db.models import (
    Case,
    Count,
    F,
    Func,
    IntegerField,
    JSONField,
    Min,
    Q,
    TextField,
    Value,
    When,
)
from django.db.models.fields.json import KeyTextTransform, KeyTransform
from django.db.models.functions import Cast, Coalesce, Lower, TruncDate
from django.urls import reverse
from django.utils.dateparse import parse_date

from common.context import filter_context
from common.history import UNKNOWN_HISTORY
from common.identifiers import identifier_condition, normalized_identifier, plate_variants
from common.navigation import request_location
from documents.history import document_changes
from documents.models import Document, DocumentEvent, DocumentEventKind, DocumentIdentifier
from work.history import CHANGE_FIELDS, DOCUMENT_EVENTS, prepare_event_history
from work.models import (
    ContactKind,
    EventKind,
    Request,
    RequestEntry,
    RequestEntryDocument,
    ResponseKind,
    Work,
    WorkDocument,
    WorkEvent,
    WorkEventDocument,
    WorkIdentifier,
)

PAGE_SIZE = 25
LABELS = {
    "work": "Работа",
    "document": "Документ",
    "request": "Запрос",
    "contact": "Контакт",
    "work_event": "История работы",
    "document_event": "История документа",
}
MATCHES = {
    1: "Точное совпадение",
    2: "Нормализованный реквизит",
    3: "Содержание",
    4: "Вариант написания",
    5: "Связанное совпадение",
}

WORK_TEXT = (
    "subject",
    "description",
    "direction__name",
    "operation__name",
    "period_start",
    "period_end",
)
DOCUMENT_TEXT = (
    "subject",
    "number",
    "original_filename",
    "archive_name",
    "direction__name",
    "document_type__name",
    "period_start",
    "period_end",
)
REQUEST_TEXT = (
    "subject",
    "recipient",
    "work__subject",
    "work__direction__name",
    "work__operation__name",
)
WORK_HISTORY = (
    "context__subject",
    "context__description",
    "context__operation__name",
    "context__direction__name",
    "context__period_start",
    "context__period_end",
    "context__assignee__name",
    "context__identifiers",
)
DOCUMENT_LINK_HISTORY = (
    "document__filename",
    "document__number",
    "document__type",
    "document__subject",
    "link_change__old__display",
    "link_change__new__display",
)
WORK_CHANGED = (
    "subject",
    "description",
    "operation__name",
    "direction__name",
    "period_start",
    "period_end",
    "assignee__name",
    "identifiers",
    "Предмет",
    "Адресат",
    "Срок ответа",
)
DOCUMENT_CHANGED = (
    "subject",
    "number",
    "document_date",
    "document_type__name",
    "direction__name",
    "period_start",
    "period_end",
    "identifiers",
)


def content_conditions(terms, fields):
    conditions = Q()
    for term in terms:
        word = Q(**{f"{fields[0]}__icontains": term})
        for field in fields[1:]:
            word |= Q(**{f"{field}__icontains": term})
        conditions &= word
    return conditions


def context_terms(terms, fields, model, prefix=""):
    """Match names through parent ID subqueries without joins that multiply result rows."""
    conditions = Q()
    for term in terms:
        word = content_conditions([term], fields)
        for field in ("organization", "site"):
            links = getattr(model, f"{field}s").through.objects.filter(
                **{f"{field}__name__icontains": term}
            )
            word |= Q(**{prefix + "pk__in": links.values(f"{model._meta.model_name}_id")})
        conditions &= word
    return conditions


def historic_fields(queryset, changed, *, initial=(), paths=(), prefix="history"):
    keys = list(initial)
    for key in changed:
        name, _, tail = key.partition("__")
        for side in ("old", "new"):
            keys.append("__".join(part for part in ("changes", name, side, tail) if part))
    fields = ["text"]
    array_paths = list(paths)
    for index, key in enumerate(keys):
        if "identifiers" in key.split("__"):
            array_paths.append(
                object_path(key) + ' ? (@.type() == "array")[*] ? (@.type() == "string")'
            )
            continue
        name = f"{prefix}_scalar_{index}"
        *parents, field = key.split("__")
        parent = F("details")
        for part in parents:
            parent = KeyTransform(part, parent)
        value = KeyTransform(field, parent)
        kind = f"{name}_type"
        queryset = queryset.alias(
            **{kind: Func(value, function="jsonb_typeof", output_field=TextField())}
        )
        queryset = queryset.alias(
            **{
                name: Case(
                    When(**{kind: "string"}, then=KeyTextTransform(field, parent)),
                    output_field=TextField(),
                )
            }
        )
        fields.append(name)
    for index, path in enumerate(array_paths):
        name = f"{prefix}_array_{index}"
        # Strict traversal and keyvalue() keep malformed siblings from replacing saved strings.
        value = Func(
            F("details"),
            Func(Value("strict " + path), template="(%(expressions)s)::jsonpath"),
            Value({}, output_field=JSONField()),
            Value(True),
            function="jsonb_path_query_array",
            output_field=JSONField(),
        )
        queryset = queryset.alias(**{name: Cast(value, TextField())})
        fields.append(name)
    return queryset, fields


def object_path(key):
    return "$" + "".join(f' ? (@.type() == "object")."{part}"' for part in key.split("__"))


def names_in_history(*, initial=False):
    containers = (
        [f"context__{key}" for key in ("organizations", "sites")]
        if initial
        else [
            f"changes__{key}__{side}"
            for key in ("organizations", "sites")
            for side in ("old", "new")
        ]
    )
    return [
        object_path(key) + ' ? (@.type() == "array")[*] ? (@.type() == "object").keyvalue()'
        ' ? (@.key == "name").value ? (@.type() == "string")'
        for key in containers
    ]


def work_history_matches(queryset, terms):
    """Match only fields allowed by the saved event's kind."""
    groups = [
        ((EventKind.REGISTERED,), (), WORK_HISTORY, names_in_history(initial=True)),
        (DOCUMENT_EVENTS, (), DOCUMENT_LINK_HISTORY, ()),
        (
            (EventKind.COMPLETED,),
            (),
            (),
            tuple(
                '$.originals ? (@.type() == "object").* ? (@.type() == "object").keyvalue()'
                f' ? (@.key == "{key}").value ? (@.type() == "string")'
                for key in ("title", "filename", "context")
            ),
        ),
    ]
    for kind, allowed in CHANGE_FIELDS.items():
        changed = tuple(key for key in WORK_CHANGED if key.split("__")[0] in allowed)
        if changed:
            paths = names_in_history() if kind == EventKind.EDITED else ()
            groups.append(((kind,), changed, (), paths))
    matches = content_conditions(terms, ("text",))
    for index, (kinds, changed, initial, paths) in enumerate(groups):
        queryset, fields = historic_fields(
            queryset, changed, initial=initial, paths=paths, prefix=f"history_{index}"
        )
        matches |= Q(kind__in=kinds) & content_conditions(terms, fields)
    return queryset, matches


def dated_conditions(query, field):
    try:
        date_value = parse_date(query)
    except ValueError:
        date_value = None
    if date_value:
        return Q(**{field: date_value})
    return Q(pk__in=[])


def object_id(query, label):
    value = query.removeprefix(label).strip() if query.startswith(label) else query
    value = value.removeprefix("№").strip()
    if value.isascii() and value.isdigit() and len(value) <= 18 and not value.startswith("0"):
        return Q(pk=int(value))
    return Q(pk__in=[])


def identifier_matches(model, parent, values, field="normalized"):
    return Q(**identifier_condition(model, parent, values, field))


def rank(queryset, *conditions):
    if not conditions:
        return queryset.annotate(relevance=Value(3))
    return queryset.annotate(
        relevance=Case(
            *(When(condition, then=Value(order)) for order, condition in conditions),
            default=Value(99),
            output_field=IntegerField(),
        )
    ).filter(relevance__lt=99)


def project(queryset, source, fact_day):
    return (
        queryset.order_by()
        .annotate(source=Value(source), fact_day=fact_day)
        .values_list(
            "relevance",
            "fact_day",
            "source",
            "pk",
        )
    )


def within_context(data):
    works = filter_context(Work.objects.all(), data)
    if data["operation"]:
        works = works.filter(operation=data["operation"])
    if data["work_status"]:
        works = works.filter(status=data["work_status"])
    if data["assignee"]:
        works = works.filter(assignee=data["assignee"])
    documents = filter_context(Document.objects.all(), data)
    if data["document_type"]:
        documents = documents.filter(document_type=data["document_type"])
    if data["number"]:
        documents = documents.filter(number__iexact=data["number"])
    requests = Request.objects.filter(work__in=works)
    if data["request_status"]:
        requests = requests.filter(status=data["request_status"])
    if data["recipient"]:
        requests = requests.filter(recipient__icontains=data["recipient"])
    return works, documents, requests


def results(data, number, return_params, batch_only=""):
    query = data["q"]
    batch = dict.fromkeys(
        data["identifiers"]
    )  # Original spellings are kept for the reconciliation list.
    keys = {normalized_identifier(value) for value in batch}
    selected = [
        value for value in batch if not batch_only or normalized_identifier(value) == batch_only
    ]
    normalized = (
        {normalized_identifier(value) for value in selected}
        if batch
        else {normalized_identifier(query)}
    )
    works, documents, requests = within_context(data)
    common = bool(
        query
        or batch
        or any(
            data[key] for key in ("direction", "organization", "site", "period_from", "period_to")
        )
    )
    work_enabled = common or any(data[key] for key in ("operation", "work_status", "assignee"))
    document_enabled = common or any(data[key] for key in ("document_type", "number"))
    request_enabled = work_enabled or any(data[key] for key in ("request_status", "recipient"))
    tab = data["tab"]
    projected = []
    terms = list(dict.fromkeys(query.split())) if query and not batch else []
    inputs = selected if batch else [query]
    work_exact = identifier_matches(WorkIdentifier, "work", inputs, "value")
    doc_exact = identifier_matches(DocumentIdentifier, "document", inputs, "value") | Q(
        number__in=inputs
    )
    work_normalized = identifier_matches(WorkIdentifier, "work", normalized)
    doc_normalized = identifier_matches(DocumentIdentifier, "document", normalized) | Q(
        number_key__in=normalized
    )
    documents = documents.alias(
        number_key=Lower("number"),
        archive_name=Func(
            F("relative_path"),
            Value("^.*/"),
            Value(""),
            function="regexp_replace",
            output_field=TextField(),
        ),
    )
    if terms:
        work_exact |= object_id(query, "работа")
        doc_exact |= object_id(query, "документ")
    alternatives = plate_variants(next(iter(normalized))) if terms else ()
    work_variant = identifier_matches(WorkIdentifier, "work", alternatives)
    doc_variant = identifier_matches(DocumentIdentifier, "document", alternatives) | Q(
        number_key__in=alternatives
    )
    work_text = (
        context_terms(terms, WORK_TEXT, Work) | dated_conditions(query, "completed_on")
        if terms
        else Q(pk__in=[])
    )
    doc_text = (
        context_terms(terms, DOCUMENT_TEXT, Document) | dated_conditions(query, "document_date")
        if terms
        else Q(pk__in=[])
    )
    # A linked result is filtered on its own context. The source of the link can have distinct archive metadata.
    from_works = Work.objects.filter(work_exact | work_normalized | work_variant)
    from_docs = Document.objects.alias(number_key=Lower("number")).filter(
        doc_exact | doc_normalized | doc_variant
    )
    # Follow the known original/operation edges once, including immutable historical links.
    to_work = (
        Q(pk__in=WorkDocument.objects.filter(document__in=from_docs).values("work_id"))
        | Q(
            pk__in=WorkEventDocument.objects.filter(document__in=from_docs).values(
                "event__work_id"
            ),
        )
        | Q(
            pk__in=RequestEntryDocument.objects.filter(document__in=from_docs).values(
                "entry__request__work_id"
            ),
        )
    )
    to_doc = (
        Q(pk__in=WorkDocument.objects.filter(work__in=from_works).values("document_id"))
        | Q(
            pk__in=WorkEventDocument.objects.filter(event__work__in=from_works).values(
                "document_id"
            ),
        )
        | Q(
            pk__in=RequestEntryDocument.objects.filter(entry__request__work__in=from_works).values(
                "document_id"
            ),
        )
    )
    to_request = Q(
        pk__in=RequestEntryDocument.objects.filter(document__in=from_docs).values(
            "entry__request_id"
        )
    )
    to_contact = Q(
        pk__in=RequestEntryDocument.objects.filter(document__in=from_docs).values("entry_id")
    )
    if work_enabled and tab in ("", "work"):
        current = (
            rank(
                works,
                (1, work_exact),
                (2, work_normalized),
                (3, work_text),
                (4, work_variant),
                (5, to_work),
            )
            if query or batch
            else rank(works)
        )
        projected.append(project(current, "work", TruncDate("created_at")))
        if terms:
            history, matches = work_history_matches(
                WorkEvent.objects.filter(work__in=works).exclude(kind__startswith="reminder_"),
                terms,
            )
            history = history.filter(matches | dated_conditions(query, "occurred_on"))
            projected.append(
                project(
                    rank(history), "work_event", Coalesce("occurred_on", TruncDate("recorded_at"))
                )
            )
    if document_enabled and tab in ("", "document"):
        current = (
            rank(
                documents,
                (1, doc_exact),
                (2, doc_normalized),
                (3, doc_text),
                (4, doc_variant),
                (5, to_doc),
            )
            if query or batch
            else rank(documents)
        )
        projected.append(
            project(current, "document", Coalesce("document_date", TruncDate("registered_at")))
        )
        if terms:
            history, fields = historic_fields(
                DocumentEvent.objects.filter(document__in=documents),
                DOCUMENT_CHANGED,
                paths=names_in_history(),
            )
            projected.append(
                project(
                    rank(
                        history.filter(
                            content_conditions(terms, ("text",))
                            | (
                                Q(kind=DocumentEventKind.METADATA_CHANGED)
                                & content_conditions(terms, fields)
                            )
                        )
                    ),
                    "document_event",
                    TruncDate("recorded_at"),
                )
            )
    if request_enabled and tab in ("", "request"):
        if query or batch:
            request_text = (
                context_terms(terms, REQUEST_TEXT, Work, "work__") if terms else Q(pk__in=[])
            )
            current = rank(
                requests,
                (1, object_id(query, "запрос") if terms else Q(pk__in=[])),
                (3, request_text),
                (5, to_request),
            )
        else:
            current = rank(requests)
        projected.append(project(current, "request", TruncDate("created_at")))
        if query or batch:
            contacts = RequestEntry.objects.filter(request__in=requests)
            matches = (
                (
                    content_conditions(terms, ["text"])
                    | dated_conditions(query, "occurred_on")
                    | Q(
                        kind__in=[
                            key
                            for key, label in ContactKind.choices
                            if query.casefold() in label.casefold()
                        ],
                    )
                    | Q(
                        response_kind__in=[
                            key
                            for key, label in ResponseKind.choices
                            if query.casefold() in label.casefold()
                        ]
                    )
                )
                if terms
                else Q(pk__in=[])
            )
            projected.append(
                project(rank(contacts, (3, matches), (5, to_contact)), "contact", F("occurred_on"))
            )
    combined = (
        projected[0].union(*projected[1:], all=True)
        if len(projected) > 1
        else projected[0]
        if projected
        else []
    )
    ordered = (
        combined.order_by("relevance", "-fact_day", "source", "-pk") if projected else combined
    )
    page = Paginator(ordered, PAGE_SIZE).get_page(number)
    page.object_list = hydrate(list(page.object_list), return_params)
    return page, reconcile(batch, works, documents, keys) if batch else []


def reconcile(batch, works, documents, keys):
    work_hits = (
        WorkIdentifier.objects.filter(work__in=works, normalized__in=keys)
        .order_by()
        .values("normalized")
    )
    document_hits = (
        DocumentIdentifier.objects.filter(document__in=documents, normalized__in=keys)
        .order_by()
        .values("normalized")
    )
    numbers = (
        documents.filter(number_key__in=keys)
        .annotate(number_key=Lower("number"))
        .order_by()
        .values("number_key")
    )
    work_summary = {
        row["normalized"]: row
        for row in work_hits.annotate(count=Count("work_id", distinct=True), first=Min("work_id"))
    }
    doc_summary = dict(numbers.annotate(first=Min("pk")).values_list("number_key", "first"))
    doc_summary.update(
        document_hits.annotate(first=Min("document_id")).values_list("normalized", "first")
    )
    originals = {}
    for value in batch:
        originals.setdefault(normalized_identifier(value), value)
    return [
        {
            "key": key,
            "value": value,
            "work": work_summary.get(key),
            "document": doc_summary.get(key),
        }
        for key, value in originals.items()
    ]


def historical_fragment(item, source):
    """Compact excerpt of saved values, using the same read contract as the cards."""
    if source == "contact":
        return ""
    fragment = ""
    if source == "work_event":
        prepare_event_history(item)
        changes, incomplete = item.display_changes, item.history_incomplete
        if item.kind == EventKind.REGISTERED:
            values = [
                value[:100]
                for key in ("direction", "subject")
                if (value := item.history_context.get(key, UNKNOWN_HISTORY))
                not in (UNKNOWN_HISTORY, "—")
            ]
            if values:
                fragment = "При регистрации: " + " · ".join(values)
        elif item.kind in DOCUMENT_EVENTS and item.history_filename != UNKNOWN_HISTORY:
            fragment = "Оригинал в записи события: " + item.history_filename[:180]
    else:
        changes, incomplete = document_changes(item)
    by_field = {field: (old, new) for field, old, new in changes}
    if not fragment:
        for key, label in (
            ("subject", "Предмет"),
            ("Предмет", "Предмет запроса"),
            ("Адресат", "Адресат"),
            ("number", "Номер документа"),
            ("direction", "Направление"),
            ("assignee", "Ответственный"),
            ("document_type", "Вид документа"),
            ("Срок ответа", "Срок ответа"),
        ):
            if key in by_field:
                old, new = by_field[key]
                if old != UNKNOWN_HISTORY or new != UNKNOWN_HISTORY:
                    fragment = f"{label}: было — {old[:90]}; стало — {new[:90]}"
                    break
    if incomplete:
        return " · ".join(part for part in (UNKNOWN_HISTORY, fragment) if part)
    return fragment


def hydrate(rows, return_params):
    sources = {
        "work": Work.objects.select_related("direction", "operation").prefetch_related(
            "organizations", "sites"
        ),
        "document": Document.objects.select_related("document_type", "direction").prefetch_related(
            "organizations", "sites"
        ),
        "request": Request.objects.select_related("work", "work__direction"),
        "contact": RequestEntry.objects.select_related(
            "request", "request__work", "request__work__direction", "actor"
        ),
        "work_event": WorkEvent.objects.select_related(
            "work", "work__direction", "request", "actor"
        ).prefetch_related("document_links"),
        "document_event": DocumentEvent.objects.select_related(
            "document",
            "document__direction",
            "document__document_type",
            "actor",
        ),
    }
    objects = {
        source: queryset.in_bulk([pk for _, _, kind, pk in rows if source == kind])
        for source, queryset in sources.items()
    }
    items = []
    query = {"search": return_params} if return_params is not None else {}
    for relevance, day, source, pk in rows:
        item = objects[source].get(pk)
        if item is None:
            continue
        date_label = "Регистрация"
        historical = source.endswith("_event") or source == "contact"
        current_parent = ""
        if source == "work":
            parent, name, state, snippet = (
                item,
                item.title,
                item.get_status_display(),
                item.description,
            )
            if item.cancellation_kind:
                state += f" · {item.get_cancellation_kind_display()}"
            url = reverse("work:detail", args=[pk], query=query)
        elif source in ("document", "document_event"):
            parent = item if source == "document" else item.document
            name, state, snippet = (
                parent.title,
                "",
                parent.original_filename if source == "document" else item.text,
            )
            if source == "document_event":
                current_parent, name = name, item.get_kind_display()
                date_label = "Запись события"
            elif parent.document_date:
                date_label = "Дата документа"
            params = {**query, "fact": pk} if source == "document_event" else query
            url = reverse(
                "documents:detail",
                args=[parent.pk],
                query=params,
                fragment=f"document-event-{pk}" if source == "document_event" else "",
            )
        elif source in ("request", "contact"):
            obligation = item if source == "request" else item.request
            parent, name, state = (
                obligation.work,
                obligation.subject,
                obligation.get_status_display(),
            )
            if source == "contact":
                current_parent = f"{name} · Текущий адресат: {obligation.recipient}"
                name = item.get_kind_display()
                if item.response_kind:
                    name += f" · {item.get_response_kind_display()}"
                date_label = "Дата контакта"
            snippet = obligation.recipient if source == "request" else item.text
            url = (
                request_location(
                    parent.pk, obligation.pk, query={**query, "contact": pk}, contact=pk
                )
                if source == "contact"
                else request_location(parent.pk, pk, query=query)
            )
        else:
            parent, name, state, snippet = (
                item.work,
                item.get_kind_display(),
                item.work.get_status_display(),
                item.text,
            )
            date_label = "Фактическая дата" if item.occurred_on else "Запись события"
            url = reverse(
                "work:detail",
                args=[parent.pk],
                query={**query, "fact": pk},
                fragment=f"work-event-{pk}",
            )
        if source == "work_event":
            current_parent = f"Работа №{parent.pk}"
        context = [parent.direction.name]
        if source == "document":
            context.extend(str(item) for item in parent.organizations.all())
            context.extend(str(item) for item in parent.sites.all())
        if source in ("request", "contact", "work_event") and parent.subject:
            context.append(parent.subject)
        basis = (
            {
                "work": "через оригинал",
                "document": "через работу",
                "request": "через оригинал контакта",
                "contact": "через оригинал контакта",
            }.get(source, "")
            if relevance == 5
            else ""
        )
        items.append(
            {
                "id": f"{source}-{pk}",
                "label": LABELS[source],
                "name": name,
                "state": state,
                "snippet": snippet,
                "day": day,
                "date_label": date_label,
                "context": " · ".join(context),
                "match": MATCHES[relevance],
                "basis": basis,
                "historical": historical,
                "url": url,
                "current_parent": current_parent,
                "historical_fragment": historical_fragment(item, source) if historical else "",
                "recorded_at": item.recorded_at if historical else None,
                "actor": item.actor if historical else None,
            }
        )
    return items
