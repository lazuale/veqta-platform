"""One-off C09.3 catalogue and model comparison. No schema writes."""

import hashlib
import json
import os
import platform
from pathlib import Path

import django
from django.apps import apps
from django.db import connection

root = Path(os.environ["VEQTA_EVIDENCE"])
queries = {
    "relations": """SELECT c.relname, c.relkind, pg_get_userbyid(c.relowner), c.relacl::text
        FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
        WHERE n.nspname='public' ORDER BY c.relkind,c.relname""",
    "columns": """SELECT table_name,column_name,ordinal_position,data_type,udt_name,is_nullable,
        column_default,is_identity,character_maximum_length
        FROM information_schema.columns WHERE table_schema='public' ORDER BY table_name,ordinal_position""",
    "constraints": """SELECT c.conrelid::regclass::text,c.conname,c.contype,pg_get_constraintdef(c.oid),
        c.convalidated,c.condeferrable,c.condeferred FROM pg_constraint c
        JOIN pg_namespace n ON n.oid=c.connamespace WHERE n.nspname='public' ORDER BY 1,2""",
    "indexes": """SELECT tablename,indexname,indexdef FROM pg_indexes WHERE schemaname='public' ORDER BY 1,2""",
    "table_acl": """SELECT table_name,grantee,privilege_type,is_grantable
        FROM information_schema.table_privileges WHERE table_schema='public' ORDER BY 1,2,3""",
    "column_acl": """SELECT table_name,column_name,grantee,privilege_type,is_grantable
        FROM information_schema.column_privileges WHERE table_schema='public' ORDER BY 1,2,3,4""",
    "extensions": "SELECT extname,extversion FROM pg_extension ORDER BY extname",
    "sequences": "SELECT * FROM pg_sequences WHERE schemaname='public' ORDER BY sequencename",
    "roles": """SELECT rolname,rolsuper,rolcreaterole,rolcreatedb,rolcanlogin,rolbypassrls
        FROM pg_roles WHERE rolname IN ('veqta_clean_runtime','veqta_clean_migrator') ORDER BY rolname""",
    "version": "SELECT version(),current_database(),current_user",
}
catalog = {}
with connection.cursor() as cursor:
    for name, sql in queries.items():
        cursor.execute(sql)
        catalog[name] = [
            dict(zip([col.name for col in cursor.description], row, strict=True))
            for row in cursor.fetchall()
        ]
    tables = set(connection.introspection.table_names(cursor))
    models = {}
    discrepancies = []
    for model in apps.get_models(include_auto_created=True):
        if not model._meta.managed or model._meta.proxy:
            continue
        table = model._meta.db_table
        expected = {field.column: field for field in model._meta.local_concrete_fields}
        if table not in tables:
            discrepancies.append(f"missing table {table}")
            continue
        description = {
            col.name: col for col in connection.introspection.get_table_description(cursor, table)
        }
        constraints = connection.introspection.get_constraints(cursor, table)
        models[table] = {
            "app": model._meta.app_label,
            "columns": {
                name: {
                    "type": field.db_type(connection),
                    "null": field.null,
                    "pk": field.primary_key,
                    "unique": field.unique,
                }
                for name, field in expected.items()
            },
            "constraints": constraints,
        }
        if set(expected) != set(description):
            discrepancies.append(f"{table}: columns differ")
        for name, field in expected.items():
            col = description.get(name)
            if col and field.null != col.null_ok:
                discrepancies.append(f"{table}.{name}: nullable differs")
            if field.primary_key and not any(
                x["primary_key"] and x["columns"] == [name] for x in constraints.values()
            ):
                discrepancies.append(f"{table}.{name}: missing PK")
            if field.unique and not any(
                x["unique"] and x["columns"] == [name] for x in constraints.values()
            ):
                discrepancies.append(f"{table}.{name}: missing UNIQUE")
            if field.remote_field and field.many_to_one and field.db_constraint:
                target = (field.remote_field.model._meta.db_table, field.target_field.column)
                if not any(
                    x["foreign_key"] == target and x["columns"] == [name]
                    for x in constraints.values()
                ):
                    discrepancies.append(f"{table}.{name}: missing FK")
        for item in [*model._meta.constraints, *model._meta.indexes]:
            if item.name not in constraints:
                discrepancies.append(f"{table}: missing {item.name}")
    extra = tables - set(models) - {"django_migrations"}
    if extra:
        discrepancies.append(f"extra tables {sorted(extra)}")
(root / "catalog.json").write_text(json.dumps(catalog, default=str, ensure_ascii=False, indent=2))
(root / "models-introspection.json").write_text(
    json.dumps(models, default=str, ensure_ascii=False, indent=2)
)
manifest = {
    "revision": os.getenv("GITHUB_SHA"),
    "python": platform.python_version(),
    "django": django.get_version(),
    "postgres": catalog["version"],
    "lock_sha256": {
        name: hashlib.sha256(Path(name).read_bytes()).hexdigest()
        for name in ("requirements.lock", "requirements-dev.lock")
    },
    "tables": len(tables),
    "models": len(models),
    "discrepancies": discrepancies,
}
(root / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2))
print("C09_SCHEMA", json.dumps(manifest, ensure_ascii=False))
assert not discrepancies, discrepancies
