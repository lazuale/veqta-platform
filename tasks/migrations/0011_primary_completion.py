from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("tasks", "0010_additional_direction")]

    operations = [
        migrations.AlterField(
            model_name="taskevent", name="kind",
            field=models.CharField(
                max_length=20,
                choices=[
                    ("registered", "Задача зарегистрирована"),
                    ("taken", "Задача принята в работу"),
                    ("completed", "Задача завершена"),
                    ("comment", "Комментарий"),
                    ("waiting", "Назначен следующий контроль"),
                    ("resumed", "Работа продолжена"),
                    ("claimed", "Ответственность принята"),
                    ("assigned", "Ответственный назначен"),
                    ("cancelled", "Задача отменена"),
                    ("reopened", "Задача возобновлена"),
                    ("deleted", "Задача удалена"),
                    ("restored", "Задача восстановлена"),
                    ("edited", "Сведения о задаче изменены"),
                    ("document_attached", "Документ прикреплён"),
                    ("document_detached", "Документ исключён"),
                    ("primary_completed", "Работа по основному направлению выполнена"),
                ],
            ),
        ),
        migrations.RemoveConstraint(model_name="taskevent", name="tasks_event_kind_valid"),
        migrations.AddConstraint(
            model_name="taskevent",
            constraint=models.CheckConstraint(
                condition=models.Q(kind="registered")
                | models.Q(kind="taken")
                | models.Q(kind="completed")
                | models.Q(kind="comment") | models.Q(kind="waiting") | models.Q(kind="resumed")
                | models.Q(kind="claimed") | models.Q(kind="assigned")
                | models.Q(kind="cancelled") | models.Q(kind="reopened") | models.Q(kind="deleted") | models.Q(kind="restored")
                | models.Q(kind="edited") | models.Q(kind="document_attached") | models.Q(kind="document_detached")
                | models.Q(kind="primary_completed"),
                name="tasks_event_kind_valid",
            ),
        ),
    ]
