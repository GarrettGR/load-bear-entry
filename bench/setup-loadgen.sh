#!/usr/bin/env bash
set -euo pipefail
[[ $EUID -eq 0 ]] || { echo "run as root"; exit 1; }
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
K6_VERSION="${K6_VERSION:-2.2.0}"
TARGET="${1:-}"
export DEBIAN_FRONTEND=noninteractive

case "$(uname -m)" in
  x86_64) ARCH=amd64 ;;
  aarch64) ARCH=arm64 ;;
  *) echo "unsupported arch $(uname -m)"; exit 1 ;;
esac

if [[ "$(k6 version 2>/dev/null | awk '{print $2}')" != "v$K6_VERSION" ]]; then
  echo "==> installing k6 v$K6_VERSION ($ARCH)"
  tmp="$(mktemp -d)"
  base="https://github.com/grafana/k6/releases/download/v$K6_VERSION"
  file="k6-v$K6_VERSION-linux-$ARCH.tar.gz"
  curl -fsSL --retry 5 -o "$tmp/$file" "$base/$file"
  curl -fsSL --retry 5 -o "$tmp/sums" "$base/k6-v$K6_VERSION-checksums.txt"
  (cd "$tmp" && grep " $file\$" sums | sha256sum -c -)
  tar -xzf "$tmp/$file" -C "$tmp"
  install -m 0755 "$tmp/k6-v$K6_VERSION-linux-$ARCH/k6" /usr/local/bin/k6
  rm -rf "$tmp"
fi
k6 version

echo "==> tuning network stack for outbound connections"
cat >/etc/sysctl.d/90-load-bear-loadgen.conf <<'EOF'
net.ipv4.ip_local_port_range = 1024 65535
net.ipv4.tcp_tw_reuse = 1
net.core.somaxconn = 65535
net.ipv4.tcp_max_syn_backlog = 65535
net.core.netdev_max_backlog = 65535
fs.file-max = 4194304
fs.nr_open = 4194304
net.ipv4.tcp_fin_timeout = 15
EOF
sysctl -q --system
# Conntrack (only if the module is loaded, e.g. ufw on) must not cap
if [[ -e /proc/sys/net/netfilter/nf_conntrack_max ]]; then
  sysctl -qw net.netfilter.nf_conntrack_max=2097152
fi
cat >/etc/security/limits.d/90-load-bear-loadgen.conf <<'EOF'
*    soft nofile 1048576
*    hard nofile 1048576
root soft nofile 1048576
root hard nofile 1048576
EOF

command -v python3 >/dev/null || { apt-get update -y && apt-get install -y --no-install-recommends python3; }
if [[ ! -s "$ROOT/seed/tokens.json" ]]; then  # only the handles + tokens, no database
  echo "==> building seed/tokens.json"
  (cd "$ROOT" && python3 seed/make_seed.py --tokens-only >/dev/null)
fi

if [[ -n "$TARGET" ]]; then
  echo "==> checking $TARGET/healthz"
  curl -fsS --max-time 10 "${TARGET%/}/healthz"; echo
fi
echo "==> load generator ready: $(nproc) vCPU, $(awk '/MemTotal/ {printf "%.1f GB", $2/1048576}' /proc/meminfo) (~$(awk '/MemTotal/ {printf "%d", $2/1024/0.35/1000}' /proc/meminfo)k VUs at ~0.35 MB each)"
