#!/usr/bin/env bash
# Benchmark one submission on DigitalOcean. Runs on the controller droplet
# (infra/), normally started by bench/controller/controller.py
#
#   bash bench/cloud-bench.sh <submission-folder-name> <nginx|direct>
#
# Steps:
#   1. Make sure the load generators exist (bench/do_infra.py) and are set up.
#   2. Create a fresh benchmark droplet with terraform (bench/terraform)
#   3. Install and build the entry, then lock the droplet down so it can only
#      talk to the load generators and controller
#   4. Run find-limit.sh on load generator 0
#   5. Copy results back and destroy the benchmark droplet. The load generators
#      stay up for the next run
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
SUB="${1:?usage: cloud-bench.sh <submission-folder-name> <nginx|direct>}"
MODE="${2:?usage: cloud-bench.sh <submission-folder-name> <nginx|direct>}"
SUB="${SUB#submissions/}"; SUB="${SUB%/}"
: "${BENCH_SIZE:?set BENCH_SIZE to a droplet size slug}"
: "${DIGITALOCEAN_TOKEN:?set DIGITALOCEAN_TOKEN}"
export REGION="${REGION:-nyc1}" LOADGEN_SIZE="${LOADGEN_SIZE:-c-8}" LOADGEN_COUNT="${LOADGEN_COUNT:-2}"
IMAGE="${IMAGE:-ubuntu-24-04-x64}"
K6_VERSION="${K6_VERSION:-2.2.0}"
START_VUS="${START_VUS:-1000}"
KEEP="${KEEP:-0}"
TF="${TF:-terraform}"
RESULTS_DIR="${RESULTS_DIR:-$ROOT/results/$SUB}"

[[ "$SUB" =~ ^[a-z0-9]+([-.][a-z0-9]+)*$ ]] || { echo "bad submission name: $SUB"; exit 1; }
[[ -d "$ROOT/submissions/$SUB" ]] || { echo "no such folder: submissions/$SUB"; exit 1; }
[[ "$MODE" == nginx || "$MODE" == direct ]] || { echo "mode must be nginx or direct"; exit 1; }
[[ "$LOADGEN_COUNT" =~ ^[1-8]$ ]] || { echo "LOADGEN_COUNT must be 1-8"; exit 1; }
[[ -z "${PR:-}" || "$PR" =~ ^[0-9]+$ ]] || { echo "PR must be a number"; exit 1; }
command -v "$TF" >/dev/null || { echo "$TF not found"; exit 1; }

RUN="load-bear-$(date -u +%Y%m%d-%H%M%S)-$RANDOM"
WORK="${WORK_DIR:-$(mktemp -d)}"
mkdir -p "$WORK"
TFDIR="$WORK/tf"
KEY="$WORK/id_ed25519"            # per-run key for the benchmark droplet
SSH_COMMON=(-o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null -o LogLevel=ERROR
            -o ServerAliveInterval=30 -o ServerAliveCountMax=10 -o ConnectTimeout=10)
BENCH=""

say() { printf '\n[%s] %s\n' "$(date -u +%H:%M:%S)" "$*"; }
on_bench() { ssh -i "$KEY" "${SSH_COMMON[@]}" "root@$BENCH" "$@"; }
on_lg() { local ip=$1; shift; ssh "${SSH_COMMON[@]}" "root@$ip" "$@"; }  # controller's own key
tf() { "$TF" -chdir="$TFDIR" "$@"; }

destroy() {
  [[ -f "$TFDIR/terraform.tfstate" ]] || return 0
  for i in 1 2 3 4 5; do
    tf destroy -auto-approve -input=false -no-color >"$WORK/destroy.log" 2>&1 && return 0
    echo "destroy attempt $i failed:"; tail -n 5 "$WORK/destroy.log"; sleep $((i * 15))
  done
  return 1
}

cleanup() {
  local rc=$?
  trap - EXIT INT TERM
  if [[ -n "${LG0:-}" ]]; then  # stop a benchmark that's still running on the load generator
    on_lg "$LG0" 'systemctl stop load-bear-bench 2>/dev/null; true' || true
  fi
  if [[ "$KEEP" == 1 ]]; then
    say "KEEP=1, leaving the benchmark droplet up: ssh -i $KEY root@${BENCH:-?}"
    say "delete it later with: $TF -chdir=$TFDIR destroy"
    exit $rc
  fi
  say "destroying the benchmark droplet"
  if destroy; then
    rm -rf "$WORK"
  else
    echo "terraform destroy failed; state kept in $TFDIR (the controller's janitor will retry)"
    rc=1
  fi
  exit $rc
}
trap cleanup EXIT
trap 'exit 130' INT TERM

say "run $RUN: $SUB ($MODE), bench=$BENCH_SIZE, ${LOADGEN_COUNT}x$LOADGEN_SIZE load generators, $REGION"

say "load generators"
lg_ips="$(python3 "$ROOT/bench/do_infra.py" loadgens ensure)"   # NOTE: a failure here stops the script
read -r -a LGS <<<"$lg_ips"
LG0="${LGS[0]:?no load generators}"
echo "load generators: ${LGS[*]}"

