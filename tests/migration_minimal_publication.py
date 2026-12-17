"""Verify the irreversible minimal publication migration on disposable PostgreSQL."""

from uuid import uuid4

from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.utils import timezone

old = [("documents", "0005_immutable_archive"), ("work", "0007_minimal_command_contract")]
new = [("documents", "0006_minimal_publication")]
apps = MigrationExecutor(connection).loader.project_state(old).apps
User = apps.get_model("accounts", "User")
Document = apps.get_model("documents", "Document")
Operation = apps.get_model("documents", "ArchiveOperation")
Work = apps.get_model("work", "Work")
Link = apps.get_model("work", "WorkEventDocument")
Event = apps.get_model("work", "WorkEvent")
WorkDocument = apps.get_model("work", "WorkDocument")
actor = User.objects.create(username="sf-02-4-migration-probe")
direction = apps.get_model("directories", "Direction").objects.first()
dtype = apps.get_model("directories", "DocumentType").objects.first()
operation = apps.get_model("directories", "Operation").objects.first()
work = Work.objects.create(
    direction=direction, operation=operation, created_by=actor, subject="Migration probe"
)
pending = Operation.objects.create(
    id=uuid4(),
    actor=actor,
    work=work,
    target_path="probe/pending.pdf",
    size_bytes=1,
    sha256="a" * 64,
    payload={"data": {"original_filename": "probe.pdf"}},
)


def reject(message):
    try:
        MigrationExecutor(connection).migrate(new)
    except RuntimeError as exc:
        assert message in str(exc), exc
    else:
        raise AssertionError(f"Migration did not reject {message}")
    assert (
        not MigrationExecutor(connection)
        .recorder.migration_qs.filter(
            app="documents",
            name="0006_minimal_publication",
        )
        .exists()
    )


reject("resolve pending attempts")
assert Operation.objects.get(pk=pending.pk).payload == pending.payload
Operation.objects.filter(pk=pending.pk).update(
    state="aborted", finished_at=timezone.now(), reason="Probe"
)
published = []
for state in ("committed", "done"):
    doc = Document.objects.create(
        direction=direction,
        document_type=dtype,
        registered_by=actor,
        original_filename="probe.pdf",
        size_bytes=1,
        sha256="b" * 64,
        relative_path=f"probe/{state}.pdf",
    )
    row = Operation.objects.create(
        id=uuid4(),
        actor=actor,
        work=work,
        document=doc,
        state=state,
        target_path=doc.relative_path,
        size_bytes=1,
        sha256=doc.sha256,
        payload={"fingerprint": "legacy"},
        finished_at=timezone.now() if state == "done" else None,
    )
    if state == "committed":
        Operation.objects.filter(pk=row.pk).update(target_path="probe/mismatch.pdf")
        reject("publication metadata mismatch")
        Operation.objects.filter(pk=row.pk).update(target_path=doc.relative_path)
        reject("missing original publication history")
    event = Event.objects.create(work=work, actor=actor, kind="document_attached")
    Link.objects.create(event=event, document=doc)
    WorkDocument.objects.create(work=work, document=doc, role="basis")
    published.append((row.pk, doc.pk, event.pk))
state = MigrationExecutor(connection).migrate(new)
Operation = state.apps.get_model("documents", "ArchiveOperation")
assert Operation.objects.get(pk=pending.pk).state == "aborted"
for key, document_id, event_id in published:
    row = Operation.objects.get(pk=key)
    assert (
        row.state == "published" and row.document_id == document_id and row.finished_at is not None
    )
    assert (
        state.apps.get_model("work", "WorkEventDocument")
        .objects.filter(
            document_id=document_id,
            event_id=event_id,
        )
        .exists()
    )
with connection.cursor() as cursor:
    cursor.execute(
        "SELECT column_name FROM information_schema.columns WHERE table_name='documents_archiveoperation'"
    )
    assert "payload" not in {row[0] for row in cursor.fetchall()}
# Only discard these disposable synthetic fixtures.
state.apps.get_model("work", "WorkEventDocument").objects.filter(event__work_id=work.pk).delete()
state.apps.get_model("work", "WorkDocument").objects.filter(work_id=work.pk).delete()
state.apps.get_model("work", "WorkEvent").objects.filter(work_id=work.pk).delete()
Operation.objects.filter(work_id=work.pk).delete()
state.apps.get_model("documents", "Document").objects.filter(
    pk__in=[row[1] for row in published]
).delete()
state.apps.get_model("work", "Work").objects.filter(pk=work.pk).delete()
state.apps.get_model("accounts", "User").objects.filter(pk=actor.pk).delete()
print(
    "SF02.4 migration guard pending, metadata and history; published/aborted and payload removal: PASS"
)
