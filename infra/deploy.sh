#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
CFG="${LOAD_BEAR_CONFIG:-$HOME/.config/load-bear}"
ENV_FILE="$CFG/controller.env"
TF="${TF:-terraform}"
REGION="${REGION:-nyc1}"

[[ -f "$ENV_FILE" ]] || { echo "missing $ENV_FILE (copy infra/controller.env.example there and fill it in)"; exit 1; }
chmod 600 "$ENV_FILE"
set -a
# shellcheck disable=SC1090
. "$ENV_FILE"
set +a
for v in DIGITALOCEAN_TOKEN GITHUB_TOKEN GITHUB_REPO BENCH_SIZE; do
  [[ -n "${!v:-}" && "${!v}" != *CHANGE-ME* ]] || { echo "$v is not set in $ENV_FILE"; exit 1; }
done
grep -q '^REGION=' "$ENV_FILE" || echo "REGION=$REGION" >>"$ENV_FILE"
REGION="$(grep '^REGION=' "$ENV_FILE" | tail -n1 | cut -d= -f2-)"

ADMIN_PUB_FILE=""
if [[ -n "${ADMIN_SSH_KEY_FINGERPRINT:-}" ]]; then
  ADMIN_PRIV="${ADMIN_SSH_IDENTITY:-}"
  ADMIN_PRIV="${ADMIN_PRIV/#\~/$HOME}"
  [[ -z "$ADMIN_PRIV" || -f "$ADMIN_PRIV" ]] || { echo "ADMIN_SSH_IDENTITY: no file at $ADMIN_PRIV"; exit 1; }
else
  ADMIN_PUB_FILE="${ADMIN_SSH_KEY:-$CFG/admin_ed25519.pub}"
  if [[ "$ADMIN_PUB_FILE" == "$CFG/admin_ed25519.pub" && ! -f "$CFG/admin_ed25519" ]]; then
    ssh-keygen -q -t ed25519 -N '' -f "$CFG/admin_ed25519" -C load-bear-admin
  fi
  [[ -f "$ADMIN_PUB_FILE" ]] || { echo "no public key at $ADMIN_PUB_FILE"; exit 1; }
  ADMIN_PRIV="${ADMIN_PUB_FILE%.pub}"
fi
if [[ -z "${ADMIN_CIDR:-}" ]]; then
  ip="$(curl -fsS4 --max-time 10 https://api.ipify.org)"
  ADMIN_CIDR="$ip/32"
fi

CKEY="$CFG/controller_ed25519"
[[ -f "$CKEY" ]] || ssh-keygen -q -t ed25519 -N '' -f "$CKEY" -C load-bear-controller

if [[ -z "${CREATE_PROJECT:-}" ]]; then
  if grep -q '"digitalocean_project"' "$CFG/infra/terraform.tfstate" 2>/dev/null &&
     grep -q '"load_bear"' "$CFG/infra/terraform.tfstate"; then
    CREATE_PROJECT=true
  else
    CREATE_PROJECT="$(python3 - <<'PY'
import json, os, urllib.request
req = urllib.request.Request("https://api.digitalocean.com/v2/projects?per_page=200",
                             headers={"Authorization": "Bearer " + os.environ["DIGITALOCEAN_TOKEN"]})
names = [p["name"] for p in json.load(urllib.request.urlopen(req, timeout=30))["projects"]]
print("false" if "Load Bear" in names else "true")
PY
)"
  fi
fi
echo "==> terraform (state in $CFG/infra, create project: $CREATE_PROJECT)"
mkdir -p "$CFG/infra"
cp "$ROOT/infra/main.tf" "$CFG/infra/main.tf"
ADMIN_CIDR="$ADMIN_CIDR" REGION="$REGION" ADMIN_KEY="$ADMIN_PUB_FILE" CKEY_PUB="$CKEY.pub" \
ADMIN_FPS="${ADMIN_SSH_KEY_FINGERPRINT:-}" \
CREATE_PROJECT="$CREATE_PROJECT" python3 - "$CFG/infra/terraform.tfvars.json" <<'PY'
import json, os, sys
json.dump({"region": os.environ["REGION"],
           "admin_ssh_public_key": open(os.environ["ADMIN_KEY"]).read().strip() if os.environ["ADMIN_KEY"] else "",
           "admin_ssh_key_fingerprints": [f.strip() for f in os.environ["ADMIN_FPS"].split(",") if f.strip()],
           "controller_ssh_public_key": open(os.environ["CKEY_PUB"]).read().strip(),
           "admin_cidrs": [os.environ["ADMIN_CIDR"]],
           "create_project": os.environ["CREATE_PROJECT"] == "true"}, open(sys.argv[1], "w"), indent=1)
