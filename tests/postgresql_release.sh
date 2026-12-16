#!/usr/bin/env bash
# Один изолированный кластер; никаких подключений к рабочим DEV/PROD.
set -Eeuo pipefail
umask 077
lab=$(mktemp -d)
trap 'pg_ctl -D "$lab/data" -m fast stop >/dev/null 2>&1 || true; rm -rf -- "$lab"' EXIT
export PGHOST="$lab" PGPORT=55432 PGUSER="$(id -un)"
unset PGPASSWORD PGDATABASE PGOPTIONS
initdb -D "$lab/data" --auth-local=trust --auth-host=scram-sha-256 --encoding=UTF8 >/dev/null
pg_ctl -D "$lab/data" -o "-h 127.0.0.1 -p $PGPORT -k $lab -c log_line_prefix=%e:%u:%d:" \
    -l "$lab/postgres.log" -w start >/dev/null

export DB_PASSWORD DB_MIGRATION_PASSWORD
DB_PASSWORD=$(python -c 'import secrets; print(secrets.token_urlsafe(32))')
DB_MIGRATION_PASSWORD=$(python -c 'import secrets; print(secrets.token_urlsafe(32))')
runtime_password=$DB_PASSWORD
migrator_password=$DB_MIGRATION_PASSWORD
python -m scripts.bootstrap_database dev
# Пустой соседний PROD только внутри одноразового кластера — проверяем реальную изоляцию.
DB_PASSWORD=$(python -c 'import secrets; print(secrets.token_urlsafe(32))')
DB_MIGRATION_PASSWORD=$(python -c 'import secrets; print(secrets.token_urlsafe(32))')
python -m scripts.bootstrap_database prod
prod_runtime=$DB_PASSWORD
prod_migrator=$DB_MIGRATION_PASSWORD
export DB_PASSWORD=$migrator_password
export VEQTA_ENV=dev DB_NAME=veqta_dev DB_USER=svc_platform_dev_migrator
export DB_HOST=127.0.0.1 DB_PORT=$PGPORT DB_SSLMODE=disable
export DJANGO_SETTINGS_MODULE=config.migration DJANGO_DEBUG=0 DJANGO_ALLOWED_HOSTS=localhost,testserver,127.0.0.1
export DJANGO_SECRET_KEY
DJANGO_SECRET_KEY=$(python -c 'import secrets; print(secrets.token_urlsafe(64))')
export DJANGO_TRUST_PROXY=0 DJANGO_SECURE_COOKIES=0
python manage.py check
python manage.py makemigrations --check --dry-run
# Фундамент уже установлен, как в фактическом DEV; предметная миграция аддитивна.
python manage.py migrate accounts --noinput
python manage.py migrate admin --noinput
python manage.py migrate sessions --noinput
python -m scripts.database_access --protect-migrations
python manage.py shell -c 'from django.contrib.auth import get_user_model; from directories.models import Direction; get_user_model().objects.create_superuser(username="foundation-probe", password=None); Direction.objects.create(code="waybills", name="Путевые листы")'
python manage.py migrate tasks 0001 --noinput
# Воспроизводим существующую задачу G03a до расширения схемы.
python manage.py shell <<'PY'
from uuid import uuid4
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
old_apps = MigrationExecutor(connection).loader.project_state([("tasks", "0001_initial")]).apps
User = old_apps.get_model("accounts", "User")
Direction = old_apps.get_model("directories", "Direction")
Task = old_apps.get_model("tasks", "Task")
Event = old_apps.get_model("tasks", "TaskEvent")
actor = User.objects.get(username="foundation-probe")
task = Task.objects.create(title="Прежняя задача", description="Основание", direction=Direction.objects.get(code="waybills"), created_by=actor, registration_key=uuid4())
Event.objects.create(task=task, actor=actor, kind="registered")
PY
python manage.py migrate tasks 0002 --noinput
python manage.py shell <<'PY'
from datetime import timedelta
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.utils import timezone
old_apps = MigrationExecutor(connection).loader.project_state([("tasks", "0002_waiting")]).apps
Task = old_apps.get_model("tasks", "Task")
Event = old_apps.get_model("tasks", "TaskEvent")
task = Task.objects.get(title="Прежняя задача")
assert task.status == "new" and task.wait_until is None and task.wait_reason == "" and task.events.count() == 1
task.status = "waiting"
task.assignee_id = task.created_by_id
task.wait_until = timezone.now() + timedelta(days=1)
task.wait_reason = "Исходящий запрос"
task.save()
Event.objects.create(task=task, actor_id=task.created_by_id, kind="waiting", text=task.wait_reason,
                     details={"wait_until": task.wait_until.isoformat()})
