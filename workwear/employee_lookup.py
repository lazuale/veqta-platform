"""Поиск сотрудников по ФИО и табельному номеру без изменения данных."""

import re

from django.db.models import CharField, F, Func, Q, Value

from .models import Employee

_SEARCH_TRANSLATION_FROM = "АБВГДЕЁЖЗИЙКЛМНОПРСТУФХЦЧШЩЪЫЬЭЮЯABCDEFGHIJKLMNOPQRSTUVWXYZё–—"
_SEARCH_TRANSLATION_TO = "абвгдеежзийклмнопрстуфхцчшщъыьэюяabcdefghijklmnopqrstuvwxyzе--"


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
    """Для поиска приравниваем «ё» к «е» и тире к дефису."""
    return (
        re.sub(r"\s+", " ", str(value).strip())
        .casefold()
        .replace("ё", "е")
        .replace("–", "-")
        .replace("—", "-")
    )


def normalize_number(value):
    code = re.sub(r"[\s\-–—]+", "", str(value)).upper()
    return re.sub(r"^([А-ЯA-Z]{2})00(?=\d)", r"\1", code)


def normalized_full_name_expression():
    """Нормализовать ФИО в PostgreSQL так же, как normalize_name()."""
    return Func(
        F("full_name"),
        Value(_SEARCH_TRANSLATION_FROM),
        Value(_SEARCH_TRANSLATION_TO),
        function="translate",
        output_field=CharField(),
    )


def _lookup(line):
    """Разбираем полное ФИО, фамилию с инициалами или табельный номер."""
    text = str(line).strip()
    number = normalize_number(text)
    digits = re.sub(r"\D", "", number)
    is_number = bool(digits) and (
        not re.search(r"\s", text) or not re.search(r"[A-Za-zА-Яа-яЁё]", text)
    )
    if is_number:
        return {
            "text": text,
            "is_number": True,
            "number": number,
            "digits": digits,
        }

    raw_parts = normalize_name(text).split()
    surname = re.sub(r"[^a-zа-я-]", "", raw_parts[0]).strip("-") if raw_parts else ""
    name_parts = []
    for token in raw_parts[1:]:
        letters = re.findall(r"[a-zа-я]", token)
        if "." in token or len(letters) == 1:
            name_parts.extend(letters)
        elif letters:
            name_parts.append("".join(letters))
    return {
        "text": text,
        "is_number": False,
        "number": number,
        "name": normalize_name(text),
        "surname": surname,
        "name_parts": name_parts,
    }


def _candidate_condition(lookups):
    """Ограничиваем чтение сотрудниками, подходящими под введённые строки."""
    condition = None
    for item in lookups:
        if item["is_number"]:
            term = Q(personnel_number__iexact=item["text"]) | Q(
                personnel_number__iexact=item["number"]
            )
            digits = item["digits"]
            has_prefix = bool(re.search(r"[A-ZА-Я]", item["number"]))
            if len(digits) >= 4 or has_prefix:
                term |= Q(personnel_number__icontains=digits)
            if item["number"].isascii() and item["number"].isdecimal() and len(item["number"]) == 4:
                term |= Q(personnel_number__endswith=item["number"])
        else:
            term = Q(personnel_number__iexact=item["text"]) | Q(
                personnel_number__iexact=item["number"]
            )
            surname = item["surname"]
            if len(surname) >= 2:
                term |= Q(_normalized_full_name__contains=surname)
        condition = term if condition is None else condition | term
    return condition if condition is not None else Q(pk__in=[])


def _candidate_rows(
    lookups,
    *,
    organization_id=None,
    latest_id=None,
    exclude_latest_id=None,
    exclude_organization_id=None,
):
    """Читаем только найденных SQL-кандидатов, без перебора кадрового справочника."""
    if not lookups:
        return []
    queryset = Employee.objects.order_by()
    if any(not item["is_number"] for item in lookups):
        queryset = queryset.annotate(_normalized_full_name=normalized_full_name_expression())
    queryset = queryset.filter(_candidate_condition(lookups))
    if organization_id is not None:
        queryset = queryset.filter(organization_id=organization_id)
    if exclude_organization_id is not None:
        queryset = queryset.exclude(organization_id=exclude_organization_id)
    if latest_id is not None:
        queryset = queryset.filter(last_seen_import_id=latest_id)
    if exclude_latest_id is not None:
        queryset = queryset.exclude(last_seen_import_id=exclude_latest_id)
    return list(
        queryset.values(
            "id",
            "full_name",
            "personnel_number",
            "organization_id",
            "last_seen_import_id",
            "position_name",
            "department_name",
            organization_name=F("organization__name"),
        ).iterator(chunk_size=2000)
    )


