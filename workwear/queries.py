"""Выборки Workwear для HTML и JSON."""

from django.core.exceptions import ObjectDoesNotExist, ValidationError
from django.core.paginator import Paginator
from django.db.models import Case, Count, DateField, F, FilteredRelation, Q, Subquery, When
from django.db.models.functions import TruncDate

from .filters import RegistryFiltersForm, query_num
from .models import Employee, Request, RequestEmployee, RequestStatus, WorkwearEvent


def find_draft_request(request_id):
    """Вернуть черновик для кадрового поиска и массового подбора."""
    return Request.objects.only("id", "organization_id").get(
        pk=request_id, status=RequestStatus.DRAFT
    )


def find_requests(params, *, clamp_offset=False):
    """Поиск по сохранённым данным заявок не зависит от текущего справочника."""
    form = RegistryFiltersForm(params)
    if not form.is_valid():
        raise next(iter(form.errors.as_data().values()))[0]
    filters = form.cleaned_data
    org, status, q = filters["organization_id"], filters["status"], filters["q"]
    date_basis = filters["date_basis"] or "created"
    sort_order = filters["sort"] or "newest"
    since, until = filters["date_from"], filters["date_to"]
    offset = query_num(params, "offset", default=0, maximum=1_000_000)
    limit = query_num(params, "limit", default=30, maximum=100)
    if limit == 0:
        raise ValidationError("Лимит должен быть положительным")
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
        query = (
            Q(snapshot_organization_name__icontains=q)
            | Q(members__snapshot_full_name__icontains=q)
            | Q(members__snapshot_personnel_number__icontains=q)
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
    requests = list(qs.order_by(*ordering)[offset : offset + limit])
    ids = [r.pk for r in requests]
    member_counts = {
        row["request_id"]: row["total"]
        for row in RequestEmployee.objects.filter(request_id__in=ids)
        .values("request_id")
        .annotate(total=Count("pk"))
    }
    for row in requests:
        row.members_count = member_counts.get(row.pk, 0)
    return {
        "count": count,
        "offset": offset,
        "requested_offset": requested_offset,
        "limit": limit,
        "results": requests,
        "filters": {
            "organization_id": org,
            "status": status,
            "q": q,
            "date_basis": date_basis,
            "date_from": form.data["date_from"],
            "date_to": form.data["date_to"],
            "sort": sort_order,
        },
    }


def find_request(request_id, *, member_ids=None):
    # Один SQL-снимок не смешивает заголовок заявки и состав при параллельной записи.
    requests = Request.objects.filter(pk=request_id)
    relation = "members"
    if member_ids is not None:
        relation = "page_members"
        requests = requests.annotate(
            page_members=FilteredRelation(
                "members",
                condition=Q(members__pk__in=Subquery(member_ids)),
            )
        )
    header_fields = (
        "id",
        "organization_id",
        "snapshot_organization_name",
        "status",
        "version",
        "created_at",
        "historical_date",
        "completed_at",
        "created_by_id",
        "completed_by_id",
    )
    rows = list(
        requests.values(
            *header_fields,
            member_id=F(f"{relation}__id"),
            member_employee_id=F(f"{relation}__employee_id"),
            member_organization_id=F(f"{relation}__organization_id"),
            member_organization=F(f"{relation}__snapshot_organization_name"),
            member_name=F(f"{relation}__snapshot_full_name"),
            member_number=F(f"{relation}__snapshot_personnel_number"),
            member_position=F(f"{relation}__snapshot_position_name"),
            member_department=F(f"{relation}__snapshot_department_name"),
            assignment_id=F(f"{relation}__assignments__id"),
            item_id=F(f"{relation}__assignments__item_id"),
            item_code=F(f"{relation}__assignments__snapshot_item_code"),
            item_name=F(f"{relation}__assignments__snapshot_item_name"),
            item_category=F(f"{relation}__assignments__snapshot_item_category"),
            item_validity_days=F(f"{relation}__assignments__snapshot_validity_days"),
        ).order_by("member_id", "assignment_id")
    )
    if not rows:
        raise Request.DoesNotExist
    result = {field: rows[0][field] for field in header_fields}
    members = {}
    for row in rows:
        member_id = row["member_id"]
        if member_id is None:
            continue
        member = members.get(member_id)
        if member is None:
            member = {
                "id": member_id,
                "employee_id": row["member_employee_id"],
                "full_name": row["member_name"],
                "personnel_number": row["member_number"],
                "snapshot_organization_name": row["member_organization"],
                "organization_id": row["member_organization_id"],
                "position_name": row["member_position"],
                "department_name": row["member_department"],
                "assignments": [],
            }
            members[member_id] = member
        assignment_id = row["assignment_id"]
        if assignment_id is not None:
            member["assignments"].append(
                {
                    "id": assignment_id,
                    "item_id": row["item_id"],
                    "code": row["item_code"],
                    "name": row["item_name"],
                    "category": row["item_category"],
                    "validity_days": row["item_validity_days"],
                }
            )
    result["members"] = list(members.values())
    return result


def find_request_composition(request_id):
    """Читаем только поля редактора в одном снимке версии и состава."""
    rows = list(
        Request.objects.filter(pk=request_id)
        .values(
            "version",
            member_id=F("members__id"),
            employee_id=F("members__employee_id"),
            member_organization_id=F("members__organization_id"),
            full_name=F("members__snapshot_full_name"),
            personnel_number=F("members__snapshot_personnel_number"),
            organization_name=F("members__snapshot_organization_name"),
            position_name=F("members__snapshot_position_name"),
            department_name=F("members__snapshot_department_name"),
            item_id=F("members__assignments__item_id"),
            item_name=F("members__assignments__snapshot_item_name"),
            item_category=F("members__assignments__snapshot_item_category"),
            item_validity_days=F("members__assignments__snapshot_validity_days"),
        )
        .order_by("members__id", "members__assignments__id")
    )
    if not rows:
        raise Request.DoesNotExist

    result = {"version": rows[0]["version"], "members": []}
    members = {}
    for row in rows:
        member_id = row["member_id"]
        if member_id is None:
            continue
        member = members.get(member_id)
        if member is None:
            member = {
                "id": member_id,
                "employee_id": row["employee_id"],
                "organization_id": row["member_organization_id"],
                "full_name": row["full_name"],
                "personnel_number": row["personnel_number"],
                "snapshot_organization_name": row["organization_name"],
                "position_name": row["position_name"],
                "department_name": row["department_name"],
                "assignments": [],
            }
            members[member_id] = member
        if row["item_id"] is not None:
            member["assignments"].append(
                {
                    "item_id": row["item_id"],
                    "name": row["item_name"],
                    "category": row["item_category"],
                    "validity_days": row["item_validity_days"],
                }
            )
    result["members"] = list(members.values())
    return result


def find_request_page(request_id, page_number, *, page_size, can_change):
    status, version = Request.objects.values_list("status", "version").get(pk=request_id)
    if status != RequestStatus.DRAFT or not can_change:
        member_ids = (
            RequestEmployee.objects.filter(request_id=request_id).order_by("pk").values("pk")
        )
        page = Paginator(member_ids, page_size).get_page(page_number)
        # Нулевой срез Django исключает весь запрос. Оставляем соединение для пустой заявки.
        selected_ids = page.object_list if page.paginator.count else member_ids[:page_size]
        record = find_request(request_id, member_ids=selected_ids)
        if record["version"] == version:
            page.object_list = record["members"]
            return record, page
        # После смены версии считаем страницы по тому же снимку, что и состав.
    record = find_request(request_id)
    return record, Paginator(record["members"], page_size).get_page(page_number)


def find_events(params, request_id, *, default_limit=100):
    offset = query_num(params, "offset", default=0, maximum=1_000_000)
    limit = query_num(params, "limit", default=default_limit, maximum=100)
    if limit == 0:
        raise ValidationError("Лимит должен быть положительным")
    qs = WorkwearEvent.objects.filter(request_number=request_id)
    count = qs.count()
    if count == 0 and not Request.objects.filter(pk=request_id).exists():
        raise ObjectDoesNotExist("Неизвестная заявка")
    rows = qs.order_by("-occurred_at", "-pk")[offset : offset + limit]
    rows = list(rows)
    return {
        "results": rows,
        "count": count,
        "offset": offset,
        "limit": limit,
        "has_more": offset + len(rows) < count,
    }


def find_employee_history(request_id, employee_id):
    # История доступна до сохранения сотрудника; организацию проверяет сервер.
    req = Request.objects.get(pk=request_id)
    Employee.objects.get(pk=employee_id, organization_id=req.organization_id)
    rows = list(
        RequestEmployee.objects.filter(
            employee_id=employee_id,
            request__status__in=(RequestStatus.CLOSED, RequestStatus.HISTORICAL),
        )
        .exclude(request_id=request_id)
        .select_related("request")
        .prefetch_related("assignments")
        .annotate(
            _history_date=Case(
                When(
                    request__status=RequestStatus.HISTORICAL,
                    then=F("request__historical_date"),
                ),
                default=TruncDate("request__completed_at"),
                output_field=DateField(),
            )
        )
        .order_by("-_history_date", "-request__completed_at", "-request_id")[:100]
    )
    return [
        {
            "request_id": m.request_id,
            "status": m.request.status,
            "completed_at": m.request.completed_at,
            "historical_date": m.request.historical_date,
            "snapshot_organization_name": m.snapshot_organization_name,
            "full_name": m.snapshot_full_name,
            "personnel_number": m.snapshot_personnel_number,
            "department_name": m.snapshot_department_name,
            "items": [
                {
                    "id": a.item_id,
                    "name": a.snapshot_item_name,
                    "category": a.snapshot_item_category,
                    "code": a.snapshot_item_code,
                    "validity_days": a.snapshot_validity_days,
                }
                for a in m.assignments.all()
            ],
        }
        for m in rows
    ]
