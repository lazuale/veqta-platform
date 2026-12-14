"""Проверяем права PostgreSQL из служебного окружения VEQTA."""

import argparse
import hashlib
import os
from pathlib import Path

import django
from django.apps import apps
from django.conf import settings
from django.contrib.postgres.indexes import GinIndex
from django.core.management.base import CommandError
from django.db import connection, transaction
from django.db import models as django_models

from config.database import database_role, require_target, revoke_relation_grants

VERIFY_SQL = Path(__file__).resolve().parents[1] / "deploy" / "postgresql" / "verify.sql"


def verify_workwear_catalog(
    cursor, *, tables, constraints, composite_foreign_keys, functions, triggers
):
    """Сверяем фактическую схему Workwear с моделями и явными защитами."""
    workwear_models = tuple(apps.get_app_config("workwear").get_models())
    expected_tables = {model._meta.db_table for model in workwear_models}
    problems = []
    if expected_tables != set(tables):
        problems.append("Неполный контракт таблиц Workwear в аудите")

    cursor.execute("""
        SELECT relname FROM pg_class
        WHERE relnamespace = 'public'::regnamespace
          AND relkind IN ('r', 'p') AND left(relname, 9) = 'workwear_'
    """)
    actual_tables = {name for (name,) in cursor.fetchall()}
    for name in sorted(expected_tables - actual_tables):
        problems.append(f"нет обязательной таблицы: public.{name}")
    for name in sorted(actual_tables - expected_tables):
        problems.append(f"неожиданная таблица Workwear: public.{name}")

    expected_checks, expected_unique, expected_nonunique = set(), set(), set()
    expected_named_indexes, expected_constraints = {}, set()
    expected_primary = {}
    automatic_checks = {}
    for model in workwear_models:
        table = model._meta.db_table
        for constraint in model._meta.constraints:
            if isinstance(constraint, django_models.CheckConstraint):
                expected_checks.add((table, constraint.name))
                expected_constraints.add((table, constraint.name, "c"))
            elif isinstance(constraint, django_models.UniqueConstraint):
                expected_constraints.add((table, constraint.name, "u"))
                fields = tuple(getattr(constraint, "fields", ()))
                if not fields or getattr(constraint, "expressions", ()) or constraint.condition:
                    problems.append(
                        f"Неполный контракт уникального ограничения: public.{table}.{constraint.name}"
                    )
                else:
                    expected_unique.add(
                        (
                            table,
                            tuple(model._meta.get_field(name).column for name in fields),
                        )
                    )
            else:
                problems.append(
                    f"Неподдерживаемое ограничение модели: public.{table}.{constraint.name}"
                )

        for field in model._meta.local_fields:
            if field.primary_key:
                expected_primary[table] = (field.column,)
            elif field.unique:
                expected_unique.add((table, (field.column,)))
            elif field.db_index:
                expected_nonunique.add((table, (field.column,), (False,), "btree"))

            # PostgreSQL создаёт дополнительные индексы для LIKE и CHECK полей PositiveIntegerField.
            if (field.unique or field.db_index) and field.get_internal_type() in (
                "CharField",
                "TextField",
            ):
                expected_nonunique.add((table, (field.column,), (False,), "btree"))
            if field.get_internal_type() in (
                "PositiveSmallIntegerField",
                "PositiveIntegerField",
                "PositiveBigIntegerField",
            ):
                name = f"{table}_{field.column}_check"
                expected_checks.add((table, name))
                automatic_checks[(table, name)] = field.column

        for index in model._meta.indexes:
            if not index.fields or getattr(index, "expressions", ()):
                problems.append(f"Неполный контракт индекса модели: public.{table}.{index.name}")
                continue
            columns = tuple(
                model._meta.get_field(name.removeprefix("-")).column for name in index.fields
            )
            descending = tuple(name.startswith("-") for name in index.fields)
            expected_nonunique.add(
                (
                    table,
                    columns,
                    descending,
                    "gin" if isinstance(index, GinIndex) else "btree",
                )
            )
            expected_named_indexes[(table, index.name)] = (
                columns,
                descending,
                "gin" if isinstance(index, GinIndex) else "btree",
                tuple(index.opclasses or ()),
            )

    contract_constraints = {(table, name, kind) for table, name, kind, _ in constraints}
    if expected_constraints != contract_constraints:
        problems.append("Неполный перечень ограничений Workwear в аудите")

    cursor.execute("""
        SELECT relation.relname, con.conname,
               con.convalidated, con.conenforced, pg_get_constraintdef(con.oid)
        FROM pg_constraint AS con
        JOIN pg_class AS relation ON relation.oid = con.conrelid
        WHERE relation.relnamespace = 'public'::regnamespace
          AND left(relation.relname, 9) = 'workwear_' AND con.contype = 'c'
    """)
    actual_checks = set()
    for table, name, validated, enforced, definition in cursor.fetchall():
        actual_checks.add((table, name))
        if not validated or not enforced:
            problems.append(f"непроверенное ограничение CHECK: public.{table}.{name}")
        column = automatic_checks.get((table, name))
        if column and (column not in definition or ">= 0" not in definition):
            problems.append(f"неверное определение ограничения: public.{table}.{name}")
    for table, name in sorted(expected_checks - actual_checks):
        problems.append(f"нет обязательного ограничения CHECK: public.{table}.{name}")
    for table, name in sorted(actual_checks - expected_checks):
        problems.append(f"неожиданное ограничение CHECK: public.{table}.{name}")

    cursor.execute(
        """
        SELECT relation.relname, index_class.relname,
               idx.indisunique, idx.indisprimary, idx.indisvalid, idx.indisready,
               idx.indpred IS NOT NULL, idx.indexprs IS NOT NULL,
               idx.indnatts, idx.indnkeyatts, access_method.amname,
               ARRAY(
                   SELECT attribute.attname::text
                   FROM unnest(idx.indkey) WITH ORDINALITY AS key(attnum, ordinal)
                   JOIN pg_attribute AS attribute
                     ON attribute.attrelid = relation.oid AND attribute.attnum = key.attnum
                   WHERE key.ordinal <= idx.indnkeyatts ORDER BY key.ordinal
               ),
               ARRAY(
                   SELECT (key.bitmask & 1) = 1
                   FROM unnest(idx.indoption) WITH ORDINALITY AS key(bitmask, ordinal)
                   WHERE key.ordinal <= idx.indnkeyatts ORDER BY key.ordinal
               ),
               ARRAY(
                   SELECT CASE
                       WHEN opclass_namespace.nspname = 'pg_catalog' THEN operator_class.opcname::text
                       ELSE opclass_namespace.nspname || '.' || operator_class.opcname
                   END
                   FROM unnest(idx.indclass) WITH ORDINALITY AS key(opclass_oid, ordinal)
                   JOIN pg_opclass AS operator_class ON operator_class.oid = key.opclass_oid
                   JOIN pg_namespace AS opclass_namespace
                     ON opclass_namespace.oid = operator_class.opcnamespace
                   WHERE key.ordinal <= idx.indnkeyatts ORDER BY key.ordinal
               )
        FROM pg_index AS idx
        JOIN pg_class AS relation ON relation.oid = idx.indrelid
        JOIN pg_class AS index_class ON index_class.oid = idx.indexrelid
        JOIN pg_am AS access_method ON access_method.oid = index_class.relam
        WHERE relation.relnamespace = 'public'::regnamespace
          AND relation.relname = ANY(%s)
    """,
        [sorted(expected_tables)],
    )
    actual_unique, actual_nonunique, actual_primary, actual_named = set(), set(), {}, {}
    for (
        table,
        name,
        unique,
        primary,
        valid,
        ready,
        partial,
        expression,
        total_columns,
        key_columns,
        access_method,
        columns,
        descending,
        opclasses,
    ) in cursor.fetchall():
        columns, descending, opclasses = tuple(columns), tuple(descending), tuple(opclasses)
        actual_named[(table, name)] = (
            unique,
            primary,
            valid,
            ready,
            partial,
            expression,
            total_columns,
            key_columns,
            access_method,
            columns,
            descending,
            opclasses,
        )
        expected_index = expected_named_indexes.get((table, name))
        expected_method = expected_index[2] if expected_index else "btree"
        if (
            not valid
            or not ready
            or partial
            or expression
            or total_columns != key_columns
            or access_method != expected_method
        ):
            problems.append(f"неверное определение индекса: public.{name}")
        if primary:
            actual_primary[table] = columns
            if not unique:
                problems.append(f"неуникальный первичный индекс: public.{name}")
            continue
        if unique:
            shape = (table, columns)
            if shape in actual_unique:
                problems.append(f"повторный уникальный индекс: public.{name}")
            actual_unique.add(shape)
        else:
            shape = (table, columns, descending, access_method)
            if shape in actual_nonunique:
                problems.append(f"повторный индекс: public.{name}")
            actual_nonunique.add(shape)

    if actual_primary != expected_primary:
        problems.append("Неверный состав первичных ключей Workwear")
    for table, columns in sorted(expected_unique - actual_unique):
        problems.append(f"нет уникального индекса: public.{table}({', '.join(columns)})")
    for table, columns in sorted(actual_unique - expected_unique):
        problems.append(f"неожиданный уникальный индекс: public.{table}({', '.join(columns)})")
    for table, columns, descending, method in sorted(expected_nonunique - actual_nonunique):
        problems.append(
            f"нет индекса: public.{table}({', '.join(columns)}), метод {method}"
        )
    for table, columns, descending, method in sorted(actual_nonunique - expected_nonunique):
        problems.append(
            f"неожиданный индекс: public.{table}({', '.join(columns)}), метод {method}"
        )

    for (table, name), (columns, descending, method, opclasses) in expected_named_indexes.items():
        found = actual_named.get((table, name))
        if found is None:
            problems.append(f"нет обязательного индекса: public.{table}.{name}")
        elif (
            found[:8] != (False, False, True, True, False, False, len(columns), len(columns))
            or found[8] != method
            or found[9] != columns
            or found[10] != descending
            or (opclasses and found[11] != opclasses)
        ):
            problems.append(f"неверное определение индекса: public.{table}.{name}")

    expected_foreign_keys = set()
    for model in workwear_models:
        table = model._meta.db_table
        for field in model._meta.local_fields:
            if field.many_to_one and field.db_constraint:
                expected_foreign_keys.add(
                    (
                        table,
                        (field.column,),
                        field.remote_field.model._meta.db_table,
                        (field.target_field.column,),
                        "a",
                        "a",
                    )
                )
    for table, source, target_table, target, update_action, delete_action in composite_foreign_keys:
        expected_foreign_keys.add(
            (
                table,
                tuple(source),
                target_table,
                tuple(target),
                update_action,
                delete_action,
            )
        )

    cursor.execute("""
        SELECT source.relname,
               ARRAY(
                   SELECT attribute.attname::text
                   FROM unnest(con.conkey) WITH ORDINALITY AS key(attnum, ordinal)
                   JOIN pg_attribute AS attribute
                     ON attribute.attrelid = source.oid AND attribute.attnum = key.attnum
                   ORDER BY key.ordinal
               ),
               target.relname,
               ARRAY(
                   SELECT attribute.attname::text
                   FROM unnest(con.confkey) WITH ORDINALITY AS key(attnum, ordinal)
                   JOIN pg_attribute AS attribute
                     ON attribute.attrelid = target.oid AND attribute.attnum = key.attnum
                   ORDER BY key.ordinal
               ),
               con.confupdtype::text, con.confdeltype::text,
               con.convalidated, con.conenforced
        FROM pg_constraint AS con
        JOIN pg_class AS source ON source.oid = con.conrelid
        JOIN pg_class AS target ON target.oid = con.confrelid
        WHERE source.relnamespace = 'public'::regnamespace
          AND left(source.relname, 9) = 'workwear_' AND con.contype = 'f'
    """)
    actual_foreign_keys = set()
    for row in cursor.fetchall():
        (table, source, target_table, target, update_action, delete_action, validated, enforced) = (
            row
        )
        shape = (table, tuple(source), target_table, tuple(target), update_action, delete_action)
        actual_foreign_keys.add(shape)
        if not validated or not enforced:
            problems.append(f"непроверенный внешний ключ: public.{table}({', '.join(source)})")
    for table, source, target_table, target, *_ in sorted(
        expected_foreign_keys - actual_foreign_keys
    ):
        problems.append(f"нет обязательного внешнего ключа: public.{table}({', '.join(source)})")
    for table, source, target_table, target, *_ in sorted(
        actual_foreign_keys - expected_foreign_keys
    ):
        problems.append(f"неожиданный внешний ключ: public.{table}({', '.join(source)})")

    cursor.execute("""
        SELECT source.relname, con.conname, con.contype
        FROM pg_constraint AS con
        JOIN pg_class AS source ON source.oid = con.conrelid
        WHERE source.relnamespace = 'public'::regnamespace
          AND left(source.relname, 9) = 'workwear_'
          AND con.contype NOT IN ('p', 'u', 'c', 'f', 'n')
    """)
    for table, name, kind in cursor.fetchall():
        problems.append(f"неожиданный тип ограничения Workwear: public.{table}.{name} ({kind})")

    cursor.execute("""
        SELECT proname FROM pg_proc
        WHERE pronamespace = 'public'::regnamespace AND left(proname, 3) = 'ww_'
    """)
    actual_functions = {name for (name,) in cursor.fetchall()}
    for name in sorted(set(functions) - actual_functions):
        problems.append(f"нет обязательной функции: public.{name}")
    for name in sorted(actual_functions - set(functions)):
        problems.append(f"неожиданная функция: public.{name}")

    if {table for table, *_ in triggers} != expected_tables:
        problems.append("Неполный перечень таблиц с триггерами Workwear в аудите")
    return problems