def _matching_candidates(rows, item):
    if item["is_number"]:
        number = item["number"]
        exact = [row for row in rows if normalize_number(row["personnel_number"]) == number]
        if exact:
            return exact
        if number.isascii() and number.isdecimal() and len(number) == 4:
            return [
                row for row in rows if normalize_number(row["personnel_number"]).endswith(number)
            ]
        return []

    exact = [row for row in rows if normalize_name(row["full_name"]) == item["name"]]
    if exact:
        return exact

    matches = []
    for row in rows:
        parts = normalize_name(row["full_name"]).split()
        if not parts or item["surname"] not in parts[0]:
            continue
        if not item["name_parts"]:
            matches.append(row)
            continue
        if len(parts) < len(item["name_parts"]) + 1:
            continue
        if all(
            parts[index + 1].startswith(value) for index, value in enumerate(item["name_parts"])
        ):
            matches.append(row)
    if matches:
        return matches
    return [row for row in rows if normalize_number(row["personnel_number"]) == item["number"]]


def resolve_many(*, lines, organization_id, latest, already):
    """Сопоставляем строки только с SQL-кандидатами нужной организации."""
    if latest is None:
        return [
            {
                "input": line.strip(),
                "status": "import_unavailable",
                "candidates": [],
                "candidate_count": 0,
            }
            for line in lines
        ]

    lookups = [_lookup(line) for line in lines]
    current_rows = _candidate_rows(
        lookups,
        organization_id=organization_id,
        latest_id=latest.pk,
    )
    current_matches = [_matching_candidates(current_rows, item) for item in lookups]

    states = [None] * len(lookups)
    used_ids = set()
    ambiguous_ids = set()
    unresolved_indices = []
    for index, candidates in enumerate(current_matches):
        if len(candidates) > 1:
            states[index] = "ambiguous"
            ambiguous_ids.update(row["id"] for row in candidates)
        elif len(candidates) == 1:
            employee_id = candidates[0]["id"]
            states[index] = (
                "included"
                if employee_id in already
                else "duplicate"
                if employee_id in used_ids
                else "matched"
            )
            used_ids.add(employee_id)
        else:
            unresolved_indices.append(index)

    previous_matches = {}
    if unresolved_indices:
        unresolved_lookups = [lookups[index] for index in unresolved_indices]
        previous_rows = _candidate_rows(
            unresolved_lookups,
            organization_id=organization_id,
            exclude_latest_id=latest.pk,
        )
        previous_matches = {
            index: _matching_candidates(previous_rows, lookups[index])
            for index in unresolved_indices
        }

    foreign_indices = [index for index in unresolved_indices if not previous_matches.get(index)]
    foreign_matches = {}
    if foreign_indices:
        foreign_lookups = [lookups[index] for index in foreign_indices]
        foreign_rows = _candidate_rows(
            foreign_lookups,
            exclude_organization_id=organization_id,
        )
        foreign_matches = {
            index: _matching_candidates(foreign_rows, lookups[index]) for index in foreign_indices
        }

    for index in unresolved_indices:
        if previous_matches.get(index):
            states[index] = "outdated"
        elif foreign_matches.get(index):
            states[index] = "other_organization"
        else:
            states[index] = "not_found"

    candidate_order = {}
    if ambiguous_ids:
        ordered_ids = (
            Employee.objects.filter(pk__in=ambiguous_ids)
            .order_by(
                "full_name",
                "pk",
            )
            .values_list("pk", flat=True)
        )
        candidate_order = {
            employee_id: position for position, employee_id in enumerate(ordered_ids)
        }

    results = []
    for item, state, candidates in zip(lookups, states, current_matches):
        if len(candidates) > 1:
            candidates.sort(key=lambda row: candidate_order[row["id"]])
        selected = []
        for candidate in candidates[:10]:
            data = candidate.copy()
            del data["last_seen_import_id"]
            data["is_current"] = True
            selected.append(data)
        results.append(
            {
                "input": item["text"],
                "status": state,
                "candidates": selected,
                "candidate_count": len(candidates),
            }
        )
    return results
