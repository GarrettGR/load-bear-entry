#!/usr/bin/env bash
# Build a submission, start it on a fresh copy of the seed DB, run the test suite.
#
#   bash test/run.sh submissions/<your-folder>
#
# Env overrides: PORT (default 3000), HOST (127.0.0.1), SKIP_BUILD=1,
#                TOKEN_SECRET (default load-bear-secret)
# Needs: bash, python3. Run `sudo bash <your-folder>/install.sh` once first,
# and `python3 seed/make_seed.py` once to create seed/events.db.
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
SUB="${1:?usage: test/run.sh submissions/<folder>}"
SUB="$(cd "$SUB" && pwd)"
PORT="${PORT:-3000}"
HOST="${HOST:-127.0.0.1}"
TOKEN_SECRET="${TOKEN_SECRET:-load-bear-secret}"

say() { printf '\n==> %s\n' "$*"; }

say "checking $SUB"
for f in install.sh build.sh start.sh README.md .gitignore; do
  [[ -f "$SUB/$f" ]] || { echo "missing required file: $f"; exit 1; }
done
[[ -f "$ROOT/seed/events.db" ]] || { echo "seed/events.db not found - run: python3 seed/make_seed.py"; exit 1; }

if [[ "${SKIP_BUILD:-0}" != 1 ]]; then
  say "build.sh"
  (cd "$SUB" && bash ./build.sh)
fi

WORK="$(mktemp -d)"
cp "$ROOT/seed/events.db" "$WORK/events.db"
LOG="$WORK/server.log"
PID=""

cleanup() {
  if [[ -n "$PID" ]] && kill -0 "$PID" 2>/dev/null; then
    kill -TERM -- "-$PID" 2>/dev/null || kill -TERM "$PID" 2>/dev/null || true
    for _ in $(seq 1 20); do kill -0 "$PID" 2>/dev/null || break; sleep 0.25; done
    kill -KILL -- "-$PID" 2>/dev/null || true
  fi
  rm -rf "$WORK"
}
trap cleanup EXIT

say "start.sh (SQLITE_PATH=$WORK/events.db HOST=$HOST PORT=$PORT)"
pushd "$SUB" >/dev/null
# setsid gives the server its own process group so we can stop everything it spawns.
SQLITE_PATH="$WORK/events.db" TOKEN_SECRET="$TOKEN_SECRET" HOST="$HOST" PORT="$PORT" \
  setsid bash ./start.sh >"$LOG" 2>&1 &
PID=$!
popd >/dev/null

say "waiting up to 60s for GET /healthz"
if ! python3 - "$HOST" "$PORT" "$PID" <<'EOF'
import http.client, os, sys, time
host, port, pid = sys.argv[1], int(sys.argv[2]), int(sys.argv[3])
deadline = time.time() + 60
while time.time() < deadline:
    try:
        os.kill(pid, 0)
    except OSError:
        sys.exit("server process exited during startup")
    try:
        c = http.client.HTTPConnection(host, port, timeout=2)
        c.request("GET", "/healthz")
        if c.getresponse().status == 200:
            print(f"healthy after {60 - (deadline - time.time()):.1f}s")
            sys.exit(0)
    except OSError:
        pass
    time.sleep(0.25)
sys.exit("server did not become healthy within 60s")
EOF
then
  echo "--- server log ---"; tail -n 50 "$LOG"; exit 1
fi

say "running test suite"
set +e
python3 "$ROOT/test/test.py" --base-url "http://$HOST:$PORT" --db "$WORK/events.db" --secret "$TOKEN_SECRET"
RC=$?
set -e

if [[ $RC -ne 0 ]]; then
  echo; echo "--- last 50 lines of server log ---"; tail -n 50 "$LOG"
fi
exit $RC
