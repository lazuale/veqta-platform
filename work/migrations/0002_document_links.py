from django.db import migrations, models
from django.db.models import Q


class Migration(migrations.Migration):
    dependencies = [
        ("work", "0001_initial"),
        ("documents", "0001_initial"),
    ]

    operations = [
        migrations.AlterField(
            model_name="workevent", name="kind",
            field=models.CharField(max_length=32, choices=[
                ("registered", "Работа зарегистрирована"), ("edited", "Реквизиты изменены"),
                ("assigned", "Ответственный изменён"), ("completed", "Работа завершена"),
                ("cancelled", "Работа отменена"), ("reopened", "Работа возобновлена"),
                ("comment", "Комментарий"), ("document_attached", "Документ прикреплён"),
            ]),
        ),
        migrations.RemoveConstraint(model_name="workevent", name="work_event_kind_ck"),
        migrations.AddConstraint(
            model_name="workevent",
            constraint=models.CheckConstraint(
                condition=Q(kind__in=[
                    "registered", "edited", "assigned", "completed",
                    "cancelled", "reopened", "comment", "document_attached",
                ]),
                name="work_event_kind_ck",
            ),
        ),
        migrations.CreateModel(
            name="WorkDocument",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("work", models.ForeignKey("work.work", on_delete=models.PROTECT, related_name="document_links")),
                ("document", models.ForeignKey("documents.document", on_delete=models.PROTECT, related_name="work_links")),
                ("role", models.CharField("Назначение", max_length=16, choices=[("basis", "Основание"), ("material", "Материал"), ("result", "Результат")])),
            ],
            options={
                "default_permissions": (),
                "constraints": [
                    models.UniqueConstraint(fields=["work", "document", "role"], name="work_document_role_uq"),
                    models.CheckConstraint(condition=Q(role__in=["basis", "material", "result"]), name="work_document_role_ck"),
                ],
            },
        ),
        migrations.CreateModel(
            name="WorkEventDocument",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("event", models.ForeignKey("work.workevent", on_delete=models.PROTECT, related_name="document_links")),
                ("document", models.ForeignKey("documents.document", on_delete=models.PROTECT, related_name="work_event_links")),
            ],
            options={
                "default_permissions": (),
                "constraints": [
                    models.UniqueConstraint(fields=["event", "document"], name="work_event_document_uq"),
                ],
            },
        ),
    ]
