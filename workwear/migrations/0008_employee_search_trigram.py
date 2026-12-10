"""Добавляем нормализованное поле и индексы для поиска по подстроке."""

from django.contrib.postgres.indexes import GinIndex
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("workwear", "0007_historical_requests"),
    ]

    operations = [
        migrations.RunSQL(
            "CREATE SCHEMA veqta_extensions AUTHORIZATION CURRENT_USER",
            "DROP SCHEMA veqta_extensions",
        ),
        migrations.RunSQL(
            "CREATE EXTENSION pg_trgm WITH SCHEMA veqta_extensions",
            "DROP EXTENSION pg_trgm",
        ),
        migrations.AddField(
            model_name="employee",
            name="normalized_full_name",
            field=models.GeneratedField(
                expression=models.Func(
                    models.F("full_name"),
                    models.Value(
                        "АБВГДЕЁЖЗИЙКЛМНОПРСТУФХЦЧШЩЪЫЬЭЮЯABCDEFGHIJKLMNOPQRSTUVWXYZё–—"
                    ),
                    models.Value(
                        "абвгдеежзийклмнопрстуфхцчшщъыьэюяabcdefghijklmnopqrstuvwxyzе--"
                    ),
                    function="translate",
                    output_field=models.CharField(max_length=255),
                ),
                output_field=models.CharField(max_length=255),
                db_persist=True,
            ),
        ),
        migrations.AddIndex(
            model_name="employee",
            index=GinIndex(
                fields=["normalized_full_name"],
                opclasses=["veqta_extensions.gin_trgm_ops"],
                name="ww_emp_name_trgm_idx",
            ),
        ),
        migrations.AddField(
            model_name="employee",
            name="normalized_personnel_number",
            field=models.GeneratedField(
                expression=models.Func(
                    models.F("personnel_number"),
                    function="upper",
                    output_field=models.CharField(max_length=64),
                ),
                output_field=models.CharField(max_length=64),
                db_persist=True,
            ),
        ),
        migrations.RemoveIndex(
            model_name="employee",
            name="ww_emp_org_number_idx",
        ),
        migrations.AddIndex(
            model_name="employee",
            index=models.Index(
                fields=["organization", "normalized_personnel_number"],
                name="ww_emp_org_number_idx",
            ),
        ),
        migrations.AddIndex(
            model_name="employee",
            index=GinIndex(
                fields=["normalized_personnel_number"],
                opclasses=["veqta_extensions.gin_trgm_ops"],
                name="ww_emp_number_trgm_idx",
            ),
        ),
    ]
