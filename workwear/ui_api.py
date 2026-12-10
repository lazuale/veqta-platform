"""API интерфейса использует общие сервисы для записи и предупреждений. Читать заявки могут аналитики всех организаций."""

from django.core.exceptions import ValidationError
from django.utils import timezone

from .eligibility import latest_import
from .employee_queries import find_employees, resolve_employees
from .http import endpoint, payload, positive_int, require_permission, respond, version
from .limits import (
    MAX_ITEMS_PER_MEMBER,
    MAX_JSON_BYTES,
    MAX_REPEAT_PAIRS,
    MAX_REQUEST_MEMBERS,
    MAX_SYNC_JSON_BYTES,
)
from .models import Organization, WorkwearItem
from .queries import find_employee_history, find_events, find_requests
from .repeats import scan_request_repeats
from .services import save_draft


@endpoint("GET")
def metadata(request):
    """Дата приёма выгрузки не подтверждает период исходных данных."""
    require_permission(request, "view_request")
    latest = latest_import()
    items = []
    if request.user.has_perm("workwear.view_workwearitem"):
        items = [
            {
                "id": item.pk,
                "code": item.code,
                "name": item.name,
                "category": item.category,
                "validity_days": item.validity_days,
                "is_active": item.is_active,
            }
            for item in WorkwearItem.objects.all().order_by("sort_order", "pk")
        ]
    return respond(
        {
            "organizations": [
                {"value": org.pk, "label": org.name}
                for org in Organization.objects.filter(requests_enabled=True)
            ],
            "registry_organizations": [
                {"value": org.pk, "label": org.name} for org in Organization.objects.all()
            ],
            "items": items,
            "import": {
                "accepted_at": latest.accepted_at.isoformat() if latest else None,
                "employee_count": latest.employee_count if latest else None,
                # Дата приёма не подтверждает период выгрузки.
                "source_export_date": latest.source_export_date.isoformat() if latest else None,
            },
            "limits": {
                "request_members": MAX_REQUEST_MEMBERS,
                "items_per_member": MAX_ITEMS_PER_MEMBER,
                "repeat_pairs": MAX_REPEAT_PAIRS,
                "json_bytes": MAX_JSON_BYTES,
                "sync_bytes": MAX_SYNC_JSON_BYTES,
            },
            "permissions": {
                key: request.user.has_perm("workwear." + key)
                for key in (
                    "view_request",
                    "add_request",
                    "change_request",
                    "delete_request",
                    "reopen_request",
                    "view_employee",
                    "view_workwearitem",
                    "view_workwearevent",
                )
            },
        }
    )


@endpoint("GET")
def registry(request):
    """Поиск по сохранённым данным заявок не зависит от текущего справочника."""
    require_permission(request, "view_request")
    page = find_requests(request.GET)
    return respond(
        {
            "count": page["count"],
            "offset": page["offset"],
            "limit": page["limit"],
            "results": [
                {
                    "id": row.pk,
                    "organization_id": row.organization_id,
                    "snapshot_organization_name": row.snapshot_organization_name,
                    "status": row.status,
                    "version": row.version,
                    "created_at": row.created_at.isoformat(),
                    "historical_date": row.historical_date.isoformat()
                    if row.historical_date
                    else None,
                    "completed_at": row.completed_at.isoformat() if row.completed_at else None,
                    "members_count": row.members_count,
                }
                for row in page["results"]
            ],
        }
    )


@endpoint("GET")
def employees(request):
    require_permission(request, "view_employee")
    return respond(find_employees(request.GET))


@endpoint("POST")
def resolve(request):
    require_permission(request, "view_employee")
    obj = payload(
        request, "organization_id", "lines", optional_fields=("request_id", "present_employee_ids")
    )
    obj["organization_id"] = positive_int(obj["organization_id"], "organization_id")
    if "request_id" in obj:
        require_permission(request, "view_request")
        obj["request_id"] = positive_int(obj["request_id"], "request_id")
    return respond(resolve_employees(obj))


@endpoint("GET")
def events(request, request_id):
    """События удалённого черновика остаются доступны в истории."""
    require_permission(request, "view_request")
    require_permission(request, "view_workwearevent")
    page = find_events(request.GET, request_id)
    page["results"] = [
        {
            "id": row.pk,
            "event_type": row.event_type,
            "occurred_at": row.occurred_at.isoformat(),
            "actor_username": row.actor_username,
            "details": row.details,
        }
        for row in page["results"]
    ]
    return respond(page)


@endpoint("GET")
def employee_history(request, request_id, employee_id):
    """Историю сотрудника можно посмотреть до сохранения его в заявке."""
    require_permission(request, "view_request")
    require_permission(request, "view_workwearevent")
    rows = find_employee_history(request_id, employee_id)
    for row in rows:
        row["completed_at"] = row["completed_at"].isoformat()
    return respond({"results": rows, "limit": 100})


@endpoint("POST")
def sync_request(request, request_id):
    obj = payload(request, "members", "expected_version", "finish", max_bytes=MAX_SYNC_JSON_BYTES)
    result = save_draft(
        request_id=request_id,
        actor=request.user,
        expected_version=version(obj),
        members=obj["members"],
        finish=obj["finish"],
    )
    return respond(
        {
            "request_id": result.request_id,
            "version": result.version,
            "changed": result.changed,
            "completion": result.completion,
        }
    )


@endpoint("POST")
def repeat_scan(request, request_id):
    """Для локальных назначений используем тот же расчёт повторов."""
    require_permission(request, "view_request")
    require_permission(request, "view_employee")
    obj = payload(request, "pairs")
    pairs = obj["pairs"]
    if not isinstance(pairs, list) or len(pairs) > MAX_REPEAT_PAIRS:
        raise ValidationError("Слишком много позиций для проверки")
    normalized = []
    for pair in pairs:
        if not isinstance(pair, dict) or set(pair) != {"employee_id", "item_id"}:
            raise ValidationError("Некорректная пара для проверки")
        normalized.append(
            (
                positive_int(pair["employee_id"], "employee_id"),
                positive_int(pair["item_id"], "item_id"),
            )
        )
    wanted = set(normalized)
    if len(wanted) != len(normalized):
        raise ValidationError("Дублирующиеся пары")
    reference_date = timezone.localdate()
    warnings = scan_request_repeats(request_id, pairs=wanted, as_of_date=reference_date)
    return respond(
        {
            "as_of_date": reference_date.isoformat(),
            "warnings": [
                {
                    "employee_id": employee_id,
                    "item_id": item_id,
                    "previous_request_id": warning.previous_request_id,
                    "previous_request_date": warning.previous_request_date.isoformat(),
                    "remaining_days": warning.remaining_days,
                    "validity_days": warning.validity_days,
                }
                for (employee_id, item_id), warning in sorted(warnings.items())
            ],
        }
    )
