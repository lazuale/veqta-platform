"""Проверка и публикация исторического реестра выдачи СИЗ."""

import csv
from collections import defaultdict
from datetime import date, datetime, time
import hashlib
import io
import json
import os
from pathlib import Path

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.core.management.base import BaseCommand, CommandError
from django.db import IntegrityError, transaction
from django.utils import timezone

from config.database import require_target
from workwear.ingest_lock import lock_for_acceptance, lock_for_membership
from workwear.limits import MAX_ITEMS_PER_MEMBER, MAX_REQUEST_MEMBERS, WRITE_BATCH_SIZE
from workwear.models import (
    Employee, EmployeeImport, Organization, Request, RequestAssignment,
    RequestEmployee, RequestStatus, WorkwearEvent, WorkwearItem,
)


ORGANIZATIONS = {
    "АЛ": "81a86e44-87c5-11ef-ae86-005056010b51",
    "АВ": "025ce436-86dd-11ef-ae86-005056010b51",
    "УК": "ea4dc22d-6dfb-11f0-ae9d-005056010b51",
}
ITEM_CODES = {
    "Костюм летний": "SUIT_SUMMER",
    "Костюм зимний": "SUIT_WINTER",
    "Костюм специальный": "SUIT_SPECIAL",
    "Обувь летняя": "SHOES_SUMMER",
    "Обувь зимняя": "SHOES_WINTER",
    "Обувь специальная": "SHOES_SPECIAL",
    "Сапоги резиновые": "BOOTS_RUBBER",
    "Жилет сигнальный": "VEST_SIGNAL",
    "Плащ влагозащитный": "RAINCOAT",
    "Головной убор летний": "HEADWEAR_SUMMER",
    "Головной убор зимний": "HEADWEAR_WINTER",
    "Каска": "HELMET_PROTECTIVE",
}
FIELDS = ("Табельный номер", "Спец. Одежда", "Дата заявки")


def read_source(path):
    """Проверяем CSV, сохраняем полный табельный номер и убираем только точные дубли."""
    source = Path(path)
    if source.is_symlink() or not source.is_file() or not 0 < source.stat().st_size <= 32 * 1024 * 1024:
        raise CommandError("Источник должен быть обычным непустым CSV-файлом размером не более 32 МБ")
    raw = source.read_bytes()
    digest = hashlib.sha256(raw).hexdigest()
    rows, seen, duplicates = [], set(), 0

    try:
        reader = csv.DictReader(io.StringIO(raw.decode("utf-8-sig"), newline=""), delimiter=";", strict=True)
        if tuple(reader.fieldnames or ()) != FIELDS:
            raise CommandError("Ожидаются ровно три столбца: " + "; ".join(FIELDS))
        for line, row in enumerate(reader, start=2):
            if line > 100001:
                raise CommandError("В источнике больше 100 000 строк")
            if None in row or any(value is None for value in row.values()):
                raise CommandError(f"Строка {line}: неверное количество столбцов")
            number = (row["Табельный номер"] or "").strip()
            name = (row["Спец. Одежда"] or "").strip()
            raw_date = (row["Дата заявки"] or "").strip()
            if not number or len(number) > 64 or not name or not raw_date:
                raise CommandError(f"Строка {line}: пустое или недопустимое значение")
            prefix = number[:2]
            if prefix not in ORGANIZATIONS:
                raise CommandError(f"Строка {line}: неизвестный префикс табельного номера {number!r}")
            if name not in ITEM_CODES:
                raise CommandError(f"Строка {line}: неизвестная позиция СИЗ {name!r}")
            try:
                request_date = date.fromisoformat(raw_date)
            except ValueError as exc:
                raise CommandError(f"Строка {line}: дата должна иметь формат YYYY-MM-DD") from exc
            if request_date > timezone.localdate():
                raise CommandError(f"Строка {line}: дата находится в будущем")
            key = (number, ITEM_CODES[name], request_date)
            if key in seen:
                duplicates += 1
                continue
            seen.add(key)
            rows.append({
                "source_line": line, "personnel_number": number, "prefix": prefix,
                "organization_external_id": ORGANIZATIONS[prefix], "source_item_name": name,
                "item_code": ITEM_CODES[name], "source_date": request_date,
            })
    except (UnicodeDecodeError, csv.Error) as exc:
        raise CommandError(f"Ошибка чтения CSV: {exc}") from exc

    if not rows:
        raise CommandError("В источнике нет строк для импорта")
    canonical = "\n".join(
        "\x1f".join((number, code, request_date.isoformat()))
        for number, code, request_date in sorted(seen)
    ).encode("utf-8")
    return rows, line - 1, duplicates, digest, hashlib.sha256(canonical).hexdigest()


