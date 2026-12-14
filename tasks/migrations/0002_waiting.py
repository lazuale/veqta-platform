from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("tasks", "0001_initial")]

    operations = [
        migrations.AddField(
            model_name="task", name="wait_until",
            field=models.DateTimeField(blank=True, null=True, verbose_name="Следующий контроль"),
        ),
        migrations.AddField(
            model_name="task", name="wait_reason",
            field=models.TextField(blank=True, default="", verbose_name="Причина ожидания"),
            preserve_default=False,
        ),
        migrations.AlterField(
            model_name="task", name="status",
            field=models.CharField(choices=[("new", "Новая"), ("in_progress", "В работе"), ("waiting", "Ожидание"), ("completed", "Завершена")], default="new", max_length=20, verbose_name="Состояние"),
        ),
        migrations.AlterField(
            model_name="taskevent", name="kind",
            field=models.CharField(choices=[("registered", "Задача зарегистрирована"), ("taken", "Задача принята в работу"), ("completed", "Задача завершена"), ("comment", "Комментарий"), ("waiting", "Назначен следующий контроль"), ("resumed", "Работа продолжена")], max_length=20),
        ),
        migrations.RemoveConstraint(model_name="task", name="tasks_task_status_valid"),
        migrations.RemoveConstraint(model_name="task", name="tasks_task_assignee_by_status"),
        migrations.RemoveConstraint(model_name="taskevent", name="tasks_event_kind_valid"),
        migrations.RemoveConstraint(model_name="taskevent", name="tasks_event_text_present"),
        migrations.AddConstraint(
            model_name="task",
            constraint=models.CheckConstraint(condition=models.Q(status="new") | models.Q(status="in_progress") | models.Q(status="waiting") | models.Q(status="completed"), name="tasks_task_status_valid"),
        ),
        migrations.AddConstraint(
            model_name="task",
            constraint=models.CheckConstraint(condition=models.Q(status="new", assignee__isnull=True) | (models.Q(assignee__isnull=False) & models.Q(status__in=["in_progress", "waiting", "completed"])), name="tasks_task_assignee_by_status"),
        ),
        migrations.AddConstraint(
            model_name="task",
            constraint=models.CheckConstraint(condition=models.Q(status="waiting", wait_until__isnull=False, wait_reason__regex=r"\S") | (~models.Q(status="waiting") & models.Q(wait_until__isnull=True, wait_reason="")), name="tasks_task_wait_valid"),
        ),
        migrations.AddConstraint(
            model_name="taskevent",
            constraint=models.CheckConstraint(condition=models.Q(kind="registered") | models.Q(kind="taken") | models.Q(kind="completed") | models.Q(kind="comment") | models.Q(kind="waiting") | models.Q(kind="resumed"), name="tasks_event_kind_valid"),
        ),
        migrations.AddConstraint(
            model_name="taskevent",
            constraint=models.CheckConstraint(condition=models.Q(kind="registered") | models.Q(kind="taken") | models.Q(kind="resumed") | models.Q(text__regex=r"\S"), name="tasks_event_text_present"),
        ),
    ]
