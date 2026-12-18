#!/usr/bin/env bash
# First install only, explicit revision. No existing service or database is modified.
set -euo pipefail
umask 077
[[ "$(id -u)" == 0 && $# == 2 && "$1" == --synthetic-local ]]
REV="$2"
[[ "$REV" =~ ^[0-9a-f]{40}$ ]]
SRC="$(cd "$(dirname "$0")/../.." && pwd)"
APP=/opt/veqta-dev-n09
DATA=/var/lib/veqta-dev-n09
CONF=/etc/veqta-dev-n09
PKG=deployment/n09_local
PG=/usr/lib/postgresql/19/bin
git -c safe.directory="$SRC" -C "$SRC" cat-file -e "$REV^{commit}"
test "$(git -c safe.directory="$SRC" -C "$SRC" rev-parse HEAD)" = "$REV"
test "$(python3.14 -c 'import platform; print(platform.python_version())')" = 3.14.4
test "$("$PG/postgres" --version | awk '{print $NF}' | cut -d. -f1)" = 19
test -x /usr/sbin/nginx
test "$(findmnt -n -o FSTYPE --target /var/lib)" = ext4
test "$(findmnt -n -o FSTYPE --target /opt)" = ext4
# 16 GiB conservative free-space admission. No implied quota.
for p in /var/lib /opt; do
  test "$(df -B1 --output=avail "$p" | tail -1)" -ge 17179869184
done
for p in "$APP" "$DATA" "$CONF" /run/veqta-dev-n09-db /run/veqta-dev-n09-proxy; do
  if [[ -e "$p" || -L "$p" ]]; then echo "Namespace occupied: $p" >&2; exit 1; fi
done
for name in veqta-n09 veqta-n09-db; do
  if getent passwd "$name" || getent group "$name"; then echo "Identity occupied: $name" >&2; exit 1; fi
done
for service in veqta-n09-db veqta-n09-app veqta-n09-proxy; do
  test "$(systemctl show -p LoadState --value "$service.service")" = not-found
done
for port in 55439 8769 8770; do
  listener="$(ss -H -ltn "sport = :$port")"
  test -z "$listener"
done
echo "Preflight PASS; creating only the isolated N09 namespaces."
useradd --system --user-group --no-create-home --shell /usr/sbin/nologin veqta-n09
useradd --system --user-group --no-create-home --shell /usr/sbin/nologin veqta-n09-db
install -d -m 0755 "$APP" "$DATA" "$CONF"
install -d -m 0700 -o veqta-n09 -g veqta-n09 "$DATA/storage"
install -d -m 0700 -o veqta-n09-db -g veqta-n09-db "$DATA/pgdata"
install -d -m 0700 "$DATA/backups"
# Copy only tracked accepted bytes. No secrets from the source checkout.
git -c safe.directory="$SRC" -C "$SRC" archive "$REV" | tar -xf - -C "$APP"
chmod -R u=rwX,go=rX "$APP"
printf '%s\n' "$REV" > "$APP/REVISION"
chmod 0444 "$APP/REVISION"
python3.14 -m venv "$APP/.venv"
"$APP/.venv/bin/python" -m pip install --require-hashes -r "$APP/requirements.lock"
"$APP/.venv/bin/python" -m pip check
chmod -R u=rwX,go=rX "$APP/.venv"
cd "$APP"
"$APP/.venv/bin/python" -m deployment.n09_local.admit_storage
for f in cluster_hba.conf nginx.conf; do
  install -m 0644 "$PKG/$f" "$CONF/$f"
done
for service in veqta-n09-db veqta-n09-app veqta-n09-proxy; do
  install -m 0644 "$PKG/$service.service" "/etc/systemd/system/$service.service"
done
systemd-analyze verify /etc/systemd/system/veqta-n09-{db,app,proxy}.service
runuser -u veqta-n09-db -- "$PG/initdb" -D "$DATA/pgdata" \
  -U veqta-n09-db --locale=C.UTF-8 --auth-local=peer --auth-host=reject
systemctl daemon-reload
systemctl start veqta-n09-db
for _ in {1..60}; do
  if runuser -u veqta-n09-db -- "$PG/pg_isready" -h /run/veqta-dev-n09-db -p 55439 -U veqta-n09-db; then break; fi
  sleep 1
done
admin() { runuser -u veqta-n09-db -- "$PG/psql" -X -v ON_ERROR_STOP=1 -h /run/veqta-dev-n09-db -p 55439 -U veqta-n09-db "$@"; }
export VEQTA_RUNTIME_PASSWORD="$(python3.14 -c 'import secrets; print(secrets.token_hex(32))')"
export VEQTA_MIGRATOR_PASSWORD="$(python3.14 -c 'import secrets; print(secrets.token_hex(32))')"
SECRET="$(python3.14 -c 'import secrets; print(secrets.token_urlsafe(64))')"
admin postgres -f "$PKG/database.sql"
for role in runtime migrator; do
  if [[ "$role" == runtime ]]; then password="$VEQTA_RUNTIME_PASSWORD"; else password="$VEQTA_MIGRATOR_PASSWORD"; fi
  cat > "$CONF/$role.env" <<EOF
VEQTA_ENV=dev-n09-local
DJANGO_SETTINGS_MODULE=config.settings
DJANGO_SECRET_KEY=$SECRET
DB_NAME=veqta_dev_n09
DB_HOST=127.0.0.1
DB_PORT=55439
DB_USER=veqta_n09_$role
DB_PASSWORD=$password
VEQTA_LOCAL_STORAGE_ROOT=$DATA/storage
EOF
  chmod 0600 "$CONF/$role.env"
done
unset VEQTA_RUNTIME_PASSWORD VEQTA_MIGRATOR_PASSWORD SECRET password
(
  set -a; source "$CONF/migrator.env"; set +a
  runuser -u veqta-n09 -- "$APP/.venv/bin/python" manage.py check --settings=config.migration
  runuser -u veqta-n09 -- "$APP/.venv/bin/python" manage.py migrate --noinput --settings=config.migration
  runuser -u veqta-n09 -- "$APP/.venv/bin/python" manage.py makemigrations --check --dry-run --settings=config.migration
)
admin veqta_dev_n09 -f "$PKG/acl.sql"
(
  set -a; source "$CONF/runtime.env"; set +a
  "$APP/.venv/bin/python" manage.py collectstatic --noinput
  chmod -R u=rwX,go=rX "$APP/staticfiles"
  runuser -u veqta-n09 -- "$APP/.venv/bin/python" -m deployment.n09_local.preflight
)
echo "Foundation installed. Seed separately; application/proxy not started or enabled."
