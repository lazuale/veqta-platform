import django.db.models.deletion
from django.db import migrations, models
from django.db.models.functions import Lower

import documents.validators


class Migration(migrations.Migration):
    dependencies = [("documents", "0002_documentregistration")]

    operations = [
        migrations.CreateModel(
            name="ArchivePolicy",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("folder", models.CharField(max_length=255, validators=[documents.validators.validate_archive_component], verbose_name="Каталог направления")),
                ("monthly", models.BooleanField(verbose_name="Размещать по месяцам")),
                ("direction", models.OneToOneField(on_delete=django.db.models.deletion.PROTECT, to="directories.direction", verbose_name="Направление")),
            ],
            options={
                "verbose_name": "Правило архивного размещения",
                "verbose_name_plural": "Правила архивного размещения",
                "default_permissions": ("add", "change", "view"),
                "constraints": [models.UniqueConstraint(Lower("folder"), name="documents_archive_folder_ci_uq")],
            },
        ),
    ]
