"""Запрещаем прикладной роли удалять сотрудников из кадрового справочника."""
from django.conf import settings
from django.db import migrations
from psycopg import sql

from config.database import database_role, verify_connection


def _set_employee_delete_access(schema_editor, *, allowed):
    database = schema_editor.connection
    runtime = database_role(settings.VEQTA_ENV)
    verify_connection(database, database.settings_dict["NAME"], f"{runtime}_migrator")

    with database.cursor() as cursor:
        cursor.execute("""
            SELECT relowner = current_user::regrole
            FROM pg_class
            WHERE oid = 'public.workwear_employee'::regclass
        """)
        if cursor.fetchone() != (True,):
            raise RuntimeError("Изменение прав сотрудников требует владельца таблицы")

        command = (
            "GRANT DELETE ON TABLE public.workwear_employee TO {}"
            if allowed else "REVOKE DELETE ON TABLE public.workwear_employee FROM {}"
        )
        cursor.execute(sql.SQL(command).format(sql.Identifier(runtime)))


def restrict_employee_delete(apps, schema_editor):
    _set_employee_delete_access(schema_editor, allowed=False)


def restore_employee_delete(apps, schema_editor):
    _set_employee_delete_access(schema_editor, allowed=True)


class Migration(migrations.Migration):
    dependencies = [("workwear", "0005_russian_guard_messages")]
    operations = [
        migrations.RunPython(restrict_employee_delete, restore_employee_delete),
    ]