PY
python manage.py migrate tasks 0003 --noinput
python manage.py shell <<'PY'
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
old_apps = MigrationExecutor(connection).loader.project_state([("tasks", "0003_responsibility")]).apps
Task = old_apps.get_model("tasks", "Task")
Event = old_apps.get_model("tasks", "TaskEvent")
User = old_apps.get_model("accounts", "User")
task = Task.objects.get(title="Прежняя задача")
target = User.objects.create(username="historical-assignee")
Event.objects.create(task=task, actor_id=task.created_by_id, kind="assigned", text="Передача",
                     previous_assignee_id=task.assignee_id, next_assignee_id=target.pk)
task.assignee_id = target.pk
task.save(update_fields=["assignee"])
PY
python manage.py migrate tasks 0004 --noinput
python manage.py shell <<'PY'
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.utils import timezone
old_apps = MigrationExecutor(connection).loader.project_state([("tasks", "0004_lifecycle")]).apps
Task = old_apps.get_model("tasks", "Task")
Event = old_apps.get_model("tasks", "TaskEvent")
task = Task.objects.get(title="Прежняя задача")
task.deleted_at = timezone.now()
task.save(update_fields=["deleted_at"])
Event.objects.create(task=task, actor_id=task.assignee_id, kind="deleted", text="Ошибка регистрации")
PY
python manage.py migrate tasks 0005 --noinput
python manage.py migrate tasks 0008 --noinput
# B03: фактически воспроизводим старый CHECK, не оставляя дефектную запись.
psql -Xw -d veqta_dev -v ON_ERROR_STOP=1 <<'SQL'
BEGIN;
INSERT INTO tasks_taskevent (task_id, actor_id, kind, text, details, created_at)
SELECT id, created_by_id, 'completed', '',
       '{"result_documents":[{"document_id":1,"title":"Проверка"}]}'::jsonb, now()
FROM tasks_task WHERE title = 'Прежняя задача';
ROLLBACK;
SQL
echo 'B03: прежний CHECK пропустил результат без SHA-256 (запись откатана)'
# P5: индекс применяется поверх схемы P4 с существующим уведомлением.
python manage.py migrate documents 0009 --noinput
python manage.py migrate tasks 0013 --noinput
python manage.py shell --no-imports <<'PY'
from django.db import connection
from django.utils import timezone
from tasks.models import Notification, Task

task = Task.objects.get(title="Прежняя задача")
Notification.objects.create(recipient_id=task.assignee_id,
    event=task.events.get(kind="registered"), kind="event", read_at=timezone.now())
with connection.cursor() as cursor:
    cursor.execute("SELECT to_regclass('public.tasks_notice_order_idx')")
    assert cursor.fetchone()[0] is None
print("P5: исходная схема P4 с существующим уведомлением: PASS")
PY
psql -XAtw -d veqta_dev -c 'SELECT row_to_json(n) FROM tasks_notification n ORDER BY id' > "$lab/p5-before.json"
python manage.py migrate tasks 0014 --noinput
psql -XAtw -d veqta_dev -c 'SELECT row_to_json(n) FROM tasks_notification n ORDER BY id' > "$lab/p5-after.json"
diff -u "$lab/p5-before.json" "$lab/p5-after.json"
echo 'P5: аддитивная миграция, исходные уведомления сохранены: PASS'

# P6: регистрируем реальный оригинал и результат задачи на полной схеме P5.
python manage.py shell --no-imports <<'PY'
import os
from datetime import date
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.db import connection
from django.test import override_settings

from directories.models import Direction, Organization
from documents.models import ArchivePolicy, Document, DocumentType, OrganizationScope
from documents.registration import register_employee_original
from documents.storage import stage_upload
from tasks.models import DocumentRole, TaskStatus
from tasks.services import register_task

actor = get_user_model().objects.get(username="foundation-probe")
direction = Direction.objects.create(code="p6_probe", name="Проверка P6")
organization = Organization.objects.create(name="Организация P6", external_id="p6-probe")
kind = DocumentType.objects.create(code="p6_probe", name="Оригинал P6")
ArchivePolicy.objects.create(direction=direction, folder="Проверка P6", monthly=True)
archive = Path(os.environ["PGHOST"]) / "p6-archive"
staging = Path(os.environ["PGHOST"]) / "p6-staging"
archive.mkdir()
staging.mkdir()
staged = stage_upload(staging, [b"P6 original before migration"])
metadata = Document(title="Оригинал до P6", document_type=kind, direction=direction,
    organization_scope=OrganizationScope.ORGANIZATIONS,
    document_date=date(2026, 12, 14), original_filename="p6.pdf")
with (
    patch("documents.registration.storage_roots", return_value=(archive, staging)),
    override_settings(DOCUMENTS_UNC_ROOT=r"\\server\share\archive"),
):
    document = register_employee_original(
        actor=actor, document=metadata, staged=staged, organization_ids=[organization.pk],
    )
