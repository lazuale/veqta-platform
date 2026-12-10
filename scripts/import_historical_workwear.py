"""Одноразовый атомарный импорт исторических заявок Workwear."""

from __future__ import annotations

import argparse
import csv
import hashlib
import io
import json
import os
import unicodedata
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path

SOURCE_SHA256 = "13fda0d91d7a04ff2c993e10d3d52e8c46506e52f8ef832706fb538dbc600e7e"
CATALOG_SHA256 = "ec33ed9f0d8b2fb0c36ab2a5db830c11e9f99846cfe584668de696f65ca17f84"

ROSTER = {
    "source_export_date": date(2026, 12, 2),
    "source_row_count": 9635,
    "employee_count": 9635,
    "employees_sha256": "3d8d7e997997d6878ddf0897d292e490b58a7f489451dd21005426c479fb1277",
    "positions_sha256": "755170e298df5303be8904e1a3c72a7bafe3c1c48e6c058191f03ae20d5cf9c8",
    "units_sha256": "20a88f1ec7d1bf3365a87dbca3e3885ea1e42aa99c2b314feae45ef9c07e52e1",
}

EXPECTED = {
    "source_rows": 22914,
    "duplicate_rows": 1,
    "unique_assignments": 22913,
    "unique_employees": 5612,
    "requests": 181,
    "memberships": 7198,
    "max_members_per_request": 830,
    "max_assignments_per_request": 3320,
    "first_date": date(2026, 1, 1),
    "last_date": date(2026, 11, 29),
}

SOURCE_HEADERS = ("Табельный номер", "Спец. Одежда", "Дата заявки")
CATALOG_HEADERS = ("code", "name", "category", "validity_days", "sort_order", "is_active")
ITEM_ALIASES = {"каска": "HELMET_PROTECTIVE"}
EVENT_TYPE = "historical_imported"
ACTOR_USERNAME = "historical_import"


class ImportRejected(RuntimeError):
    """Источник или целевая база не соответствуют утверждённому контракту."""


@dataclass(frozen=True)
class SourceRow:
    personnel_number: str
    item_label: str
    request_date: date
    duplicate: bool


@dataclass(frozen=True)
class ParsedSource:
    filename: str
    sha256: str
    rows: tuple[SourceRow, ...]
    duplicate_count: int


@dataclass(frozen=True)
class CatalogRow:
    code: str
    name: str
    category: str
    validity_days: int
    sort_order: int
    is_active: bool


@dataclass
class RequestGroup:
    organization_id: int
    request_date: date
    members: set[int] = field(default_factory=set)
    assignments: set[tuple[int, int]] = field(default_factory=set)
    source_rows: int = 0
    duplicate_rows: int = 0


@dataclass
class ImportPlan:
    source: ParsedSource
    catalog_sha256: str
    roster: object
    groups: tuple[RequestGroup, ...]
    organizations: dict[int, object]
    batch_sha256: str
    summary: dict


def _text(value: str) -> str:
    return unicodedata.normalize("NFC", value or "").strip()


def normalize_name(value: str) -> str:
    return " ".join(_text(value).split()).casefold()


def parse_date(value: str) -> date:
    value = _text(value)
    for pattern in ("%d.%m.%Y", "%Y-%m-%d"):
        try:
            return datetime.strptime(value, pattern).date()
        except ValueError:
            pass
    raise ImportRejected("В источнике найдена дата в неподдерживаемом формате")


