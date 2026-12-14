from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("documents", "0004_documentreclassification")]

    operations = [
        migrations.RenameModel(
            old_name="DocumentReclassification", new_name="DocumentMovement",
        ),
        migrations.AddField(
            model_name="document", name="is_deleted",
            field=models.BooleanField(default=False, editable=False),
        ),
        migrations.AddField(
            model_name="documentmovement", name="kind",
            field=models.CharField(
                choices=[("reclassified", "Изменение классификации"), ("deleted", "Удаление"), ("restored", "Восстановление")],
                default="reclassified", max_length=20,
            ),
        ),
        migrations.AddField(
            model_name="documentmovement", name="reason",
            field=models.TextField(blank=True, default=""), preserve_default=False,
        ),
        migrations.AddConstraint(
            model_name="documentmovement",
            constraint=models.CheckConstraint(
                condition=models.Q(kind="reclassified", reason="")
                | models.Q(kind__in=["deleted", "restored"], reason__regex=r"\S"),
                name="documents_movement_reason_ck",
            ),
        ),
        migrations.RemoveConstraint(
            model_name="documentevent", name="documents_event_kind_ck",
        ),
        migrations.AlterField(
            model_name="documentevent", name="kind",
            field=models.CharField(
                choices=[("registered", "Документ зарегистрирован"), ("reclassified", "Классификация изменена"),
                         ("deleted", "Документ удалён"), ("restored", "Документ восстановлен")],
                max_length=20,
            ),
        ),
        migrations.AddConstraint(
            model_name="documentevent",
            constraint=models.CheckConstraint(
                condition=models.Q(kind__in=["registered", "reclassified", "deleted", "restored"]),
                name="documents_event_kind_ck",
            ),
        ),
    ]
