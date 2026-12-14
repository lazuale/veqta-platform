from django.db import migrations, models
from django.db.models.functions import Lower


class Migration(migrations.Migration):
    initial = True
    dependencies = []

    operations = [
        migrations.CreateModel(
            name="Department",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("code", models.CharField(max_length=64, unique=True, verbose_name="Код")),
                ("name", models.CharField(max_length=255, verbose_name="Наименование")),
                ("is_active", models.BooleanField(default=True, verbose_name="Активен")),
            ],
            options={
                "ordering": ["name", "pk"],
                "verbose_name": "Отдел",
                "verbose_name_plural": "Отделы",
                "constraints": [
                    models.CheckConstraint(condition=models.Q(code__regex=r"^[a-z][a-z0-9_]*$"), name="directories_department_code_ck"),
                    models.CheckConstraint(condition=models.Q(name__regex=r"\S"), name="directories_department_name_ck"),
                ],
            },
        ),
        migrations.CreateModel(
            name="Organization",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("name", models.CharField(max_length=255, verbose_name="Наименование")),
                ("external_id", models.CharField(blank=True, max_length=255, null=True, unique=True, verbose_name="Идентификатор 1С (orgExtId)")),
                ("source_name", models.CharField(blank=True, editable=False, max_length=255, verbose_name="Последнее название из 1С")),
                ("is_active", models.BooleanField(default=True, verbose_name="Активна")),
            ],
            options={
                "ordering": ["name", "pk"],
                "verbose_name": "Организация",
                "verbose_name_plural": "Организации",
                "constraints": [
                    models.CheckConstraint(condition=models.Q(name__regex=r"\S"), name="directories_organization_name_ck"),
                    models.CheckConstraint(condition=models.Q(external_id__isnull=True) | (models.Q(external_id__regex=r"^[^\s]+$") & models.Q(external_id=Lower("external_id"))), name="directories_organization_external_id_ck"),
                ],
            },
        ),
        migrations.CreateModel(
            name="Direction",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("code", models.CharField(max_length=64, unique=True, verbose_name="Код")),
                ("name", models.CharField(max_length=120, verbose_name="Наименование")),
                ("is_active", models.BooleanField(default=True, verbose_name="Активно")),
            ],
            options={
                "ordering": ["name", "pk"],
                "verbose_name": "Направление",
                "verbose_name_plural": "Направления",
                "constraints": [
                    models.CheckConstraint(condition=models.Q(code__regex=r"^[a-z][a-z0-9_]*$"), name="directories_direction_code_ck"),
                    models.CheckConstraint(condition=models.Q(name__regex=r"\S"), name="directories_direction_name_ck"),
                ],
            },
        ),
        migrations.RunSQL(
            """
            CREATE FUNCTION directories_guard_organization_identity()
            RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN
                IF NEW.id IS DISTINCT FROM OLD.id OR
                    (OLD.external_id IS NOT NULL AND NEW.external_id IS DISTINCT FROM OLD.external_id)
                THEN
                    RAISE EXCEPTION 'Идентификатор организации неизменяем'
                        USING ERRCODE = '23514',
                              CONSTRAINT = 'directories_organization_identity_immutable';
                END IF;
                RETURN NEW;
            END;
            $$;
            CREATE TRIGGER directories_organization_identity_bu
                BEFORE UPDATE ON directories_organization
                FOR EACH ROW EXECUTE FUNCTION directories_guard_organization_identity();
            """,
            reverse_sql="""
                DROP TRIGGER directories_organization_identity_bu ON directories_organization;
                DROP FUNCTION directories_guard_organization_identity();
            """,
        ),
    ]
