"""Выборки Workwear для HTML и JSON."""
from datetime import date

from django.core.exceptions import ValidationError
from django.db.models import Case, Count, DateField, F, Q, When
from django.db.models.functions import TruncDate

from .models import Organization, Request, RequestEmployee, RequestStatus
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


def find_requests(params):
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
        "count": count, "offset": offset, "limit": limit, "results": requests,
        "filters": {
            "organization_id": org, "status": status, "q": q, "date_basis": date_basis,
            "date_from": date_from, "date_to": date_to, "sort": sort_order,
        },
    }
