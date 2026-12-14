import django.db.models.deletion
import django.utils.timezone
from django.conf import settings
from django.db import migrations, models
from django.db.models.functions import Lower

import documents.validators


class Migration(migrations.Migration):
    dependencies = [
        ("documents", "0003_archivepolicy"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.RemoveConstraint(
            model_name="documentevent", name="documents_event_kind_ck",
        ),
        migrations.AlterField(
            model_name="documentevent", name="kind",
            field=models.CharField(
                choices=[("registered", "Документ зарегистрирован"), ("reclassified", "Классификация изменена")],
                max_length=20,
            ),
        ),
        migrations.AddConstraint(
            model_name="documentevent",
            constraint=models.CheckConstraint(
                condition=models.Q(kind__in=["registered", "reclassified"]),
                name="documents_event_kind_ck",
            ),
        ),
        migrations.CreateModel(
            name="DocumentReclassification",
            fields=[
                ("id", models.UUIDField(editable=False, primary_key=True, serialize=False)),
                ("source_path", models.CharField(max_length=512, validators=[documents.validators.validate_archive_path])),
                ("target_path", models.CharField(max_length=512, validators=[documents.validators.validate_archive_path])),
                ("payload", models.JSONField()),
                ("created_at", models.DateTimeField(default=django.utils.timezone.now, editable=False)),
                ("applied", models.BooleanField(default=False)),
                ("completed", models.BooleanField(default=False)),
                ("document", models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name="+", to="documents.document")),
                ("actor", models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name="+", to=settings.AUTH_USER_MODEL)),
            ],
            options={
                "default_permissions": (),
                "constraints": [
                    models.UniqueConstraint(fields=["document"], condition=models.Q(completed=False), name="documents_reclass_document_uq"),
                    models.UniqueConstraint(Lower("target_path"), condition=models.Q(completed=False), name="documents_reclass_target_uq"),
                    models.CheckConstraint(condition=models.Q(completed=False) | models.Q(applied=True), name="documents_reclass_state_ck"),
                ],
            },
        ),
    ]
