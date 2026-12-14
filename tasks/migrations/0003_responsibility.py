from django.conf import settings
from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):
    dependencies = [
        ("tasks", "0002_waiting"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.AlterModelOptions(
            name="task",
            options={"verbose_name": "Задача", "verbose_name_plural": "Задачи",
                     "default_permissions": ("add", "change", "view"),
                     "ordering": ["-priority", "-created_at", "-pk"],
                     "permissions": (("coordinate_task", "Координация задач аналитиков своего отдела"),)},
        ),
        migrations.AddField(
            model_name="taskevent", name="previous_assignee",
            field=models.ForeignKey(to=settings.AUTH_USER_MODEL, on_delete=django.db.models.deletion.PROTECT,
                                    related_name="+", null=True, blank=True),
        ),
        migrations.AddField(
            model_name="taskevent", name="next_assignee",
            field=models.ForeignKey(to=settings.AUTH_USER_MODEL, on_delete=django.db.models.deletion.PROTECT,
                                    related_name="+", null=True, blank=True),
        ),
        migrations.AlterField(
            model_name="taskevent", name="kind",
            field=models.CharField(choices=[("registered", "Задача зарегистрирована"),
                ("taken", "Задача принята в работу"), ("completed", "Задача завершена"),
                ("comment", "Комментарий"), ("waiting", "Назначен следующий контроль"),
                ("resumed", "Работа продолжена"), ("claimed", "Ответственность принята"),
                ("assigned", "Ответственный назначен")], max_length=20),
        ),
        migrations.RemoveConstraint(model_name="task", name="tasks_task_assignee_by_status"),
        migrations.RemoveConstraint(model_name="taskevent", name="tasks_event_kind_valid"),
        migrations.AddConstraint(
            model_name="task",
            constraint=models.CheckConstraint(condition=models.Q(status="new") |
                (models.Q(assignee__isnull=False) & models.Q(status__in=["in_progress", "waiting", "completed"])),
                name="tasks_task_assignee_by_status"),
        ),
        migrations.AddConstraint(
            model_name="taskevent",
            constraint=models.CheckConstraint(condition=models.Q(kind="registered") |
                models.Q(kind="taken") | models.Q(kind="completed") | models.Q(kind="comment") |
                models.Q(kind="waiting") | models.Q(kind="resumed") | models.Q(kind="claimed") |
                models.Q(kind="assigned"), name="tasks_event_kind_valid"),
        ),
        migrations.AddConstraint(
            model_name="taskevent",
            constraint=models.CheckConstraint(
                condition=~models.Q(kind__in=["claimed", "assigned"]) |
                (models.Q(next_assignee__isnull=False) &
                 (models.Q(previous_assignee__isnull=True) | ~models.Q(previous_assignee=models.F("next_assignee"))) &
                 (~models.Q(kind="claimed") | models.Q(previous_assignee__isnull=False, next_assignee=models.F("actor")))),
                name="tasks_event_transfer_valid",
            ),
        ),
    ]
