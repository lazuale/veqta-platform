"""Добавляем отдельное неизменяемое состояние для исторических заявок."""
from importlib import import_module

from django.conf import settings
from django.db import migrations, models
from django.db.models import Q

from config.database import database_role, verify_connection


NEW_FUNCTION_BODY = """BEGIN
    IF TG_OP = 'DELETE' THEN
        IF OLD.status = 'historical' THEN
            RAISE EXCEPTION 'Историческую заявку нельзя удалить'
                USING ERRCODE = '23514',
                      CONSTRAINT = 'ww_historical_request_immutable';
        END IF;
        IF OLD.status = 'closed' THEN
            RAISE EXCEPTION 'Завершённую заявку нельзя удалить'
                USING ERRCODE = '23514',
                      CONSTRAINT = 'ww_request_closed_delete_guard';
        END IF;
        RETURN OLD;
    END IF;

    IF OLD.status = 'historical' THEN
        RAISE EXCEPTION 'Историческую заявку нельзя изменять'
            USING ERRCODE = '23514',
                  CONSTRAINT = 'ww_historical_request_immutable';
    END IF;

    IF OLD.status = 'closed'
       AND NEW.status = 'closed'
       AND NEW IS DISTINCT FROM OLD
    THEN
        RAISE EXCEPTION 'Завершённую заявку нельзя изменять'
            USING ERRCODE = '23514',
                  CONSTRAINT = 'ww_request_closed_update_guard';
    END IF;

    IF NEW.version < OLD.version THEN
        RAISE EXCEPTION 'Версия заявки не может уменьшаться'
            USING ERRCODE = '23514',
                  CONSTRAINT = 'ww_request_version_monotonic_guard';
    END IF;

    IF NEW.status IS DISTINCT FROM OLD.status THEN
        IF NEW.version <> OLD.version + 1 THEN
            RAISE EXCEPTION 'При смене состояния версия заявки должна увеличиваться'
                USING ERRCODE = '23514',
                      CONSTRAINT = 'ww_request_transition_version_guard';
        END IF;

        IF NOT (
            (OLD.status = 'draft' AND NEW.status IN ('closed', 'historical'))
            OR (OLD.status = 'closed' AND NEW.status = 'draft')
        ) THEN
            RAISE EXCEPTION 'Недопустимый переход состояния заявки'
                USING ERRCODE = '23514',
                      CONSTRAINT = 'ww_request_transition_guard';
        END IF;
    END IF;

    IF OLD.status = 'draft' AND NEW.status = 'closed' THEN
        IF NOT EXISTS (
            SELECT 1
            FROM workwear_requestemployee m
            JOIN workwear_requestassignment a
              ON a.request_employee_id = m.id
            WHERE m.request_id = NEW.id
        ) THEN
            RAISE EXCEPTION 'В заявке нет назначений'
                USING ERRCODE = '23514',
                      CONSTRAINT = 'ww_request_nonempty_guard';
        END IF;

        IF EXISTS (
            SELECT 1
            FROM workwear_requestemployee m
            WHERE m.request_id = NEW.id
              AND NOT EXISTS (
                  SELECT 1
                  FROM workwear_requestassignment a
                  WHERE a.request_employee_id = m.id
              )
        ) THEN
            RAISE EXCEPTION 'В заявке есть сотрудники без назначений'
                USING ERRCODE = '23514',
                      CONSTRAINT = 'ww_request_member_completeness_guard';
        END IF;
    ELSIF OLD.status = 'draft' AND NEW.status = 'historical' THEN
        IF current_user NOT IN (
            'svc_platform_dev_migrator',
            'svc_platform_prod_migrator'
        ) THEN
            RAISE EXCEPTION 'Исторические заявки может загружать только служебная роль'
                USING ERRCODE = '42501',
                      CONSTRAINT = 'ww_historical_import_role_guard';
        END IF;

        IF NEW.historical_date IS NULL
           OR NEW.completed_at IS NOT NULL
           OR NEW.completed_by_id IS NOT NULL
        THEN
            RAISE EXCEPTION 'Историческая заявка должна иметь исходную дату и не иметь признаков завершения'
                USING ERRCODE = '23514',
                      CONSTRAINT = 'ww_historical_request_date_guard';
        END IF;

        IF NOT EXISTS (
            SELECT 1
            FROM workwear_requestemployee m
            JOIN workwear_requestassignment a
              ON a.request_employee_id = m.id
            WHERE m.request_id = NEW.id
        ) THEN
            RAISE EXCEPTION 'В исторической заявке нет назначений'
                USING ERRCODE = '23514',
                      CONSTRAINT = 'ww_request_nonempty_guard';
        END IF;

        IF EXISTS (
            SELECT 1
            FROM workwear_requestemployee m
            WHERE m.request_id = NEW.id
              AND NOT EXISTS (
                  SELECT 1
                  FROM workwear_requestassignment a
                  WHERE a.request_employee_id = m.id
              )
        ) THEN
            RAISE EXCEPTION 'В исторической заявке есть сотрудники без назначений'
                USING ERRCODE = '23514',
                      CONSTRAINT = 'ww_request_member_completeness_guard';
        END IF;
    END IF;

    RETURN NEW;
END;"""


