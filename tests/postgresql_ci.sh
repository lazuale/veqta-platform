#!/usr/bin/env bash
set -euo pipefail

lab=$(mktemp -d)
trap 'pg_ctl -D "$lab/data" -m fast stop >/dev/null 2>&1 || true; rm -rf -- "$lab"' EXIT
mkdir -m 750 "$lab/archive"
mkdir -m 700 "$lab/staging"
export VEQTA_ARCHIVE_ROOT="$lab/archive" VEQTA_ARCHIVE_STAGING_ROOT="$lab/staging"
export PGHOST="$lab" PGPORT=55432 PGUSER="$(id -un)"
initdb -D "$lab/data" --auth-local=trust --auth-host=scram-sha-256 --encoding=UTF8 >/dev/null
pg_ctl -D "$lab/data" -o "-h 127.0.0.1 -p $PGPORT -k $lab" -l "$lab/postgres.log" -w start

migrator_password=$(openssl rand -hex 32)
runtime_password=$(openssl rand -hex 32)
psql -Xw -d postgres -v ON_ERROR_STOP=1 \
  -v migrator_password="$migrator_password" -v runtime_password="$runtime_password" <<'SQL'
CREATE ROLE veqta_clean_migrator LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE PASSWORD :'migrator_password';
CREATE ROLE veqta_clean_runtime LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE PASSWORD :'runtime_password';
CREATE DATABASE veqta_clean_ci OWNER veqta_clean_migrator;
CREATE DATABASE test_veqta_clean_ci OWNER veqta_clean_migrator;
REVOKE ALL ON DATABASE veqta_clean_ci, test_veqta_clean_ci FROM PUBLIC;
GRANT CONNECT ON DATABASE veqta_clean_ci TO veqta_clean_runtime;
\connect veqta_clean_ci
ALTER SCHEMA public OWNER TO veqta_clean_migrator;
REVOKE ALL ON SCHEMA public FROM PUBLIC;
GRANT USAGE ON SCHEMA public TO veqta_clean_runtime;
\connect test_veqta_clean_ci
ALTER SCHEMA public OWNER TO veqta_clean_migrator;
REVOKE ALL ON SCHEMA public FROM PUBLIC;
SQL

export VEQTA_ENV=clean-ci DB_NAME=veqta_clean_ci DB_HOST=127.0.0.1 DB_PORT="$PGPORT"
export DJANGO_SECRET_KEY
DJANGO_SECRET_KEY=$(openssl rand -hex 32)
export DB_USER=veqta_clean_migrator DB_PASSWORD="$migrator_password"
export DJANGO_SETTINGS_MODULE=config.migration
python manage.py check
python manage.py migrate documents 0004_independent_originals --noinput
python manage.py shell < tests/migration_immutable_archive.py
python manage.py migrate work 0007_minimal_command_contract --noinput
python manage.py shell < tests/migration_minimal_publication.py
python manage.py migrate --noinput
python manage.py makemigrations --check --dry-run
python manage.py migrate --check
python manage.py test tests --settings=tests.settings --keepdb --noinput --verbosity 2

psql -Xw -d veqta_clean_ci -v ON_ERROR_STOP=1 <<'SQL'
GRANT SELECT ON ALL TABLES IN SCHEMA public TO veqta_clean_runtime;
GRANT INSERT, UPDATE ON accounts_user, auth_group,
    directories_direction, directories_operation, directories_organization,
    directories_site, directories_documenttype TO veqta_clean_runtime;
GRANT INSERT, UPDATE, DELETE ON django_session, accounts_user_groups,
    accounts_user_user_permissions, auth_group_permissions TO veqta_clean_runtime;
GRANT DELETE ON auth_group TO veqta_clean_runtime;
GRANT INSERT ON django_admin_log TO veqta_clean_runtime;
GRANT INSERT ON work_work TO veqta_clean_runtime;
GRANT UPDATE (direction_id, operation_id, subject, description, period_start, period_end,
    assignee_id, priority, due_on, status, completed_on, closed_at, closed_by_id,
    cancellation_kind, revision) ON work_work TO veqta_clean_runtime;
GRANT INSERT ON work_workevent, work_request, work_requestentry, work_requestentrydocument
    TO veqta_clean_runtime;
