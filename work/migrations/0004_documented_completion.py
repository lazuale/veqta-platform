from django.db import migrations, models
from django.db.models import Q


class Migration(migrations.Migration):
    dependencies = [("work", "0003_document_event_kinds")]

    operations = [
        migrations.RemoveConstraint(model_name="workevent", name="work_event_text_ck"),
        migrations.AddConstraint(
            model_name="workevent",
            constraint=models.CheckConstraint(
                condition=(
                    ~Q(kind__in=["cancelled", "reopened", "comment", "document_detached", "document_historical"])
                    | Q(text__regex=r"\S")
                ),
                name="work_event_text_ck",
            ),
        ),
    ]
