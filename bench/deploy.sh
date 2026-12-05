#!/usr/bin/env bash
# example usage:
#   sudo bash bench/deploy.sh submissions/rust-axum-someone nginx    # app on 127.0.0.1:3000 behind Nginx :80
#   sudo bash bench/deploy.sh submissions/go-fasthttp-someone direct # app on 0.0.0.0:80
set -euo pipefail
[[ $EUID -eq 0 ]] || { echo "run as root"; exit 1; }

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
SUB="$(cd "${1:?usage: deploy.sh <submission-folder> <nginx|direct>}" && pwd)"
MODE="${2:?usage: deploy.sh <submission-folder> <nginx|direct>}"
SECRET="${TOKEN_SECRET:-load-bear-secret}"
[[ "$MODE" == nginx || "$MODE" == direct ]] || { echo "mode must be nginx or direct"; exit 1; }
[[ -f "$ROOT/seed/events.db" ]] || { echo "build the seed first: python3 seed/make_seed.py"; exit 1; }

id bench >/dev/null 2>&1 || useradd --create-home --shell /bin/bash bench
mkdir -p /var/lib/load-bear /etc/load-bear
chown bench:bench /var/lib/load-bear
chown -R bench:bench "$SUB"

echo "==> install.sh (root)"
(cd "$SUB" && bash ./install.sh)
echo "==> build.sh (bench)"
sudo -u bench -H bash -c "cd '$SUB' && bash ./build.sh"

if [[ "$MODE" == nginx ]]; then HOST=127.0.0.1; PORT=3000; else HOST=0.0.0.0; PORT=80; fi
cat >/etc/load-bear/env <<EOF
SQLITE_PATH=/var/lib/load-bear/events.db
TOKEN_SECRET=$SECRET
HOST=$HOST
PORT=$PORT
EOF
cat >/etc/load-bear/seed-path <<EOF
$ROOT/seed/events.db
EOF

# The entry (and Nginx, if used) get BENCH_CPUS CPUs and BENCH_MEMORY of RAM with
# no swap, whatever size the droplet is. This lets a dedicated-CPU droplet stand
# in for a smaller machine (build steps above are not limited)
#
# Two layers:
#  1. The CPUs outside the budget are taken offline. A cpuset alone only
#     confines the entry's own processes: the kernel would still handle network
#     interrupts on the other CPUs, which is a large part of the work of a busy
#     HTTP server and would make "1 CPU" worth noticeably more than one. With
#     them offline the machine really has BENCH_CPUS CPUs, and nproc and every
#     runtime's CPU count agree. BENCH_OFFLINE_SPARE=0 skips this
#  2. A systemd slice with AllowedCPUs and MemoryMax. MemoryMax covers
#     everything charged to the entry: its heap, the page cache for the
#     database, and kernel socket buffers, like RAM on a small machine would
BENCH_CPUS="${BENCH_CPUS:-1}"
BENCH_MEMORY="${BENCH_MEMORY:-2G}"
[[ "$BENCH_CPUS" =~ ^[1-9][0-9]*$ ]] || { echo "BENCH_CPUS must be a positive integer"; exit 1; }
(( BENCH_CPUS <= $(nproc) )) || { echo "BENCH_CPUS=$BENCH_CPUS but this machine has $(nproc)"; exit 1; }
cpus="0"; (( BENCH_CPUS > 1 )) && cpus="0-$((BENCH_CPUS - 1))"
if [[ "${BENCH_OFFLINE_SPARE:-1}" == 1 ]]; then
  for c in /sys/devices/system/cpu/cpu[0-9]*; do
    n="${c##*/cpu}"
    (( n >= BENCH_CPUS )) || continue
    [[ "$(cat "$c/online" 2>/dev/null)" == 0 ]] && continue
    echo 0 >"$c/online" 2>/dev/null || echo "warning: could not take CPU $n offline; it stays available to the kernel"
  done
fi
echo "==> CPUs online: $(cat /sys/devices/system/cpu/online) (budget: $BENCH_CPUS)"
cat >/etc/systemd/system/load-bear.slice <<EOF
[Unit]
Description=Load Bear benchmark budget ($BENCH_CPUS CPU, $BENCH_MEMORY RAM)

[Slice]
AllowedCPUs=$cpus
MemoryMax=$BENCH_MEMORY
MemorySwapMax=0
EOF

cat >/etc/systemd/system/load-bear.service <<EOF
[Unit]
Description=Load Bear submission ($(basename "$SUB"))
After=network.target

[Service]
User=bench
Group=bench
WorkingDirectory=$SUB
EnvironmentFile=/etc/load-bear/env
ExecStart=/bin/bash $SUB/start.sh
Slice=load-bear.slice
LimitNOFILE=65535
AmbientCapabilities=CAP_NET_BIND_SERVICE
Restart=no

[Install]
WantedBy=multi-user.target
EOF
systemctl daemon-reload

if [[ "$MODE" == nginx ]]; then
  echo "==> nginx"
  command -v nginx >/dev/null || (apt-get update -y && apt-get install -y nginx)
  cp "$ROOT/bench/nginx.conf" /etc/nginx/nginx.conf
  sed -i "s/^worker_processes .*/worker_processes $BENCH_CPUS;/" /etc/nginx/nginx.conf
  mkdir -p /etc/systemd/system/nginx.service.d
  printf '[Service]\nSlice=load-bear.slice\n' >/etc/systemd/system/nginx.service.d/load-bear.conf
  systemctl daemon-reload
  nginx -t
  systemctl enable --now nginx
  systemctl restart nginx
else
  systemctl disable --now nginx 2>/dev/null || true
  rm -f /etc/systemd/system/nginx.service.d/load-bear.conf
fi

bash "$ROOT/bench/reset.sh"

pid="$(systemctl show -p MainPID --value load-bear)"
# taskset reports the CPUs the process can really run on (its affinity minus
# offline CPUs). Cpus_allowed_list in /proc still lists the offline ones.
allowed="$(taskset -cp "$pid" | awk '{print $NF}')"
[[ "$allowed" == "$cpus" ]] || { echo "service runs on CPUs '$allowed', expected '$cpus'"; exit 1; }
grep -q "/load-bear.slice/" "/proc/$pid/cgroup" || { echo "service is not in load-bear.slice"; exit 1; }
if [[ "$MODE" == nginx ]]; then
  npid="$(systemctl show -p MainPID --value nginx)"
  grep -q "/load-bear.slice/" "/proc/$npid/cgroup" || { echo "nginx is not in load-bear.slice"; exit 1; }
fi
# The slice's cgroup is /load.slice/load-bear.slice: systemd nests on the dash.
swapmax="/sys/fs/cgroup$(systemctl show -p ControlGroup --value load-bear.slice)/memory.swap.max"   # absent when the kernel has no swap accounting
[[ ! -e "$swapmax" || "$(cat "$swapmax")" == 0 ]] || { echo "swap limit not applied"; exit 1; }
echo "==> deployed $(basename "$SUB") ($MODE), CPUs $allowed, memory max $(systemctl show -p MemoryMax --value load-bear.slice)"
