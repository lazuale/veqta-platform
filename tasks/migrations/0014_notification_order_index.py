from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("tasks", "0013_taskevent_anchor_index")]

    operations = [
        migrations.AddIndex(
            model_name="notification",
            index=models.Index(
                fields=["recipient", "-created_at", "-id"],
                name="tasks_notice_order_idx",
            ),
        ),
    ]