def _set_lifecycle_function(schema_editor, body):
    schema_editor.execute(
        "CREATE OR REPLACE FUNCTION public.ww_guard_request_lifecycle() "
        "RETURNS trigger LANGUAGE plpgsql AS $function$" + body + "$function$;"
    )


def _verify_migrator(schema_editor):
    database = schema_editor.connection
    runtime = database_role(settings.VEQTA_ENV)
    verify_connection(database, database.settings_dict["NAME"], f"{runtime}_migrator")


def update_lifecycle(apps, schema_editor):
    _verify_migrator(schema_editor)
    _set_lifecycle_function(schema_editor, NEW_FUNCTION_BODY)


def restore_lifecycle(apps, schema_editor):
    _verify_migrator(schema_editor)
    initial = import_module("workwear.migrations.0001_initial")
    operation = next(
        item for item in initial.Migration.operations
        if isinstance(item, migrations.RunSQL)
        and "CREATE FUNCTION ww_guard_request_lifecycle()" in item.sql
    )
    start = operation.sql.index("CREATE FUNCTION ww_guard_request_lifecycle()")
    end = operation.sql.index("CREATE FUNCTION ww_reject_structure_truncate()", start)
    definition = operation.sql[start:end]
    body = definition[definition.index("AS $$") + 5:definition.rindex("$$;")]
    replacements = (
        ("Closed request cannot be deleted", "Завершённую заявку нельзя удалить"),
        ("Closed request cannot be edited", "Завершённую заявку нельзя изменять"),
        ("Request version cannot decrease", "Версия заявки не может уменьшаться"),
        ("Status transition must increment version", "При смене состояния версия заявки должна увеличиваться"),
        ("Request has no assignments", "В заявке нет назначений"),
        ("Request members are incomplete", "В заявке есть сотрудники без назначений"),
    )
    for source, target in replacements:
        if body.count(source) != 1:
            raise RuntimeError(f"Не найдено сообщение в исходной функции: {source}")
        body = body.replace(source, target)
    _set_lifecycle_function(schema_editor, body)


class Migration(migrations.Migration):
    dependencies = [("workwear", "0006_employee_delete_protection")]

    operations = [
        migrations.AddField(
            model_name="request",
            name="historical_date",
            field=models.DateField(blank=True, null=True, verbose_name="Дата исторической заявки"),
        ),
        migrations.AlterField(
            model_name="request",
            name="status",
            field=models.CharField(
                choices=[
                    ("draft", "Черновик"),
                    ("closed", "Завершена"),
                    ("historical", "Историческая"),
                ],
                default="draft",
                max_length=12,
            ),
        ),
        migrations.RemoveConstraint(model_name="request", name="ww_req_status_ck"),
        migrations.RemoveConstraint(model_name="request", name="ww_req_completion_ck"),
        migrations.AddConstraint(
            model_name="request",
            constraint=models.CheckConstraint(
                condition=Q(status__in=("draft", "closed", "historical")),
                name="ww_req_status_ck",
            ),
        ),
        migrations.AddConstraint(
            model_name="request",
            constraint=models.CheckConstraint(
                condition=(
                    Q(status="draft", completed_at__isnull=True, completed_by__isnull=True,
                      historical_date__isnull=True)
                    | Q(status="closed", completed_at__isnull=False, completed_by__isnull=False,
                        historical_date__isnull=True)
                    | Q(status="historical", completed_at__isnull=True, completed_by__isnull=True,
                        historical_date__isnull=False)
                ),
                name="ww_req_completion_ck",
            ),
        ),
        migrations.RunPython(update_lifecycle, restore_lifecycle),
    ]
