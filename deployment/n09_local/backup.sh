#!/usr/bin/env bash
# Offline synthetic checkpoint. Copy is NOT a proven original-identity restore.
set -euo pipefail
umask 077
test "$(id -u)" = 0
APP=/opt/veqta-dev-n09
DATA=/var/lib/veqta-dev-n09
CONF=/etc/veqta-dev-n09
test "$(stat -c '%u:%a' "$DATA/backups")" = 0:700
cd "$APP"
(
  set -a; source "$CONF/runtime.env"; set +a
  runuser -u veqta-n09 -- .venv/bin/python -m deployment.n09_local.preflight
)
systemctl stop veqta-n09-proxy veqta-n09-app
# Fail closed on ambiguity. Operator restarts only after verifying the checkpoint.
D="$(mktemp -d "$DATA/backups/checkpoint-XXXXXXXX")"
runuser -u veqta-n09-db -- /usr/lib/postgresql/19/bin/pg_dump -h /run/veqta-dev-n09-db -p 55439 -U veqta-n09-db -Fc veqta_dev_n09 > "$D/database.dump"
tar --one-file-system -C "$DATA" -cpf "$D/storage.tar" storage
cp "$CONF/storage.identity" "$APP/REVISION" "$D/"
/usr/lib/postgresql/19/bin/pg_restore -l "$D/database.dump" > "$D/database.contents"
tar -tf "$D/storage.tar" > "$D/storage.contents"
(cd "$D"; sha256sum database.dump storage.tar storage.identity REVISION database.contents storage.contents > SHA256SUMS; sha256sum -c SHA256SUMS)
printf 'Checkpoint complete (capture only): %s\n' "$D"
echo "Services remain stopped until explicit operator restart."
