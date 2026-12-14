from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("tasks", "0004_lifecycle")]

    operations = [
        migrations.AlterField(
            model_name="taskevent", name="kind",
            field=models.CharField(choices=[("registered", "Задача зарегистрирована"),
                ("taken", "Задача принята в работу"), ("completed", "Задача завершена"),
                ("comment", "Комментарий"), ("waiting", "Назначен следующий контроль"),
                ("resumed", "Работа продолжена"), ("claimed", "Ответственность принята"),
                ("assigned", "Ответственный назначен"), ("cancelled", "Задача отменена"),
                ("reopened", "Задача возобновлена"), ("deleted", "Задача удалена"),
                ("restored", "Задача восстановлена"), ("edited", "Сведения о задаче изменены")], max_length=20),
        ),
        migrations.RemoveConstraint(model_name="taskevent", name="tasks_event_kind_valid"),
        migrations.RemoveConstraint(model_name="taskevent", name="tasks_event_text_present"),
        migrations.AddConstraint(
            model_name="taskevent",
            constraint=models.CheckConstraint(condition=models.Q(kind="registered") |
                models.Q(kind="taken") | models.Q(kind="completed") | models.Q(kind="comment") |
                models.Q(kind="waiting") | models.Q(kind="resumed") | models.Q(kind="claimed") |
                models.Q(kind="assigned") | models.Q(kind="cancelled") | models.Q(kind="reopened") |
                models.Q(kind="deleted") | models.Q(kind="restored") | models.Q(kind="edited"),
                name="tasks_event_kind_valid"),
        ),
        migrations.AddConstraint(
            model_name="taskevent",
            constraint=models.CheckConstraint(condition=models.Q(kind="registered") | models.Q(kind="taken") |
                models.Q(kind="resumed") | models.Q(kind="edited") | models.Q(text__regex=r"\S"),
                name="tasks_event_text_present"),
        ),
    ]