def verify_database(
    environment,
    *,
    append_tables=(),
    delete_restricted_tables=(),
    triggers=(),
    foreign_keys=(),
    constraints=(),
    functions=None,
    tables=(),
    composite_foreign_keys=(),
):
    other_environment = "prod" if environment == "dev" else "dev"
    with transaction.atomic(), connection.cursor() as cursor:
        cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        cursor.execute("SET LOCAL search_path = pg_catalog")
        cursor.execute("SET LOCAL statement_timeout = '30s'")
        cursor.execute(
            VERIFY_SQL.read_text(encoding="utf-8"),
            {
                "runtime": database_role(environment),
                "other_runtime": database_role(other_environment),
                "other_database": f"veqta_{other_environment}",
                "append_tables": list(append_tables),
                "delete_restricted_tables": list(delete_restricted_tables),
            },
        )
        problems = [problem for (problem,) in cursor.fetchall()]

        if triggers:
            trigger_tables = sorted({table for table, *_ in triggers})
            cursor.execute(
                """
                SELECT c.relname, t.tgname, p.proname, t.tgtype, t.tgenabled,
                       t.tgisinternal, t.tgqual IS NOT NULL, t.tgnargs,
                       t.tgattr::text, t.tgconstraint <> 0, p.prosecdef
                FROM pg_trigger AS t
                JOIN pg_class AS c ON c.oid = t.tgrelid
                JOIN pg_proc AS p ON p.oid = t.tgfoid
                WHERE c.relnamespace = 'public'::regnamespace
                  AND c.relname = ANY(%s)
                  AND NOT t.tgisinternal
            """,
                [trigger_tables],
            )
            actual = {
                (table, name): (
                    table,
                    name,
                    function,
                    event,
                    enabled,
                    internal,
                    has_condition,
                    argument_count,
                    attributes,
                    is_constraint,
                    security_definer,
                )
                for (
                    table,
                    name,
                    function,
                    event,
                    enabled,
                    internal,
                    has_condition,
                    argument_count,
                    attributes,
                    is_constraint,
                    security_definer,
                ) in cursor.fetchall()
            }
            expected_names = set()
            for table, name, function, event in triggers:
                key = (table, name)
                expected_names.add(key)
                expected = (table, name, function, event, "O", False, False, 0, "", False, False)
                found = actual.get(key)
                if found is None:
                    problems.append(f"нет обязательного триггера: public.{table}.{name}")
                elif found != expected:
                    problems.append(f"неверная конфигурация триггера: public.{table}.{name}")
            for table, name in sorted(set(actual) - expected_names):
                problems.append(f"неожиданный триггер: public.{table}.{name}")

        if functions:
            names = sorted(functions)
            cursor.execute(
                """
                SELECT p.proname, p.prosrc, l.lanname, p.prosecdef,
                       p.prorettype = 'trigger'::regtype
                FROM pg_proc AS p
                JOIN pg_language AS l ON l.oid = p.prolang
                WHERE p.pronamespace = 'public'::regnamespace
                  AND p.proname = ANY(%s)
            """,
                [names],
            )
            actual = {
                name: (body, language, security_definer, returns_trigger)
                for name, body, language, security_definer, returns_trigger in cursor.fetchall()
            }
            for name, expected_hash in functions.items():
                found = actual.get(name)
                if found is None:
                    problems.append(f"нет защитной функции: public.{name}")
                    continue
                body, language, security_definer, returns_trigger = found
                actual_hash = hashlib.sha256(body.encode("utf-8")).hexdigest()
                if (
                    actual_hash != expected_hash
                    or language != "plpgsql"
                    or security_definer
                    or not returns_trigger
                ):
                    problems.append(
                        f"неверное определение защитной функции: public.{name} (SHA-256: {actual_hash})"
                    )

        if constraints:
            constraint_tables = sorted({table for table, *_ in constraints})
            constraint_names = sorted({name for _, name, *_ in constraints})
            cursor.execute(
                """
                SELECT c.relname, k.conname, k.contype, k.convalidated,
                       k.conenforced, pg_get_constraintdef(k.oid)
                FROM pg_constraint AS k
                JOIN pg_class AS c ON c.oid = k.conrelid
                WHERE c.relnamespace = 'public'::regnamespace
                  AND c.relname = ANY(%s)
                  AND k.conname = ANY(%s)
            """,
                [constraint_tables, constraint_names],
            )
            actual = {
                (table, name): (kind, validated, enforced, definition)
                for table, name, kind, validated, enforced, definition in cursor.fetchall()
            }
            for table, name, kind, markers in constraints:
                found = actual.get((table, name))
                if found is None:
                    problems.append(f"нет обязательного ограничения: public.{table}.{name}")
                    continue
                actual_kind, validated, enforced, definition = found
                normalized = " ".join(definition.split()).casefold()
                missing = [marker for marker in markers if marker.casefold() not in normalized]
                if actual_kind != kind or not validated or not enforced or missing:
                    problems.append(f"неверное определение ограничения: public.{table}.{name}")

        if foreign_keys:
            cursor.execute("""
                SELECT c.relname, k.conname, pg_get_constraintdef(k.oid)
                FROM pg_constraint AS k JOIN pg_class AS c ON c.oid = k.conrelid
                WHERE c.relnamespace = 'public'::regnamespace
                  AND k.contype = 'f' AND k.convalidated AND k.conenforced
            """)
            for table, name, _ in sorted(set(foreign_keys) - set(cursor.fetchall())):
                problems.append(
                    f"нет обязательного внешнего ключа в ожидаемом состоянии: public.{table}.{name}"
                )

        if tables:
            problems.extend(
                verify_workwear_catalog(
                    cursor,
                    tables=tables,
                    constraints=constraints,
                    composite_foreign_keys=composite_foreign_keys,
                    functions=functions or {},
                    triggers=triggers,
                )
            )

    if problems:
        raise CommandError("Отклонения в PostgreSQL:\n" + "\n".join(problems))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--protect-migrations",
        action="store_true",
        help="Отозвать посторонние права журнала миграций и его последовательности",
    )
    args = parser.parse_args()
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.migration")
    django.setup()
    try:
        environment = settings.VEQTA_ENV
        require_target(environment, settings.EXPECTED_DATABASE, migration=True)
        if args.protect_migrations:
            with transaction.atomic(), connection.cursor() as cursor:
                revoke_relation_grants(cursor, "django_migrations")
                revoke_relation_grants(cursor, "django_migrations_id_seq", sequence=True)
            print("PostgreSQL: права журнала миграций применены")
        else:
            if apps.is_installed("workwear"):
                from workwear.database_access import (
                    COMPOSITE_FOREIGN_KEYS,
                    CONSTRAINTS,
                    DELETE_RESTRICTED_TABLES,
                    EVENT_TABLE,
                    FOREIGN_KEYS,
                    FUNCTIONS,
                    IMPORT_TABLE,
                    TABLES,
                    TRIGGERS,
                )

                verify_database(
                    environment,
                    append_tables=(EVENT_TABLE, IMPORT_TABLE, "tasks_taskevent"),
                    delete_restricted_tables=DELETE_RESTRICTED_TABLES,
                    triggers=TRIGGERS,
                    foreign_keys=FOREIGN_KEYS,
                    constraints=CONSTRAINTS,
                    functions=FUNCTIONS,
                    tables=TABLES,
                    composite_foreign_keys=COMPOSITE_FOREIGN_KEYS,
                )
            else:
                verify_database(environment)
            print(
                "PostgreSQL: роли, права, таблицы, ограничения, связи, индексы, триггеры и функции проверены"
            )
    except CommandError as error:
        parser.exit(1, f"{error}\n")


if __name__ == "__main__":
    main()
