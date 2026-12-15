#!/usr/bin/env bash
# Один изолированный кластер; никаких подключений к рабочим DEV/PROD.
set -Eeuo pipefail
umask 077
lab=$(mktemp -d)
trap 'pg_ctl -D "$lab/data" -m fast stop >/dev/null 2>&1 || true; rm -rf -- "$lab"' EXIT
export PGHOST="$lab" PGPORT=55432 PGUSER="$(id -un)"
unset PGPASSWORD PGDATABASE PGOPTIONS
initdb -D "$lab/data" --auth-local=trust --auth-host=scram-sha-256 --encoding=UTF8 >/dev/null
pg_ctl -D "$lab/data" -o "-h 127.0.0.1 -p $PGPORT -k $lab" -l "$lab/postgres.log" -w start >/dev/null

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
python manage.py migrate --noinput
python manage.py shell -c 'from tasks.models import Task; t=Task.objects.get(title="Прежняя задача"); assert t.status == "waiting" and t.wait_until is not None and t.wait_reason == "Исходящий запрос" and t.assignee.username == "historical-assignee" and t.events.count() == 4 and t.events.get(kind="assigned").next_assignee_id == t.assignee_id and t.deleted_at is not None and t.events.get(kind="deleted").text == "Ошибка регистрации"; print("Данные G03a/G03b/G03c/G03d сохранены: PASS")'
python -m scripts.database_access --protect-migrations
python -m scripts.database_access
python manage.py migrate --check

psql -Xw -d postgres -f tests/postgresql.sql
python manage.py test tests --settings=tests.settings --keepdb --noinput --verbosity 2

export DB_PASSWORD=$runtime_password DB_USER=svc_platform_dev DJANGO_SETTINGS_MODULE=config.settings
python manage.py check
python manage.py shell <<'PY'
from datetime import date
from uuid import uuid4
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from directories.models import Direction
from documents.models import Document, DocumentEvent, DocumentType, OrganizationScope
from tasks.models import TaskStatus, TaskEvent
from tasks.services import register_task, apply_command

User = get_user_model()
assert User._meta.label == "accounts.User"
actor = User.objects.get(username="foundation-probe")
task = register_task(
    actor=actor, registration_key=uuid4(), status=TaskStatus.IN_PROGRESS,
    result="", organizations=[], title="Проверка Runtime", description="Текстовое основание",
    direction=Direction.objects.get(code="waybills"),
    period_start=None, period_end=None, due_at=None, priority=1,
)
target = User.objects.create_user(username="assignment-probe")
target.user_permissions.add(Permission.objects.get(content_type__app_label="tasks", codename="view_task"))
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

# Только синтетическая метаданная запись в одноразовом кластере CI, без реального архива.
kind = DocumentType.objects.create(code="report", name="Отчёт")
document = Document.objects.create(title="Проверка метаданных", document_type=kind,
    direction=task.direction, organization_scope=OrganizationScope.COMMON,
    document_date=date(2026, 12, 14), registered_by=actor, original_filename="probe.pdf",
    relative_path="Общие/2026/probe.pdf", size_bytes=123, sha256="a"*64)
DocumentEvent.objects.create(document=document, actor=actor, kind=DocumentEvent.Kind.REGISTERED)
assert document.events.count() == 1
print("Runtime Documents metadata: PASS")
PY
runtime_sql() { PGPASSWORD="$runtime_password" psql -X -w -h "$DB_HOST" -U svc_platform_dev -d veqta_dev -v ON_ERROR_STOP=1 "$@"; }
runtime_sql -c 'SELECT count(*) FROM accounts_user'
for statement in 'SELECT * FROM django_migrations' 'CREATE TABLE denied_probe (id int)' 'TRUNCATE accounts_user' 'UPDATE tasks_taskevent SET text = text' 'DELETE FROM tasks_task WHERE false' 'DELETE FROM tasks_taskevent' 'TRUNCATE tasks_taskevent' 'DELETE FROM documents_document WHERE false' 'UPDATE documents_documentevent SET text=text' 'DELETE FROM documents_documentevent' 'UPDATE documents_document SET size_bytes=size_bytes+1'; do
    if runtime_sql -c "$statement"; then
        echo "FAIL: Runtime: $statement" >&2
        exit 1
    fi
