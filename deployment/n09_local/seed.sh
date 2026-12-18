#!/usr/bin/env bash
set -euo pipefail
test "$(id -u)" = 0
cd /opt/veqta-dev-n09
set -a
source /etc/veqta-dev-n09/runtime.env
set +a
runuser -u veqta-n09 -- .venv/bin/python -m deployment.n09_local.seed
