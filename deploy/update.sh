#!/usr/bin/env bash
# Update the tool on the server: pull the code, rebuild, restart, check.
#   cd /srv/tour-tool && ./deploy/update.sh
set -euo pipefail
cd "$(dirname "$0")/.."

echo "== pull"
git pull --ff-only

echo "== build and restart"
sudo docker compose up -d --build

echo "== health check"
for _ in $(seq 1 30); do
  if curl -fsS http://127.0.0.1:8000/api/health > /dev/null 2>&1; then
    echo "ok, running $(git log --oneline -1)"
    sudo docker image prune -f > /dev/null      # remove old images
    exit 0
  fi
  sleep 1
done
echo "the tool does not answer after 30 s; last log lines:" >&2
sudo docker compose logs --tail 30 >&2
exit 1
