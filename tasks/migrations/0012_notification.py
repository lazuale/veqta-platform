import django.db.models.deletion
import django.utils.timezone
from django.conf import settings
from django.db import migrations, models
from django.db.models import Q
from psycopg import sql

from config.database import database_role, revoke_relation_grants, verify_connection


def protect_notifications(apps, schema_editor):
    database = schema_editor.connection
    runtime = database_role(settings.VEQTA_ENV)
    verify_connection(database, database.settings_dict["NAME"], f"{runtime}_migrator")
    with database.cursor() as cursor:
        revoke_relation_grants(cursor, "tasks_notification")
        cursor.execute(sql.SQL("GRANT SELECT, INSERT ON public.tasks_notification TO {}").format(
            sql.Identifier(runtime)
        ))
        cursor.execute(sql.SQL("GRANT UPDATE (read_at, management_only) ON public.tasks_notification TO {}").format(
            sql.Identifier(runtime)
        ))
    for statement in schema_editor.deferred_sql:
        schema_editor.execute(statement, None)
    schema_editor.deferred_sql.clear()


class Migration(migrations.Migration):
    dependencies = [("tasks", "0011_primary_completion"), migrations.swappable_dependency(settings.AUTH_USER_MODEL)]

    operations = [
        migrations.CreateModel(
            name="Notification",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("recipient", models.ForeignKey(on_delete=django.db.models.deletion.PROTECT,
                                                 related_name="+", to=settings.AUTH_USER_MODEL)),
                ("event", models.ForeignKey(on_delete=django.db.models.deletion.PROTECT,
                                             related_name="+", to="tasks.taskevent")),
                ("kind", models.CharField(max_length=24, choices=[("event","Событие"),("commission_completed","Поручение завершено"),("due_soon","Приближается срок"),("overdue","Просрочка"),("wait_due","Истёкшее ожидание")])),
                ("management_only", models.BooleanField(default=False)),
                ("created_at", models.DateTimeField(default=django.utils.timezone.now, editable=False)),
                ("read_at", models.DateTimeField(null=True, blank=True, editable=False)),
            ],
            options={
                "default_permissions": (), "ordering": ["-created_at", "-pk"],
                "constraints": [
                    models.UniqueConstraint(fields=["recipient", "event", "kind"], name="tasks_notification_semantic_uq"),
                    models.CheckConstraint(condition=Q(kind="event", management_only=False)
                | Q(kind="due_soon", management_only=False)
                | Q(kind="commission_completed", management_only=True)
                | Q(kind="overdue") | Q(kind="wait_due"),
                                           name="tasks_notification_kind_ck"),
                ],
            },
        ),
        migrations.RunPython(protect_notifications, migrations.RunPython.noop),
    ]
