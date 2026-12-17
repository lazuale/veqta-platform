from django.db import migrations, models
from django.db.models import Q
from django.db.models.functions import Lower
from django.utils import timezone


def resolve_legacy_states(apps, schema_editor):
    operation = apps.get_model("documents", "ArchiveOperation")
    history = apps.get_model("work", "WorkEventDocument")
    db = schema_editor.connection.alias
    schema_editor.execute("LOCK TABLE documents_archiveoperation IN ACCESS EXCLUSIVE MODE")
    rows = operation.objects.using(db)
    if rows.filter(state="pending").exists():
        raise RuntimeError("SF-02.4: resolve pending attempts using the previous release before migration.")
    for row in rows.filter(state__in=["committed", "done"]).select_related("document").iterator():
        document = row.document
        if document is None or (row.target_path, row.size_bytes, row.sha256) != (
            document.relative_path, document.size_bytes, document.sha256
        ):
            raise RuntimeError("SF-02.4: publication metadata mismatch; operator review required.")
        if document.registered_by_id != row.actor_id or not history.objects.using(db).filter(
            document_id=document.pk, event__work_id=row.work_id, event__actor_id=row.actor_id,
            event__kind__in=["document_attached", "document_historical"],
        ).exists():
            raise RuntimeError("SF-02.4: missing original publication history; operator review required.")
        rows.filter(pk=row.pk).update(state="published", finished_at=row.finished_at or timezone.now())


class Migration(migrations.Migration):
    dependencies = [("documents", "0005_immutable_archive"), ("work", "0007_minimal_command_contract")]
    operations = [
        migrations.RemoveConstraint(model_name="archiveoperation", name="archive_operation_state_ck"),
        migrations.RemoveConstraint(model_name="archiveoperation", name="archive_operation_document_ck"),
        migrations.RemoveConstraint(model_name="archiveoperation", name="archive_operation_path_uq"),
        migrations.RunPython(resolve_legacy_states),
        migrations.RemoveField(model_name="archiveoperation", name="payload"),
        migrations.AlterField(
            model_name="archiveoperation", name="state",
            field=models.CharField(choices=[("pending", "Pending"), ("published", "Published"),
                                           ("aborted", "Aborted")], default="pending", max_length=16),
        ),
        migrations.AddConstraint(
            model_name="archiveoperation",
            constraint=models.CheckConstraint(
                condition=Q(state="pending", finished_at__isnull=True, reason="")
                | Q(state="published", finished_at__isnull=False, reason="")
                | Q(state="aborted", finished_at__isnull=False, reason__regex=r"\S"),
                name="archive_operation_state_ck",
            ),
        ),
        migrations.AddConstraint(
            model_name="archiveoperation",
            constraint=models.CheckConstraint(
                condition=Q(state__in=["pending", "aborted"], document__isnull=True)
                | Q(state="published", document__isnull=False),
                name="archive_operation_document_ck",
            ),
        ),
        migrations.AddConstraint(
            model_name="archiveoperation",
            constraint=models.UniqueConstraint(
                Lower("target_path"), condition=Q(state="pending"), name="archive_operation_path_uq",
            ),
        ),
    ]
