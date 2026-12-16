from django.db import migrations, models


class Migration(migrations.Migration):
    initial = True
    dependencies = []
    operations = [
        migrations.CreateModel(
            name="Direction",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("code", models.CharField(max_length=64, unique=True, verbose_name="Код")),
                ("name", models.CharField(max_length=120, verbose_name="Наименование")),
                ("is_active", models.BooleanField(default=True, verbose_name="Активно")),
            ],
            options={
                "verbose_name": "Направление",
                "verbose_name_plural": "Направления",
                "ordering": ["name", "pk"],
                "abstract": False,
                "constraints": [
                    models.CheckConstraint(condition=models.Q(("code__regex", "^[a-z][a-z0-9_]*$")), name="directories_direction_code_ck"),
                    models.CheckConstraint(condition=models.Q(("name__regex", "\\S")), name="directories_direction_name_ck"),
                ],
            },
        ),
        migrations.CreateModel(
            name="Operation",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("code", models.CharField(max_length=64, unique=True, verbose_name="Код")),
                ("name", models.CharField(max_length=120, verbose_name="Наименование")),
                ("is_active", models.BooleanField(default=True, verbose_name="Активно")),
            ],
            options={
                "verbose_name": "Операция",
                "verbose_name_plural": "Операции",
                "ordering": ["name", "pk"],
                "abstract": False,
                "constraints": [
                    models.CheckConstraint(condition=models.Q(("code__regex", "^[a-z][a-z0-9_]*$")), name="directories_operation_code_ck"),
                    models.CheckConstraint(condition=models.Q(("name__regex", "\\S")), name="directories_operation_name_ck"),
                ],
            },
        ),
        migrations.CreateModel(
            name="Organization",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("code", models.CharField(max_length=64, unique=True, verbose_name="Код")),
                ("name", models.CharField(max_length=255, verbose_name="Наименование")),
                ("is_active", models.BooleanField(default=True, verbose_name="Активно")),
                ("short_name", models.CharField(blank=True, default="", max_length=120, verbose_name="Краткое наименование")),
            ],
            options={
                "verbose_name": "Организация",
                "verbose_name_plural": "Организации",
                "ordering": ["name", "pk"],
                "abstract": False,
                "constraints": [
                    models.CheckConstraint(condition=models.Q(("code__regex", "^[a-z][a-z0-9_]*$")), name="directories_organization_code_ck"),
                    models.CheckConstraint(condition=models.Q(("name__regex", "\\S")), name="directories_organization_name_ck"),
                ],
            },
        ),
        migrations.CreateModel(
            name="Site",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("code", models.CharField(max_length=64, unique=True, verbose_name="Код")),
                ("name", models.CharField(max_length=255, verbose_name="Наименование")),
                ("is_active", models.BooleanField(default=True, verbose_name="Активно")),
            ],
            options={
                "verbose_name": "Участок",
                "verbose_name_plural": "Участки",
                "ordering": ["name", "pk"],
                "abstract": False,
                "constraints": [
                    models.CheckConstraint(condition=models.Q(("code__regex", "^[a-z][a-z0-9_]*$")), name="directories_site_code_ck"),
                    models.CheckConstraint(condition=models.Q(("name__regex", "\\S")), name="directories_site_name_ck"),
                ],
            },
        ),
        migrations.CreateModel(
            name="DocumentType",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("code", models.CharField(max_length=64, unique=True, verbose_name="Код")),
                ("name", models.CharField(max_length=120, verbose_name="Наименование")),
                ("is_active", models.BooleanField(default=True, verbose_name="Активно")),
            ],
            options={
                "verbose_name": "Вид документа",
                "verbose_name_plural": "Виды документов",
                "ordering": ["name", "pk"],
                "abstract": False,
                "constraints": [
                    models.CheckConstraint(condition=models.Q(("code__regex", "^[a-z][a-z0-9_]*$")), name="directories_documenttype_code_ck"),
                    models.CheckConstraint(condition=models.Q(("name__regex", "\\S")), name="directories_documenttype_name_ck"),
                ],
            },
        ),
    ]