GRANT UPDATE (subject, recipient, due_on, status, closed_at, closed_by_id, cancellation_kind)
    ON work_request TO veqta_clean_runtime;
GRANT INSERT ON work_reminder TO veqta_clean_runtime;
GRANT UPDATE (text, remind_at, resolved_at, resolved_by_id, resolution)
    ON work_reminder TO veqta_clean_runtime;
GRANT INSERT, DELETE ON work_work_organizations, work_work_sites, work_workidentifier TO veqta_clean_runtime;
GRANT INSERT ON documents_document, documents_documentidentifier, documents_document_organizations,
    documents_document_sites, documents_archiveoperation, work_workdocument, work_workeventdocument
    TO veqta_clean_runtime;
GRANT UPDATE (direction_id, period_start, period_end, document_type_id, subject, number,
    document_date, revision) ON documents_document TO veqta_clean_runtime;
GRANT DELETE ON documents_documentidentifier, documents_document_organizations, documents_document_sites,
    work_workdocument TO veqta_clean_runtime;
GRANT INSERT ON documents_documentevent TO veqta_clean_runtime;
GRANT UPDATE (state, document_id, finished_at, reason) ON documents_archiveoperation
    TO veqta_clean_runtime;
GRANT USAGE ON ALL SEQUENCES IN SCHEMA public TO veqta_clean_runtime;
SQL

export DB_USER=veqta_clean_runtime DB_PASSWORD="$runtime_password"
export DJANGO_SETTINGS_MODULE=config.settings
python manage.py check
if [[ -n "${VEQTA_EVIDENCE:-}" ]]; then
    python tests/evidence_cleanliness.py
    pg_dump --schema-only -d veqta_clean_ci > "$VEQTA_EVIDENCE/schema.sql"
    python manage.py showmigrations --list > "$VEQTA_EVIDENCE/migrations.txt"
    python -m pip list --format=json > "$VEQTA_EVIDENCE/packages.json"
    python manage.py shell < tests/evidence_schema.py
fi
python manage.py shell <<'PY'
from django.contrib.auth import get_user_model
from django.db import DatabaseError, connection, transaction
from django.test import Client
from directories.models import Direction

with connection.cursor() as cursor:
    cursor.execute("SELECT current_database(), session_user, current_user")
    assert cursor.fetchone() == ("veqta_clean_ci", "veqta_clean_runtime", "veqta_clean_runtime")
    cursor.execute("SELECT has_schema_privilege(current_user, 'public', 'CREATE')")
    assert cursor.fetchone() == (False,)
    cursor.execute("SELECT to_regclass(%s), to_regclass(%s)", ["documents_archive" + "batch", "documents_attachment" + "receipt"])
    assert cursor.fetchone() == (None, None)

for statement in (
    "CREATE TABLE forbidden_probe (id integer)",
    "DELETE FROM directories_direction WHERE false",
    "DELETE FROM accounts_user WHERE false",
    "UPDATE django_migrations SET name = name WHERE false",
    "DELETE FROM work_work WHERE false",
    "UPDATE work_work SET id = id WHERE false",
    "UPDATE work_work SET created_by_id = created_by_id WHERE false",
    "UPDATE work_work SET created_at = created_at WHERE false",
    "UPDATE work_workevent SET text = text WHERE false",
    "DELETE FROM work_workevent WHERE false",
    "UPDATE work_request SET work_id = work_id WHERE false",
    "UPDATE work_request SET created_by_id = created_by_id WHERE false",
    "UPDATE work_request SET created_at = created_at WHERE false",
    "UPDATE work_request SET initial_due_on = initial_due_on WHERE false",
    "DELETE FROM work_request WHERE false",
    "UPDATE work_requestentry SET text = text WHERE false",
    "DELETE FROM work_requestentry WHERE false",
    "UPDATE work_requestentrydocument SET document_id = document_id WHERE false",
    "DELETE FROM work_requestentrydocument WHERE false",
    "UPDATE work_reminder SET id = id WHERE false",
    "UPDATE work_reminder SET work_id = work_id WHERE false",
    "UPDATE work_reminder SET request_id = request_id WHERE false",
    "UPDATE work_reminder SET created_by_id = created_by_id WHERE false",
    "UPDATE work_reminder SET created_at = created_at WHERE false",
    "DELETE FROM work_reminder WHERE false",
    "UPDATE documents_document SET original_filename = original_filename WHERE false",
    "UPDATE documents_document SET relative_path = relative_path WHERE false",
    "DELETE FROM documents_document WHERE false",
    "UPDATE documents_document SET id = id, sha256 = sha256, size_bytes = size_bytes WHERE false",
    "UPDATE documents_document SET registered_by_id = registered_by_id, registered_at = registered_at WHERE false",
    "UPDATE documents_documentevent SET text = text WHERE false",
    "DELETE FROM documents_documentevent WHERE false",
    "UPDATE documents_documentidentifier SET value = value WHERE false",
    "UPDATE documents_archiveoperation SET target_path = target_path WHERE false",
    "UPDATE documents_archiveoperation SET sha256 = sha256, size_bytes = size_bytes WHERE false",
    "UPDATE documents_archiveoperation SET actor_id = actor_id, work_id = work_id WHERE false",
    "DELETE FROM documents_archiveoperation WHERE false",
    "UPDATE work_workdocument SET role = role WHERE false",
    "DELETE FROM work_workeventdocument WHERE false",
    "UPDATE work_workeventdocument SET document_id = document_id WHERE false",
):
    try:
        with transaction.atomic(), connection.cursor() as cursor:
            cursor.execute(statement)
    except DatabaseError as exc:
        assert exc.__cause__.sqlstate == "42501", str(exc)
    else:
        raise AssertionError(f"Runtime unexpectedly allowed: {statement}")

