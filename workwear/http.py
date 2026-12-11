"""Проверяем методы, сессию и CSRF. Ошибки БД не раскрываем в ответах."""

import json
from functools import wraps

from django.core.exceptions import (
    ObjectDoesNotExist,
    PermissionDenied,
    RequestDataTooBig,
    ValidationError,
)
from django.db import IntegrityError
from django.http import JsonResponse
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import csrf_protect

from . import services
from .limits import MAX_JSON_BYTES


def respond(data, status=200):
    return JsonResponse(data, status=status, json_dumps_params={"ensure_ascii": False})


def error(status, code, message):
    return respond({"error": {"code": code, "message": message}}, status)


def endpoint(*methods):
    """Проверяем метод, сессию и CSRF. Ошибки целостности возвращаем без подробностей SQL."""

    def decorate(view):
        @never_cache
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
                return error(
                    409,
                    "integrity_conflict",
                    "Не удалось выполнить действие из-за конфликта данных",
                )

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
    except ValueError, RecursionError:
        raise ValidationError("Некорректный JSON")
    if (
        not isinstance(obj, dict)
        or not set(fields).issubset(obj)
        or not set(obj).issubset(set(fields) | set(optional_fields))
    ):
        raise ValidationError("Неверный набор полей запроса")
    return obj


def positive_int(value, field):
    if (
        isinstance(value, bool)
        or not isinstance(value, int)
        or value <= 0
        or value > 9223372036854775807
    ):
        raise ValidationError(f"Поле {field} должно быть положительным целым числом")
    return value


def version(obj):
    return positive_int(obj["expected_version"], "expected_version")
