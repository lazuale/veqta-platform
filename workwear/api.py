"""Проверяем методы, сессию и CSRF. Ошибки БД не раскрываем в ответах."""
import json
from functools import wraps

from django.core.exceptions import ObjectDoesNotExist, PermissionDenied, RequestDataTooBig, ValidationError
from django.db import IntegrityError
from django.http import JsonResponse
from django.middleware.csrf import get_token
from django.views.decorators.csrf import csrf_protect

from . import services
from .models import Organization, Request

from .limits import MAX_JSON_BYTES


def respond(data, status=200):
    return JsonResponse(data, status=status, json_dumps_params={"ensure_ascii": False})


def error(status, code, message):
    return respond({"error": {"code": code, "message": message}}, status)


def endpoint(*methods):
    """Проверяем метод, сессию и CSRF. Ошибки целостности возвращаем без подробностей SQL."""
    def decorate(view):
        @csrf_protect
        @wraps(view)
        def wrapped(request, *args, **kwargs):
            if request.method not in methods:
                result = error(405, "method_not_allowed", "Метод не поддерживается")
                result["Allow"] = ", ".join(methods)
                return result
            if not request.user.is_authenticated or not request.user.is_active:
                return error(401, "unauthorized", "Необходим вход в систему")
            try:
                return view(request, *args, **kwargs)
            except services.WorkwearConflict:
                return error(409, "stale_version", "Заявка была изменена. Обновите данные")
            except RequestDataTooBig:
                return error(413, "payload_too_large", "Слишком большой запрос")
            except PermissionDenied:
                return error(403, "forbidden", "Недостаточно прав")
            except ValidationError as exc:
                return error(400, "validation_error", "; ".join(exc.messages))
            except ObjectDoesNotExist:
                return error(404, "not_found", "Объект не найден")
            except IntegrityError:
                # Не раскрываем SQL и имена ограничений в ответе.
                return error(409, "integrity_conflict", "Не удалось выполнить действие из-за конфликта данных")
        return wrapped
    return decorate


def require_permission(request, codename):
    if not request.user.has_perm("workwear." + codename):
        raise PermissionDenied


def _reject_json_constant(value):
    raise ValueError("JSON не поддерживает NaN и бесконечность")


def payload(request, *fields, optional_fields=(), max_bytes=MAX_JSON_BYTES):
    """Принимаем только JSON заданного размера и с разрешёнными полями."""
    if request.content_type != "application/json":
        raise ValidationError("Ожидается Content-Type: application/json")
    try:
        content_length = int(request.META.get("CONTENT_LENGTH", "0") or "0")
    except ValueError:
        raise ValidationError("Некорректная длина запроса")
    if content_length > max_bytes:
        raise RequestDataTooBig
    raw = request.body
    if len(raw) > max_bytes:
        raise RequestDataTooBig
    try:
        obj = json.loads(raw.decode("utf-8"), parse_constant=_reject_json_constant)
    except (ValueError, RecursionError):
        raise ValidationError("Некорректный JSON")
    if (not isinstance(obj, dict)
            or not set(fields).issubset(obj)
            or not set(obj).issubset(set(fields) | set(optional_fields))):
        raise ValidationError("Неверный набор полей запроса")
    return obj


def positive_int(value, field):
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0 or value > 9223372036854775807:
        raise ValidationError(f"Поле {field} должно быть положительным целым числом")
    return value


def query_organization_id(value):
    """Организацию определяем по ID, а не по названию."""
    if not value or not value.isascii() or not value.isdecimal() or len(value) > 19:
        raise ValidationError("Недопустимая организация")
    number = int(value)
    if number <= 0 or number > 9223372036854775807 or not Organization.objects.filter(pk=number).exists():
        raise ValidationError("Недопустимая организация")
    return number


def version(obj):
    return positive_int(obj["expected_version"], "expected_version")


def as_request(req):
    return {
        "id": req.pk, "organization_id": req.organization_id, "snapshot_organization_name": req.snapshot_organization_name,
        "status": req.status, "version": req.version,
        "created_at": req.created_at.isoformat(),
        "historical_date": req.historical_date.isoformat() if req.historical_date else None,
        "completed_at": req.completed_at.isoformat() if req.completed_at else None,
        "created_by_id": req.created_by_id,
        "completed_by_id": req.completed_by_id,
    }


@endpoint("GET")
def session(request):
    return respond({"csrf_token": get_token(request), "username": request.user.get_username()})


@endpoint("POST")
def request_collection(request):
    obj = payload(request, "organization_id")
    req = services.create_request(organization_id=positive_int(obj["organization_id"], "organization_id"), actor=request.user)
    return respond({"request": as_request(req)}, 201)


@endpoint("GET", "DELETE")
def request_detail(request, request_id):
    if request.method == "DELETE":
        obj = payload(request, "expected_version")
        services.delete_draft(request_id=request_id, actor=request.user, expected_version=version(obj))
        return respond({"deleted": True})
    require_permission(request, "view_request")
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
        "created_at": header["created_at"].isoformat(),
        "historical_date": header["historical_date"].isoformat() if header["historical_date"] else None,
        "completed_at": header["completed_at"].isoformat() if header["completed_at"] else None,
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
    return respond({"request": result})


@endpoint("POST")
def reopen(request, request_id):
    obj = payload(request, "expected_version", optional_fields=("reason",))
    req = services.reopen_request(
        request_id=request_id,
        actor=request.user,
        expected_version=version(obj),
        reason=obj.get("reason", ""),
    )
    return respond({"request": as_request(req)})