user = get_user_model().objects.create_user(username="runtime-probe", password="test-password-42")
assert Direction.objects.count() == 12
client = Client()
assert client.login(username=user.username, password="test-password-42")
assert client.get("/").status_code == 200
assert client.post("/logout/").status_code == 302
from uuid import uuid4
from directories.models import Operation
from work.models import Work, WorkEvent

response = client.post("/login/", {"username": user.username, "password": "test-password-42"})
assert response.status_code == 302
response = client.post("/work/register/", {
    "command_key": str(uuid4()), "direction": Direction.objects.get(code="waybills").pk,
    "operation": Operation.objects.get(code="correction").pk,
    "assignee": user.pk, "priority": 1, "identifiers": "0001\n0002",
    "originals-TOTAL_FORMS": 0, "originals-INITIAL_FORMS": 0,
})
assert response.status_code == 302, response.content[:3000]
work = Work.objects.get()
assert WorkEvent.objects.filter(work=work, kind="registered").count() == 1
assert work.identifiers.count() == 2
assert set(work.events.get(kind="registered").details) == {"context"}
assert client.post("/work/register/", {
    "command_key": work.events.get(kind="registered").command_key,
    "direction": work.direction_id, "operation": work.operation_id,
    "assignee": user.pk, "priority": 1,
    "originals-TOTAL_FORMS": 0, "originals-INITIAL_FORMS": 0,
}).status_code == 409
assert Work.objects.count() == 1
print("Runtime isolation and authenticated work registration: PASS")

from django.core.files.uploadedfile import SimpleUploadedFile
from directories.models import DocumentType
from documents.models import ArchiveOperation, Document
from work.models import WorkDocument, WorkEventDocument

response = client.post(f"/archive/work/{work.pk}/originals/", {
    "originals-TOTAL_FORMS": 1, "originals-INITIAL_FORMS": 0,
    "originals-0-command_key": str(uuid4()),
    "originals-0-document_type": DocumentType.objects.get(code="act").pk,
    "originals-0-role": "basis",
    "originals-0-original": SimpleUploadedFile("runtime.pdf", b"archive runtime check"),
})
assert response.status_code == 302, response.content[:4000]
document = Document.objects.get()
assert ArchiveOperation.objects.get(document=document).state == "published"
assert ArchiveOperation.objects.get(document=document).finished_at is not None
try:
    with transaction.atomic(), connection.cursor() as cursor:
        cursor.execute("UPDATE documents_archiveoperation SET state = 'done' WHERE document_id = %s", [document.pk])
except DatabaseError as exc:
    assert exc.__cause__.sqlstate == "23514", str(exc)
else:
    raise AssertionError("Runtime accepted removed publication state")