assert (archive / document.relative_path).read_bytes() == b"P6 original before migration"
assert not staged.path.exists()
task = register_task(
    actor=actor, registration_key=uuid4(), status=TaskStatus.COMPLETED, result="",
    organizations=[organization], title="Результат до P6", description="Основание",
    direction=direction, period_start=None, period_end=None, due_at=None, priority=1,
    result_document_ids=[document.pk],
)
assert document.events.count() == 1
assert task.document_links.get(role=DocumentRole.RESULT).document_id == document.pk
assert task.events.get(kind="completed").details["result_documents"][0]["sha256"] == document.sha256
with connection.cursor() as cursor:
    cursor.execute("SELECT to_regclass('public.documents_live_order_idx'), "
                   "to_regclass('public.documents_live_path_idx')")
    assert cursor.fetchone() == (None, None)
print("P6: схема P5 с оригиналом и документальным результатом: PASS")
PY
p6_facts() {
    psql -XAtw -d veqta_dev -v ON_ERROR_STOP=1 <<'SQL'
SELECT format('SELECT %L, row_to_json(t)::text FROM public.%I t ORDER BY row_to_json(t)::text',
              tablename, tablename)
FROM pg_tables
WHERE schemaname = 'public' AND tablename ~ '^(documents|tasks)_'
ORDER BY tablename \gexec
SQL
}
p6_originals() {
    find "$lab/p6-archive" -type f -print0 | sort -z | xargs -0 sha256sum
}
p6_facts > "$lab/p6-before.json"
p6_originals > "$lab/p6-before.sha256"
python manage.py migrate --noinput
p6_facts > "$lab/p6-after.json"
p6_originals > "$lab/p6-after.sha256"
diff -u "$lab/p6-before.json" "$lab/p6-after.json"
diff -u "$lab/p6-before.sha256" "$lab/p6-after.sha256"
echo 'P6: аддитивная миграция, строки Tasks/Documents и байты оригинала сохранены: PASS'
python manage.py shell -c 'from tasks.models import Task; t=Task.objects.get(title="Прежняя задача"); assert t.status == "waiting" and t.wait_until is not None and t.wait_reason == "Исходящий запрос" and t.assignee.username == "historical-assignee" and t.events.count() == 4 and t.events.get(kind="assigned").next_assignee_id == t.assignee_id and t.deleted_at is not None and t.events.get(kind="deleted").text == "Ошибка регистрации"; print("Данные G03a/G03b/G03c/G03d сохранены: PASS")'
python -m scripts.database_access --protect-migrations
psql -XAtw -d veqta_dev -c "SELECT 'P2 created: ' || pg_get_indexdef('public.tasks_event_anchor_idx'::regclass)"
psql -XAtw -d veqta_dev -c "SELECT 'P5 created: ' || pg_get_indexdef('public.tasks_notice_order_idx'::regclass)"
p6_indexes() {
    psql -XAtw -d "$1" -v ON_ERROR_STOP=1 <<'SQL'
SELECT pg_get_indexdef(indexrelid), indisvalid, indisready, indislive
FROM pg_index
WHERE indrelid = 'public.documents_document'::regclass
    AND indexrelid IN ('public.documents_live_order_idx'::regclass, 'public.documents_live_path_idx'::regclass)
ORDER BY indexrelid::regclass::text;
SQL
}
p6_indexes veqta_dev > "$lab/p6-indexes.txt"
cat "$lab/p6-indexes.txt"
python -m scripts.database_access
python manage.py migrate --check

psql -Xw -d postgres -f tests/postgresql.sql
python manage.py test tests --settings=tests.settings --keepdb --noinput --verbosity 2
p6_indexes test_veqta_dev > "$lab/p6-clean-indexes.txt"
diff -u "$lab/p6-indexes.txt" "$lab/p6-clean-indexes.txt"
echo 'P6: физические индексы чистой тестовой базы совпадают: PASS'

export DB_PASSWORD=$runtime_password DB_USER=svc_platform_dev DJANGO_SETTINGS_MODULE=config.settings
python manage.py check
python manage.py shell <<'PY'
from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.db import DatabaseError, connection, transaction
from django.test import override_settings
from django.utils import timezone

from directories.models import Direction, Organization
from documents.models import ArchivePolicy, Document, DocumentType, OrganizationScope
from documents.storage import stage_upload
from tasks.document_operations import register_task_original
from tasks.models import DocumentRole, Notification, TaskEvent, TaskStatus
from tasks.notification_times import sync_time_notifications
from tasks.notifications import available_notifications
from tasks.services import apply_command, register_task

User = get_user_model()
assert User._meta.label == "accounts.User"
actor = User.objects.get(username="foundation-probe")
organization = Organization.objects.create(name="Проверка восстановления", external_id="restore-probe")
task = register_task(
    actor=actor, registration_key=uuid4(), status=TaskStatus.IN_PROGRESS,
    result="", organizations=[organization], title="Проверка Runtime", description="Текстовое основание",
    direction=Direction.objects.get(code="waybills"),
    period_start=None, period_end=None, due_at=None, priority=1,
)
target = User.objects.create_user(username="assignment-probe")
target.user_permissions.add(
    Permission.objects.get(content_type__app_label="tasks", codename="view_task"),
    Permission.objects.get(content_type__app_label="tasks", codename="add_task"),
    Permission.objects.get(content_type__app_label="documents", codename="view_document"),
    Permission.objects.get(content_type__app_label="documents", codename="add_document"),
)
apply_command(task_id=task.pk, actor=actor, kind=TaskEvent.Kind.ASSIGNED,
              version=1, command_key=uuid4(), text="Передача", assignee=target)
