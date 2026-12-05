#!/usr/bin/env bash
set -euo pipefail
[[ $EUID -eq 0 ]] || { echo "run as root"; exit 1; }

systemctl stop load-bear 2>/dev/null || true
SEED="$(cat /etc/load-bear/seed-path)"
rm -f /var/lib/load-bear/events.db /var/lib/load-bear/events.db-wal /var/lib/load-bear/events.db-shm
cp "$SEED" /var/lib/load-bear/events.db
chown bench:bench /var/lib/load-bear/events.db
sync; echo 3 >/proc/sys/vm/drop_caches
systemctl start load-bear

. /etc/load-bear/env
for _ in $(seq 1 240); do
  if curl -fsS "http://127.0.0.1:$PORT/healthz" >/dev/null 2>&1; then
    echo "healthy"; exit 0
  fi
  sleep 0.25
done
echo "not healthy after 60s"; journalctl -u load-bear -n 50 --no-pager; exit 1