assert WorkDocument.objects.get(document=document).work_id == work.pk
assert WorkEventDocument.objects.get(document=document).event.work_id == work.pk
work.refresh_from_db()
response = client.post(f"/archive/work/{work.pk}/attach/{document.pk}/", {
    "command_key": str(uuid4()), "role": "material", "revision": work.revision,
})
assert response.status_code == 302, response.content[:4000]
assert WorkDocument.objects.filter(document=document, work=work).count() == 2
response = client.get(f"/archive/{document.pk}/download/")
assert response.status_code == 200 and b"".join(response.streaming_content) == b"archive runtime check"
response.close()
print("Runtime archive publication, reuse and download: PASS")

from pathlib import Path
from unittest.mock import patch
from django.conf import settings
from documents import corrections, services
from documents.models import DocumentEvent, DocumentEventKind
from directories.models import Site

old_path = document.relative_path
data = corrections.current_values(document)
site = Site.objects.create(code="runtime_correction", name="Контрольный участок")
data.update(number="RT-001", sites=[site.pk], identifiers=["Сверка"])
corrections.correct(user, document.pk, uuid4(), document.revision, data, "Проверка прав Runtime")
document.refresh_from_db()
assert document.number == "RT-001" and document.relative_path == old_path
assert document.identifiers.get().value == "Сверка" and document.sites.get() == site
assert DocumentEvent.objects.get(document=document).kind == DocumentEventKind.METADATA_CHANGED

from datetime import date

data.update(period_start=date(2025, 12, 31), period_end=date(2026, 1, 2), identifiers=[], sites=[])
source_file = Path(settings.ARCHIVE_ROOT) / old_path
with patch("documents.storage.archive_directory", side_effect=OSError("archive offline")) as archive:
    assert corrections.correct(user, document.pk, uuid4(), document.revision, data, "Новый период")
    archive.assert_not_called()
document.refresh_from_db()
assert document.relative_path == old_path and document.revision == 3
assert document.sha256 and not document.identifiers.exists() and not document.sites.exists()
assert document.events.filter(kind=DocumentEventKind.METADATA_CHANGED).count() == 2
assert source_file.read_bytes() == b"archive runtime check"
before = document.revision
assert not corrections.correct(user, document.pk, uuid4(), before, data, "Без изменений")
document.refresh_from_db()
assert document.revision == before and document.events.count() == 2
assert ArchiveOperation.objects.filter(document=document).count() == 1
with transaction.atomic(), connection.cursor() as cursor:
    cursor.execute("SELECT has_column_privilege(current_user, 'documents_document', 'relative_path', 'UPDATE')")
    assert cursor.fetchone() == (False,)

from documents import links

basis = WorkDocument.objects.get(document=document, work=work, role="basis")
links.correct_link(user, work.pk, document.pk, basis.pk, work.pk, "material", uuid4(), "Исправление роли")
assert WorkDocument.objects.filter(document=document, work=work).count() == 1
assert WorkEventDocument.objects.filter(document=document, event__work=work).count() == 3
print("Runtime immutable archive metadata, no-op, path ACL and link correction: PASS")

from django.urls import reverse
from work.models import WorkStatus

registration_key = uuid4()
originals_form = {
    "command_key": registration_key, "direction": work.direction_id,
    "operation": work.operation_id, "priority": 1, "assignee": user.pk,
    "originals-TOTAL_FORMS": 2, "originals-INITIAL_FORMS": 0,
}
for index in range(2):
    originals_form.update({
        f"originals-{index}-command_key": uuid4(),
        f"originals-{index}-original": SimpleUploadedFile(f"independent-{index}.pdf", f"independent {index}".encode()),
        f"originals-{index}-document_type": DocumentType.objects.get(code="act").pk,
        f"originals-{index}-role": "result",
    })
response = client.post("/work/register/", originals_form)
assert response.status_code == 302, response.content[:4000]
registered = Work.objects.get(events__command_key=registration_key)
assert response.url == reverse("work:detail", args=[registered.pk])
assert registered.status == WorkStatus.OPEN and registered.document_links.count() == 2
assert ArchiveOperation.objects.filter(work=registered, state="published").count() == 2
from django.utils import timezone
response = client.post(reverse("work:action", args=[registered.pk, "complete"]), {
    "command_key": uuid4(), "revision": registered.revision, "completed_on": timezone.localdate(),
    "documents": list(registered.document_links.values_list("document_id", flat=True)),
})
assert response.status_code == 302, response.content[:4000]
registered.refresh_from_db()
assert registered.status == WorkStatus.COMPLETED
assert registered.events.get(kind="completed").document_links.count() == 2
print("Runtime independent originals and explicit completion: PASS")

