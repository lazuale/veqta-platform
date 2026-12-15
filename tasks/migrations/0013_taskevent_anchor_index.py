from django.db import migrations, models
from django.db.models import Q


class Migration(migrations.Migration):
    dependencies = [("tasks", "0012_notification")]

    operations = [
        migrations.AddIndex(
            model_name="taskevent",
            index=models.Index(
                fields=["task", "id"],
                condition=Q(kind__in=("registered", "edited", "reopened", "waiting", "resumed", "completed", "cancelled", "assigned")),
                name="tasks_event_anchor_idx",
            ),
        ),
    ]
