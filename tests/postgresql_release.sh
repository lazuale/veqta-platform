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
python manage.py migrate --noinput
python -m scripts.database_access --protect-migrations
python -m scripts.database_access
python manage.py migrate --check

psql -Xw -d postgres -f tests/postgresql.sql
python manage.py test tests --settings=tests.settings --keepdb --noinput --verbosity 2

export DB_PASSWORD=$runtime_password DB_USER=svc_platform_dev DJANGO_SETTINGS_MODULE=config.settings
python manage.py check
python manage.py shell -c 'from django.contrib.auth import get_user_model; assert get_user_model()._meta.label == "accounts.User"; assert not get_user_model().objects.exists(); print("Runtime ORM: PASS")'
runtime_sql() { PGPASSWORD="$runtime_password" psql -X -w -h "$DB_HOST" -U svc_platform_dev -d veqta_dev -v ON_ERROR_STOP=1 "$@"; }
runtime_sql -c 'SELECT count(*) FROM accounts_user'
for statement in 'SELECT * FROM django_migrations' 'CREATE TABLE denied_probe (id int)' 'TRUNCATE accounts_user'; do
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
echo 'Восстановление фундамента: PASS'