from django.utils import timezone
from work.models import EventKind

link = WorkDocument.objects.get(document=document, work=work)
links.correct_link(user, work.pk, document.pk, link.pk, work.pk, "result", uuid4(), "Подтверждающий акт")
work.refresh_from_db()
completion_key = uuid4()
complete_url = reverse("work:action", args=[work.pk, "complete"])
form = {
    "command_key": completion_key, "revision": work.revision,
    "completed_on": timezone.localdate(), "documents": [document.pk],
}
response = client.post(complete_url, form)
assert response.status_code == 302, response.content[:4000]
assert client.post(complete_url, form).status_code == 409
work.refresh_from_db()
event = work.events.get(kind=EventKind.COMPLETED)
assert work.status == WorkStatus.COMPLETED and event.text == ""
assert event.document_links.get().document_id == document.pk
assert event.details["originals"][str(document.pk)]["filename"] == "runtime.pdf"
for statement, value in (
    ("UPDATE work_workevent SET text = 'changed' WHERE id = %s", event.pk),
    ("DELETE FROM work_workeventdocument WHERE event_id = %s", event.pk),
):
    try:
        with transaction.atomic(), connection.cursor() as cursor:
            cursor.execute(statement, [value])
    except DatabaseError as exc:
        assert exc.__cause__.sqlstate == "42501", str(exc)
    else:
        raise AssertionError(f"Runtime unexpectedly allowed: {statement}")
print("Runtime documented completion, duplicate rejection and historical protection: PASS")

def work_action(client, work, name, **data):
    work.refresh_from_db()
    response = client.post(reverse("work:action", args=[work.pk, name]), {
        "command_key": uuid4(), "revision": work.revision, **data,
    })
    assert response.status_code == 302, response.content[:4000]

work_action(client, work, "reopen", text="Контроль прав")
work.refresh_from_db()
response = client.post(reverse("work:edit", args=[work.pk]), {
    "command_key": uuid4(), "revision": work.revision, "direction": work.direction_id,
    "operation": work.operation_id, "assignee": user.pk, "priority": 1, "subject": "Сверено",
    "identifiers": "0001\n0002",
})
assert response.status_code == 302, response.content[:4000]
coworker = get_user_model().objects.create_user(username="runtime-assignee")
client.force_login(coworker)
work_action(client, work, "take")
work_action(client, work, "cancel", cancellation_kind="unnecessary", text="Проверка проекции")
work.refresh_from_db()
assert work.status == WorkStatus.CANCELLED and work.assignee_id == coworker.pk
assert work.created_by_id == user.pk
print("Runtime Work lifecycle with immutable registration fields: PASS")

from io import StringIO
from django.core.management import call_command

pending_key = uuid4()
pending_data = {**corrections.current_values(document), "role": "material", "confirm_duplicate": False}
with patch("documents.services.commit_document", side_effect=RuntimeError("test before commit")):
    try:
        services.register(
            user, work.pk, pending_key, pending_data,
            SimpleUploadedFile("runtime-abort.pdf", b"retained staging"), note="Проверка отказа",
        )
    except RuntimeError as exc:
        assert str(exc) == "test before commit"
    else:
        raise AssertionError("The test publication unexpectedly committed")
pending = ArchiveOperation.objects.get(pk=pending_key)
assert pending.state == "pending" and (Path(settings.ARCHIVE_ROOT) / pending.target_path).exists()
call_command("reconcile_archive", str(pending_key), abort=True, reason="Контрольный отказ", stdout=StringIO())
pending.refresh_from_db()
assert pending.state == "aborted" and not (Path(settings.ARCHIVE_ROOT) / pending.target_path).exists()
assert (Path(settings.ARCHIVE_STAGING_ROOT) / pending_key.hex).read_bytes() == b"retained staging"
print("Runtime pending publication withdrawal preserves staging: PASS")

from work.models import Request, RequestEntry, RequestStatus