def build_plan(rows, source_count, duplicates, digest, normalized_digest, manual_review_numbers):
    """Сверяем организации, каталог и полные табельные номера без приблизительного поиска."""
    organizations = {
        org.external_id: org for org in Organization.objects.filter(
            external_id__in=set(ORGANIZATIONS.values())
        ).order_by("pk")
    }
    items = {
        item.code: item for item in WorkwearItem.objects.filter(
            code__in=set(ITEM_CODES.values())
        ).order_by("pk")
    }
    latest = EmployeeImport.objects.order_by("-accepted_at", "-pk").first()
    numbers = {row["personnel_number"] for row in rows}
    by_org_number, by_number = defaultdict(list), defaultdict(list)
    for employee in Employee.objects.filter(
        personnel_number__in=numbers
    ).select_related("organization").order_by("organization_id", "personnel_number", "pk"):
        by_org_number[(employee.organization_id, employee.personnel_number)].append(employee)
        by_number[employee.personnel_number].append(employee)

    exceptions, resolved = [], []
    for row in rows:
        reasons = []
        organization = organizations.get(row["organization_external_id"])
        if organization is None:
            reasons.append("organization_not_found")
        elif not organization.requests_enabled:
            reasons.append("organization_requests_disabled")
        item = items.get(row["item_code"])
        if item is None:
            reasons.append("catalog_item_not_found")
        elif not item.is_active:
            reasons.append("catalog_item_inactive")

        candidates = by_org_number.get((organization.pk, row["personnel_number"]), []) if organization else []
        if row["personnel_number"] in manual_review_numbers:
            reasons.append("manual_review_required")
        elif len(candidates) > 1:
            reasons.append("ambiguous_personnel_number")
        elif not candidates:
            candidates = by_number.get(row["personnel_number"], [])
            reasons.append("other_organization" if candidates else "employee_not_found")
        elif latest is None or candidates[0].last_seen_import_id != latest.pk:
            reasons.append("employee_not_in_latest_import")

        if reasons:
            exceptions.append({
                "source_line": row["source_line"],
                "personnel_number": row["personnel_number"],
                "item": row["source_item_name"],
                "date": row["source_date"].isoformat(),
                "organization_prefix": row["prefix"],
                "reason": ";".join(reasons),
                "candidates": " | ".join(
                    f"{person.pk}: {person.full_name} ({person.organization.name})"
                    for person in candidates
                ),
            })
        else:
            resolved.append({**row, "organization": organization, "employee": candidates[0], "item": item})

    groups = defaultdict(list)
    planned_groups = defaultdict(set)
    for row in rows:
        planned_groups[(row["organization_external_id"], row["source_date"])].add(row["personnel_number"])
    for row in resolved:
        groups[(row["organization"].pk, row["source_date"])].append(row)

    planned_sizes = [len(value) for value in planned_groups.values()]
    resolved_sizes = [len({row["employee"].pk for row in value}) for value in groups.values()]
    member_items = defaultdict(set)
    for row in rows:
        member_items[(row["organization_external_id"], row["source_date"], row["personnel_number"])].add(row["item_code"])
    too_many_members = sum(size > MAX_REQUEST_MEMBERS for size in planned_sizes)
    too_many_items = sum(len(value) > MAX_ITEMS_PER_MEMBER for value in member_items.values())
    if too_many_members or too_many_items:
        exceptions.append({
            "source_line": "", "personnel_number": "", "item": "", "date": "",
            "organization_prefix": "",
            "reason": f"request_limits_exceeded:members={too_many_members};items={too_many_items}",
            "candidates": "",
        })

    organizations_summary = {}
    for prefix, external_id in ORGANIZATIONS.items():
        subset = [row for row in rows if row["organization_external_id"] == external_id]
        organizations_summary[prefix] = {
            "source_rows": len(subset),
            "unique_employees": len({row["personnel_number"] for row in subset}),
            "requests": len({row["source_date"] for row in subset}),
        }
    items_summary = defaultdict(int)
    for row in rows:
        items_summary[row["source_item_name"]] += 1

    report = {
        "mode": "DRY_RUN",
        "database": "veqta_dev",
        "source_sha256": digest,
        "normalized_sha256": normalized_digest,
        "latest_employee_import_id": latest.pk if latest else None,
        "source_rows": source_count,
        "duplicate_rows_removed": duplicates,
        "unique_assignments": len(rows),
        "unique_source_employees": len(numbers),
        "planned_requests": len(planned_groups),
        "planned_memberships": sum(planned_sizes),
        "resolved_requests": len(groups),
        "resolved_memberships": sum(resolved_sizes),
        "resolved_assignments": len(resolved),
        "max_source_employees_in_request": max(planned_sizes, default=0),
        "max_resolved_employees_in_request": max(resolved_sizes, default=0),
        "organizations": organizations_summary,
        "items": dict(sorted(items_summary.items())),
        "exceptions": len(exceptions),
        "ready": not exceptions,
    }
    return {"groups": groups, "exceptions": exceptions, "report": report}


