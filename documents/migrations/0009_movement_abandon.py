from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("documents", "0008_replacement_abandon")]

    operations = [
        migrations.AddField(
            model_name="documentmovement", name="abandoned_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="documentmovement", name="abandon_reason",
            field=models.TextField(blank=True, default=""), preserve_default=False,
        ),
        migrations.RemoveConstraint(
            model_name="documentmovement", name="documents_reclass_state_ck",
        ),
        migrations.AddConstraint(
            model_name="documentmovement",
            constraint=models.CheckConstraint(
                condition=(
                    (models.Q(completed=False) | models.Q(applied=True) | models.Q(kind="replaced"))
                    & models.Q(abandoned_at__isnull=True, abandon_reason="")
                ) | (
                    models.Q(completed=True, applied=False, abandoned_at__isnull=False,
                             abandon_reason__regex=r"\S")
                    & ~models.Q(kind="replaced")
                ),
                name="documents_reclass_state_ck",
            ),
        ),
    ]
