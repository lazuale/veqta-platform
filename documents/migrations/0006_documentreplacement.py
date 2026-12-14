import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("documents", "0005_documentmovement")]

    operations = [
        migrations.AddField(
            model_name="document", name="replaced_by",
            field=models.OneToOneField(blank=True, editable=False, null=True, on_delete=django.db.models.deletion.PROTECT, related_name="replaces", to="documents.document"),
        ),
        migrations.AddConstraint(
            model_name="document",
            constraint=models.CheckConstraint(condition=~models.Q(replaced_by=models.F("pk")), name="documents_replacement_not_self_ck"),
        ),
        migrations.AddField(
            model_name="documentmovement", name="replacement_registration",
            field=models.OneToOneField(blank=True, null=True, on_delete=django.db.models.deletion.PROTECT, related_name="replacement_movement", to="documents.documentregistration"),
        ),
        migrations.AlterField(
            model_name="documentmovement", name="kind",
            field=models.CharField(choices=[("reclassified", "Изменение классификации"), ("deleted", "Удаление"), ("restored", "Восстановление"), ("replaced", "Замена оригинала")], default="reclassified", max_length=20),
        ),
        migrations.RemoveConstraint(model_name="documentmovement", name="documents_movement_reason_ck"),
        migrations.AddConstraint(
            model_name="documentmovement",
            constraint=models.CheckConstraint(
                condition=models.Q(kind="reclassified", reason="")
                | models.Q(kind__in=["deleted", "restored", "replaced"], reason__regex=r"\S"),
                name="documents_movement_reason_ck",
            ),
        ),
        migrations.AddConstraint(
            model_name="documentmovement",
            constraint=models.CheckConstraint(
                condition=models.Q(kind="replaced", replacement_registration__isnull=False)
                | (~models.Q(kind="replaced") & models.Q(replacement_registration__isnull=True)),
                name="documents_movement_replacement_ck",
            ),
        ),
        migrations.AlterField(
            model_name="documentevent", name="kind",
            field=models.CharField(choices=[("registered", "Документ зарегистрирован"), ("reclassified", "Классификация изменена"), ("deleted", "Документ удалён"), ("restored", "Документ восстановлен"), ("replaced", "Документ заменён")], max_length=20),
        ),
        migrations.RemoveConstraint(model_name="documentevent", name="documents_event_kind_ck"),
        migrations.AddConstraint(
            model_name="documentevent",
            constraint=models.CheckConstraint(condition=models.Q(kind__in=["registered", "reclassified", "deleted", "restored", "replaced"]), name="documents_event_kind_ck"),
        ),
    ]