def _local_midnight(value):
    """Дата источника хранится как местная полночь, без выдуманного времени."""
    return timezone.make_aware(datetime.combine(value, time.min), timezone.get_current_timezone())


def _legacy_actor():
    """Создаём отдельную неактивную техническую учётную запись без прав входа."""
    user_model = get_user_model()
    actor, created = user_model.objects.get_or_create(
        **{user_model.USERNAME_FIELD: "legacy"},
        defaults={"is_active": False, "is_staff": False, "is_superuser": False},
    )
    if actor.is_active or actor.is_staff or actor.is_superuser:
        raise CommandError("Учётная запись legacy должна быть неактивной и без административных прав")
    if created or actor.has_usable_password():
        actor.set_unusable_password()
        actor.save(update_fields=["password"])
    return actor


@transaction.atomic
def publish(plan, *, source_sha256, normalized_sha256, source_count, duplicate_count, status):
    """Публикуем весь реестр одной транзакцией через Django ORM и защитные триггеры БД."""
    imported_hashes = set(WorkwearEvent.objects.filter(
        event_type="created", details__source="legacy_import",
    ).values_list("details__normalized_sha256", flat=True))
    if normalized_sha256 in imported_hashes:
        raise CommandError("Этот набор уже импортирован; повторная публикация запрещена")
    if imported_hashes:
        raise CommandError("В DEV уже есть другой исторический импорт; автоматическая повторная публикация запрещена")
    if plan["exceptions"]:
        raise CommandError("Есть неразрешённые строки. Публикация запрещена")

    actor = _legacy_actor()
    request_count = member_count = assignment_count = 0
    for (organization_id, request_date), rows in sorted(
        plan["groups"].items(), key=lambda entry: (entry[0][1], entry[0][0])
    ):
        organization = rows[0]["organization"]
        created_at = _local_midnight(request_date)
        completed_at = created_at if status == RequestStatus.CLOSED else None
        request = Request(
            organization=organization,
            snapshot_organization_name=organization.name,
            status=RequestStatus.DRAFT,
            version=1,
            created_at=created_at,
            completed_at=None,
            created_by=actor,
            completed_by=None,
        )
        request.full_clean(validate_unique=False)
        # raw=True отключает auto_now_add: Django иначе подменит дату источника текущим временем.
        # Запись выполняется через ORM; защитные триггеры PostgreSQL срабатывают штатно.
        request.save_base(raw=True, force_insert=True)

        employees = {row["employee"].pk: row["employee"] for row in rows}
        members = RequestEmployee.objects.bulk_create([
            RequestEmployee(
                request_id=request.pk, employee_id=employee.pk,
                organization_id=organization_id,
            )
            for employee in employees.values()
        ], batch_size=WRITE_BATCH_SIZE)
        member_by_employee = {member.employee_id: member for member in members}
        if len(member_by_employee) != len(employees):
            raise CommandError("После записи состава заявки число сотрудников не совпало")

        assignments = RequestAssignment.objects.bulk_create([
            RequestAssignment(
                request_employee_id=member_by_employee[row["employee"].pk].pk,
                item_id=row["item"].pk,
            )
            for row in rows
        ], batch_size=WRITE_BATCH_SIZE)
        if len(assignments) != len(rows):
            raise CommandError("После записи назначений число строк не совпало")

        if status == RequestStatus.CLOSED:
            updated = Request.objects.filter(pk=request.pk).update(
                status=RequestStatus.CLOSED, version=2,
                completed_at=completed_at, completed_by=actor,
            )
            if updated != 1:
                raise CommandError("Не удалось завершить историческую заявку")

        details = {
            "source": "legacy_import",
            "source_sha256": source_sha256,
            "normalized_sha256": normalized_sha256,
            "source_request_date": request_date.isoformat(),
            "source_rows": len(rows),
            "members": len(members),
            "assignments": len(assignments),
            "duplicate_rows_removed": duplicate_count,
            "source_total_rows": source_count,
        }
        events = [WorkwearEvent(
            request_number=request.pk, event_type="created", occurred_at=created_at,
            actor=actor, actor_username="legacy", details=details,
        )]
        if status == RequestStatus.CLOSED:
            events.append(WorkwearEvent(
                request_number=request.pk, event_type="completed", occurred_at=completed_at,
                actor=actor, actor_username="legacy",
                details={
                    **details,
                    "final_members": len(members),
                    "final_assignments": len(assignments),
                    "completion_date_source": "request_date",
                },
            ))
        WorkwearEvent.objects.bulk_create(events, batch_size=WRITE_BATCH_SIZE)
        request_count += 1
        member_count += len(members)
        assignment_count += len(assignments)

    return {
        "created_requests": request_count,
        "created_memberships": member_count,
        "created_assignments": assignment_count,
        "status": status,
    }


