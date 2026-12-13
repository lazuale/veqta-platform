"""Нормализация и проверка параметров выборок Workwear."""

from django import forms
from django.core.exceptions import ValidationError

from .models import Organization, RequestStatus
from .validators import validate_text


def query_organization_id(value):
    """Организацию определяем по ID, сохранённому в ссылке."""
    if not value or not value.isascii() or not value.isdecimal() or len(value) > 19:
        raise ValidationError("Недопустимая организация")
    number = int(value)
    if (
        number <= 0
        or number > 9223372036854775807
        or not Organization.objects.filter(pk=number).exists()
    ):
        raise ValidationError("Недопустимая организация")
    return number


class RegistryFiltersForm(forms.Form):
    organization_id = forms.CharField(
        required=False,
        max_length=19,
        error_messages={"max_length": "Слишком длинный параметр organization_id"},
    )
    status = forms.ChoiceField(
        required=False,
        choices=RequestStatus.choices,
        error_messages={"invalid_choice": "Недопустимый статус"},
    )
    q = forms.CharField(
        required=False,
        max_length=120,
        validators=[validate_text],
        error_messages={"max_length": "Слишком длинный параметр q"},
    )
    date_basis = forms.ChoiceField(
        required=False,
        choices=(("created", "Дата заявки"), ("completed", "Дата завершения")),
        error_messages={"invalid_choice": "Недопустимый вид даты"},
    )
    date_from = forms.DateField(
        required=False,
        input_formats=["%Y-%m-%d"],
        error_messages={"invalid": "Дата должна иметь формат YYYY-MM-DD"},
    )
    date_to = forms.DateField(
        required=False,
        input_formats=["%Y-%m-%d"],
        error_messages={"invalid": "Дата должна иметь формат YYYY-MM-DD"},
    )
    sort = forms.ChoiceField(
        required=False,
        choices=(("newest", "Сначала новые"), ("oldest", "Сначала старые")),
        error_messages={"invalid_choice": "Недопустимый порядок сортировки"},
    )

    def __init__(self, params):
        super().__init__({field: params.get(field, "").strip() for field in self.base_fields})

    def clean_organization_id(self):
        value = self.cleaned_data["organization_id"]
        return query_organization_id(value) if value else ""

    def clean(self):
        cleaned = super().clean()
        since, until = cleaned.get("date_from"), cleaned.get("date_to")
        # strptime допускает однозначные день и месяц. В ссылках сохраняем YYYY-MM-DD.
        for field in ("date_from", "date_to"):
            value = cleaned.get(field)
            if value and value.isoformat() != self.data[field]:
                raise ValidationError("Дата должна иметь формат YYYY-MM-DD")
        if since and until and since > until:
            raise ValidationError("Начало периода позже окончания")
        return cleaned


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
