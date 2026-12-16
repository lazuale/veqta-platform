from django.conf import settings
from django.db import migrations, models
from django.db.models import Q
from django.utils import timezone


class Migration(migrations.Migration):
    dependencies = [
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
        ("documents", "0001_initial"),
        ("work", "0002_document_links"),
    ]

    operations = [
        migrations.CreateModel(
            name="ArchiveBatch",
            fields=[
                ("id", models.UUIDField(primary_key=True, serialize=False, editable=False)),
                ("work", models.ForeignKey("work.work", on_delete=models.PROTECT, related_name="archive_batches")),
                ("actor", models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)),
                ("payload", models.JSONField()),
                ("active", models.BooleanField(default=True)),
                ("created_at", models.DateTimeField(default=timezone.now)),
            ],
            options={
                "default_permissions": (),
                "constraints": [
                    models.UniqueConstraint(fields=["work"], condition=Q(active=True), name="archive_batch_active_uq"),
                ],
            },
        ),
        migrations.CreateModel(
            name="AttachmentReceipt",
            fields=[
                ("id", models.UUIDField(primary_key=True, serialize=False, editable=False)),
                ("work", models.ForeignKey("work.work", on_delete=models.PROTECT)),
                ("document", models.ForeignKey("documents.document", on_delete=models.PROTECT)),
                ("actor", models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)),
                ("role", models.CharField(max_length=16)),
            ],
            options={
                "default_permissions": (),
                "constraints": [
                    models.CheckConstraint(
                        condition=Q(role__in=["basis", "material", "result"]),
                        name="archive_attachment_role_ck",
                    ),
                ],
            },
        ),
    ]
