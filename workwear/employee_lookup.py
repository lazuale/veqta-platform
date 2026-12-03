"""Поиск по ФИО и номеру 1С не меняет данные. Ключ сотрудника — GUID, а не совпадение имени."""
import re

from django.db.models import F
from .models import Employee


def employee_data(employee, latest_id=None):
    return {
        "id": employee.pk,
        "full_name": employee.full_name,
        "personnel_number": employee.personnel_number,
        "position_name": employee.position_name,
        "department_name": employee.department_name,
        "organization_name": employee.organization.name,
        "organization_id": employee.organization_id,
        "is_current": latest_id is not None and employee.last_seen_import_id == latest_id,
    }


def normalize_name(value):
    """Для поиска приравниваем «ё» к «е», не меняя сохранённое ФИО."""
    return re.sub(r"\s+", " ", str(value).strip()).casefold().replace("ё", "е")


def normalize_number(value):
    code = re.sub(r"[\s\-–—]+", "", str(value)).upper()
    return re.sub(r"^([А-ЯA-Z]{2})00(?=\d)", r"\1", code)


def resolve_many(*, lines, organization_id, latest, already):
    """Неоднозначные совпадения помечаем отдельно. Перед добавлением сотрудника сервис повторно проверяет его данные."""
    if latest is None:
        return [
            {"input": line.strip(), "status": "import_unavailable",
             "candidates": [], "candidate_count": 0}
            for line in lines
        ]

    lookups = [(text, normalize_name(text), normalize_number(text)) for text in map(str.strip, lines)]
    name_map = {name: [] for _, name, _ in lookups}
    number_map = {number: [] for _, _, number in lookups}
    suffix_map = {number: [] for number in number_map
                  if len(number) == 4 and number.isascii() and number.isdecimal()}
    # Читаем словари без создания ORM-объекта сотрудника и связанной организации.
    # Порядок модели и единый снимок SQL сохраняют порядок и состав кандидатов.
    # Снимаем сортировку модели: для поиска она не нужна и заставляет БД сортировать весь справочник.
    queryset = Employee.objects.order_by().values(
        "id", "full_name", "personnel_number", "organization_id",
        "last_seen_import_id", "position_name", "department_name",
        organization_name=F("organization__name"),
    )
    # Сохраняем только совпадения со строками запроса. Для статуса «Другая организация»
    # проверяем весь справочник, включая сотрудников предыдущих выгрузок.
    for employee in queryset.iterator(chunk_size=2000):
        name = normalize_name(employee["full_name"])
        if name in name_map:
            name_map[name].append(employee)
        number = normalize_number(employee["personnel_number"])
        if number in number_map:
            number_map[number].append(employee)
        suffix = number[-4:]
        if suffix in suffix_map:
            suffix_map[suffix].append(employee)

    used_ids = set()
    ambiguous_ids = set()
    pending = []
    for text, name, number in lookups:
        candidates = name_map[name] or number_map[number] or suffix_map.get(number, [])
        relevant = [x for x in candidates if x["organization_id"] == organization_id]
        current = [x for x in relevant if x["last_seen_import_id"] == latest.pk]
        if len(current) > 1:
            state = "ambiguous"
            ambiguous_ids.update(x["id"] for x in current)
        elif len(current) == 1:
            employee_id = current[0]["id"]
            state = ("included" if employee_id in already else
                     "duplicate" if employee_id in used_ids else "matched")
            used_ids.add(employee_id)
        elif relevant:
            state = "outdated"
        elif candidates:
            state = "other_organization"
        else:
            state = "not_found"
        pending.append({
            "input": text,
            "status": state,
            "current": current,
            "candidate_count": len(current),
        })

    # Сортируем только неоднозначные совпадения, сохраняя порядок и локаль PostgreSQL.
    candidate_order = {}
    if ambiguous_ids:
        ordered_ids = Employee.objects.filter(pk__in=ambiguous_ids).order_by(
            "full_name", "pk",
        ).values_list("pk", flat=True)
        candidate_order = {employee_id: index for index, employee_id in enumerate(ordered_ids)}

    results = []
    for entry in pending:
        current = entry.pop("current")
        if len(current) > 1:
            current.sort(key=lambda item: candidate_order[item["id"]])
        selected = []
        for candidate in current[:10]:
            data = candidate.copy()
            del data["last_seen_import_id"]
            data["is_current"] = True
            selected.append(data)
        results.append({
            "input": entry["input"],
            "status": entry["status"],
            "candidates": selected,
            "candidate_count": entry["candidate_count"],
        })
    return results
