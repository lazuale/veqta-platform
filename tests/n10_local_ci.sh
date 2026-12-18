#!/usr/bin/env bash
set -euo pipefail
test "${GITHUB_ACTIONS:-}" = true
E="$(realpath "$VEQTA_EVIDENCE")"
mkdir -p "$E/local"
diagnostic() {
  local rc=$?
  if [[ "$rc" != 0 ]]; then
    sudo journalctl -u veqta-n09-db -u veqta-n09-app -u veqta-n09-proxy --no-pager -n 120 > "$E/local/service-failure.log" || true
    cat "$E/local/service-failure.log" || true
  fi
}
trap diagnostic EXIT
APP=/opt/veqta-dev-n09
DATA=/var/lib/veqta-dev-n09
CONF=/etc/veqta-dev-n09
PKG=deployment/n09_local
sudo bash "$PKG/install.sh" --synthetic-local "$(git rev-parse HEAD)" | tee "$E/local/install.log"
sudo runuser -u veqta-n09-db -- /usr/lib/postgresql/19/bin/psql -X -v ON_ERROR_STOP=1 \
  -h /run/veqta-dev-n09-db -p 55439 -U veqta-n09-db -d veqta_dev_n09 \
  -f "$APP/$PKG/acl_evidence.sql" | tee "$E/local/acl.txt"
# The copied source is root-owned. Execute tests under the exact runtime service identity.
sudo bash -c '
  set -euo pipefail; cd /opt/veqta-dev-n09
  set -a; source /etc/veqta-dev-n09/runtime.env; set +a
  runuser -u veqta-n09 -- .venv/bin/python -m tests.n10_local
' | tee "$E/local/operational.log"
sudo bash -c '
  set -euo pipefail; cd /opt/veqta-dev-n09
  set -a; source /etc/veqta-dev-n09/runtime.env; set +a
  for db in postgres template0 template1 ddc veqta_dev veqta_prod; do
    if PGPASSWORD="$DB_PASSWORD" psql -X -h 127.0.0.1 -p 55439 -U "$DB_USER" -d "$db" -c "select 1"; then exit 1; fi
  done
  if PGPASSWORD="$DB_PASSWORD" psql -X -h 127.0.0.1 -p 55439 -U "$DB_USER" -d "$DB_NAME" -c "CREATE DATABASE forbidden_probe"; then exit 1; fi
' 2>&1 | tee "$E/local/database-negatives.log"
sudo bash -c '
  set -euo pipefail; cd /opt/veqta-dev-n09
  set -a; source /etc/veqta-dev-n09/runtime.env; set +a
  mv /var/lib/veqta-dev-n09/storage /var/lib/veqta-dev-n09/storage.saved
  trap "rmdir /var/lib/veqta-dev-n09/storage; mv /var/lib/veqta-dev-n09/storage.saved /var/lib/veqta-dev-n09/storage" EXIT
  install -d -m 700 -o veqta-n09 -g veqta-n09 /var/lib/veqta-dev-n09/storage
  if runuser -u veqta-n09 -- .venv/bin/python -m deployment.n09_local.preflight; then exit 1; fi
  echo "Fresh process with substituted root rejected"
' 2>&1 | tee "$E/local/root-negative.log"
sudo systemctl start veqta-n09-app veqta-n09-proxy
for _ in {1..30}; do
  if curl -fsS http://127.0.0.1:8770/activity/login/ > "$E/local/login.html"; then break; fi
  sleep 1
done
grep -q 'csrfmiddlewaretoken' "$E/local/login.html"
curl -fsS http://127.0.0.1:8770/static/activity/desktop.css > "$E/local/desktop.css"
cmp "$E/local/desktop.css" activity/static/activity/desktop.css
test "$(curl -s -o /dev/null -w '%{http_code}' http://127.0.0.1:8770/activity/)" = 302
test "$(curl -s -o /dev/null -w '%{http_code}' -X POST http://127.0.0.1:8770/activity/login/)" = 403
if curl -fsS -H 'Host: external.invalid' http://127.0.0.1:8770/activity/login/; then exit 1; fi
sudo ss -ltnp | grep -E ':(55439|8769|8770) ' | tee "$E/local/listeners.txt"
for port in 55439 8769 8770; do
  test "$(ss -H -ltn "sport = :$port" | awk '{print $4}')" = "127.0.0.1:$port"
done
sudo bash "$PKG/backup.sh" | tee "$E/local/backup.log"
sudo systemctl is-active veqta-n09-db
for service in veqta-n09-app veqta-n09-proxy; do
  test "$(systemctl is-active "$service")" = inactive
done
sudo systemctl start veqta-n09-app veqta-n09-proxy
sudo systemctl is-active veqta-n09-app veqta-n09-proxy
echo "N09 local deployment package acceptance PASS"
