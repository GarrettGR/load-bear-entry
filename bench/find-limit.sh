#!/usr/bin/env bash
# Organizer script: find a submission's score. Run on the LOAD GENERATOR,
# with the submission already running on the benchmark machine.
#
#   BASE_URL=http://10.0.0.5 bash bench/find-limit.sh rust-axum-someone
#
# 1. Start at START_VUS and multiply by GROWTH percent (200 = double) until a
#    probe fails. FIRST_GROWTH is used for the first increase only: when
#    START_VUS is a good guess (the entry's previous score, say), a small first
#    step such as 125 brackets the limit in two probes.
# 2. Bisect between last pass / first fail until the gap is at most PRECISION
#    percent of the passing level (and never finer than STEP users)
# 3. Confirm with a full HOLD at that level; on failure step down by the same
#    margin and retry
#
# Each run is ramp-up, hold, ramp-down, and only the hold is judged (see
# load.js). The target is reset and restarted before every run, so there is no
# separate warm-up: set WARMUP_VUS to get one anyway. Probes use a shorter ramp
# and hold than the confirm run; they only decide where to confirm.
#
# CONFIRM_AT=<users> skips steps 1-2 and only confirms (used for repeat runs).
#
# Optional MONITOR_START / MONITOR_STOP run just before and after each k6 run,
# with RUN_LABEL (e.g. probe-1000) in the environment; cloud-bench.sh uses them
# to record CPU and memory on the benchmark machine. Every run is also listed in
# results/<name>/runs.jsonl for bench/report.py.
#
# Score = highest VU count that passes a HOLD-long run with
# p95 < 500 ms, p99 < 1 s, and < 1% failed requests (409s don't count as failures).
#
# Optional LOADGEN_HOSTS spreads the users over more machines: a space-separated
# list of extra load generators (already set up with bench/setup-loadgen.sh, repo
# at the same path), reached as root over ssh with LOADGEN_SSH options. This
# machine always takes a share too. A probe passes only if EVERY machine's k6
# passes its thresholds. Each machine gets a distinct slice of tokens.
#
# Optional RESET_CMD is run before every probe, e.g. to restore a fresh DB and
# restart the service on the target:
#   RESET_CMD='ssh bench@10.0.0.5 sudo /opt/load-bear/bench/reset.sh'
set -uo pipefail

NAME="${1:?usage: find-limit.sh <submission-name>}"
HERE="$(cd "$(dirname "$0")" && pwd)"
BASE_URL="${BASE_URL:?set BASE_URL, e.g. http://10.0.0.5}"
WARMUP_VUS="${WARMUP_VUS:-0}"
WARMUP="${WARMUP:-2m}"
START_VUS="${START_VUS:-1000}"
GROWTH="${GROWTH:-200}"
FIRST_GROWTH="${FIRST_GROWTH:-$GROWTH}"
PRECISION="${PRECISION:-7}"
MAX_VUS="${MAX_VUS:-64000}"
STEP="${STEP:-250}"
PROBE="${PROBE:-60s}"
PROBE_RAMP_UP="${PROBE_RAMP_UP:-30s}"
HOLD="${HOLD:-5m}"
RAMP_UP="${RAMP_UP:-60s}"
RAMP_DOWN="${RAMP_DOWN:-5s}"
COOLDOWN="${COOLDOWN:-5}"
for g in "$GROWTH" "$FIRST_GROWTH"; do
  [[ "$g" =~ ^[0-9]+$ ]] && (( g >= 110 )) || { echo "GROWTH and FIRST_GROWTH must be percentages, 110 or more"; exit 1; }
done
[[ "$PRECISION" =~ ^[0-9]+$ && "$STEP" =~ ^[1-9][0-9]*$ ]] || { echo "PRECISION and STEP must be whole numbers"; exit 1; }
OUT="${OUT:-$HERE/../results/$NAME}"
mkdir -p "$OUT"
ulimit -n 1048576 2>/dev/null || ulimit -n 65535 2>/dev/null || true

log() { echo "[$(date -u +%H:%M:%S)] $*" | tee -a "$OUT/summary.txt"; }

read -r -a HOSTS <<<"local ${LOADGEN_HOSTS:-}"
read -r -a LG_SSH <<<"${LOADGEN_SSH:-}"
REPO="$(cd "$HERE/.." && pwd)"