def parse_source_text(text: str, *, filename: str = "source.csv", sha256: str = "") -> ParsedSource:
    reader = csv.DictReader(io.StringIO(text), delimiter=";")
    if tuple(reader.fieldnames or ()) != SOURCE_HEADERS:
        raise ImportRejected("Заголовок исторического CSV не соответствует контракту")

    seen: set[tuple[str, str, str]] = set()
    rows: list[SourceRow] = []
    duplicates = 0

    for line, row in enumerate(reader, 2):
        if None in row or any(value is None for value in row.values()):
            raise ImportRejected(f"Некорректное число столбцов в строке {line}")

        number = _text(row["Табельный номер"])
        label = _text(row["Спец. Одежда"])
        if not number or not label:
            raise ImportRejected(f"Пустое обязательное значение в строке {line}")

        request_date = parse_date(row["Дата заявки"])
        key = tuple(row[name] for name in SOURCE_HEADERS)
        duplicate = key in seen
        if duplicate:
            duplicates += 1
        else:
            seen.add(key)

        rows.append(SourceRow(number, label, request_date, duplicate))

    return ParsedSource(filename, sha256, tuple(rows), duplicates)


def read_source(path: Path) -> ParsedSource:
    if not path.is_file() or path.is_symlink():
        raise ImportRejected("Файл исторических заявок отсутствует или является ссылкой")
    raw = path.read_bytes()
    digest = hashlib.sha256(raw).hexdigest()
    if digest != SOURCE_SHA256:
        raise ImportRejected("SHA-256 исторического источника не совпадает с утверждённым")
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError as error:
        raise ImportRejected("Исторический CSV должен быть в UTF-8") from error
    return parse_source_text(text, filename=path.name, sha256=digest)


def parse_catalog_text(text: str) -> dict[str, CatalogRow]:
    reader = csv.DictReader(io.StringIO(text), delimiter=";")
    if tuple(reader.fieldnames or ()) != CATALOG_HEADERS:
        raise ImportRejected("Заголовок каталога СИЗ не соответствует контракту")

    result: dict[str, CatalogRow] = {}
    for line, row in enumerate(reader, 2):
        if None in row or any(value is None for value in row.values()):
            raise ImportRejected(f"Некорректное число столбцов каталога в строке {line}")

        code = _text(row["code"])
        name = _text(row["name"])
        category = _text(row["category"])
        if not code or not name or not category or code in result:
            raise ImportRejected(f"Пустой или повторяющийся код каталога в строке {line}")

        try:
            validity_days = int(row["validity_days"])
            sort_order = int(row["sort_order"])
        except (TypeError, ValueError) as error:
            raise ImportRejected(f"Некорректное число в строке каталога {line}") from error

        active_value = _text(row["is_active"])
        if active_value not in {"0", "1"} or validity_days < 1 or sort_order < 0:
            raise ImportRejected(f"Некорректные значения каталога в строке {line}")

        result[code] = CatalogRow(
            code,
            name,
            category,
            validity_days,
            sort_order,
            active_value == "1",
        )

    if len(result) != 12 or not all(item.is_active for item in result.values()):
        raise ImportRejected("Ожидается ровно 12 активных позиций каталога СИЗ")
    if "HELMET_PROTECTIVE" not in result:
        raise ImportRejected("В каталоге отсутствует HELMET_PROTECTIVE")
    return result


def read_catalog(path: Path) -> tuple[dict[str, CatalogRow], str]:
    if not path.is_file() or path.is_symlink():
        raise ImportRejected("Файл каталога отсутствует или является ссылкой")
    raw = path.read_bytes()
    digest = hashlib.sha256(raw).hexdigest()
    if digest != CATALOG_SHA256:
        raise ImportRejected("SHA-256 каталога не совпадает с утверждённым")
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError as error:
        raise ImportRejected("Каталог должен быть в UTF-8") from error
    return parse_catalog_text(text), digest


def resolve_item_code(label: str, catalog: dict[str, CatalogRow]) -> str:
    normalized = normalize_name(label)
    alias = ITEM_ALIASES.get(normalized)
    if alias:
        if alias not in catalog:
            raise ImportRejected("Целевая позиция для утверждённого соответствия отсутствует")
        return alias

    matches = [code for code, item in catalog.items() if normalize_name(item.name) == normalized]
    if len(matches) != 1:
        raise ImportRejected("Наименование СИЗ не имеет единственного точного соответствия")
    return matches[0]


