import django.db.models.deletion
import django.utils.timezone
from django.db import migrations, models
from django.db.models.functions import Lower

import documents.validators


class Migration(migrations.Migration):
    dependencies = [("documents", "0001_initial")]

    operations = [
        migrations.CreateModel(
            name="DocumentRegistration",
            fields=[
                ("id", models.UUIDField(editable=False, primary_key=True, serialize=False)),
                ("relative_path", models.CharField(max_length=512, validators=[documents.validators.validate_archive_path])),
                ("payload", models.JSONField()),
                ("created_at", models.DateTimeField(default=django.utils.timezone.now, editable=False)),
                ("document", models.OneToOneField(blank=True, null=True, on_delete=django.db.models.deletion.PROTECT, related_name="+", to="documents.document")),
            ],
            options={
                "default_permissions": (),
                "constraints": [
                    models.UniqueConstraint(Lower("relative_path"), condition=models.Q(document__isnull=True), name="documents_pending_path_ci_uq"),
                ],
            },
        ),
    ]
