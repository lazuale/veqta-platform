"""Проверка изоляции и прав общего фундамента VEQTA."""

import argparse
import os
from pathlib import Path

import django
from django.apps import apps
from django.conf import settings
from django.core.management.base import CommandError
from django.db import connection, transaction

from config.database import database_role, require_target, revoke_relation_grants

VERIFY_SQL = Path(__file__).resolve().parents[1] / "deploy" / "postgresql" / "verify.sql"


def verify_database():
    expected = {
        model._meta.db_table
        for model in apps.get_models(include_auto_created=True)
        if model._meta.managed and not model._meta.proxy
    } | {"django_migrations"}
    with transaction.atomic(), connection.cursor() as cursor:
        cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        cursor.execute("SET LOCAL search_path = pg_catalog")
        cursor.execute("SET LOCAL statement_timeout = '30s'")
        cursor.execute(
            VERIFY_SQL.read_text(encoding="utf-8"),
            {
                "runtime": database_role("dev"),
                "other_runtime": database_role("prod"),
                "other_database": "veqta_prod",
                "append_tables": ["tasks_taskevent", "documents_documentevent"],
                "delete_restricted_tables": ["tasks_task", "documents_document"],
            },
        )
        problems = [problem for (problem,) in cursor.fetchall()]
        cursor.execute("""
            SELECT relname FROM pg_class
            WHERE relnamespace = 'public'::regnamespace AND relkind IN ('r', 'p')
        """)
        actual = {name for (name,) in cursor.fetchall()}
        problems += [f"Нет таблицы {name}" for name in sorted(expected - actual)]
        problems += [f"Лишняя таблица {name}" for name in sorted(actual - expected)]
        cursor.execute("""
            SELECT conname FROM pg_constraint
            WHERE connamespace = 'public'::regnamespace
              AND (NOT convalidated OR NOT conenforced)
        """)
        problems += [f"Не действует ограничение {name}" for (name,) in cursor.fetchall()]
        cursor.execute("""
            SELECT count(*) FROM pg_trigger
            WHERE tgrelid = 'public.directories_organization'::regclass
              AND tgname = 'directories_organization_identity_bu'
              AND tgenabled = 'O' AND NOT tgisinternal
        """)
        if cursor.fetchone() != (1,):
            problems.append("Нет активной защиты идентичности организации")
        cursor.execute("""
            SELECT count(*) FROM pg_trigger
            WHERE tgrelid = 'public.documents_document'::regclass
              AND tgname = 'documents_original_bu'
              AND tgenabled = 'O' AND NOT tgisinternal
        """)
        if cursor.fetchone() != (1,):
            problems.append("Нет активной защиты оригиналов документов")
    if problems:
        raise CommandError("Отклонения в PostgreSQL:\n" + "\n".join(problems))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--protect-migrations", action="store_true")
    args = parser.parse_args()
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.migration")
    django.setup()
    try:
        require_target("dev", settings.EXPECTED_DATABASE, migration=True)
        if args.protect_migrations:
            with transaction.atomic(), connection.cursor() as cursor:
                revoke_relation_grants(cursor, "django_migrations")
                revoke_relation_grants(cursor, "django_migrations_id_seq", sequence=True)
            print("PostgreSQL: права журнала миграций применены")
        else:
            verify_database()
            print("PostgreSQL: изоляция, ACL, состав таблиц и действующие ограничения проверены")
    except CommandError as error:
        parser.exit(1, f"{error}\n")


if __name__ == "__main__":
    main()
