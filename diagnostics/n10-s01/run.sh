#!/usr/bin/env bash
set -euo pipefail
HARNESS="$(cd "$(dirname "$0")" && pwd)"
# CWD is exact source checkout.
test "$(git rev-parse HEAD)" = bb194d6d49e71d4cccca56f96c69e39b3d69d364
E="${VEQTA_EVIDENCE:-$(mktemp -d)}"
mkdir -p "$E"
E="$(realpath "$E")"
D=$(mktemp -d)
cleanup() {
  if [[ -n "${server_pid:-}" ]]; then kill "$server_pid" 2>/dev/null || true; wait "$server_pid" 2>/dev/null || true; fi
  pg_ctl -D "$D/data" -m fast stop >> "$E/postgres-stop.log" 2>&1 || true
  rm -rf "$D"
}
trap cleanup EXIT
export VEQTA_ENV=clean-ci DJANGO_SETTINGS_MODULE=config.settings DB_NAME=veqta_clean_ci DB_HOST=127.0.0.1
export DJANGO_SECRET_KEY="$(python -c 'import secrets; print(secrets.token_urlsafe(64))')"
export DB_PORT="$(python -c 'import socket; s=socket.socket(); s.bind(("127.0.0.1",0)); print(s.getsockname()[1])')"
export DB_PASSWORD="$(python -c 'import secrets; print(secrets.token_hex(24))')"
MIGRATOR_PASSWORD="$(python -c 'import secrets; print(secrets.token_hex(24))')"
RUNTIME_PASSWORD="$DB_PASSWORD"
P=veqta_s00_owner
OWNER_PASSWORD="$(python -c 'import secrets; print(secrets.token_hex(24))')"
printf "%s\n" "$OWNER_PASSWORD" > "$D/owner-password"
chmod 600 "$D/owner-password"
git rev-parse HEAD > "$E/head.txt"
git rev-parse HEAD^{tree} > "$E/tree.txt"
python --version > "$E/versions.txt"
python -m pip freeze >> "$E/versions.txt"
postgres --version >> "$E/versions.txt"
python -m pip check
test "$(python -c 'import platform; print(platform.python_version())')" = "$(cat .python-version)"
test "$(postgres --version | awk '{print $NF}' | cut -d. -f1)" = 19
initdb -D "$D/data" -U "$P" --locale=C.UTF-8 --auth-local=reject --auth-host=scram-sha-256 --pwfile="$D/owner-password" ${PG_SHARE:+-L "$PG_SHARE"} > "$E/initdb.log"
pg_ctl -D "$D/data" -l "$E/postgres.log" -o "-h 127.0.0.1 -p $DB_PORT -c unix_socket_directories= -c fsync=on -c synchronous_commit=on" start
admin_psql() { PGPASSWORD="$OWNER_PASSWORD" psql -X -v ON_ERROR_STOP=1 -h 127.0.0.1 -p "$DB_PORT" -U "$P" "$@"; }
admin_psql postgres <<SQL
CREATE ROLE veqta_clean_migrator LOGIN CREATEDB PASSWORD '$MIGRATOR_PASSWORD';
CREATE ROLE veqta_clean_runtime LOGIN PASSWORD '$RUNTIME_PASSWORD';
CREATE DATABASE veqta_clean_ci OWNER veqta_clean_migrator;
REVOKE CONNECT ON DATABASE veqta_clean_ci FROM PUBLIC;
GRANT CONNECT ON DATABASE veqta_clean_ci TO veqta_clean_runtime;
SQL
export DB_USER=veqta_clean_migrator DB_PASSWORD="$MIGRATOR_PASSWORD"
python manage.py check --settings=config.migration
python manage.py migrate --noinput --settings=config.migration | tee "$E/migrations.log"
python manage.py makemigrations --check --dry-run --settings=config.migration | tee "$E/drift.log"
admin_psql veqta_clean_ci <<'SQL' | tee "$E/grants.log"
REVOKE CREATE ON SCHEMA public FROM PUBLIC;
GRANT USAGE ON SCHEMA public TO veqta_clean_runtime;
GRANT SELECT, INSERT, UPDATE ON accounts_user TO veqta_clean_runtime;
GRANT SELECT, INSERT, DELETE ON accounts_user_groups, accounts_user_user_permissions, auth_group_permissions TO veqta_clean_runtime;
GRANT SELECT, INSERT, UPDATE, DELETE ON auth_group, django_session TO veqta_clean_runtime;
GRANT SELECT ON auth_permission, django_content_type TO veqta_clean_runtime;
GRANT SELECT, INSERT ON django_admin_log TO veqta_clean_runtime;
GRANT USAGE ON SEQUENCE accounts_user_id_seq, accounts_user_groups_id_seq, accounts_user_user_permissions_id_seq,
    auth_group_id_seq, auth_group_permissions_id_seq, django_admin_log_id_seq TO veqta_clean_runtime;
SQL
admin_psql veqta_clean_ci -f tests/s01_acl.sql | tee "$E/s01-grants.log"
export DB_USER=veqta_clean_runtime DB_PASSWORD="$RUNTIME_PASSWORD"
python manage.py check
export VEQTA_EVIDENCE="$E"
python -m tests.s07_http | tee "$E/s07-http.json"
BROWSER_BIN=""
for candidate in google-chrome google-chrome-stable chromium chromium-browser; do
  if command -v "$candidate" >/dev/null && "$candidate" --version >/dev/null 2>&1; then BROWSER_BIN="$(command -v "$candidate")"; break; fi
done
test -n "$BROWSER_BIN"
"$BROWSER_BIN" --version | tee "$E/browser-version.txt"
mkdir -m 700 "$D/browser-storage"
export VEQTA_LOCAL_STORAGE_ROOT="$D/browser-storage"
python -m tests.s07_server --evidence "$E/browser-http.jsonl" > "$E/browser-url.txt" 2> "$E/browser-server.log" &
server_pid=$!
for _ in {1..100}; do test -s "$E/browser-url.txt" && break; sleep .1; done
test -s "$E/browser-url.txt"
set +e
node tests/s07_browser.mjs "$(head -1 "$E/browser-url.txt")" "$E" "$BROWSER_BIN"
legacy_rc=$?
xvfb-run -a -s '-screen 0 2560x1600x24 -nolisten tcp' bash -c '
  openbox > "$2/window-manager.log" 2>&1 &
  wm=$!
  trap "kill $wm 2>/dev/null || true" EXIT
  node "$1/native.mjs" "$(head -1 "$2/browser-url.txt")" "$2" "$3"
' _ "$HARNESS" "$E" "$BROWSER_BIN"
native_rc=$?
PYTHONPATH="$PWD" python "$HARNESS/oracle.py" "$E"
oracle_rc=$?
set -e
printf '{"legacy":%s,"native":%s,"oracle":%s}
' "$legacy_rc" "$native_rc" "$oracle_rc" | tee "$E/gate-exit.json"
test "$legacy_rc" = 0 && test "$native_rc" = 0 && test "$oracle_rc" = 0