# run <vus> <hold> <label> <ramp-up>  -> exit 0 if all thresholds pass on every load generator
run() {
  local vus=$1 dur=$2 label=$3 ramp=$4 n=${#HOSTS[@]} rc=0 offset=0 i share logf
  local -a pids=() logs=()
  [[ -n "${RESET_CMD:-}" ]] && { bash -c "$RESET_CMD" || { log "RESET_CMD failed"; exit 1; }; }
  [[ -n "${MONITOR_START:-}" ]] && { RUN_LABEL="$label-$vus" bash -c "$MONITOR_START" || log "(monitor did not start)"; }
  log "$label: $vus VUs for $dur after a $ramp ramp ($n load generator$( ((n > 1)) && echo s)) ..."
  for i in "${!HOSTS[@]}"; do
    share=$(( vus / n + (i < vus % n ? 1 : 0) ))
    if (( n == 1 )); then logf="$OUT/$label-$vus.log"; else logf="$OUT/$label-$vus.lg$i.log"; fi
    local args=(k6 run --quiet -e BASE_URL="$BASE_URL" -e VUS="$share" -e VU_OFFSET="$offset"
                -e DURATION="$dur" -e RAMP_UP="$ramp" -e RAMP_DOWN="$RAMP_DOWN" -e TOKENS="${TOKENS:-$REPO/seed/tokens.json}"
                "$REPO/bench/load.js")
    if [[ "${HOSTS[$i]}" == local ]]; then
      "${args[@]}" >"$logf" 2>&1 &
    else
      ssh "${LG_SSH[@]}" "root@${HOSTS[$i]}" "ulimit -n 1048576; $(printf '%q ' "${args[@]}")" >"$logf" 2>&1 &
    fi
    pids+=($!); logs+=("$logf"); offset=$(( offset + share ))
  done
  for i in "${!pids[@]}"; do
    wait "${pids[$i]}" || { rc=1; (( n > 1 )) && log "    load generator $i (${HOSTS[$i]}) failed its thresholds"; }
  done
  for logf in "${logs[@]}"; do
    grep -E 'http_req_duration\.*:|http_req_failed\.*:|http_reqs\.*:' "$logf" | sed 's/^/    /' | tee -a "$OUT/summary.txt"
  done
  [[ -n "${MONITOR_STOP:-}" ]] && { RUN_LABEL="$label-$vus" bash -c "$MONITOR_STOP" || true; }
  printf '{"label":"%s","vus":%d,"duration":"%s","ramp_up":"%s","passed":%s,"loadgens":%d}\n' \
    "$label" "$vus" "$dur" "$ramp" "$( ((rc == 0)) && echo true || echo false)" "$n" >>"$OUT/runs.jsonl"
  if [[ $rc -eq 0 ]]; then log "$label: $vus PASS"; else log "$label: $vus FAIL"; fi
  sleep "$COOLDOWN"
  return $rc
}

round_step() { echo $(( ($1 + STEP / 2) / STEP * STEP )); }
# How close two levels have to be before we stop telling them apart:
# PRECISION percent of the level, rounded to STEP, at least STEP.
margin() { local m; m=$(round_step $(( $1 * PRECISION / 100 ))); (( m < STEP )) && m=$STEP; echo "$m"; }

log "=== $NAME against $BASE_URL"
(( WARMUP_VUS > 0 )) && { run "$WARMUP_VUS" "$WARMUP" warmup "$RAMP_UP" >/dev/null || true; }

if [[ -n "${CONFIRM_AT:-}" ]]; then
  # Repeat run (final scoring): skip the search and confirm at a known level,
  # stepping down from there like a normal run.
  [[ "$CONFIRM_AT" =~ ^[1-9][0-9]*$ ]] || { log "bad CONFIRM_AT: $CONFIRM_AT"; exit 1; }
  log "confirm-only run at $CONFIRM_AT users"
  lo=$CONFIRM_AT; hi=$CONFIRM_AT; n=$(( MAX_VUS + 1 ))
else
  lo=0; hi=0; n=$START_VUS; grow=$FIRST_GROWTH
  (( n > MAX_VUS )) && n=$MAX_VUS
fi
while (( n <= MAX_VUS )); do
  if run "$n" "$PROBE" probe "$PROBE_RAMP_UP"; then lo=$n; else hi=$n; break; fi
  (( n == MAX_VUS )) && break
  n=$(round_step $(( n * grow / 100 ))); grow=$GROWTH
  (( n <= lo )) && n=$(( lo + STEP ))
  (( n > MAX_VUS )) && n=$MAX_VUS
done
(( hi == 0 )) && hi=$lo   # never failed: lo is MAX_VUS (or CONFIRM_AT)

while (( hi - lo > $(margin "$lo") )); do
  mid=$(round_step $(( (lo + hi) / 2 )))
  (( mid <= lo )) && mid=$(( lo + STEP ))
  (( mid >= hi )) && break
  if run "$mid" "$PROBE" probe "$PROBE_RAMP_UP"; then lo=$mid; else hi=$mid; fi
done

score=$lo
while (( score > 0 )); do
  if run "$score" "$HOLD" confirm "$RAMP_UP"; then break; fi
  score=$(( score - $(margin "$score") ))
done
(( score < 0 )) && score=0

log "=== SCORE $NAME: $score users"
echo "$score" >"$OUT/score"
