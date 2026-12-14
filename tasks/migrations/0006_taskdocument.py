import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("tasks", "0005_editing"),
        ("documents", "0006_documentreplacement"),
    ]

    operations = [
        migrations.CreateModel(
            name="TaskDocument",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("role", models.CharField(choices=[("basis", "Основание"), ("material", "Материалы"), ("result", "Результат")], max_length=16)),
                ("task", models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name="document_links", to="tasks.task")),
                ("document", models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name="task_links", to="documents.document")),
            ],
            options={
                "default_permissions": (),
                "constraints": [
                    models.UniqueConstraint(fields=["task", "document", "role"], name="tasks_document_role_uq"),
                    models.CheckConstraint(condition=models.Q(role__in=["basis", "material", "result"]), name="tasks_document_role_ck"),
                ],
            },
        ),
        migrations.AlterField(
            model_name="taskevent", name="kind",
            field=models.CharField(choices=[("registered", "Задача зарегистрирована"),
                ("taken", "Задача принята в работу"), ("completed", "Задача завершена"),
                ("comment", "Комментарий"), ("waiting", "Назначен следующий контроль"),
                ("resumed", "Работа продолжена"), ("claimed", "Ответственность принята"),
                ("assigned", "Ответственный назначен"), ("cancelled", "Задача отменена"),
                ("reopened", "Задача возобновлена"), ("deleted", "Задача удалена"),
                ("restored", "Задача восстановлена"), ("edited", "Сведения о задаче изменены"),
                ("document_attached", "Документ прикреплён"), ("document_detached", "Документ исключён")], max_length=20),
        ),
        migrations.RemoveConstraint(model_name="taskevent", name="tasks_event_kind_valid"),
        migrations.RemoveConstraint(model_name="taskevent", name="tasks_event_text_present"),
        migrations.AddConstraint(
            model_name="taskevent",
            constraint=models.CheckConstraint(condition=models.Q(kind="registered") |
                models.Q(kind="taken") | models.Q(kind="completed") | models.Q(kind="comment") |
                models.Q(kind="waiting") | models.Q(kind="resumed") | models.Q(kind="claimed") |
                models.Q(kind="assigned") | models.Q(kind="cancelled") | models.Q(kind="reopened") |
                models.Q(kind="deleted") | models.Q(kind="restored") | models.Q(kind="edited") |
                models.Q(kind="document_attached") | models.Q(kind="document_detached"),
                name="tasks_event_kind_valid"),
        ),
        migrations.AddConstraint(
            model_name="taskevent",
            constraint=models.CheckConstraint(condition=models.Q(kind="registered") | models.Q(kind="taken") |
                models.Q(kind="resumed") | models.Q(kind="edited") | models.Q(kind="document_attached") |
                models.Q(text__regex=r"\S"), name="tasks_event_text_present"),
        ),
    ]
