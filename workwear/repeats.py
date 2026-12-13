"""Предупреждаем о повторной выдаче, но не запрещаем её."""

from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime

from django.core.exceptions import ValidationError
from django.db.models import Case, DateField, F, Q, When
from django.db.models.functions import TruncDate
from django.utils import timezone

from .limits import MAX_REPEAT_PAIRS
from .models import Employee, Request, RequestAssignment, RequestStatus, WorkwearItem


@dataclass(frozen=True)
class RepeatWarning:
    previous_request_id: int
    previous_request_date: date
    elapsed_days: int
    validity_days: int
    remaining_days: int


def scan_request_repeats(request_id, *, pairs, as_of_date):
    """Проверяем назначения сотрудников организации заявки."""
    organization_id = Request.objects.values_list("organization_id", flat=True).get(pk=request_id)
    employee_ids = {employee_id for employee_id, _ in pairs}
    count = Employee.objects.filter(pk__in=employee_ids, organization_id=organization_id).count()
    if count != len(employee_ids):
        raise ValidationError("Недопустимая организация сотрудника")
    return scan_repeats(pairs=pairs, as_of_date=as_of_date, exclude_request_id=request_id)


def scan_repeats(*, pairs, as_of_date=None, exclude_request_id=None):
    """Считаем закрытые и исторические назначения по исходной дате выдачи."""
    reference = as_of_date if as_of_date is not None else timezone.localdate()
    if isinstance(reference, datetime) or not isinstance(reference, date):
        raise ValidationError("Неверная дата проверки повторов")

    wanted = set(pairs)
    if not wanted:
        return {}
    if len(wanted) > MAX_REPEAT_PAIRS or any(
        not isinstance(pair, tuple)
        or len(pair) != 2
        or any(type(pk) is not int or pk <= 0 for pk in pair)
        for pair in wanted
    ):
        raise ValidationError("Некорректные пары для проверки повторов")

    items = {item for _, item in wanted}
    known_items = set(
        WorkwearItem.objects.filter(pk__in=items).order_by().values_list("pk", flat=True)
    )
    if known_items != items:
        raise ValidationError("Неизвестная позиция спецодежды")

    # Объединяем позиции с одинаковым набором сотрудников. Плотная матрица
    # остаётся одним условием IN, разреженная не выбирает посторонние пары.
    by_item = defaultdict(list)
    for employee_id, item_id in sorted(wanted):
        by_item[item_id].append(employee_id)
    by_people = defaultdict(list)
    for item_id, employee_ids in by_item.items():
        by_people[tuple(employee_ids)].append(item_id)
    pair_filter = Q()
    for employee_ids, item_ids in by_people.items():
        pair_filter |= Q(request_employee__employee_id__in=employee_ids, item_id__in=item_ids)
    history = RequestAssignment.objects.filter(
        pair_filter,
        request_employee__request__status__in=(
            RequestStatus.CLOSED,
            RequestStatus.HISTORICAL,
        ),
    ).annotate(
        _request_date=Case(
            When(
                request_employee__request__status=RequestStatus.HISTORICAL,
                then=F("request_employee__request__historical_date"),
            ),
            default=TruncDate("request_employee__request__completed_at"),
            output_field=DateField(),
        )
    )
    if exclude_request_id is not None:
        history = history.exclude(request_employee__request_id=exclude_request_id)
    # Будущая дата не должна скрывать более раннее назначение.
    history = history.filter(_request_date__lte=reference)
    # DISTINCT ON оставляет последнее назначение для каждой пары.
    history = (
        history.order_by(
            "request_employee__employee_id",
            "item_id",
            "-_request_date",
            "-pk",
        )
        .distinct("request_employee__employee_id", "item_id")
        .values_list(
            "request_employee__employee_id",
            "item_id",
            "request_employee__request_id",
            "_request_date",
            "snapshot_validity_days",
        )
    )
    warnings = {}
    for employee_id, item_id, request_id, request_date, validity in history.iterator(
        chunk_size=1000
    ):
        key = (employee_id, item_id)
        elapsed = (reference - request_date).days
        if elapsed < validity:
            warnings[key] = RepeatWarning(
                previous_request_id=request_id,
                previous_request_date=request_date,
                elapsed_days=elapsed,
                validity_days=validity,
                remaining_days=validity - elapsed,
            )
    return warnings