work_action(client, work, "reopen", text="Контроль запросов")
request_form = {
    "command_key": uuid4(), "subject": "Сверка архива", "recipient": "Ответственный за участок",
    "occurred_on": timezone.localdate(), "due_on": timezone.localdate(), "documents": [document.pk],
}
request_url = reverse("work:request_register", args=[work.pk])
response = client.post(request_url, request_form)
assert response.status_code == 302, response.content[:4000]
assert client.post(request_url, request_form).status_code == 409
obligation = Request.objects.get(work=work)
assert client.get(response.url).status_code == 200
assert client.get(reverse("work:request_index")).status_code == 200
assert obligation.entries.get(kind="sent").document_links.get().document_id == document.pk
url = reverse("work:request_action", args=[work.pk, obligation.pk, "due"])
response = client.post(url, {
    "command_key": uuid4(), "expected_due_on": obligation.due_on, "due_on": "2030-01-02", "reason": "Согласовано",
})
assert response.status_code == 302, response.content[:4000]
assert WorkEvent.objects.get(request=obligation, kind="request_due_changed").text == "Согласовано"
url = reverse("work:request_action", args=[work.pk, obligation.pk, "respond"])
answer = {
    "command_key": uuid4(), "occurred_on": timezone.localdate(), "response_kind": "sufficient",
    "documents": [document.pk],
}
assert client.post(url, answer).status_code == 302
assert client.post(url, answer).status_code == 409
obligation.refresh_from_db()
assert obligation.status == RequestStatus.FULFILLED
assert RequestEntry.objects.filter(request=obligation, kind="response").count() == 1
assert obligation.entries.get(kind="response").document_links.get().document_id == document.pk
assert WorkEvent.objects.filter(request=obligation).count() == 1
print("Runtime request registration, due change, documentary response and duplicate rejection: PASS")

from datetime import UTC, datetime
from work.models import Reminder, ReminderResolution

new_request_form = {**request_form, "command_key": uuid4(), "subject": "Контроль ответа"}
assert client.post(request_url, new_request_form).status_code == 302
open_request = work.requests.get(status=RequestStatus.WAITING)
reminder_form = {"command_key": uuid4(), "control_date": "2026-01-02", "control_time": "14:30"}
linked_url = reverse("work:request_reminder_register", args=[work.pk, open_request.pk])
response = client.post(linked_url, reminder_form)
assert response.status_code == 302, response.content[:4000]
assert client.post(linked_url, reminder_form).status_code == 409
linked = Reminder.objects.get(work=work, request=open_request)
assert linked.remind_at == datetime(2026, 1, 2, 11, 30, tzinfo=UTC)
assert client.get(response.url).status_code == 200

with transaction.atomic(), connection.cursor() as cursor:
    cursor.execute("SET TRANSACTION READ ONLY")
    workspace = client.get(reverse("home"), {"scope": "department"})
assert workspace.status_code == 200
for key in (f"work-{work.pk}", f"request-{open_request.pk}", f"reminder-{linked.pk}"):
    assert f'id="workspace-{key}"'.encode() in workspace.content
print("Runtime unified workspace reads three sources without writes: PASS")

with transaction.atomic(), connection.cursor() as cursor:
    cursor.execute("SET TRANSACTION READ ONLY")
    response = client.get(reverse("search"), {"q": "0001"})
    assert response.status_code == 200 and f'id="search-work-{work.pk}"'.encode() in response.content
    response = client.post(reverse("search"), {"identifiers": "0001\n009900"})
    assert response.status_code == 200 and "Принято 2 · найдено 1 · не найдено 1".encode() in response.content
print("Runtime global and batch searches in READ ONLY: PASS")

with transaction.atomic(), connection.cursor() as cursor:
    cursor.execute("SET TRANSACTION READ ONLY")
    response = client.get(reverse("search"), {"q": "Достаточный", "tab": "request"})
    assert response.status_code == 200
    assert "Получен ответ · Достаточный".encode() in response.content
    assert "Текущий контекст:".encode() in response.content
    assert "Текущее состояние:".encode() in response.content
    assert "Зафиксировано".encode() in response.content
print("Runtime R3 historical search in READ ONLY: PASS")

