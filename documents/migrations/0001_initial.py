from django.conf import settings
from django.db import migrations, models
from django.db.models import F, Q
from django.db.models.functions import Lower
from django.utils import timezone


class Migration(migrations.Migration):
    initial = True

    dependencies = [
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
        ("directories", "0002_seed_classifiers"),
        ("work", "0001_initial"),
    ]

    operations = [
        migrations.CreateModel(
            name="Document",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("direction", models.ForeignKey("directories.direction", on_delete=models.PROTECT, verbose_name="Направление", related_name="%(app_label)s_%(class)s_records")),
                ("organizations", models.ManyToManyField("directories.organization", blank=True, verbose_name="Организации", related_name="%(app_label)s_%(class)s_records")),
                ("sites", models.ManyToManyField("directories.site", blank=True, verbose_name="Участки", related_name="%(app_label)s_%(class)s_records")),
                ("period_start", models.DateField("Начало периода", null=True, blank=True)),
                ("period_end", models.DateField("Конец периода", null=True, blank=True)),
                ("document_type", models.ForeignKey("directories.documenttype", on_delete=models.PROTECT, verbose_name="Вид документа")),
                ("subject", models.CharField("Уточнение предмета", max_length=255, blank=True, default="")),
                ("number", models.CharField("Номер документа", max_length=120, blank=True, default="")),
                ("document_date", models.DateField("Дата документа", blank=True, null=True)),
                ("registered_by", models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="registered_documents")),
                ("registered_at", models.DateTimeField(default=timezone.now)),
                ("original_filename", models.CharField(max_length=255)),
                ("size_bytes", models.PositiveBigIntegerField()),
                ("sha256", models.CharField(max_length=64, db_index=True)),
                ("relative_path", models.CharField(max_length=512)),
                ("revision", models.PositiveIntegerField(default=1)),
            ],
            options={
                "abstract": False,
                "default_permissions": (),
                "constraints": [
                    models.CheckConstraint(
                        condition=(Q(period_start__isnull=True, period_end__isnull=True) | Q(period_start__isnull=False, period_end__isnull=False, period_start__lte=F("period_end"))),
                        name="documents_document_period_ck",
                    ),
                    models.UniqueConstraint(Lower("relative_path"), name="documents_path_uq"),
                    models.CheckConstraint(
                        condition=Q(original_filename__regex=r"\S") & ~Q(original_filename__regex=r"[/\\]"),
                        name="documents_filename_ck",
                    ),
                    models.CheckConstraint(condition=Q(relative_path__regex=r"\S"), name="documents_path_ck"),
                    models.CheckConstraint(
                        condition=Q(size_bytes__gt=0, sha256__regex=r"^[0-9a-f]{64}$", revision__gte=1),
                        name="documents_content_ck",
                    ),
                ],
                "indexes": [
                    models.Index(fields=["-registered_at", "-id"], name="documents_registered_idx"),
                ],
            },
        ),
        migrations.CreateModel(
            name="DocumentIdentifier",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("document", models.ForeignKey("documents.document", on_delete=models.PROTECT, related_name="identifiers")),
                ("value", models.CharField(max_length=255)),
                ("normalized", models.CharField(max_length=512, db_index=True)),
            ],
            options={
                "default_permissions": (),
                "constraints": [
                    models.UniqueConstraint(fields=["document", "value"], name="documents_identifier_value_uq"),
                    models.CheckConstraint(condition=Q(value__regex=r"\S", normalized__regex=r"\S"), name="documents_identifier_text_ck"),
                ],
            },
        ),
        migrations.CreateModel(
            name="ArchiveOperation",
            fields=[
                ("id", models.UUIDField(primary_key=True, editable=False, serialize=False)),
                ("state", models.CharField(max_length=16, choices=[("pending", "Pending"), ("committed", "Committed"), ("done", "Done"), ("aborted", "Aborted")], default="pending")),
                ("actor", models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)),
                ("work", models.ForeignKey("work.work", on_delete=models.PROTECT)),
                ("document", models.ForeignKey("documents.document", on_delete=models.PROTECT, null=True, blank=True, related_name="archive_operations")),
                ("target_path", models.CharField(max_length=512)),
                ("size_bytes", models.PositiveBigIntegerField()),
                ("sha256", models.CharField(max_length=64)),
                ("payload", models.JSONField()),
                ("created_at", models.DateTimeField(default=timezone.now)),
                ("finished_at", models.DateTimeField(null=True, blank=True)),
                ("reason", models.TextField(blank=True, default="")),
            ],
            options={
                "default_permissions": (),
                "constraints": [
                    models.CheckConstraint(
                        condition=(
                            Q(state="pending", document__isnull=True, finished_at__isnull=True, reason="")
                            | Q(state="committed", document__isnull=False, finished_at__isnull=True, reason="")
                            | Q(state="done", document__isnull=False, finished_at__isnull=False, reason="")
                            | Q(state="aborted", document__isnull=True, finished_at__isnull=False, reason__regex=r"\S")
                        ),
                        name="archive_operation_state_ck",
                    ),
                    models.CheckConstraint(
                        condition=Q(size_bytes__gt=0, sha256__regex=r"^[0-9a-f]{64}$", target_path__regex=r"\S"),
                        name="archive_operation_content_ck",
                    ),
                    models.UniqueConstraint(Lower("target_path"), condition=Q(state__in=["pending", "committed"]), name="archive_operation_path_uq"),
                    models.UniqueConstraint(fields=["document"], condition=Q(document__isnull=False), name="archive_operation_document_uq"),
                ],
                "indexes": [models.Index(fields=["state", "created_at"], name="archive_operation_state_idx")],
            },
        ),
    ]
