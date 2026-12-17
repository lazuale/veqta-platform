import django.db.models.deletion
from django.db import migrations, models
from django.db.models import Q


def remove_resolved_moves(apps, schema_editor):
    operation = apps.get_model("documents", "ArchiveOperation")
    event = apps.get_model("documents", "DocumentEvent")
    db = schema_editor.connection.alias
    # Prevent any old writer from adding a MOVE between the guard and DDL.
    schema_editor.execute("LOCK TABLE documents_archiveoperation IN ACCESS EXCLUSIVE MODE")
    moves = operation.objects.using(db).filter(kind="move")
    unresolved = moves.filter(state__in=["pending", "committed"])
    if unresolved.exists():
        raise RuntimeError("SF-02.2: unresolved MOVE; reconcile using the previous release before migration.")
    for row in moves.filter(state="done").iterator():
        if not event.objects.using(db).filter(
            command_key=row.pk, document_id=row.document_id, kind="path_changed",
            details__changes__relative_path__old=row.source_path,
            details__changes__relative_path__new=row.target_path,
        ).exists():
            raise RuntimeError("SF-02.2: completed MOVE lacks its historical path fact; manual review required.")
    # Only resolved experimental technical records are discarded; history is untouched.
    moves.delete()


class Migration(migrations.Migration):
    dependencies = [("documents", "0004_independent_originals")]
    operations = [
        migrations.RunPython(remove_resolved_moves),
        migrations.RemoveConstraint(model_name="archiveoperation", name="archive_operation_kind_ck"),
        migrations.RemoveConstraint(model_name="archiveoperation", name="archive_operation_publish_uq"),
        migrations.RemoveConstraint(model_name="archiveoperation", name="archive_operation_active_move_uq"),
        migrations.RemoveIndex(model_name="archiveoperation", name="archive_operation_source_idx"),
        migrations.RemoveField(model_name="archiveoperation", name="kind"),
        migrations.RemoveField(model_name="archiveoperation", name="source_path"),
        migrations.AlterField(
            model_name="archiveoperation", name="work",
            field=models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, to="work.work"),
        ),
        migrations.AddConstraint(
            model_name="archiveoperation",
            constraint=models.CheckConstraint(
                condition=Q(state__in=["pending", "aborted"], document__isnull=True)
                | Q(state__in=["committed", "done"], document__isnull=False),
                name="archive_operation_document_ck",
            ),
        ),
        migrations.AddConstraint(
            model_name="archiveoperation",
            constraint=models.UniqueConstraint(
                fields=["document"], condition=Q(document__isnull=False),
                name="archive_operation_publish_uq",
            ),
        ),
        migrations.DeleteModel(name="DocumentCorrectionReceipt"),
    ]
