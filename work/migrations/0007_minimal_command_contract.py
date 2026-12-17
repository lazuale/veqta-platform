from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [("work", "0006_reminders")]
    operations = [migrations.RemoveField(model_name="requestentry", name="fingerprint")]
