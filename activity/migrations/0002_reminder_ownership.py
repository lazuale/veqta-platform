from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [("activity", "0001_initial")]
    operations = [
        migrations.RunSQL(
            "ALTER TABLE reminder ADD CONSTRAINT reminder_request_work_fk "
            "FOREIGN KEY (request_id, work_id) REFERENCES request (id, work_id) "
            "MATCH SIMPLE",
            "ALTER TABLE reminder DROP CONSTRAINT reminder_request_work_fk",
        )
    ]
