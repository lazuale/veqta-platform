"""Выборки справочников Workwear для HTML и JSON."""

from .models import Organization, WorkwearItem


def find_organizations():
    """Вернуть организации для фильтров сохранённых заявок."""
    return list(Organization.objects.all())


def find_request_enabled_organizations():
    """Вернуть организации, которым разрешено создавать новые заявки."""
    return list(Organization.objects.filter(requests_enabled=True))


def find_workwear_catalog(*, include_code=False):
    """Вернуть полный каталог, включая неактивные позиции и их текущие атрибуты."""
    fields = ("id", "name", "category", "validity_days", "is_active")
    if include_code:
        fields = ("id", "code", "name", "category", "validity_days", "is_active")
    return list(WorkwearItem.objects.order_by("sort_order", "pk").values(*fields))
