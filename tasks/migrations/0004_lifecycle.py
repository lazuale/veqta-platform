from django.conf import settings
from django.db import migrations, models
from psycopg import sql

from config.database import database_role, verify_connection


def protect_task(apps, schema_editor):
    database = schema_editor.connection
    runtime = database_role(settings.VEQTA_ENV)
    verify_connection(database, database.settings_dict["NAME"], f"{runtime}_migrator")
    with database.cursor() as cursor:
        cursor.execute(sql.SQL("REVOKE DELETE ON public.tasks_task FROM {}").format(sql.Identifier(runtime)))


def unprotect_task(apps, schema_editor):
    database = schema_editor.connection
    runtime = database_role(settings.VEQTA_ENV)
    verify_connection(database, database.settings_dict["NAME"], f"{runtime}_migrator")
    with database.cursor() as cursor:
        cursor.execute(sql.SQL("GRANT DELETE ON public.tasks_task TO {}").format(sql.Identifier(runtime)))


class Migration(migrations.Migration):
    dependencies = [("tasks", "0003_responsibility")]

    operations = [
        migrations.AddField(
            model_name="task", name="deleted_at",
            field=models.DateTimeField(null=True, blank=True, editable=False),
        ),
        migrations.AlterField(
            model_name="task", name="status",
            field=models.CharField(choices=[("new", "Новая"), ("in_progress", "В работе"),
                ("waiting", "Ожидание"), ("completed", "Завершена"), ("cancelled", "Отменена")],
                default="new", max_length=20, verbose_name="Состояние"),
        ),
        migrations.AlterField(
            model_name="taskevent", name="kind",
            field=models.CharField(choices=[("registered", "Задача зарегистрирована"),
                ("taken", "Задача принята в работу"), ("completed", "Задача завершена"),
                ("comment", "Комментарий"), ("waiting", "Назначен следующий контроль"),
                ("resumed", "Работа продолжена"), ("claimed", "Ответственность принята"),
                ("assigned", "Ответственный назначен"), ("cancelled", "Задача отменена"),
                ("reopened", "Задача возобновлена"), ("deleted", "Задача удалена"),
                ("restored", "Задача восстановлена")], max_length=20),
        ),
        migrations.RemoveConstraint(model_name="task", name="tasks_task_status_valid"),
        migrations.RemoveConstraint(model_name="task", name="tasks_task_assignee_by_status"),
        migrations.RemoveConstraint(model_name="taskevent", name="tasks_event_kind_valid"),
        migrations.AddConstraint(
            model_name="task",
            constraint=models.CheckConstraint(condition=models.Q(status="new") |
                models.Q(status="in_progress") | models.Q(status="waiting") |
                models.Q(status="completed") | models.Q(status="cancelled"),
                name="tasks_task_status_valid"),
        ),
        migrations.AddConstraint(
            model_name="task",
            constraint=models.CheckConstraint(condition=models.Q(status__in=["new", "cancelled"]) |
                (models.Q(assignee__isnull=False) & models.Q(status__in=["in_progress", "waiting", "completed"])),
                name="tasks_task_assignee_by_status"),
        ),
        migrations.AddConstraint(
            model_name="taskevent",
            constraint=models.CheckConstraint(condition=models.Q(kind="registered") |
                models.Q(kind="taken") | models.Q(kind="completed") | models.Q(kind="comment") |
                models.Q(kind="waiting") | models.Q(kind="resumed") | models.Q(kind="claimed") |
                models.Q(kind="assigned") | models.Q(kind="cancelled") | models.Q(kind="reopened") |
                models.Q(kind="deleted") | models.Q(kind="restored"), name="tasks_event_kind_valid"),
        ),
        migrations.RunPython(protect_task, unprotect_task),
    ]