def build_plan(source, catalog, catalog_sha256, roster, employees, items_by_code) -> ImportPlan:
    if len(employees) != ROSTER["employee_count"]:
        raise ImportRejected("Число сотрудников текущей выгрузки не совпадает с утверждённым")

    employees_by_number: dict[str, list[object]] = defaultdict(list)
    for employee in employees:
        number = _text(employee.personnel_number)
        if not number:
            raise ImportRejected("В текущем справочнике найден пустой табельный номер")
        employees_by_number[number].append(employee)

    source_numbers = {row.personnel_number for row in source.rows}
    source_item_labels = {normalize_name(row.item_label) for row in source.rows}
    if len(source_item_labels) != 12:
        raise ImportRejected("Ожидается ровно 12 наименований СИЗ в историческом источнике")
    missing = {number for number in source_numbers if not employees_by_number.get(number)}
    ambiguous = {
        number for number in source_numbers if len(employees_by_number.get(number, ())) > 1
    }
    if missing or ambiguous:
        raise ImportRejected(
            f"Сопоставление сотрудников не прошло: отсутствует {len(missing)}, "
            f"неоднозначных {len(ambiguous)}"
        )

    if set(items_by_code) != set(catalog):
        raise ImportRejected("Состав каталога в базе отличается от проверенного CSV")
    for code, expected in catalog.items():
        actual = items_by_code[code]
        actual_values = (
            actual.name,
            actual.category,
            actual.validity_days,
            actual.sort_order,
            actual.is_active,
        )
        expected_values = (
            expected.name,
            expected.category,
            expected.validity_days,
            expected.sort_order,
            expected.is_active,
        )
        if actual_values != expected_values:
            raise ImportRejected(f"Позиция каталога {code} в базе отличается от источника")

    groups_by_key: dict[tuple[int, date], RequestGroup] = {}
    organizations: dict[int, object] = {}
    mapped_codes: set[str] = set()

    for row in source.rows:
        employee = employees_by_number[row.personnel_number][0]
        if employee.organization_id is None or employee.organization.external_id is None:
            raise ImportRejected("У сотрудника исторической заявки не определена организация 1С")

        code = resolve_item_code(row.item_label, catalog)
        item = items_by_code[code]
        mapped_codes.add(code)

        key = (employee.organization_id, row.request_date)
        group = groups_by_key.setdefault(
            key,
            RequestGroup(employee.organization_id, row.request_date),
        )
        organizations[employee.organization_id] = employee.organization
        group.source_rows += 1

        assignment_key = (employee.pk, item.pk)
        if row.duplicate:
            if assignment_key not in group.assignments:
                raise ImportRejected("Повторная строка источника не совпала с исходным назначением")
            group.duplicate_rows += 1
            continue

        if assignment_key in group.assignments:
            raise ImportRejected("Разные строки источника сводятся к одному назначению")
        group.members.add(employee.pk)
        group.assignments.add(assignment_key)

    groups = tuple(
        sorted(
            groups_by_key.values(),
            key=lambda group: (group.request_date, group.organization_id),
        )
    )
    unique_employees = {employee_id for group in groups for employee_id in group.members}
    memberships = sum(len(group.members) for group in groups)
    assignments = sum(len(group.assignments) for group in groups)
    max_members = max((len(group.members) for group in groups), default=0)
    max_assignments = max((len(group.assignments) for group in groups), default=0)
    max_items_per_employee = max(
        (
            max(Counter(employee_id for employee_id, _ in group.assignments).values(), default=0)
            for group in groups
        ),
        default=0,
    )

    dates = [row.request_date for row in source.rows]
    organization_groups = Counter(group.organization_id for group in groups)

    actual = {
        "source_rows": len(source.rows),
        "duplicate_rows": source.duplicate_count,
        "unique_assignments": assignments,
        "unique_employees": len(unique_employees),
        "requests": len(groups),
        "memberships": memberships,
        "max_members_per_request": max_members,
        "max_assignments_per_request": max_assignments,
        "first_date": min(dates) if dates else None,
        "last_date": max(dates) if dates else None,
    }
    if actual != EXPECTED:
        raise ImportRejected(
            "Контрольные показатели исторического источника не совпали: "
            + json.dumps({key: str(value) for key, value in actual.items()}, ensure_ascii=False)
        )
    if len(mapped_codes) != 12:
        raise ImportRejected("Не все 12 позиций каталога представлены в историческом источнике")

    identity = {
        "source_sha256": source.sha256,
        "catalog_sha256": catalog_sha256,
        "source_export_date": roster.source_export_date.isoformat(),
        "employees_sha256": roster.employees_sha256,
        "positions_sha256": roster.positions_sha256,
        "units_sha256": roster.units_sha256,
    }
    batch_sha256 = hashlib.sha256(
        json.dumps(identity, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()

    summary = {
        **{key: str(value) if isinstance(value, date) else value for key, value in actual.items()},
        "mapped_item_codes": len(mapped_codes),
        "organizations": [
            {
                "external_id": organizations[org_id].external_id,
                "name": organizations[org_id].source_name or organizations[org_id].name,
                "requests": count,
            }
            for org_id, count in sorted(organization_groups.items())
        ],
        "max_items_per_employee_in_request": max_items_per_employee,
        "batch_sha256": batch_sha256,
    }
    return ImportPlan(
        source,
        catalog_sha256,
        roster,
        groups,
        organizations,
        batch_sha256,
        summary,
    )


def _load_plan(source_path, catalog_path):
    from workwear.models import Employee, EmployeeImport, WorkwearItem

    source = read_source(source_path)
    catalog, catalog_sha = read_catalog(catalog_path)
    roster = EmployeeImport.objects.order_by("-accepted_at", "-pk").first()
    if roster is None:
        raise ImportRejected("В базе нет принятой кадровой выгрузки")

    for field_name, expected in ROSTER.items():
        actual = getattr(roster, field_name)
        if actual != expected:
            raise ImportRejected(
                f"Кадровая выгрузка не соответствует утверждённому полю {field_name}"
            )

    employees = list(
        Employee.objects.filter(last_seen_import=roster).select_related("organization")
    )
    if len({employee.personnel_number for employee in employees}) != len(employees):
        raise ImportRejected("В текущем кадровом справочнике повторяются табельные номера")

    items = {item.code: item for item in WorkwearItem.objects.all()}
    plan = build_plan(source, catalog, catalog_sha, roster, employees, items)
    return plan


def _already_imported(plan):
    from workwear.models import Request, RequestStatus, WorkwearEvent

    historical_ids = set(
        Request.objects.filter(status=RequestStatus.HISTORICAL).values_list("pk", flat=True)
    )
    matching_events = WorkwearEvent.objects.filter(
        event_type=EVENT_TYPE,
        details__batch_sha256=plan.batch_sha256,
    )
    other_events = WorkwearEvent.objects.filter(event_type=EVENT_TYPE).exclude(
        details__batch_sha256=plan.batch_sha256,
    )

    if other_events.exists():
        raise ImportRejected("В базе уже есть исторические импорты с другим контрольным хешем")

    if matching_events.exists():
        event_ids = set(matching_events.values_list("request_number", flat=True))
        expected_ids = len(plan.groups)
        if (
            matching_events.count() == expected_ids
            and len(historical_ids) == expected_ids
            and event_ids == historical_ids
        ):
            return True
        raise ImportRejected("Найдена неполная или несогласованная предыдущая загрузка")

    if historical_ids:
        raise ImportRejected("В базе уже есть исторические заявки без подтверждённого импорта")
    return False


def _ensure_import_actor():
    from django.contrib.auth import get_user_model

    user_model = get_user_model()
    actor = user_model.objects.filter(username=ACTOR_USERNAME).first()
    if actor is None:
        actor = user_model(
            username=ACTOR_USERNAME,
            is_active=False,
            is_staff=False,
            is_superuser=False,
        )
        actor.set_unusable_password()
        actor.save()
    elif actor.is_active or actor.is_staff or actor.is_superuser or actor.has_usable_password():
        raise ImportRejected("Служебная учётная запись исторического импорта настроена небезопасно")
    return actor


def _apply_plan(plan, source_path, catalog_path):
    from django.db import connection, transaction

    from workwear.models import (
        Organization,
        Request,
        RequestAssignment,
        RequestEmployee,
        RequestStatus,
        WorkwearEvent,
        WorkwearItem,
    )

    with transaction.atomic():
        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_advisory_xact_lock(1448171348, 2)")
            cursor.execute("SELECT pg_advisory_xact_lock_shared(1448171348, 1)")

        locked_items = list(WorkwearItem.objects.select_for_update().all())
        items_by_code = {item.code: item for item in locked_items}
        if len(items_by_code) != 12:
            raise ImportRejected("Каталог изменился перед импортом")

        locked_orgs = list(
            Organization.objects.select_for_update().filter(pk__in=plan.organizations.keys())
        )
        if len(locked_orgs) != len(plan.organizations):
            raise ImportRejected("Организация исторической заявки отсутствует")

        # Повторно строим план под блокировками: кадровый снимок и каталог не должны измениться.
        current_plan = _load_plan(source_path, catalog_path)
        if current_plan.batch_sha256 != plan.batch_sha256:
            raise ImportRejected("Исходные данные или кадровый снимок изменились после проверки")

        if _already_imported(current_plan):
            return {"mode": "ALREADY_IMPORTED", **current_plan.summary}

        actor = _ensure_import_actor()
        previous_flags = {org.pk: org.requests_enabled for org in locked_orgs}

        for organization in locked_orgs:
            organization.requests_enabled = True
        Organization.objects.bulk_update(locked_orgs, ["requests_enabled"])

        for group in current_plan.groups:
            request = Request.objects.create(
                organization_id=group.organization_id,
                created_by=actor,
                snapshot_organization_name="",
            )

            RequestEmployee.objects.bulk_create(
                [
                    RequestEmployee(
                        request_id=request.pk,
                        employee_id=employee_id,
                        organization_id=group.organization_id,
                        snapshot_full_name="",
                        snapshot_personnel_number="",
                        snapshot_organization_name="",
                        snapshot_position_name="",
                        snapshot_department_name="",
                    )
                    for employee_id in sorted(group.members)
                ],
                batch_size=500,
            )
            member_ids = dict(
                RequestEmployee.objects.filter(request_id=request.pk).values_list(
                    "employee_id", "pk"
                )
            )
            if set(member_ids) != group.members:
                raise ImportRejected("Не удалось создать полный состав исторической заявки")

            RequestAssignment.objects.bulk_create(
                [
                    RequestAssignment(
                        request_employee_id=member_ids[employee_id],
                        item_id=item_id,
                        snapshot_item_code="",
                        snapshot_item_name="",
                        snapshot_item_category="",
                        snapshot_validity_days=1,
                    )
                    for employee_id, item_id in sorted(group.assignments)
                ],
                batch_size=1000,
            )

            Request.objects.filter(pk=request.pk).update(
                status=RequestStatus.HISTORICAL,
                historical_date=group.request_date,
                version=2,
            )

            organization = current_plan.organizations[group.organization_id]
            WorkwearEvent.objects.create(
                request_number=request.pk,
                event_type=EVENT_TYPE,
                actor=actor,
                actor_username=actor.get_username(),
                details={
                    "source_file": current_plan.source.filename,
                    "source_sha256": current_plan.source.sha256,
                    "catalog_file": catalog_path.name,
                    "catalog_sha256": current_plan.catalog_sha256,
                    "batch_sha256": current_plan.batch_sha256,
                    "employee_import_id": current_plan.roster.pk,
                    "source_export_date": current_plan.roster.source_export_date.isoformat(),
                    "employees_sha256": current_plan.roster.employees_sha256,
                    "positions_sha256": current_plan.roster.positions_sha256,
                    "units_sha256": current_plan.roster.units_sha256,
                    "historical_date": group.request_date.isoformat(),
                    "organization_external_id": organization.external_id,
                    "organization_source_name": organization.source_name,
                    "source_rows": group.source_rows,
                    "duplicate_rows": group.duplicate_rows,
                    "members": len(group.members),
                    "assignments": len(group.assignments),
                },
            )

        for organization in locked_orgs:
            organization.requests_enabled = previous_flags[organization.pk]
        Organization.objects.bulk_update(locked_orgs, ["requests_enabled"])

        historical = Request.objects.filter(status=RequestStatus.HISTORICAL)
        if historical.count() != len(current_plan.groups):
            raise ImportRejected("Контрольное число исторических заявок не совпало")
        if (
            RequestEmployee.objects.filter(request__status=RequestStatus.HISTORICAL).count()
            != EXPECTED["memberships"]
        ):
            raise ImportRejected("Контрольное число участников исторических заявок не совпало")
        if (
            RequestAssignment.objects.filter(
                request_employee__request__status=RequestStatus.HISTORICAL
            ).count()
            != EXPECTED["unique_assignments"]
        ):
            raise ImportRejected("Контрольное число назначений исторических заявок не совпало")
        if WorkwearEvent.objects.filter(
            event_type=EVENT_TYPE,
            details__batch_sha256=current_plan.batch_sha256,
        ).count() != len(current_plan.groups):
            raise ImportRejected("Не все исторические заявки получили запись аудита")
        if (
            historical.filter(historical_date__isnull=True).exists()
            or historical.filter(completed_at__isnull=False).exists()
            or historical.filter(completed_by__isnull=False).exists()
        ):
            raise ImportRejected("Нарушены ограничения исторического состояния")

        if RequestEmployee.objects.filter(
            request__status=RequestStatus.HISTORICAL,
            assignments__isnull=True,
        ).exists():
            raise ImportRejected("В исторической заявке обнаружен сотрудник без назначения")

        restored_orgs = Organization.objects.in_bulk(previous_flags)
        if any(
            restored_orgs[org_id].requests_enabled != enabled
            for org_id, enabled in previous_flags.items()
        ):
            raise ImportRejected("Не удалось восстановить исходные разрешения организаций")

        return {"mode": "APPLY", **current_plan.summary}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", required=True, type=Path)
    parser.add_argument("--catalog", required=True, type=Path)
    parser.add_argument(
        "--apply", action="store_true", help="Записать проверенные исторические заявки"
    )
    args = parser.parse_args(argv)

    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.migration")
    import django

    django.setup()

    from django.conf import settings
    from django.db import connection

    from config.database import database_role, verify_connection

    if settings.VEQTA_ENV not in {"dev", "prod"}:
        raise SystemExit("STOP: импорт разрешён только в DEV или PROD")
    runtime = database_role(settings.VEQTA_ENV)
    verify_connection(
        connection,
        settings.DATABASES["default"]["NAME"],
        f"{runtime}_migrator",
    )

    plan = _load_plan(args.source, args.catalog)
    already = _already_imported(plan)
    if already:
        print(
            json.dumps(
                {
                    "mode": "ALREADY_IMPORTED",
                    "database": settings.DATABASES["default"]["NAME"],
                    **plan.summary,
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0

    if not args.apply:
        print(
            json.dumps(
                {
                    "mode": "DRY_RUN",
                    "database": settings.DATABASES["default"]["NAME"],
                    "writes": False,
                    **plan.summary,
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0

    result = _apply_plan(plan, args.source, args.catalog)
    print(
        json.dumps(
            {"database": settings.DATABASES["default"]["NAME"], **result},
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except ImportRejected as error:
        raise SystemExit(f"STOP: {error}")
