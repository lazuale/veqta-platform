#!/usr/bin/env bash
set -euo pipefail

lab=$(mktemp -d)
trap 'pg_ctl -D "$lab/data" -m fast stop >/dev/null 2>&1 || true; rm -rf -- "$lab"' EXIT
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
GRANT INSERT, UPDATE ON work_work TO veqta_clean_runtime;
GRANT INSERT ON work_workevent TO veqta_clean_runtime;
GRANT INSERT, DELETE ON work_work_organizations, work_work_sites, work_workidentifier TO veqta_clean_runtime;
GRANT USAGE ON ALL SEQUENCES IN SCHEMA public TO veqta_clean_runtime;
SQL

export DB_USER=veqta_clean_runtime DB_PASSWORD="$runtime_password"
export DJANGO_SETTINGS_MODULE=config.settings
python manage.py check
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

for statement in (
    "CREATE TABLE forbidden_probe (id integer)",
    "DELETE FROM directories_direction WHERE false",
    "DELETE FROM accounts_user WHERE false",
    "UPDATE django_migrations SET name = name WHERE false",
    "DELETE FROM work_work WHERE false",
    "UPDATE work_workevent SET text = text WHERE false",
    "DELETE FROM work_workevent WHERE false",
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
})
assert response.status_code == 302, response.content[:3000]
work = Work.objects.get()
assert WorkEvent.objects.filter(work=work, kind="registered").count() == 1
assert work.identifiers.count() == 2
print("Runtime isolation and authenticated work registration: PASS")
PY