apply_command(task_id=task.pk, actor=target, kind=TaskEvent.Kind.COMPLETED,
              version=2, command_key=uuid4(), text="Выполнено")
task.refresh_from_db()
assert task.status == TaskStatus.COMPLETED and task.assignee_id == target.pk
assert task.events.count() == 4
event = task.events.get(kind=TaskEvent.Kind.ASSIGNED)
assert event.previous_assignee_id == actor.pk and event.next_assignee_id == target.pk
apply_command(task_id=task.pk, actor=target, kind=TaskEvent.Kind.DELETED,
              version=3, command_key=uuid4(), text="Дубликат")
apply_command(task_id=task.pk, actor=target, kind=TaskEvent.Kind.RESTORED,
              version=4, command_key=uuid4(), text="Восстановление")
task.refresh_from_db()
assert task.deleted_at is None and task.events.count() == 6 and task.status == TaskStatus.COMPLETED
apply_command(task_id=task.pk, actor=actor, kind=TaskEvent.Kind.REOPENED,
              version=5, command_key=uuid4(), text="Уточнение")
apply_command(task_id=task.pk, actor=target, kind=TaskEvent.Kind.EDITED,
              version=6, command_key=uuid4(), changes={"priority": 2, "title": "Уточнённая работа"})
task.refresh_from_db()
assert task.priority == 2 and task.events.count() == 8 and task.title == "Уточнённая работа"
print("Аддитивная миграция и Runtime Tasks: PASS")

# Штатная регистрация под Runtime, оригинал на временной файловой системе CI.
kind = DocumentType.objects.create(code="report", name="Отчёт")
ArchivePolicy.objects.create(direction=task.direction, folder="Путевые листы", monthly=True)
metadata = Document(title="Проверка метаданных", document_type=kind,
    direction=task.direction, organization_scope=OrganizationScope.ORGANIZATIONS,
    document_date=date(2026, 12, 14), original_filename="probe.pdf")
with TemporaryDirectory() as root:
    archive, staging = Path(root) / "archive", Path(root) / "staging"
    archive.mkdir()
    staging.mkdir()
    staged = stage_upload(staging, [b"runtime registration probe"])
    context = {"task_id": task.pk, "version": task.version, "role": DocumentRole.RESULT}
    with (
        patch("documents.registration.storage_roots", return_value=(archive, staging)),
        override_settings(DOCUMENTS_UNC_ROOT=r"\\server\share\archive"),
    ):
        document = register_task_original(
            actor=target, document=metadata, staged=staged, context=context, organization_ids=[organization.pk],
        )
    assert (archive / document.relative_path).read_bytes() == b"runtime registration probe"
    assert not staged.path.exists()
assert document.events.count() == 1
assert task.document_links.get().document_id == document.pk
task.refresh_from_db()
task = apply_command(
    task_id=task.pk, actor=target, kind=TaskEvent.Kind.COMPLETED,
    version=task.version, command_key=uuid4(), result_document_ids=[document.pk],
)
assert task.status == TaskStatus.COMPLETED
assert task.events.filter(kind=TaskEvent.Kind.COMPLETED).first().details["result_documents"] == [
    {"document_id": document.pk, "title": document.title, "sha256": document.sha256},
]
print("Runtime: штатная регистрация оригинала из задачи и документальный результат: PASS")

registration = {
    "actor": target, "registration_key": uuid4(), "status": TaskStatus.COMPLETED, "result": "",
    "organizations": [organization], "title": "Выполненная работа с оригиналом", "description": "Основание",
    "direction": task.direction, "period_start": None, "period_end": None, "due_at": None,
    "priority": 1, "result_document_ids": [document.pk],
}
completed = register_task(**registration)
assert register_task(**registration).pk == completed.pk
assert completed.version == 1 and completed.status == TaskStatus.COMPLETED
assert completed.document_links.get(role=DocumentRole.RESULT).document_id == document.pk
assert list(completed.events.order_by("pk").values_list("kind", flat=True)) == ["registered", "completed"]
event = completed.events.get(kind=TaskEvent.Kind.COMPLETED)
assert event.text == "" and event.details == {
    "result_document_ids": [document.pk],
    "result_documents": [{"document_id": document.pk, "title": document.title, "sha256": document.sha256}],
}
print("Runtime: регистрация выполненной работы и повтор с тем же UUID: PASS")