work_url = reverse("work:reminder_register", args=[work.pk])
response = client.post(work_url, {**reminder_form, "command_key": uuid4()})
assert response.status_code == 302, response.content[:4000]
standalone = work.reminders.get(request=None)
same_due = work.due_on
change_url = reverse("work:reminder_action", args=[work.pk, standalone.pk, "change"])
change_form = {
    "command_key": uuid4(), "expected_at": standalone.remind_at.isoformat(), "expected_text": "",
    "control_date": "2026-01-02", "control_time": "15:31", "text": "Повторная сверка",
}
response = client.post(change_url, change_form)
assert response.status_code == 302, response.content[:4000]
standalone.refresh_from_db()
done_url = reverse("work:reminder_action", args=[work.pk, standalone.pk, "done"])
response = client.post(done_url, {
    "command_key": uuid4(), "expected_at": standalone.remind_at.isoformat(), "expected_text": standalone.text,
})
assert response.status_code == 302, response.content[:4000]
standalone.refresh_from_db()
work.refresh_from_db()
assert standalone.resolution == ReminderResolution.DONE and work.due_on == same_due and work.status == WorkStatus.OPEN
open_request.refresh_from_db()
assert open_request.status == RequestStatus.WAITING

respond_url = reverse("work:request_action", args=[work.pk, open_request.pk, "respond"])
response = client.post(respond_url, {
    "command_key": uuid4(), "occurred_on": timezone.localdate(), "response_kind": "sufficient", "text": "Принято",
})
assert response.status_code == 302, response.content[:4000]
linked.refresh_from_db()
assert linked.resolution == ReminderResolution.CANCELLED
assert WorkEvent.objects.get(reminder=linked, kind=EventKind.REMINDER_RESOLVED).text == "Запрос исполнен."
print("Runtime reminder creation, reschedule, completion, duplicate rejection and request closure: PASS")

from django.contrib.auth.models import Permission

with transaction.atomic(), connection.cursor() as cursor:
    cursor.execute("SET TRANSACTION READ ONLY")
    assert client.get(reverse("control")).status_code == 403
    assert client.get(reverse("control_facts"), {"metric": "open_work"}).status_code == 403
user.user_permissions.add(Permission.objects.get(content_type__app_label="work", codename="manage_work"))
client.force_login(user)
with transaction.atomic(), connection.cursor() as cursor:
    cursor.execute("SET TRANSACTION READ ONLY")
    overview = client.get(reverse("control"))
    current = client.get(reverse("control_facts"), {"metric": "open_work"})
    movement = client.get(reverse("control_facts"), {"metric": "completed"})
    assert overview.status_code == current.status_code == movement.status_code == 200
    assert b'id="metric-open_work"' in overview.content
    assert f'id="workspace-work-{work.pk}"'.encode() in current.content
    assert b'id="control-event-' in movement.content
print("Runtime management permission, summary and both fact views in READ ONLY: PASS")

# R2: the ordinary HTTP form picker may read a selection but never execute a command.
from work.models import RequestEntry
with transaction.atomic(), connection.cursor() as cursor:
    cursor.execute("SET TRANSACTION READ ONLY")
    assert client.get(reverse("work:detail", args=[work.pk]), {"documents": 2}).status_code == 200
    count = RequestEntry.objects.count()
    key = uuid4()
    picker = client.post(reverse("work:request_register", args=[work.pk]), {
        "command_key": key, "subject": "R2 Runtime", "recipient": "Участок",
        "occurred_on": timezone.localdate(), "due_on": timezone.localdate(),
        "originals_page": "1", "originals_q": "",
    })
    assert picker.status_code == 200, picker.content[:4000]
    assert str(key).encode() in picker.content
    assert RequestEntry.objects.count() == count
    picker = client.post(reverse("work:action", args=[work.pk, "complete"]), {
        "command_key": uuid4(), "revision": work.revision, "text": "Не завершать",
        "completed_on": timezone.localdate(), "originals_page": "1",
    })
    assert picker.status_code == 200, picker.content[:4000]
print("Runtime R2 document page and completion/contact picker navigation in READ ONLY: PASS")
PY

if [[ -n "${VEQTA_EVIDENCE:-}" ]]; then
    result=0
    python manage.py shell < tests/evidence_performance.py || result=1
    PLAYWRIGHT_HOST_PLATFORM_OVERRIDE=ubuntu24.04-x64 python manage.py shell < tests/evidence_browser.py || result=1
    exit "$result"
fi