PY
"$TF" -chdir="$CFG/infra" init -input=false -upgrade >/dev/null
"$TF" -chdir="$CFG/infra" apply -input=false -auto-approve
IP="$("$TF" -chdir="$CFG/infra" output -raw controller_ip)"
echo "controller: $IP"

SSH=(-o StrictHostKeyChecking=accept-new -o UserKnownHostsFile="$CFG/known_hosts" -o ConnectTimeout=10)
[[ -n "$ADMIN_PRIV" ]] && SSH=(-i "$ADMIN_PRIV" -o IdentitiesOnly=yes "${SSH[@]}")
for i in $(seq 1 60); do ssh "${SSH[@]}" "root@$IP" true 2>/dev/null && break; sleep 5; [[ $i == 60 ]] && { echo "ssh never came up"; exit 1; }; done

echo "==> packages"
ssh "${SSH[@]}" "root@$IP" 'set -e
  cloud-init status --wait >/dev/null 2>&1 || true
  export DEBIAN_FRONTEND=noninteractive
  if ! command -v terraform >/dev/null; then
    apt-get update -y >/dev/null
    apt-get install -y --no-install-recommends gnupg curl ca-certificates >/dev/null
    curl -fsSL https://apt.releases.hashicorp.com/gpg | gpg --dearmor -o /usr/share/keyrings/hashicorp.gpg
    echo "deb [signed-by=/usr/share/keyrings/hashicorp.gpg] https://apt.releases.hashicorp.com $(. /etc/os-release; echo $VERSION_CODENAME) main" >/etc/apt/sources.list.d/hashicorp.list
  fi
  apt-get update -y >/dev/null
  apt-get install -y --no-install-recommends python3 git openssh-client terraform >/dev/null
  id loadbear >/dev/null 2>&1 || useradd --create-home --shell /bin/bash loadbear
  install -d -o loadbear -g loadbear -m 700 /var/lib/load-bear /home/loadbear/.ssh
  install -d -m 755 /etc/load-bear /opt/load-bear-controller/bench/controller
  terraform version | head -n1'

echo "==> controller code, key and config"
tar -C "$ROOT" -czf - bench/controller/controller.py bench/do_infra.py |
  ssh "${SSH[@]}" "root@$IP" 'tar -xzf - -C /opt/load-bear-controller'
scp -q "${SSH[@]}" "$CKEY" "root@$IP:/home/loadbear/.ssh/id_ed25519"
scp -q "${SSH[@]}" "$CKEY.pub" "root@$IP:/home/loadbear/.ssh/id_ed25519.pub"
scp -q "${SSH[@]}" "$ENV_FILE" "root@$IP:/etc/load-bear/controller.env"
ssh "${SSH[@]}" "root@$IP" 'set -e
  chown -R loadbear:loadbear /home/loadbear/.ssh && chmod 600 /home/loadbear/.ssh/id_ed25519
  chown root:loadbear /etc/load-bear/controller.env && chmod 640 /etc/load-bear/controller.env
  cat >/etc/systemd/system/load-bear-controller.service <<EOF
[Unit]
Description=Load Bear benchmark controller
After=network-online.target
Wants=network-online.target

[Service]
User=loadbear
EnvironmentFile=/etc/load-bear/controller.env
Environment=STATE_DIR=/var/lib/load-bear
ExecStart=/usr/bin/python3 /opt/load-bear-controller/bench/controller/controller.py serve
Restart=always
RestartSec=10
KillMode=mixed
TimeoutStopSec=600

[Install]
WantedBy=multi-user.target
EOF
  cat >/usr/local/bin/load-bear <<EOF
#!/bin/sh
# load-bear status | load-bear enqueue <folder-on-main> | load-bear logs
if [ "\$1" = logs ]; then exec journalctl -u load-bear-controller -f; fi
exec sudo -u loadbear STATE_DIR=/var/lib/load-bear python3 /opt/load-bear-controller/bench/controller/controller.py "\$@"
EOF
  chmod 755 /usr/local/bin/load-bear
  systemctl daemon-reload
  systemctl enable load-bear-controller >/dev/null 2>&1
  systemctl restart load-bear-controller
  sleep 3
  systemctl --no-pager --lines=5 status load-bear-controller'

echo
echo "Done. Controller: ssh ${ADMIN_PRIV:+-i $ADMIN_PRIV }-o UserKnownHostsFile=$CFG/known_hosts root@$IP"
echo "  load-bear status        queue and running job"
echo "  load-bear logs          follow the service log"