assignment = task.events.get(kind=TaskEvent.Kind.ASSIGNED)
notice = Notification.objects.get(recipient=target, event=assignment, kind=Notification.Kind.EVENT)
assert available_notifications(target).filter(pk=notice.pk).update(read_at=timezone.now()) == 1
notice.refresh_from_db()
assert notice.read_at is not None and not notice.management_only
print("Runtime Notification: INSERT/SELECT/read_at UPDATE: PASS")

boss = User.objects.create_user(username="notification-manager")
boss.user_permissions.add(*Permission.objects.filter(content_type__app_label="tasks",
                                                      codename__in=("view_task", "change_task")))
now = timezone.now()
timed = register_task(
    actor=target, registration_key=uuid4(), status=TaskStatus.IN_PROGRESS,
    result="", organizations=[], title="Проверка временного уведомления", description="Основание",
    direction=task.direction, period_start=None, period_end=None, due_at=now, priority=3,
)
errors = []
counts = sync_time_notifications(now, report=errors.append)
assert not errors and counts["created"] == 2
assert not Notification.objects.filter(event__task=timed, recipient=actor).exists()
notice = Notification.objects.get(event__task=timed, recipient=boss, kind="overdue")
assert notice.management_only
assert available_notifications(boss).filter(pk=notice.pk).update(read_at=now) == 1
apply_command(task_id=timed.pk, actor=target, kind=TaskEvent.Kind.ASSIGNED,
              version=1, command_key=uuid4(), text="Передача", assignee=boss)
counts = sync_time_notifications(now, report=errors.append)
notice.refresh_from_db()
assert not errors and counts["created"] == 0 and counts["promoted"] == 1
assert not notice.management_only and notice.read_at == now
print("Runtime Notification: time command, explicit management, promotion and retained read_at: PASS")

def expect_denial(statement, state, constraint=None):
    try:
        with transaction.atomic(), connection.cursor() as cursor:
            cursor.execute(statement)
            cursor.execute("SET CONSTRAINTS ALL IMMEDIATE")
            raise AssertionError(f"Runtime выполнила запрещённую операцию: {statement}")
    except DatabaseError as error:
        cause = error.__cause__
        actual = (cause.sqlstate, cause.diag.constraint_name)
        assert actual == (state, constraint), (statement, actual, state, constraint)

for statement in (
    "SELECT * FROM django_migrations",
    "CREATE TABLE denied_probe (id int)",
    "TRUNCATE accounts_user",
    "UPDATE tasks_taskevent SET text = text",
    "DROP INDEX public.tasks_event_anchor_idx",
    "DROP INDEX public.tasks_notice_order_idx",
    "DROP INDEX public.documents_live_order_idx",
    "DROP INDEX public.documents_live_path_idx",
    "DELETE FROM tasks_task WHERE false",
    "DELETE FROM tasks_taskevent",
    "TRUNCATE tasks_taskevent",
    "DELETE FROM documents_document WHERE false",
    "UPDATE documents_documentevent SET text = text",
    "DELETE FROM documents_documentevent",
    "DELETE FROM tasks_notification",
    "TRUNCATE tasks_notification",
    "UPDATE tasks_notification SET recipient_id = recipient_id",
    "UPDATE tasks_notification SET event_id = event_id",
    "UPDATE tasks_notification SET kind = kind",
    "UPDATE tasks_notification SET created_at = created_at",
    "UPDATE tasks_notification SET id = id",
):
    expect_denial(statement, "42501")
expect_denial(
    "UPDATE documents_document SET size_bytes = size_bytes + 1",
    "23514", "documents_original_immutable",
)
expect_denial(
    "UPDATE directories_organization SET external_id = 'other-probe' WHERE external_id = 'restore-probe'",
    "23514", "directories_organization_identity_immutable",
)
expect_denial(
    "UPDATE tasks_notification SET management_only = true WHERE kind = 'event'",
    "23514", "tasks_notification_kind_ck",
)
expect_denial(
    "INSERT INTO tasks_notification (recipient_id,event_id,kind,management_only,created_at) "
    "SELECT recipient_id,event_id,kind,management_only,created_at FROM tasks_notification LIMIT 1",
    "23505", "tasks_notification_semantic_uq",
)
with connection.cursor() as cursor:
    cursor.execute("SELECT conname FROM pg_constraint WHERE conrelid = 'tasks_notification'::regclass "
                   "AND confrelid = 'tasks_taskevent'::regclass")
    notification_fk = cursor.fetchone()[0]
