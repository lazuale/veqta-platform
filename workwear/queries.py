"""Выборки Workwear для HTML и JSON."""
from datetime import date

from django.core.exceptions import ObjectDoesNotExist, ValidationError
from django.db import transaction
from django.db.models import Case, CharField, Count, DateField, F, Func, IntegerField, Q, Value, When
from django.db.models.functions import TruncDate

from .eligibility import latest_import
from .employee_lookup import employee_data, resolve_many
from .ingest_lock import lock_for_membership
from .limits import MAX_REQUEST_MEMBERS
from .models import Employee, Organization, Request, RequestEmployee, RequestStatus, WorkwearEvent
from .validators import validate_text


def query_text(params, key, *, limit=120):
    value = params.get(key, "").strip()
    if len(value) > limit:
        raise ValidationError(f"Слишком длинный параметр {key}")
    validate_text(value)
    return value


def query_num(params, key, *, default, maximum):
    raw = params.get(key, str(default))
    if not raw.isascii() or not raw.isdigit():
        raise ValidationError(f"Некорректный параметр {key}")
    digits = raw.lstrip("0") or "0"
    if len(digits) > len(str(maximum)):
        raise ValidationError(f"Параметр {key} вне допустимого диапазона")
    number = int(digits)
    if number > maximum:
        raise ValidationError(f"Параметр {key} вне допустимого диапазона")
    return number


def query_organization_id(value):
    """Организацию определяем по ID, а не по названию."""
    if not value or not value.isascii() or not value.isdecimal() or len(value) > 19:
        raise ValidationError("Недопустимая организация")
    number = int(value)
    if number <= 0 or number > 9223372036854775807 or not Organization.objects.filter(pk=number).exists():
        raise ValidationError("Недопустимая организация")
    return number


