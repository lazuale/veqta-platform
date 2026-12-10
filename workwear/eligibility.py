"""Новое включение требует последней принятой выгрузки и совпадения организации. Старые участники сохраняются при обновлении справочника."""

from django.core.exceptions import ValidationError

from .models import EmployeeImport


def latest_import():
    return EmployeeImport.objects.order_by("-accepted_at", "-pk").first()


def require_current(employee, *, organization_id, latest=None):
    """Вызывающий сервис удерживает блокировку импорта на время проверки."""
    # Сервис передаёт данные из своей транзакции.
    # Отсутствие выгрузки не требует повторного чтения БД.
    if latest is None:
        raise ValidationError("Нет успешно принятой выгрузки сотрудников 1С")
    if employee.organization_id != organization_id:
        raise ValidationError("Организация сотрудника не совпадает с организацией заявки")
    if employee.last_seen_import_id != latest.pk:
        raise ValidationError("Сотрудник отсутствует в последней принятой выгрузке 1С")