expect_denial(
    "INSERT INTO tasks_notification (recipient_id,event_id,kind,management_only,created_at) "
    "SELECT recipient_id,-1,kind,management_only,created_at FROM tasks_notification LIMIT 1",
    "23503", notification_fk,
)
print("Запреты Runtime: SQLSTATE 42501 и точные ограничения 23514/23505/23503: PASS")
PY
for role in svc_platform_dev svc_platform_dev_migrator svc_platform_prod svc_platform_prod_migrator; do
    case "$role" in
        svc_platform_dev) password=$runtime_password; own=veqta_dev; target=veqta_prod ;;
        svc_platform_dev_migrator) password=$migrator_password; own=veqta_dev; target=veqta_prod ;;
        svc_platform_prod) password=$prod_runtime; own=veqta_prod; target=veqta_dev ;;
        *) password=$prod_migrator; own=veqta_prod; target=veqta_dev ;;
    esac
    identity=$(PGPASSWORD="$password" psql -XAtw -h "$DB_HOST" -U "$role" -d "$own" \
        -v ON_ERROR_STOP=1 -c 'SELECT current_database(), session_user, current_user')
    [[ "$identity" == "$own|$role|$role" ]]
    # libpq не выдаёт SQLSTATE через обычную ошибку подключения.
    # Код берём из новой строки журнала этого временного PostgreSQL.
    log_start=$(wc -l < "$lab/postgres.log")
    if PGPASSWORD="$password" psql -Xw -h "$DB_HOST" -U "$role" -d "$target" -c 'SELECT 1'; then
        echo "FAIL: межконтурный доступ $role" >&2
        exit 1
    fi
    new_log=$(tail -n "+$((log_start + 1))" "$lab/postgres.log")
    if [[ "$new_log" != *"42501:$role:$target:"* ]]; then
        echo "FAIL: нет SQLSTATE 42501 при подключении $role к $target" >&2
        exit 1
    fi
done
echo 'Runtime и изоляция DEV/PROD (четыре отказа SQLSTATE 42501): PASS'

# Реальная копия и восстановление нового фундамента в одноразовую БД.
export DB_PASSWORD=$migrator_password DB_USER=svc_platform_dev_migrator DJANGO_SETTINGS_MODULE=config.migration
restore_facts() {
    python manage.py shell --no-imports <<'PY'
import json

from django.db import connection
from django.db.migrations.recorder import MigrationRecorder

from directories.models import Organization
from documents.models import Document
from tasks.models import Notification, Task, TaskDocument, TaskDocumentRegistration, TaskEvent

organization = Organization.objects.get(external_id="restore-probe")
document = Document.objects.get(title="Проверка метаданных")
task = Task.objects.get(title="Уточнённая работа")
historical = Task.objects.get(title="Прежняя задача")
completed = Task.objects.get(title="Выполненная работа с оригиналом")
link = TaskDocument.objects.get(task=task, document=document)
result_link = TaskDocument.objects.get(task=completed, document=document)
intent = TaskDocumentRegistration.objects.select_related("registration").get(task=task)
timed = Task.objects.get(title="Проверка временного уведомления")
task_ids = [task.pk, historical.pk, completed.pk, timed.pk]
facts = {
    "organization": [organization.pk, organization.name, organization.external_id],
    "tasks": list(Task.objects.filter(pk__in=task_ids).order_by("pk").values(
        "id", "title", "description", "created_by_id", "assignee_id", "status", "wait_until",
        "wait_reason", "deleted_at", "priority", "version", "registration_key",
    )),
    "task_events": list(TaskEvent.objects.filter(task_id__in=task_ids).order_by("pk").values(
        "id", "task_id", "actor_id", "previous_assignee_id", "next_assignee_id",
        "kind", "text", "details", "created_at", "command_key",
    )),
    "notifications": list(Notification.objects.order_by("pk").values(
        "id", "recipient_id", "event_id", "kind", "management_only", "created_at", "read_at",
    )),
    "document": [
        document.pk, document.registered_by_id, document.registered_at, document.document_date,
        document.original_filename, document.relative_path, document.size_bytes, document.sha256,
    ],
    "document_events": list(document.events.order_by("pk").values("id", "actor_id", "kind", "created_at")),
    "links": [link.pk, link.task_id, link.document_id, link.role,
              task.organizations.get().pk, document.organizations.get().pk],
    "registered_result": [result_link.pk, result_link.task_id, result_link.document_id, result_link.role,
                          completed.organizations.get().pk],
    "intent": [intent.pk, intent.task_id, intent.role, intent.task_version,
               intent.registration.document_id, intent.registration.payload],
    "migrations": list(MigrationRecorder(connection).migration_qs.order_by("app", "name").values_list("app", "name")),
}
print(json.dumps(facts, default=str, ensure_ascii=False, sort_keys=True))
PY
}
restore_facts > "$lab/source-facts.json"
p6_facts > "$lab/p6-source-facts.json"
source scripts/server_backup.sh
backup_receipt=$(veqta_archive_database "$lab")
sha256sum --check --strict <<< "$backup_receipt"
read -r _ backup_path <<< "$backup_receipt"
# Освобождаем имя только во временном кластере. --create сохраняет ACL базы и владельцев,
# поэтому восстановление проверяется штатной командой с обычной проверкой имени контура.
psql -Xw -d postgres -v ON_ERROR_STOP=1 -c 'ALTER DATABASE veqta_dev RENAME TO veqta_dev_before_restore'
pg_restore --create --exit-on-error -d postgres "$backup_path"
psql -XAtw -d veqta_dev -c "SELECT 'P2 restored: ' || pg_get_indexdef('public.tasks_event_anchor_idx'::regclass)"
psql -XAtw -d veqta_dev -c "SELECT 'P5 restored: ' || pg_get_indexdef('public.tasks_notice_order_idx'::regclass)"
python -m scripts.database_access
python manage.py migrate --check
restore_facts > "$lab/restored-facts.json"
diff -u "$lab/source-facts.json" "$lab/restored-facts.json"
p6_indexes veqta_dev > "$lab/p6-restored-indexes.txt"
diff -u "$lab/p6-indexes.txt" "$lab/p6-restored-indexes.txt"
p6_facts > "$lab/p6-restored-facts.json"
diff -u "$lab/p6-source-facts.json" "$lab/p6-restored-facts.json"
sha256sum --check --strict "$lab/p6-before.sha256"
echo 'P6: индексы и предметные строки восстановлены, исходный файл неизменен: PASS'
echo 'Восстановление Tasks/Documents: факты, связи, история, роли и физические гарантии: PASS'

