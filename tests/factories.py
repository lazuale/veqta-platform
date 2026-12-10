"""Минимальные тестовые записи для выполнения настоящих операций Django и PostgreSQL."""

import secrets
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.db import connection
from django.db.models import F
from django.utils import timezone

from workwear.models import (
    Employee,
    EmployeeImport,
    Organization,
    Request,
    RequestAssignment,
    RequestEmployee,
    RequestStatus,
    WorkwearItem,
)


def make_user(*, administrator=True):
    return get_user_model().objects.create_user(
        username=f"test_{secrets.token_hex(6)}",
        is_staff=administrator,
        is_superuser=administrator,
    )


def make_import(*, employee_count=2, accepted_at=None, source_export_date=None):
    if type(employee_count) is not int or employee_count < 1:
        raise ValueError("В снимке должен быть хотя бы один сотрудник")
    values = {
        "employees_sha256": secrets.token_hex(32),
        "positions_sha256": secrets.token_hex(32),
        "units_sha256": secrets.token_hex(32),
        "source_row_count": employee_count,
        "employee_count": employee_count,
        "source_export_date": source_export_date or timezone.localdate(),
    }
    if accepted_at is not None:
        values["accepted_at"] = accepted_at
    return EmployeeImport.objects.create(**values)


def make_organization(name="Тестовая организация А", *, enabled=True, external_id=None):
    return Organization.objects.get_or_create(
        name=name,
        defaults={
            "external_id": external_id or str(uuid4()),
            "requests_enabled": enabled,
        },
    )[0]


def make_employees(snapshot, count=2, organization=None):
    organization = organization or make_organization()
    return Employee.objects.bulk_create(
        [
            Employee(
                employee_guid=uuid4(),
                personnel_number=f"TEST-{i:05d}",
                full_name=f"Тестовый сотрудник {i:05d}",
                organization=organization,
                last_seen_import=snapshot,
            )
            for i in range(count)
        ]
    )


def make_items(count=2):
    return WorkwearItem.objects.bulk_create(
        [
            WorkwearItem(
                code=f"TEST-{i:02d}",
                name=f"Тестовая позиция {i:02d}",
                category="Тестовая категория",
                validity_days=365 if i % 2 == 0 else 730,
                sort_order=i,
            )
            for i in range(count)
        ]
    )


def make_historical_request(*, employee, item, actor, issue_date):
    """Создаёт неизменяемую историческую заявку штатным порядком записи."""
    request = Request.objects.create(
        organization=employee.organization,
        created_by=actor,
        snapshot_organization_name="",
    )
    member = RequestEmployee.objects.create(
        request=request,
        employee=employee,
        organization=employee.organization,
        snapshot_full_name="",
        snapshot_personnel_number="",
        snapshot_organization_name="",
        snapshot_position_name="",
        snapshot_department_name="",
    )
    RequestAssignment.objects.create(
        request_employee=member,
        item=item,
        snapshot_item_code="",
        snapshot_item_name="",
        snapshot_item_category="",
        snapshot_validity_days=1,
    )
    Request.objects.filter(pk=request.pk).update(
        status=RequestStatus.HISTORICAL,
        historical_date=issue_date,
        version=F("version") + 1,
    )
    request.refresh_from_db()
    return request


def install_test_trigger(name, table, body, *, event="INSERT"):
    """Добавляет триггер PostgreSQL в транзакцию текущего теста."""
    from psycopg import sql

    if event not in {"INSERT", "UPDATE"}:
        raise ValueError("Недопустимое событие тестового триггера")
    with connection.cursor() as cursor:
        cursor.execute(
            sql.SQL("CREATE FUNCTION {}() RETURNS trigger LANGUAGE plpgsql AS {}").format(
                sql.Identifier("public", name), sql.Literal(body)
            )
        )
        cursor.execute(
            sql.SQL("CREATE TRIGGER {} BEFORE {} ON {} FOR EACH ROW EXECUTE FUNCTION {}()").format(
                sql.Identifier(name),
                sql.SQL(event),
                sql.Identifier("public", table),
                sql.Identifier("public", name),
            )
        )


def can_acquire_roster_lock(*, shared):
    """Проверяет конфликт блокировки справочника из отдельного сеанса PostgreSQL."""
    from psycopg import connect

    from workwear.ingest_lock import _NAMESPACE, _SNAPSHOT

    function = "pg_try_advisory_xact_lock_shared" if shared else "pg_try_advisory_xact_lock"
    database = connection.settings_dict
    parameters = {
        "dbname": database["NAME"],
        "user": database["USER"],
        "password": database["PASSWORD"],
        "host": database["HOST"],
        "port": database["PORT"],
        "connect_timeout": 5,
        "autocommit": True,
        **database.get("OPTIONS", {}),
    }
    with connect(**parameters) as contender:
        return contender.execute(
            f"SELECT {function}(%s, %s)",
            (_NAMESPACE, _SNAPSHOT),
        ).fetchone()[0]
