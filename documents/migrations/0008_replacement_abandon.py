from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("documents", "0007_registration_abandon")]

    operations = [
        migrations.RemoveConstraint(
            model_name="documentmovement", name="documents_reclass_state_ck",
        ),
        migrations.AddConstraint(
            model_name="documentmovement",
            constraint=models.CheckConstraint(
                condition=models.Q(completed=False) | models.Q(applied=True) | models.Q(kind="replaced"),
                name="documents_reclass_state_ck",
            ),
        ),
    ]