# PERF-CI: только явный диагностический проход в одноразовом кластере после restore.
if [[ "${VEQTA_PERF_CI:-0}" == 1 ]]; then
    VEQTA_PERF_LAB="$lab" python manage.py shell --no-imports < tests/perf_ci.py
fi

# P6: каждый тип дрейфа проверяется отдельно на восстановленной схеме.
p6_drift() {
    local expected=$1 statement=$2 correction=$3 output
    psql -Xw -d veqta_dev -v ON_ERROR_STOP=1 -c "SET ROLE svc_platform_dev_migrator; $statement"
    if output=$(python -m scripts.database_access 2>&1); then
        echo "FAIL: пропущено отклонение $expected" >&2
        exit 1
    fi
    if ! grep -Fxq "$expected" <<< "$output"; then
        printf '%s\n' "$output" >&2
        exit 1
    fi
    psql -Xw -d veqta_dev -v ON_ERROR_STOP=1 -c "SET ROLE svc_platform_dev_migrator; $correction"
    python -m scripts.database_access
    echo "P6: $expected: PASS"
}
p6_order='CREATE INDEX documents_live_order_idx ON public.documents_document (registered_at DESC, id DESC) WHERE NOT is_deleted'
p6_path='CREATE INDEX documents_live_path_idx ON public.documents_document (relative_path varchar_pattern_ops) WHERE NOT is_deleted'
drop_order='DROP INDEX public.documents_live_order_idx'
drop_path='DROP INDEX public.documents_live_path_idx'
p6_drift 'нет индекса: public.documents_live_order_idx' "$drop_order" "$p6_order"
p6_drift 'нет индекса: public.documents_live_path_idx' "$drop_path" "$p6_path"
p6_drift 'изменён индекс: public.documents_live_order_idx' \
    "$drop_order; CREATE INDEX documents_live_order_idx ON public.documents_document (id DESC, registered_at DESC) WHERE NOT is_deleted" \
    "$drop_order; $p6_order"
p6_drift 'изменён индекс: public.documents_live_order_idx' \
    "$drop_order; CREATE INDEX documents_live_order_idx ON public.documents_document (registered_at, id DESC) WHERE NOT is_deleted" \
    "$drop_order; $p6_order"
p6_drift 'изменён индекс: public.documents_live_order_idx' \
    "$drop_order; CREATE INDEX documents_live_order_idx ON public.documents_document (registered_at DESC, id DESC)" \
    "$drop_order; $p6_order"
p6_drift 'изменён индекс: public.documents_live_path_idx' \
    "$drop_path; CREATE INDEX documents_live_path_idx ON public.documents_document (relative_path varchar_pattern_ops) WHERE is_deleted" \
    "$drop_path; $p6_path"
p6_drift 'изменён индекс: public.documents_live_path_idx' \
    "$drop_path; CREATE INDEX documents_live_path_idx ON public.documents_document (relative_path) WHERE NOT is_deleted" \
    "$drop_path; $p6_path"

# P2: отдельно проверяем отсутствие и неверное определение нового индекса.
psql -Xw -d veqta_dev -v ON_ERROR_STOP=1 <<'SQL'
BEGIN;
SET LOCAL ROLE svc_platform_dev_migrator;
DROP INDEX public.tasks_event_anchor_idx;
DROP INDEX public.tasks_notice_order_idx;
COMMIT;
SQL
if missing_index=$(python -m scripts.database_access 2>&1); then
    echo 'FAIL: пропущен отсутствующий индекс TaskEvent' >&2
    exit 1
fi
if ! grep -Fxq 'нет индекса: public.tasks_event_anchor_idx' <<< "$missing_index"; then
    printf '%s\n' "$missing_index" >&2
    exit 1
