from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [("documents", "0003_archive_corrections")]
    operations = [
        migrations.DeleteModel(name="AttachmentReceipt"),
        migrations.DeleteModel(name="ArchiveBatch"),
    ]
