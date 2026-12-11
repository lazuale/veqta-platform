"""Согласованные запросы кадрового справочника и массового подбора."""

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Case, CharField, F, Func, IntegerField, Q, Value, When

from .eligibility import latest_import
from .employee_lookup import (
    employee_data,
    normalize_name,
    number_search_terms,
    resolve_many,
)
from .filters import query_num, query_organization_id, query_text
from .ingest_lock import lock_for_membership
from .limits import MAX_REQUEST_MEMBERS
from .models import Employee, Organization, RequestEmployee
from .queries import find_draft_request
from .validators import validate_text


@transaction.atomic
def find_employees(params, *, organization_id=None):
    """Ранжируем результаты в SQL до применения LIMIT/OFFSET."""
    org = organization_id
    if org is None:
        org = query_organization_id(query_text(params, "organization_id", limit=19))
    q = query_text(params, "q", limit=120)
    normalized_q = normalize_name(q)
    number_terms = tuple(sorted(number_search_terms(q)))
    number_contains = Q()
    number_exact = Q()
    number_prefix = Q()
    for number in number_terms:
        number_contains |= Q(normalized_personnel_number__contains=number)
        number_exact |= Q(normalized_personnel_number__exact=number)
        number_prefix |= Q(normalized_personnel_number__startswith=number)
    offset = query_num(params, "offset", default=0, maximum=1_000_000)
    limit = query_num(params, "limit", default=40, maximum=40)
    if limit == 0:
        raise ValidationError("Лимит должен быть положительным")
    # Согласуем чтение снимка и сотрудников с публикацией новой выгрузки.
    lock_for_membership()
    latest = latest_import()
    if len(q) < 2 or latest is None:
        return {
            "results": [],
            "min_query_length": 2,
            "count": 0,
            "offset": offset,
            "limit": limit,
            "has_more": False,
            "import_available": latest is not None,
        }
    # Точное совпадение фамилии должно быть выше совпадения в отчестве.
    surname = Func(
        F("normalized_full_name"),
        Value(" "),
        Value(1),
        function="split_part",
        output_field=CharField(),
    )
    given_name = Func(
        F("normalized_full_name"),
        Value(" "),
        Value(2),
        function="split_part",
        output_field=CharField(),
    )
    patronymic = Func(
        F("normalized_full_name"),
        Value(" "),
        Value(3),
        function="split_part",
        output_field=CharField(),
    )
    qs = (
        Employee.objects.select_related("organization")
        .filter(organization_id=org, last_seen_import_id=latest.pk)
        .filter(Q(normalized_full_name__contains=normalized_q) | number_contains)
        .annotate(_sr_surname=surname, _sr_given=given_name, _sr_patronymic=patronymic)
        .annotate(
            _sr_rank=Case(
                When(number_exact, then=Value(0)),
                When(_sr_surname__exact=normalized_q, then=Value(0)),
                When(normalized_full_name__exact=normalized_q, then=Value(0)),
                When(_sr_surname__startswith=normalized_q, then=Value(1)),
                When(number_prefix, then=Value(1)),
                When(normalized_full_name__startswith=normalized_q, then=Value(1)),
                When(_sr_given__exact=normalized_q, then=Value(2)),
                When(_sr_given__startswith=normalized_q, then=Value(3)),
                When(_sr_patronymic__exact=normalized_q, then=Value(4)),
                When(_sr_patronymic__startswith=normalized_q, then=Value(5)),
                default=Value(6),
                output_field=IntegerField(),
            )
        )
        .order_by("_sr_rank", "full_name", "pk")
    )
    count = qs.count()
    result = list(qs[offset : offset + limit])
    return {
        "results": [employee_data(e, latest.pk) for e in result],
        "count": count,
        "offset": offset,
        "limit": limit,
        "has_more": offset + len(result) < count,
        "import_available": True,
    }


@transaction.atomic
def resolve_employees(obj, *, max_lines=100):
    """Подбор читает один кадровый снимок, включая несколько частей одного списка."""
    org, lines = obj["organization_id"], obj["lines"]
    if not Organization.objects.filter(pk=org).exists():
        raise ValidationError("Недопустимая организация")
    if not isinstance(lines, list) or not 1 <= len(lines) <= max_lines:
        raise ValidationError(f"Список должен содержать от 1 до {max_lines} строк")
    if any(not isinstance(line, str) or len(line) > 255 or not line.strip() for line in lines):
        raise ValidationError("Каждая строка должна содержать ФИО или табельный номер")
    for line in lines:
        validate_text(line)
    # Читаем последний снимок и кадровый справочник под общей блокировкой с импортом.
    lock_for_membership()
    latest = latest_import()
    present = obj.get("present_employee_ids", [])
    if (
        not isinstance(present, list)
        or len(present) > MAX_REQUEST_MEMBERS
        or any(type(employee_id) is not int or employee_id <= 0 for employee_id in present)
    ):
        raise ValidationError("Недопустимый список сотрудников черновика")
    already = set(present)
    if "request_id" in obj:
        request_id = obj["request_id"]
        parent = find_draft_request(request_id)
        if parent.organization_id != org:
            raise ValidationError("Организация заявки не совпадает с запросом")
        if "present_employee_ids" not in obj:
            already.update(
                RequestEmployee.objects.filter(request_id=request_id).values_list(
                    "employee_id", flat=True
                )
            )
    results = []
    matched = set()
    for start in range(0, len(lines), 100):
        batch = resolve_many(
            lines=lines[start : start + 100], organization_id=org, latest=latest, already=already
        )
        for row in batch:
            if row["status"] == "matched":
                employee_id = row["candidates"][0]["id"]
                if employee_id in matched:
                    row["status"] = "duplicate"
                matched.add(employee_id)
        results.extend(batch)
    return {"import_id": latest.pk if latest else None, "results": results}
