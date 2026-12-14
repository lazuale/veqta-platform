from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("tasks", "0008_document_result")]

    operations = [
        migrations.RemoveConstraint(model_name="taskevent", name="tasks_event_text_present"),
        migrations.AddConstraint(
            model_name="taskevent",
            constraint=models.CheckConstraint(
                condition=models.Q(kind="registered") | models.Q(kind="taken") | models.Q(kind="resumed")
                | models.Q(kind="edited") | models.Q(kind="document_attached") | models.Q(text__regex=r"\S")
                | models.Q(models.Case(
                    models.When(
                        kind="completed",
                        details__result_documents__0__document_id__regex=r"^[1-9][0-9]*$",
                        details__result_documents__0__title__regex=r"\S",
                        details__result_documents__0__sha256__regex=r"^[0-9a-f]{64}$",
                        then=models.Value(True),
                    ),
                    default=models.Value(False),
                    output_field=models.BooleanField(),
                )),
                name="tasks_event_text_present",
            ),
        ),
    ]
