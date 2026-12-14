import django.db.models.deletion
import django.utils.timezone
from django.conf import settings
from django.db import migrations, models
from psycopg import sql

from config.database import database_role, revoke_relation_grants, verify_connection


def finalize_schema(apps, schema_editor):
    database = schema_editor.connection
    runtime = database_role(settings.VEQTA_ENV)
    verify_connection(database, database.settings_dict["NAME"], f"{runtime}_migrator")
    with database.cursor() as cursor:
        revoke_relation_grants(cursor, "tasks_taskevent")
        cursor.execute(
            sql.SQL("GRANT SELECT, INSERT ON public.tasks_taskevent TO {}").format(
                sql.Identifier(runtime)
            )
        )

    # При пустой очереди Django фиксирует схему и запись о миграции в одной транзакции.
    for statement in schema_editor.deferred_sql:
        schema_editor.execute(statement, None)
    schema_editor.deferred_sql.clear()


class Migration(migrations.Migration):
    initial = True

    dependencies = [
        ("directories", "0001_initial"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.CreateModel(
            name="Task",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("title", models.CharField(max_length=255, verbose_name="Наименование")),
                ("description", models.TextField(verbose_name="Содержание и основание")),
                ("period_start", models.DateField(blank=True, null=True, verbose_name="Период с")),
                ("period_end", models.DateField(blank=True, null=True, verbose_name="Период по")),
                (
                    "due_at",
                    models.DateTimeField(blank=True, null=True, verbose_name="Срок исполнения"),
                ),
                (
                    "priority",
                    models.PositiveSmallIntegerField(
                        choices=[(1, "Обычный"), (2, "Высокий"), (3, "Критический")],
                        default=1,
                        verbose_name="Приоритет",
                    ),
                ),
                (
                    "status",
                    models.CharField(
                        choices=[
                            ("new", "Новая"),
                            ("in_progress", "В работе"),
                            ("completed", "Завершена"),
                        ],
                        default="new",
                        max_length=20,
                        verbose_name="Состояние",
                    ),
                ),
                (
                    "created_at",
                    models.DateTimeField(default=django.utils.timezone.now, editable=False),
                ),
                ("registration_key", models.UUIDField(editable=False)),
                ("version", models.PositiveIntegerField(default=1, editable=False)),
                (
                    "assignee",
                    models.ForeignKey(
                        null=True,
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="+",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
                (
                    "created_by",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="+",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
                (
                    "direction",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        to="directories.direction",
                        verbose_name="Направление",
                    ),
                ),
            ],
            options={
                "verbose_name": "Задача",
                "verbose_name_plural": "Задачи",
                "default_permissions": ("add", "change", "view"),
                "ordering": ["-priority", "-created_at", "-pk"],
            },
        ),
        migrations.CreateModel(
            name="TaskOrganization",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                (
                    "organization",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT, to="directories.organization"
                    ),
                ),
                (
                    "task",
                    models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, to="tasks.task"),
                ),
            ],
            options={"default_permissions": ()},
        ),
        migrations.AddField(
            model_name="task",
            name="organizations",
            field=models.ManyToManyField(
                blank=True,
                related_name="+",
                through="tasks.TaskOrganization",
                to="directories.organization",
                verbose_name="Организации",
            ),
        ),
        migrations.CreateModel(
            name="TaskEvent",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                (
                    "kind",
                    models.CharField(
                        choices=[
                            ("registered", "Задача зарегистрирована"),
                            ("taken", "Задача принята в работу"),
                            ("completed", "Задача завершена"),
                            ("comment", "Комментарий"),
                        ],
                        max_length=20,
                    ),
                ),
                ("text", models.TextField(blank=True)),
                ("details", models.JSONField(default=dict, editable=False)),
                (
                    "created_at",
                    models.DateTimeField(default=django.utils.timezone.now, editable=False),
                ),
                ("command_key", models.UUIDField(editable=False, null=True)),
                (
                    "actor",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="+",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
                (
                    "task",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="events",
                        to="tasks.task",
                    ),
                ),
            ],
            options={
                "ordering": ["-pk"],
                "default_permissions": (),
                "constraints": [
                    models.CheckConstraint(
                        condition=models.Q(kind="registered")
                        | models.Q(kind="taken")
                        | models.Q(kind="completed")
                        | models.Q(kind="comment"),
                        name="tasks_event_kind_valid",
                    ),
                    models.CheckConstraint(
                        condition=models.Q(kind="registered")
                        | models.Q(kind="taken")
                        | models.Q(text__regex=r"\S"),
                        name="tasks_event_text_present",
                    ),
                    models.UniqueConstraint(
                        fields=("task", "actor", "command_key"), name="tasks_event_command_unique"
                    ),
                    models.UniqueConstraint(
                        fields=("task",), condition=models.Q(kind="registered"), name="tasks_event_registration_unique"
                    ),
                ],
            },
        ),
        migrations.AddConstraint(
            model_name="taskorganization",
            constraint=models.UniqueConstraint(
                fields=("task", "organization"), name="tasks_task_organization_unique"
            ),
        ),
        migrations.AddConstraint(
            model_name="task",
            constraint=models.CheckConstraint(
                condition=models.Q(("description__regex", "\\S"), ("title__regex", "\\S")),
                name="tasks_task_content_present",
            ),
        ),
        migrations.AddConstraint(
            model_name="task",
            constraint=models.CheckConstraint(
                condition=models.Q(status="new")
                | models.Q(status="in_progress")
                | models.Q(status="completed"),
                name="tasks_task_status_valid",
            ),
        ),
        migrations.AddConstraint(
            model_name="task",
            constraint=models.CheckConstraint(
                condition=models.Q(("priority__in", [1, 2, 3])), name="tasks_task_priority_valid"
            ),
        ),
        migrations.AddConstraint(
            model_name="task",
            constraint=models.CheckConstraint(
                condition=models.Q(status="new", assignee__isnull=True)
                | (
                    models.Q(assignee__isnull=False)
                    & (models.Q(status="in_progress") | models.Q(status="completed"))
                ),
                name="tasks_task_assignee_by_status",
            ),
        ),
        migrations.AddConstraint(
            model_name="task",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(("period_end__isnull", True), ("period_start__isnull", True)),
                    models.Q(
                        ("period_end__gte", models.F("period_start")),
                        ("period_end__isnull", False),
                        ("period_start__isnull", False),
                    ),
                    _connector="OR",
                ),
                name="tasks_task_period_valid",
            ),
        ),
        migrations.AddConstraint(
            model_name="task",
            constraint=models.CheckConstraint(
                condition=models.Q(("version__gte", 1)), name="tasks_task_version_positive"
            ),
        ),
        migrations.AddConstraint(
            model_name="task",
            constraint=models.UniqueConstraint(
                fields=("created_by", "registration_key"), name="tasks_task_registration_unique"
            ),
        ),
        migrations.RunPython(finalize_schema, migrations.RunPython.noop),
    ]
