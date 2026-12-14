from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("tasks", "0007_taskdocumentregistration")]

    operations = [
        migrations.RemoveConstraint(model_name="taskevent", name="tasks_event_text_present"),
        migrations.AddConstraint(
            model_name="taskevent",
            constraint=models.CheckConstraint(
                condition=models.Q(kind="registered") | models.Q(kind="taken") | models.Q(kind="resumed")
                | models.Q(kind="edited") | models.Q(kind="document_attached") | models.Q(text__regex=r"\S")
                | models.Q(
                    kind="completed", details__result_documents__0__document_id__isnull=False,
                    details__result_documents__0__sha256__regex=r"^[0-9a-f]{64}$",
                ),
                name="tasks_event_text_present",
            ),
        ),
    ]
