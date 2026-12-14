import django.db.models.deletion
import django.utils.timezone
from django.conf import settings
from django.db import migrations, models
from django.db.models.functions import Lower
from psycopg import sql

import documents.validators
from config.database import database_role, revoke_relation_grants, verify_connection


def finalize_schema(apps, schema_editor):
    database = schema_editor.connection
    runtime = database_role(settings.VEQTA_ENV)
    verify_connection(database, database.settings_dict["NAME"], f"{runtime}_migrator")
    with database.cursor() as cursor:
        revoke_relation_grants(cursor, "documents_documentevent")
        cursor.execute(sql.SQL("GRANT SELECT, INSERT ON public.documents_documentevent TO {}").format(sql.Identifier(runtime)))
        cursor.execute(sql.SQL("REVOKE DELETE ON public.documents_document FROM {}").format(sql.Identifier(runtime)))
    for statement in schema_editor.deferred_sql:
        schema_editor.execute(statement, None)
    schema_editor.deferred_sql.clear()


class Migration(migrations.Migration):
    initial = True

    dependencies = [
        ("directories", "0001_initial"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.CreateModel(
            name="DocumentType",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("code", models.CharField("Код", max_length=64, unique=True)),
                ("name", models.CharField("Наименование", max_length=120)),
                ("is_active", models.BooleanField("Активен", default=True)),
            ],
            options={
                "verbose_name": "Вид документа",
                "verbose_name_plural": "Виды документов",
                "ordering": ["name","pk"],
                "default_permissions": ("add", "change", "view",),
                "constraints": [
                    models.CheckConstraint(condition=models.Q(code__regex=r"^[a-z][a-z0-9_]*$"), name="documents_type_code_ck"),
                    models.CheckConstraint(condition=models.Q(name__regex=r"\S"), name="documents_type_name_ck"),
                ],
            },
        ),
        migrations.CreateModel(
            name="Document",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("title", models.CharField("Наименование", max_length=255)),
                ("document_type", models.ForeignKey("documents.DocumentType", on_delete=django.db.models.deletion.PROTECT, verbose_name="Вид документа")),
                ("direction", models.ForeignKey("directories.Direction", on_delete=django.db.models.deletion.PROTECT, verbose_name="Направление")),
                ("organization_scope", models.CharField("Принадлежность", max_length=16, choices=[("organizations", "По организациям"), ("common", "Общие")])),
                ("document_date", models.DateField("Дата документа", null=True, blank=True)),
                ("period_start", models.DateField("Период с", null=True, blank=True)),
                ("period_end", models.DateField("Период по", null=True, blank=True)),
                ("registered_by", models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=django.db.models.deletion.PROTECT, related_name="+", editable=False)),
                ("registered_at", models.DateTimeField(default=django.utils.timezone.now, editable=False)),
                ("original_filename", models.CharField("Исходное имя", max_length=255, editable=False)),
                ("size_bytes", models.PositiveBigIntegerField("Размер, байт", editable=False)),
                ("sha256", models.CharField("SHA-256", max_length=64, editable=False, db_index=True)),
                ("relative_path", models.CharField("Фактический относительный путь", max_length=512, validators=[documents.validators.validate_archive_path], editable=False)),
            ],
            options={
                "verbose_name": "Документ",
                "verbose_name_plural": "Документы",
                "ordering": ["-registered_at","-pk"],
                "default_permissions": ("add", "change", "view",),
                "constraints": [
                    models.CheckConstraint(condition=models.Q(title__regex=r"\S", original_filename__regex=r"\S"), name="documents_doc_content_ck"),
                    models.CheckConstraint(condition=models.Q(organization_scope__in=["organizations", "common"]), name="documents_doc_scope_ck"),
                    models.CheckConstraint(condition=models.Q(period_start__isnull=True, period_end__isnull=True) | models.Q(period_start__isnull=False, period_end__gte=models.F("period_start"), period_end__isnull=False), name="documents_doc_period_ck"),
                    models.CheckConstraint(condition=models.Q(document_date__isnull=False) | models.Q(period_start__isnull=False), name="documents_doc_date_or_period_ck"),
                    models.CheckConstraint(condition=models.Q(sha256__regex=r"^[0-9a-f]{64}$", size_bytes__gte=0), name="documents_doc_bytes_ck"),
                    models.CheckConstraint(condition=models.Q(relative_path__regex=r"^[^/]+(/[^/]+)*$") & ~models.Q(relative_path__regex=r"(^|/)\.{1,2}(/|$)") & ~models.Q(relative_path__regex=r'[\\:*?"<>|]'), name="documents_doc_relative_path_ck"),
                    models.UniqueConstraint(Lower("relative_path"), name="documents_doc_path_ci_uq"),
                ],
            },
        ),
        migrations.CreateModel(
            name="DocumentOrganization",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("document", models.ForeignKey("documents.Document", on_delete=django.db.models.deletion.PROTECT)),
                ("organization", models.ForeignKey("directories.Organization", on_delete=django.db.models.deletion.PROTECT)),
            ],
            options={
                "default_permissions": (),
                "constraints": [
                    models.UniqueConstraint(fields=["document", "organization"], name="documents_doc_org_uq"),
                ],
            },
        ),
        migrations.CreateModel(
            name="DocumentEvent",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("document", models.ForeignKey("documents.Document", on_delete=django.db.models.deletion.PROTECT, related_name="events")),
                ("actor", models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=django.db.models.deletion.PROTECT, related_name="+")),
                ("kind", models.CharField(max_length=20, choices=[("registered", "Документ зарегистрирован")])),
                ("text", models.TextField(blank=True)),
                ("details", models.JSONField(default=dict, editable=False)),
                ("created_at", models.DateTimeField(default=django.utils.timezone.now, editable=False)),
            ],
            options={
                "ordering": ["-pk"],
                "default_permissions": (),
                "constraints": [
                    models.CheckConstraint(condition=models.Q(kind="registered"), name="documents_event_kind_ck"),
                    models.UniqueConstraint(fields=["document"], condition=models.Q(kind="registered"), name="documents_event_registration_uq"),
                ],
            },
        ),
        migrations.AddField(
            model_name="document", name="organizations",
            field=models.ManyToManyField(to="directories.organization", through="documents.DocumentOrganization", related_name="+", verbose_name="Организации", blank=True),
        ),
        migrations.RunSQL(
            """
            CREATE FUNCTION documents_guard_original()
            RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN
                IF (NEW.id, NEW.original_filename, NEW.size_bytes, NEW.sha256,
                    NEW.registered_by_id, NEW.registered_at)
                    IS DISTINCT FROM
                   (OLD.id, OLD.original_filename, OLD.size_bytes, OLD.sha256,
                    OLD.registered_by_id, OLD.registered_at)
                THEN
                    RAISE EXCEPTION 'Идентичность и байты оригинала неизменяемы'
                        USING ERRCODE = '23514',
                              CONSTRAINT = 'documents_original_immutable';
                END IF;
                RETURN NEW;
            END;
            $$;
            CREATE TRIGGER documents_original_bu
                BEFORE UPDATE ON documents_document
                FOR EACH ROW EXECUTE FUNCTION documents_guard_original();
            """,
            reverse_sql="""
                DROP TRIGGER documents_original_bu ON documents_document;
                DROP FUNCTION documents_guard_original();
            """,
        ),
        migrations.RunPython(finalize_schema, migrations.RunPython.noop),
    ]
