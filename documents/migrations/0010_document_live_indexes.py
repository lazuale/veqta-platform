from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("documents", "0009_movement_abandon")]

    operations = [
        migrations.AddIndex(
            model_name="document",
            index=models.Index(
                fields=["-registered_at", "-id"],
                condition=models.Q(is_deleted=False),
                name="documents_live_order_idx",
            ),
        ),
        migrations.AddIndex(
            model_name="document",
            index=models.Index(
                fields=["relative_path"],
                opclasses=["varchar_pattern_ops"],
                condition=models.Q(is_deleted=False),
                name="documents_live_path_idx",
            ),
        ),
    ]
