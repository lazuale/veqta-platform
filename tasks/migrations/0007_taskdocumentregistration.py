import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("tasks", "0006_taskdocument")]

    operations = [
        migrations.CreateModel(
            name="TaskDocumentRegistration",
            fields=[
                ("registration", models.OneToOneField(
                    on_delete=django.db.models.deletion.PROTECT, primary_key=True,
                    related_name="task_intent", serialize=False, to="documents.documentregistration",
                )),
                ("task", models.ForeignKey(
                    on_delete=django.db.models.deletion.PROTECT,
                    related_name="document_registrations", to="tasks.task",
                )),
                ("role", models.CharField(choices=[("basis", "Основание"), ("material", "Материалы"),
                    ("result", "Результат")], max_length=16)),
                ("task_version", models.PositiveIntegerField()),
            ],
            options={
                "default_permissions": (),
                "constraints": [
                    models.CheckConstraint(condition=models.Q(role__in=["basis", "material", "result"], task_version__gte=1),
                        name="tasks_document_registration_context_ck"),
                ],
            },
        ),
    ]