done
for role in svc_platform_dev svc_platform_dev_migrator svc_platform_prod svc_platform_prod_migrator; do
    case "$role" in
        svc_platform_dev) password=$runtime_password; target=veqta_prod ;;
        svc_platform_dev_migrator) password=$migrator_password; target=veqta_prod ;;
        svc_platform_prod) password=$prod_runtime; target=veqta_dev ;;
        *) password=$prod_migrator; target=veqta_dev ;;
    esac
    if PGPASSWORD="$password" psql -Xw -h "$DB_HOST" -U "$role" -d "$target" -c 'SELECT 1'; then
        echo "FAIL: межконтурный доступ $role" >&2
        exit 1
    fi
done
echo 'Runtime и изоляция DEV/PROD: PASS'

# Реальная копия и восстановление нового фундамента в одноразовую БД.
export DB_PASSWORD=$migrator_password DB_USER=svc_platform_dev_migrator DJANGO_SETTINGS_MODULE=config.migration
python manage.py shell -c 'from directories.models import Organization; Organization.objects.create(name="Проверка восстановления", external_id="restore-probe")'
PGPASSWORD="$migrator_password" pg_dump -h "$DB_HOST" -U "$DB_USER" -Fc -f "$lab/foundation.dump" veqta_dev
psql -Xw -d postgres -v ON_ERROR_STOP=1 -c 'CREATE DATABASE veqta_dev_restore OWNER svc_platform_dev_migrator TEMPLATE template0'
pg_restore --exit-on-error --no-owner --role=svc_platform_dev_migrator -d veqta_dev_restore "$lab/foundation.dump"
test "$(psql -XAtw -d veqta_dev_restore -c "SELECT name FROM directories_organization WHERE external_id='restore-probe'")" = 'Проверка восстановления'
test "$(psql -XAtw -d veqta_dev_restore -c "SELECT count(*) FROM django_migrations")" = "$(psql -XAtw -d veqta_dev -c "SELECT count(*) FROM django_migrations")"
test "$(psql -XAtw -d veqta_dev_restore -c "SELECT has_table_privilege('svc_platform_dev','public.django_migrations','SELECT')")" = f
test "$(psql -XAtw -d veqta_dev_restore -c "SELECT count(*) FROM tasks_taskevent")" = 12
test "$(psql -XAtw -d veqta_dev_restore -c "SELECT has_table_privilege('svc_platform_dev','public.tasks_taskevent','UPDATE, DELETE, TRUNCATE')")" = f
test "$(psql -XAtw -d veqta_dev_restore -c "SELECT has_table_privilege('svc_platform_dev','public.tasks_task','DELETE')")" = f
test "$(psql -XAtw -d veqta_dev_restore -c "SELECT count(*) FROM documents_document WHERE sha256=repeat('a',64) AND size_bytes=123")" = 1
test "$(psql -XAtw -d veqta_dev_restore -c "SELECT count(*) FROM documents_documentevent")" = 1
test "$(psql -XAtw -d veqta_dev_restore -c "SELECT has_table_privilege('svc_platform_dev','public.documents_document','DELETE')")" = f
test "$(psql -XAtw -d veqta_dev_restore -c "SELECT has_table_privilege('svc_platform_dev','public.documents_documentevent','UPDATE, DELETE, TRUNCATE')")" = f
echo 'Восстановление фундамента и метаданных Documents: PASS'

# S5f: одноразовая диагностика после всех обязательных проверок.
# Не порог производительности, не дополнительный тестовый контур.
python manage.py shell <<'PY'
from datetime import timedelta
from statistics import median
from time import perf_counter
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.db import connection, transaction
from django.utils import timezone
from directories.models import Direction
from documents.forms import DocumentFilterForm
from documents.models import Document, DocumentType
from documents.queries import registry_documents
from tasks.models import Task, TaskStatus
from tasks.queries import registry_tasks, work_order, workspace_counts

