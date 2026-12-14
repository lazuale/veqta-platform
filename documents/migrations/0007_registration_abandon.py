from django.db import migrations, models
from django.db.models.functions import Lower


class Migration(migrations.Migration):
    dependencies = [("documents", "0006_documentreplacement")]

    operations = [
        migrations.AddField(
            model_name="documentregistration",
            name="abandoned_at",
            field=models.DateTimeField(null=True, blank=True, editable=False),
        ),
        migrations.AddField(
            model_name="documentregistration",
            name="abandon_reason",
            field=models.CharField(max_length=2000, blank=True, editable=False, default=""),
            preserve_default=False,
        ),
        migrations.RemoveConstraint(
            model_name="documentregistration", name="documents_pending_path_ci_uq",
        ),
        migrations.AddConstraint(
            model_name="documentregistration",
            constraint=models.UniqueConstraint(
                Lower("relative_path"),
                condition=models.Q(document__isnull=True, abandoned_at__isnull=True),
                name="documents_pending_path_ci_uq",
            ),
        ),
        migrations.AddConstraint(
            model_name="documentregistration",
            constraint=models.CheckConstraint(
                condition=models.Q(abandoned_at__isnull=True, abandon_reason="")
                | models.Q(abandoned_at__isnull=False, document__isnull=True, abandon_reason__regex=r"\S"),
                name="documents_registration_abandon_ck",
            ),
        ),
    ]