def find_requests(params, *, clamp_offset=False):
    """Поиск по сохранённым данным заявок не зависит от текущего справочника."""
    org = query_text(params, "organization_id", limit=19)
    status = query_text(params, "status", limit=12)
    q = query_text(params, "q", limit=120)
    if org:
        org = query_organization_id(org)
    if status and status not in RequestStatus.values:
        raise ValidationError("Недопустимый статус")
    offset = query_num(params, "offset", default=0, maximum=1_000_000)
    limit = query_num(params, "limit", default=30, maximum=100)
    if limit == 0:
        raise ValidationError("Лимит должен быть положительным")
    date_basis = query_text(params, "date_basis", limit=16) or "created"
    date_from = query_text(params, "date_from", limit=10)
    date_to = query_text(params, "date_to", limit=10)
    sort_order = query_text(params, "sort", limit=8) or "newest"
    if date_basis not in ("created", "completed") or sort_order not in ("newest", "oldest"):
        raise ValidationError("Недопустимые параметры сортировки или даты")

    def parse_date(raw):
        if not raw:
            return None
        try:
            if len(raw) != 10 or raw[4] != "-" or raw[7] != "-":
                raise ValueError
            return date.fromisoformat(raw)
        except ValueError:
            raise ValidationError("Дата должна иметь формат YYYY-MM-DD")

    since, until = parse_date(date_from), parse_date(date_to)
    if since and until and since > until:
        raise ValidationError("Начало периода позже окончания")
    qs = Request.objects.all()
    if date_basis == "created":
        if since:
            qs = qs.filter(
                Q(status=RequestStatus.HISTORICAL, historical_date__gte=since)
                | (~Q(status=RequestStatus.HISTORICAL) & Q(created_at__date__gte=since))
            )
        if until:
            qs = qs.filter(
                Q(status=RequestStatus.HISTORICAL, historical_date__lte=until)
                | (~Q(status=RequestStatus.HISTORICAL) & Q(created_at__date__lte=until))
            )
        qs = qs.annotate(
            _registry_date=Case(
                When(status=RequestStatus.HISTORICAL, then=F("historical_date")),
                default=TruncDate("created_at"),
                output_field=DateField(),
            )
        )
        sort_date = F("_registry_date")
    else:
        if since:
            qs = qs.filter(completed_at__date__gte=since)
        if until:
            qs = qs.filter(completed_at__date__lte=until)
        sort_date = F("completed_at")
    if org:
        qs = qs.filter(organization_id=org)
    if status:
        qs = qs.filter(status=status)
    if q:
        query = Q(snapshot_organization_name__icontains=q) | Q(members__snapshot_full_name__icontains=q) | Q(
            members__snapshot_personnel_number__icontains=q
        )
        if q.isascii() and q.isdecimal() and len(q) <= 19:
            numeric_id = int(q)
            if numeric_id <= 9223372036854775807:
                query |= Q(pk=numeric_id)
        qs = qs.filter(query).distinct()
    count = qs.count()
    requested_offset = offset
    if clamp_offset and offset and offset >= count:
        offset = max(0, (count - 1) // limit * limit)
    ordering = (
        (sort_date.desc(nulls_last=True), "-pk")
        if sort_order == "newest"
        else (sort_date.asc(nulls_last=True), "pk")
    )
    requests = list(qs.order_by(*ordering)[offset:offset + limit])
    ids = [r.pk for r in requests]
    member_counts = {
        row["request_id"]: row["total"]
        for row in RequestEmployee.objects.filter(request_id__in=ids)
        .values("request_id").annotate(total=Count("pk"))
    }
    for row in requests:
        row.members_count = member_counts.get(row.pk, 0)
    return {
        "count": count, "offset": offset, "requested_offset": requested_offset, "limit": limit, "results": requests,
        "filters": {
            "organization_id": org, "status": status, "q": q, "date_basis": date_basis,
            "date_from": date_from, "date_to": date_to, "sort": sort_order,
        },
    }


def find_request(request_id):
    # Один SQL-снимок не смешивает заголовок заявки и состав при параллельной записи.
    rows = list(
        Request.objects.filter(pk=request_id).values(
            "id", "organization_id", "snapshot_organization_name", "status",
            "version", "created_at", "historical_date", "completed_at", "created_by_id", "completed_by_id",
            "members__id", "members__employee_id", "members__snapshot_full_name",
            "members__snapshot_personnel_number", "members__snapshot_organization_name",
            "members__organization_id", "members__snapshot_position_name",
            "members__snapshot_department_name",
            "members__assignments__id", "members__assignments__item_id",
            "members__assignments__snapshot_item_code",
            "members__assignments__snapshot_item_name",
            "members__assignments__snapshot_item_category",
            "members__assignments__snapshot_validity_days",
        ).order_by("members__pk", "members__assignments__pk")
    )
    if not rows:
        raise Request.DoesNotExist
    header = rows[0]
    result = {
        "id": header["id"],
        "organization_id": header["organization_id"],
        "snapshot_organization_name": header["snapshot_organization_name"],
        "status": header["status"],
        "version": header["version"],
        "created_at": header["created_at"],
        "historical_date": header["historical_date"],
        "completed_at": header["completed_at"],
        "created_by_id": header["created_by_id"],
        "completed_by_id": header["completed_by_id"],
        "members": [],
    }
    members = {}
    for row in rows:
        member_id = row["members__id"]
        if member_id is None:
            continue
        member = members.get(member_id)
        if member is None:
            member = {
                "id": member_id,
                "employee_id": row["members__employee_id"],
                "full_name": row["members__snapshot_full_name"],
                "personnel_number": row["members__snapshot_personnel_number"],
                "snapshot_organization_name": row["members__snapshot_organization_name"],
                "organization_id": row["members__organization_id"],
                "position_name": row["members__snapshot_position_name"],
                "department_name": row["members__snapshot_department_name"],
                "assignments": [],
            }
            members[member_id] = member
        assignment_id = row["members__assignments__id"]
        if assignment_id is not None:
            member["assignments"].append({
                "id": assignment_id,
                "item_id": row["members__assignments__item_id"],
                "code": row["members__assignments__snapshot_item_code"],
                "name": row["members__assignments__snapshot_item_name"],
                "category": row["members__assignments__snapshot_item_category"],
                "validity_days": row["members__assignments__snapshot_validity_days"],
            })
    result["members"] = list(members.values())
    return result


@transaction.atomic
def find_employees(params, *, organization_id=None):
    """Ранжируем результаты в SQL до применения LIMIT/OFFSET."""
    org = organization_id
    if org is None:
        org = query_organization_id(query_text(params, "organization_id", limit=19))
    q = query_text(params, "q", limit=120)
    offset = query_num(params, "offset", default=0, maximum=1_000_000)
    limit = query_num(params, "limit", default=40, maximum=40)
    if limit == 0:
        raise ValidationError("Лимит должен быть положительным")
    # Согласуем чтение снимка и сотрудников с публикацией новой выгрузки.
    lock_for_membership()
    latest = latest_import()
    if len(q) < 2 or latest is None:
        return {"results": [], "min_query_length": 2,
                        "count": 0, "offset": offset, "limit": limit, "has_more": False,
                        "import_available": latest is not None}
    # Точное совпадение фамилии должно быть выше совпадения в отчестве.
    q = " ".join(q.split())
    surname = Func(F("full_name"), Value(" "), Value(1),
                   function="split_part", output_field=CharField())
    given_name = Func(F("full_name"), Value(" "), Value(2),
                      function="split_part", output_field=CharField())
    patronymic = Func(F("full_name"), Value(" "), Value(3),
                      function="split_part", output_field=CharField())
    qs = (Employee.objects.select_related("organization")
          .filter(organization_id=org, last_seen_import_id=latest.pk)
          .filter(Q(full_name__icontains=q) | Q(personnel_number__icontains=q))
          .annotate(_sr_surname=surname, _sr_given=given_name,
                    _sr_patronymic=patronymic)
          .annotate(_sr_rank=Case(
              When(personnel_number__iexact=q, then=Value(0)),
              When(_sr_surname__iexact=q, then=Value(0)),
              When(full_name__iexact=q, then=Value(0)),
              When(_sr_surname__istartswith=q, then=Value(1)),
              When(personnel_number__istartswith=q, then=Value(1)),
              When(full_name__istartswith=q, then=Value(1)),
              When(_sr_given__iexact=q, then=Value(2)),
              When(_sr_given__istartswith=q, then=Value(3)),
              When(_sr_patronymic__iexact=q, then=Value(4)),
              When(_sr_patronymic__istartswith=q, then=Value(5)),
              default=Value(6), output_field=IntegerField(),
          ))
          .order_by("_sr_rank", "full_name", "pk"))
    count = qs.count()
    result = list(qs[offset:offset + limit])
    return {"results": [employee_data(e, latest.pk) for e in result],
                    "count": count, "offset": offset, "limit": limit,
                    "has_more": offset + len(result) < count,
                    "import_available": True}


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
    if not isinstance(present, list) or len(present) > MAX_REQUEST_MEMBERS or any(
        type(employee_id) is not int or employee_id <= 0 for employee_id in present
    ):
        raise ValidationError("Недопустимый список сотрудников черновика")
    already = set(present)
    if "request_id" in obj:
        request_id = obj["request_id"]
        parent = Request.objects.get(pk=request_id)
        if parent.organization_id != org:
            raise ValidationError("Организация заявки не совпадает с запросом")
        if "present_employee_ids" not in obj:
            already.update(RequestEmployee.objects.filter(request_id=request_id).values_list("employee_id", flat=True))
    results = []
    matched = set()
    for start in range(0, len(lines), 100):
        batch = resolve_many(lines=lines[start:start + 100], organization_id=org, latest=latest, already=already)
        for row in batch:
            if row["status"] == "matched":
                employee_id = row["candidates"][0]["id"]
                if employee_id in matched:
                    row["status"] = "duplicate"
                matched.add(employee_id)
        results.extend(batch)
    return {"import_id": latest.pk if latest else None, "results": results}


def find_events(params, request_id, *, default_limit=100):
    offset = query_num(params, "offset", default=0, maximum=1_000_000)
    limit = query_num(params, "limit", default=default_limit, maximum=100)
    if limit == 0:
        raise ValidationError("Лимит должен быть положительным")
    qs = WorkwearEvent.objects.filter(request_number=request_id)
    count = qs.count()
    if count == 0 and not Request.objects.filter(pk=request_id).exists():
        raise ObjectDoesNotExist("Неизвестная заявка")
    rows = qs.order_by("-occurred_at", "-pk")[offset:offset + limit]
    rows = list(rows)
    return {"results": rows, "count": count, "offset": offset, "limit": limit,
            "has_more": offset + len(rows) < count}


def find_employee_history(request_id, employee_id):
    # История доступна до сохранения сотрудника; организацию проверяет сервер.
    req = Request.objects.get(pk=request_id)
    Employee.objects.get(pk=employee_id, organization_id=req.organization_id)
    rows = list(
        RequestEmployee.objects.filter(
            employee_id=employee_id,
            request__status=RequestStatus.CLOSED,
        ).exclude(request_id=request_id)
        .select_related("request")
        .prefetch_related("assignments")
        .order_by("-request__completed_at", "-request_id")[:100]
    )
    return [{
        "request_id": m.request_id,
        "completed_at": m.request.completed_at,
        "snapshot_organization_name": m.snapshot_organization_name,
        "full_name": m.snapshot_full_name,
        "personnel_number": m.snapshot_personnel_number,
        "department_name": m.snapshot_department_name,
        "items": [{
            "id": a.item_id, "name": a.snapshot_item_name,
            "category": a.snapshot_item_category, "code": a.snapshot_item_code,
            "validity_days": a.snapshot_validity_days,
        } for a in m.assignments.all()],
    } for m in rows]