fi
echo 'P2: отсутствие индекса обнаружено: PASS'
if ! grep -Fxq 'нет индекса: public.tasks_notice_order_idx' <<< "$missing_index"; then
    printf '%s\n' "$missing_index" >&2
    exit 1
fi
echo 'P5: отсутствие индекса обнаружено: PASS'

# Имитируем дрейф только после положительной проверки восстановленной БД.
psql -Xw -d veqta_dev -v ON_ERROR_STOP=1 <<'SQL'
BEGIN;
SET LOCAL ROLE svc_platform_dev_migrator;
CREATE INDEX tasks_event_anchor_idx ON public.tasks_taskevent (task_id, id)
    WHERE kind IN ('registered', 'edited', 'reopened', 'waiting', 'resumed', 'completed', 'cancelled');
CREATE INDEX tasks_notice_order_idx ON public.tasks_notification (recipient_id, created_at, id DESC);
ALTER TABLE public.tasks_notification DROP CONSTRAINT tasks_notification_kind_ck;
ALTER TABLE public.tasks_notification DROP CONSTRAINT tasks_notification_semantic_uq;
SELECT format('ALTER TABLE public.tasks_notification DROP CONSTRAINT %I', conname)
FROM pg_constraint WHERE conrelid = 'public.tasks_notification'::regclass
    AND confrelid = 'public.tasks_taskevent'::regclass \gexec
GRANT UPDATE (kind) ON public.tasks_notification TO svc_platform_dev;
REVOKE UPDATE (read_at) ON public.tasks_notification FROM svc_platform_dev;
ALTER TABLE public.tasks_task DROP CONSTRAINT tasks_task_wait_valid;
ALTER TABLE public.documents_document DROP CONSTRAINT documents_doc_bytes_ck;
ALTER TABLE public.documents_document ADD CONSTRAINT documents_doc_bytes_ck CHECK (size_bytes >= 0);
ALTER TABLE public.tasks_taskdocument
    ALTER CONSTRAINT tasks_taskdocument_document_id_7e296197_fk_documents NOT DEFERRABLE;
DROP INDEX public.documents_pending_path_ci_uq;
CREATE UNIQUE INDEX documents_pending_path_ci_uq ON public.documents_documentregistration
    (lower(relative_path)) WHERE document_id IS NULL;
CREATE OR REPLACE FUNCTION public.documents_guard_original()
RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN RETURN NEW; END; $$;
COMMIT;
SQL
if drift=$(python -m scripts.database_access 2>&1); then
    echo 'FAIL: верификатор пропустил изменённую физическую схему' >&2
    exit 1
fi
for expected in \
    'изменён индекс: public.tasks_event_anchor_idx' \
    'изменён индекс: public.tasks_notice_order_idx' \
    'нет CHECK: public.tasks_notification.tasks_notification_kind_ck' \
    'нет уникального индекса: public.tasks_notification_semantic_uq' \
    'нет или изменён FK: public.tasks_notification.event_id' \
    'неверные права столбца: public.tasks_notification.kind' \
    'неверные права столбца: public.tasks_notification.read_at' \
    'нет CHECK: public.tasks_task.tasks_task_wait_valid' \
    'изменён CHECK: public.documents_document.documents_doc_bytes_ck' \
    'нет или изменён FK: public.tasks_taskdocument.document_id' \
    'изменён уникальный индекс: public.documents_pending_path_ci_uq' \
    'нет или изменена защита: public.documents_document.documents_original_bu'; do
    if [[ $'\n'"$drift"$'\n' != *$'\n'"$expected"$'\n'* ]]; then
        printf '%s\n' "$drift" >&2
        echo "FAIL: не обнаружено отклонение $expected" >&2
        exit 1
    fi
done
printf '%s\n' "$drift"
echo 'Проверка дрейфа физических гарантий: PASS'

# Browser acceptance is opt-in and runs only after all mandatory backend checks.
# Reuse the isolated test database; do not touch the deliberately drifted DEV schema.
if [[ ${VEQTA_BROWSER_G06:-0} == 1 ]]; then
    # Playwright 1.66 supports the existing Ubuntu 26.04 runner.
    python -m pip install --no-deps playwright==1.66.0 greenlet==3.5.1
    python -m pip check
    python -m playwright install --with-deps chromium
    # Test-only package, pinned outside the repository/runtime.
    npm install --prefix "$RUNNER_TEMP/veqta-axe" --ignore-scripts --no-audit --no-fund --no-package-lock --save-exact axe-core@4.14.1
    export VEQTA_AXE_PATH="$RUNNER_TEMP/veqta-axe/node_modules/axe-core/axe.min.js"
    test -s "$VEQTA_AXE_PATH"
    export DB_PASSWORD=$migrator_password DB_USER=svc_platform_dev_migrator
    export DJANGO_SETTINGS_MODULE=config.migration
    python manage.py test tests.browser_g06_1 --settings=tests.settings --keepdb --noinput --verbosity 2
fi
