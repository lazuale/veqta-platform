"""Exercise the actual irreversible migration on disposable clean-ci's pre-SF-02.2 schema."""

from uuid import uuid4

from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.utils import timezone

old = [("documents", "0004_independent_originals")]
new = [("documents", "0005_immutable_archive")]
apps = MigrationExecutor(connection).loader.project_state(old).apps
User = apps.get_model("accounts", "User")
Document = apps.get_model("documents", "Document")
Event = apps.get_model("documents", "DocumentEvent")
Operation = apps.get_model("documents", "ArchiveOperation")
Work = apps.get_model("work", "Work")
direction = apps.get_model("directories", "Direction").objects.first()
dtype = apps.get_model("directories", "DocumentType").objects.first()
operation = apps.get_model("directories", "Operation").objects.first()
actor = User.objects.create(username="sf-02-2-migration-probe")
work = Work.objects.create(
    direction=direction, operation=operation, created_by=actor, subject="Migration probe"
)
document = Document.objects.create(
    direction=direction,
    document_type=dtype,
    registered_by=actor,
    original_filename="probe.pdf",
    size_bytes=1,
    sha256="a" * 64,
    relative_path="probe/new.pdf",
)
publication = Operation.objects.create(
    id=uuid4(),
    kind="publish",
    state="done",
    work=work,
    document=document,
    actor=actor,
    target_path="probe/old.pdf",
    size_bytes=1,
    sha256="a" * 64,
    payload={},
    finished_at=timezone.now(),
)
move = Operation.objects.create(
    id=uuid4(),
    kind="move",
    state="pending",
    actor=actor,
    document=document,
    source_path="probe/old.pdf",
    target_path="probe/new.pdf",
    size_bytes=1,
    sha256="a" * 64,
    payload={},
)
receipt = apps.get_model("documents", "DocumentCorrectionReceipt").objects.create(
    id=uuid4(),
    actor=actor,
    document=document,
    fingerprint="b" * 64,
)
for state, message in (
    ("pending", "unresolved MOVE"),
    ("committed", "unresolved MOVE"),
    ("done", "completed MOVE lacks its historical path fact"),
):
    Operation.objects.filter(pk=move.pk).update(
        state=state, finished_at=timezone.now() if state == "done" else None
    )
    try:
        MigrationExecutor(connection).migrate(new)
    except RuntimeError as exc:
        assert message in str(exc), exc
    else:
        raise AssertionError(f"Migration accepted invalid MOVE {state}")
    assert Operation.objects.get(pk=move.pk).state == state
    assert (
        apps.get_model("documents", "DocumentCorrectionReceipt")
        .objects.filter(pk=receipt.pk)
        .exists()
    )
    assert (
        not MigrationExecutor(connection)
        .recorder.migration_qs.filter(
            app="documents",
            name="0005_immutable_archive",
        )
        .exists()
    )
fact = Event.objects.create(
    document=document,
    actor=actor,
    command_key=move.pk,
    kind="path_changed",
    text="Historical move",
    details={"changes": {"relative_path": {"old": move.source_path, "new": move.target_path}}},
)
state = MigrationExecutor(connection).migrate(new)
Document = state.apps.get_model("documents", "Document")
Event = state.apps.get_model("documents", "DocumentEvent")
Operation = state.apps.get_model("documents", "ArchiveOperation")
assert not Operation.objects.filter(pk=move.pk).exists()
assert Operation.objects.filter(pk=publication.pk, document_id=document.pk, state="done").exists()
assert Document.objects.get(pk=document.pk).relative_path == "probe/new.pdf"
assert Event.objects.get(pk=fact.pk).details == fact.details
with connection.cursor() as cursor:
    cursor.execute("SELECT to_regclass(%s)", ["documents_documentcorrectionreceipt"])
    assert cursor.fetchone() == (None,)
    cursor.execute(
        "SELECT column_name FROM information_schema.columns WHERE table_name='documents_archiveoperation'"
    )
    assert not {"kind", "source_path"} & {row[0] for row in cursor.fetchall()}
# Only delete the synthetic probe; the production data migration never deletes subject facts.
Event.objects.filter(pk=fact.pk).delete()
Operation.objects.filter(pk=publication.pk).delete()
Document.objects.filter(pk=document.pk).delete()
state.apps.get_model("work", "Work").objects.filter(pk=work.pk).delete()
state.apps.get_model("accounts", "User").objects.filter(pk=actor.pk).delete()
print(
    "SF02.2 migration guard PENDING/COMMITTED/DONE-without-fact, resolved history and publication: PASS"
)