say "creating the benchmark droplet"
ssh-keygen -q -t ed25519 -N '' -f "$KEY" -C "$RUN"
mkdir -p "$TFDIR"
cp "$ROOT"/bench/terraform/*.tf "$TFDIR/"
RUN="$RUN" REGION="$REGION" BENCH_SIZE="$BENCH_SIZE" IMAGE="$IMAGE" KEYFILE="$KEY.pub" PR="${PR:-}" \
ADMIN_FPS="${ADMIN_SSH_KEY_FINGERPRINT:-}" \
python3 - "$TFDIR/terraform.tfvars.json" <<'PY'
import json, os, sys
json.dump({"run_id": os.environ["RUN"], "region": os.environ["REGION"],
           "bench_size": os.environ["BENCH_SIZE"], "image": os.environ["IMAGE"],
           "ssh_public_key": open(os.environ["KEYFILE"]).read().strip(),
           "pr": os.environ["PR"], "lockdown": False,
           "admin_ssh_key_fingerprints": [f.strip() for f in os.environ["ADMIN_FPS"].split(",") if f.strip()]},
          open(sys.argv[1], "w"), indent=1)
PY
tf init -input=false -no-color >/dev/null
tf apply -auto-approve -input=false -no-color >"$WORK/apply.log" 2>&1 || { tail -n 30 "$WORK/apply.log"; exit 1; }
BENCH="$(tf output -raw bench_private_ip)"
echo "benchmark droplet: $BENCH"

wait_ssh() {  # <name> <command...>
  local name=$1; shift
  for _ in $(seq 1 60); do "$@" true 2>/dev/null && return 0; sleep 5; done
  echo "ssh to $name never came up"; return 1
}
wait_ssh bench on_bench
for ip in "${LGS[@]}"; do wait_ssh "$ip" on_lg "$ip"; done

QUIET_APT='cloud-init status --wait >/dev/null 2>&1 || true
  systemctl disable --now unattended-upgrades apt-daily.timer apt-daily-upgrade.timer >/dev/null 2>&1 || true
  # Match process names exactly (-x). Searching command lines (-f) matched this
  # script itself, which mentions the same names. Give up waiting after 10 minutes.
  for _ in $(seq 1 300); do
    pgrep -x apt-get >/dev/null || pgrep -x apt >/dev/null || pgrep -x dpkg >/dev/null ||
      pgrep -x unattended-upgr >/dev/null || break
    sleep 2
  done'
on_bench "$QUIET_APT"
for ip in "${LGS[@]}"; do on_lg "$ip" "$QUIET_APT"; done

say "copying the repo to all droplets"
tar -C "$ROOT" --exclude=.git --exclude='seed/events.db*' --exclude=seed/tokens.json --exclude=results \
  -czf "$WORK/repo.tgz" .
on_bench 'rm -rf /opt/load-bear && mkdir -p /opt/load-bear && tar -xzf - -C /opt/load-bear' <"$WORK/repo.tgz"
for ip in "${LGS[@]}"; do
  on_lg "$ip" 'systemctl stop load-bear-bench 2>/dev/null; systemctl reset-failed load-bear-bench 2>/dev/null
    rm -rf /opt/load-bear && mkdir -p /opt/load-bear && tar -xzf - -C /opt/load-bear' <"$WORK/repo.tgz"
done

say "load generators: k6 $K6_VERSION, tuning, tokens"
pids=()
for i in "${!LGS[@]}"; do
  on_lg "${LGS[$i]}" "cd /opt/load-bear && K6_VERSION=$K6_VERSION bash bench/setup-loadgen.sh" \
    > >(sed "s/^/[loadgen-$i] /") 2>&1 &
  pids+=($!)
done
for p in "${pids[@]}"; do wait "$p" || { echo "load generator setup failed"; exit 1; }; done

say "benchmark droplet: seed, install, build, start"
on_bench "cd /opt/load-bear && python3 seed/make_seed.py &&
  BENCH_CPUS=${BENCH_CPUS:-1} BENCH_MEMORY=${BENCH_MEMORY:-2G} bash bench/deploy.sh submissions/$SUB $MODE"

if [[ "${LOCKDOWN:-1}" == 1 ]]; then
  say "locking down the benchmark droplet"
  python3 - "$TFDIR/terraform.tfvars.json" <<'PY'
import json, sys
p = sys.argv[1]; v = json.load(open(p)); v["lockdown"] = True; json.dump(v, open(p, "w"), indent=1)
PY
  tf apply -auto-approve -input=false -no-color >"$WORK/apply.log" 2>&1 || { tail -n 30 "$WORK/apply.log"; exit 1; }
  locked=0
  for i in $(seq 1 24); do
    if ! on_bench 'curl -fsS --max-time 5 https://github.com >/dev/null 2>&1'; then locked=1; break; fi
    sleep 5
  done
  (( locked )) || { echo "lockdown did not take effect after 2 minutes; refusing to benchmark"; exit 1; }
  echo "ok: the benchmark droplet can no longer reach the internet (after ${i} check(s))"
fi
on_lg "$LG0" "curl -fsS --max-time 10 http://$BENCH/healthz"; echo

scp -q "${SSH_COMMON[@]}" "$KEY" "root@$LG0:/root/.ssh/run_key"
on_lg "$LG0" 'chmod 600 /root/.ssh/run_key'
for ip in "${LGS[@]:1}"; do
  on_lg "$ip" "grep -v ' load-bear-run\$' /root/.ssh/authorized_keys > /root/.ssh/ak.tmp || true
    echo '$(cut -d' ' -f1,2 "$KEY.pub") load-bear-run' >> /root/.ssh/ak.tmp && mv /root/.ssh/ak.tmp /root/.ssh/authorized_keys"
done

RUN_SSH="-i /root/.ssh/run_key -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null -o LogLevel=ERROR -o ServerAliveInterval=30"

bench_cpus_total="$(on_bench nproc)"
mon_cpus=""
(( bench_cpus_total > ${BENCH_CPUS:-1} )) && mon_cpus="-p AllowedCPUs=${BENCH_CPUS:-1}-$((bench_cpus_total - 1))"
on_bench 'rm -rf /var/lib/load-bear-metrics && mkdir -p /var/lib/load-bear-metrics'
MON_START="systemctl stop load-bear-monitor 2>/dev/null; systemd-run --quiet --collect --unit=load-bear-monitor $mon_cpus python3 /opt/load-bear/bench/monitor.py /var/lib/load-bear-metrics/\$RUN_LABEL.jsonl"
{
  printf 'export BASE_URL=%q START_VUS=%q\n' "http://$BENCH" "$START_VUS"
  printf 'export LOADGEN_HOSTS=%q LOADGEN_SSH=%q\n' "${LGS[*]:1}" "$RUN_SSH"
  printf 'export RESET_CMD=%q\n' "ssh $RUN_SSH root@$BENCH bash /opt/load-bear/bench/reset.sh"
  printf 'export MONITOR_START=%q\n' "ssh $RUN_SSH root@$BENCH \"$MON_START\""
  printf 'export MONITOR_STOP=%q\n' "ssh $RUN_SSH root@$BENCH systemctl stop load-bear-monitor"
  for v in STEP PRECISION GROWTH FIRST_GROWTH PROBE PROBE_RAMP_UP HOLD RAMP_UP RAMP_DOWN \
           WARMUP WARMUP_VUS COOLDOWN MAX_VUS CONFIRM_AT; do
    if [[ -n "${!v:-}" ]]; then printf 'export %s=%q\n' "$v" "${!v}"; fi
  done
  printf 'cd /opt/load-bear && exec bash bench/find-limit.sh %q\n' "$SUB"
} >"$WORK/run-bench.sh"
scp -q "${SSH_COMMON[@]}" "$WORK/run-bench.sh" "root@$LG0:/root/run-bench.sh"

say "benchmarking"
on_lg "$LG0" "systemd-run --unit=load-bear-bench --collect --property=LimitNOFILE=1048576 /bin/bash /root/run-bench.sh"
SUMMARY="/opt/load-bear/results/$SUB/summary.txt"
seen=0
while :; do
  sleep 30
  lines="$(on_lg "$LG0" "cat $SUMMARY 2>/dev/null; true")" || { echo "(ssh hiccup, retrying)"; continue; }
  total=$(printf '%s' "$lines" | grep -c '' || true)
  if (( total > seen )); then printf '%s\n' "$lines" | tail -n +"$((seen + 1))"; seen=$total; fi
  state="$(on_lg "$LG0" 'systemctl is-active load-bear-bench; true')" || continue
  [[ "$state" == active || "$state" == activating ]] || break
done

say "collecting results"
mkdir -p "$RESULTS_DIR"
on_lg "$LG0" "tar -C /opt/load-bear/results/$SUB -czf - ." | tar -xzf - -C "$RESULTS_DIR"
on_bench "journalctl -u load-bear --no-pager -n 200" >"$RESULTS_DIR/server.log" 2>&1 || true
mkdir -p "$RESULTS_DIR/metrics"
on_bench "tar -C /var/lib/load-bear-metrics -czf - ." | tar -xzf - -C "$RESULTS_DIR/metrics" || echo "(no resource metrics)"
{
  echo "submission=$SUB mode=$MODE bench_size=$BENCH_SIZE loadgen=${LOADGEN_COUNT}x$LOADGEN_SIZE region=$REGION k6=$K6_VERSION"
  echo "image=$IMAGE run=$RUN budget=${BENCH_CPUS:-1}cpu/${BENCH_MEMORY:-2G}${CONFIRM_AT:+ confirm_at=$CONFIRM_AT}"
} >"$RESULTS_DIR/meta.txt"

if [[ -f "$RESULTS_DIR/score" ]]; then
  say "score for $SUB: $(cat "$RESULTS_DIR/score") users"
else
  say "no score for $SUB, see $RESULTS_DIR"; exit 1
fi