with transaction.atomic():
    now = timezone.now()
    direction = Direction.objects.get(code="waybills")
    kind = DocumentType.objects.get(code="report")
    staff = get_user_model().objects.bulk_create([
        get_user_model()(username=f"perf-{i}", password="!") for i in range(12)
    ])
    actor = staff[0]
    statuses = [TaskStatus.NEW, TaskStatus.IN_PROGRESS, TaskStatus.WAITING,
                TaskStatus.CANCELLED, *([TaskStatus.COMPLETED] * 6)]
    for start in range(0, 30000, 1000):
        tasks, documents = [], []
        for i in range(start, start + 1000):
            status = statuses[(i // 12) % 10]
            tasks.append(Task(
                title=f"{'Контроль' if i % 97 == 0 else 'Задача'} {i}", description="Синтетический замер",
                direction=direction, created_by=actor, registration_key=uuid4(), status=status,
                assignee=None if status == TaskStatus.NEW and i % 2 == 0 else staff[i % 12],
                created_at=now - timedelta(minutes=i), priority=1 + (i // 120) % 3,
                due_at=now + timedelta(days=(i % 31) - 15) if i % 3 else None,
                wait_until=now + timedelta(days=(i % 7) - 3) if status == TaskStatus.WAITING else None,
                wait_reason="Ожидание" if status == TaskStatus.WAITING else "",
                deleted_at=now if i % 47 == 0 else None,
            ))
            documents.append(Document(
                title=f"{'Контроль' if i % 97 == 0 else 'Отчёт'} {i}", document_type=kind,
                direction=direction, organization_scope="common", registered_by=actor,
                document_date=now.date() - timedelta(days=i % 365),
                registered_at=now - timedelta(minutes=i), original_filename=f"perf-{i}.txt",
                relative_path=f"perf/{i}.txt", sha256=f"{i:064x}", size_bytes=123,
                is_deleted=i % 47 == 0,
            ))
        Task.objects.bulk_create(tasks)
        Document.objects.bulk_create(documents)
    with connection.cursor() as cursor:
        cursor.execute("ANALYZE tasks_task")
        cursor.execute("ANALYZE documents_document")
        cursor.execute("SHOW server_version")
        print("S5f PostgreSQL:", cursor.fetchone()[0])
    print("S5f rows:", Task.objects.count(), Document.objects.count())
    print("S5f open status distribution:", list(Task.objects.order_by().values_list("status").distinct()))
    scopes = ("attention", "check", "overdue", "unassigned")

    def separate():
        return {scope: registry_tasks({"scope": scope}, actor, now=now).count() for scope in scopes}

    captured = []
    def capture(execute, sql, params, many, context):
        captured.append((sql, params))
        return execute(sql, params, many, context)

    with connection.execute_wrapper(capture):
        old = separate()
        new = workspace_counts(actor, now)
    assert old == new
    print("S5f counts:", new)
    for label, (sql, params) in zip((*scopes, "combined"), captured, strict=True):
        print(f"S5f EXPLAIN {label}")
        with connection.cursor() as cursor:
            cursor.execute("EXPLAIN (ANALYZE, BUFFERS) " + sql, params)
            print("\n".join(row[0] for row in cursor.fetchall()))
    timings = {"separate": [], "combined": []}
    for _ in range(5):
        for label, operation in (("separate", separate), ("combined", lambda: workspace_counts(actor, now))):
            start = perf_counter()
            operation()
            timings[label].append((perf_counter() - start) * 1000)
    print("S5f warm ORM median ms:", {name: round(median(values), 3) for name, values in timings.items()})
    for label, queryset in (
        ("my workspace", work_order(registry_tasks({"scope": "mine_open"}, actor, now=now), now)[:7]),
        ("flow workspace", work_order(registry_tasks({"scope": "flow"}, actor, now=now), now)[:7]),
        ("task registry", registry_tasks({}, actor, now=now)[:25]),
        ("task search", registry_tasks({"q": "Контроль"}, actor, now=now)[:25]),
        ("document registry", registry_documents(DocumentFilterForm({}))[:25]),
        ("document search", registry_documents(DocumentFilterForm({"q": "Контроль"}))[:25]),
    ):
        print(f"S5f EXPLAIN {label}")
        print(queryset.explain(analyze=True, buffers=True))
    transaction.set_rollback(True)
print("S5f diagnostic metadata rolled back")
PY