class Command(BaseCommand):
    help = "Проверить или импортировать исторический реестр выдачи СИЗ в DEV"

    def add_arguments(self, parser):
        parser.add_argument("--environment", required=True, choices=["dev"])
        parser.add_argument("--database-name", required=True)
        parser.add_argument("source")
        parser.add_argument("--apply", action="store_true")
        parser.add_argument("--expected-sha256")
        parser.add_argument("--manual-review-number", action="append", required=True,
                            help="Полный табельный номер, который нельзя сопоставлять автоматически; повторите для каждого номера")
        parser.add_argument("--status", choices=["draft", "closed"])
        parser.add_argument("--completed-date-from-request-date", action="store_true")
        parser.add_argument("--exceptions-file", default="/var/tmp/veqta-workwear-legacy-exceptions.csv")
        parser.add_argument("--report-file", default="/var/tmp/veqta-workwear-legacy-report.json")

    def handle(self, *args, **options):
        require_target(options["environment"], options["database_name"])
        manual_review_numbers = set()
        for value in options["manual_review_number"]:
            number = value.strip()
            if not number or len(number) > 64 or number[:2] not in ORGANIZATIONS:
                raise CommandError("Передайте полный табельный номер с известным префиксом")
            manual_review_numbers.add(number)

        rows, source_count, duplicates, digest, normalized_digest = read_source(options["source"])
        if options["apply"]:
            if options["expected_sha256"] != digest:
                raise CommandError("SHA-256 источника не совпадает с подтверждённым DRY_RUN")
            if options["status"] is None:
                raise CommandError("Для публикации явно укажите --status draft или --status closed")
            if options["status"] == "closed" and not options["completed_date_from_request_date"]:
                raise CommandError(
                    "Для закрытых заявок подтвердите дату завершения: --completed-date-from-request-date"
                )
            if options["status"] == "draft" and options["completed_date_from_request_date"]:
                raise CommandError("Для черновиков нельзя задавать дату завершения")

        lock = lock_for_acceptance if options["apply"] else lock_for_membership
        try:
            with transaction.atomic():
                lock()
                plan = build_plan(
                    rows, source_count, duplicates, digest, normalized_digest,
                    manual_review_numbers,
                )
                if options["apply"]:
                    result = publish(
                        plan, source_sha256=digest, normalized_sha256=normalized_digest,
                        source_count=source_count, duplicate_count=duplicates, status=options["status"],
                    )
                    plan["report"]["mode"] = "APPLY"
                    plan["report"]["publication"] = result
                else:
                    imported_hashes = set(WorkwearEvent.objects.filter(
                        event_type="created", details__source="legacy_import",
                    ).values_list("details__normalized_sha256", flat=True))
                    already = normalized_digest in imported_hashes
                    plan["report"]["already_imported"] = already
                    plan["report"]["legacy_import_exists"] = bool(imported_hashes)
                    if imported_hashes:
                        plan["report"]["ready"] = False
        except (IntegrityError, ValidationError) as exc:
            raise CommandError(f"Транзакция отменена: {exc}") from exc

        report_path = Path(options["report_file"])
        exceptions_path = Path(options["exceptions_file"])
        for output_path in (report_path, exceptions_path):
            output_path.parent.mkdir(parents=True, exist_ok=True)
            if output_path.is_symlink():
                raise CommandError("Файл отчёта не должен быть символической ссылкой")

        flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0)
        report_fd = os.open(report_path, flags, 0o600)
        os.fchmod(report_fd, 0o600)
        with os.fdopen(report_fd, "w", encoding="utf-8") as stream:
            stream.write(json.dumps(plan["report"], ensure_ascii=False, indent=2) + "\n")

        exceptions_fd = os.open(exceptions_path, flags, 0o600)
        os.fchmod(exceptions_fd, 0o600)
        with os.fdopen(exceptions_fd, "w", encoding="utf-8-sig", newline="") as stream:
            writer = csv.DictWriter(
                stream,
                fieldnames=(
                    "source_line", "personnel_number", "item", "date",
                    "organization_prefix", "reason", "candidates",
                ),
                delimiter=";",
            )
            writer.writeheader()
            writer.writerows(plan["exceptions"])
        self.stdout.write(json.dumps(plan["report"], ensure_ascii=False, indent=2))
        self.stdout.write(f"Отчёт: {report_path}")
        self.stdout.write(f"Строки для ручной проверки: {exceptions_path}")
