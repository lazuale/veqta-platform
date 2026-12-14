import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("tasks", "0009_document_result_check")]

    operations = [
        migrations.AddField(
            model_name="task",
            name="additional_direction",
            field=models.ForeignKey(
                blank=True, null=True, on_delete=django.db.models.deletion.PROTECT,
                related_name="+", to="directories.direction", verbose_name="Дополнительное направление",
            ),
        ),
        migrations.AddConstraint(
            model_name="task",
            constraint=models.CheckConstraint(
                condition=models.Q(additional_direction__isnull=True)
                | ~models.Q(additional_direction=models.F("direction")),
                name="tasks_task_distinct_directions",
            ),
        ),
    ]
