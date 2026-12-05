#!/usr/bin/env python3
"""DigitalOcean helpers for the benchmark controller (standard library only).

    do_infra.py loadgens ensure   # create missing load generators, print their private IPs
    do_infra.py loadgens list     # print private IPs of existing load generators
    do_infra.py loadgens delete   # delete all load generators
    do_infra.py bench ensure      # create or wipe the benchmark droplet, print its private IP
    do_infra.py bench lockdown    # cut the benchmark droplet off from the internet
    do_infra.py bench delete      # delete the benchmark droplet and its firewall
    do_infra.py janitor           # delete per-run leftovers older than MAX_AGE_HOURS

Load generators are long-lived (the controller deletes them after they've been
idle for a while).

There is one benchmark droplet, load-bear-bench, and every entry is measured on
it. Two droplets of the same size can sit on hosts with different CPUs, and the
same entry has scored 50% apart on two of them. "bench ensure" wipes it with
DigitalOcean's rebuild action, which reinstalls the image but leaves the droplet
on the same physical host. Nothing deletes it automatically: a new droplet is a
new host, and scores from before and after can't be compared.

Env: DIGITALOCEAN_TOKEN (required), REGION (nyc1), LOADGEN_SIZE (c-8),
LOADGEN_COUNT (2), BENCH_SIZE (for bench ensure), IMAGE (ubuntu-24-04-x64),
PROJECT_NAME (Load Bear),
CONTROLLER_KEY_NAME (load-bear-controller), ADMIN_SSH_KEY_FINGERPRINT (organizer
key(s) saved in DigitalOcean, comma-separated), MAX_AGE_HOURS (6), DRY_RUN=1.
"""
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone

API = "https://api.digitalocean.com/v2"
LOADGEN_TAG = "load-bear-loadgen"
COMMON_TAG = "load-bear"
BENCH_NAME = "load-bear-bench"   # also the droplet's second tag and its firewall's name
PEERS = [LOADGEN_TAG, "load-bear-controller"]
RUN_RE = re.compile(r"^load-bear-(\d{8}-\d{6})-\d+(?:-bench)?$")


def env(name, default=None):
    v = os.environ.get(name, "")
    return v if v else default


def call(method, path, body=None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(API + path, data=data, method=method, headers={
        "Authorization": f"Bearer {os.environ['DIGITALOCEAN_TOKEN']}",
        "Content-Type": "application/json",
    })
    for attempt in range(5):
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                raw = r.read()
                return json.loads(raw) if raw else None
        except urllib.error.HTTPError as e:
            if e.code in (429, 500, 502, 503, 504) and attempt < 4:
                time.sleep(2 ** attempt * 3)
                continue
            raise SystemExit(f"DigitalOcean API {method} {path}: {e.code} {e.read()[:300]!r}")
        except urllib.error.URLError:
            if attempt < 4:
                time.sleep(2 ** attempt * 3)
                continue
            raise


def list_all(path, key):
    out, page = [], 1
    while True:
        sep = "&" if "?" in path else "?"
        data = call("GET", f"{path}{sep}per_page=200&page={page}")
        out += data.get(key, [])
        if not data.get("links", {}).get("pages", {}).get("next"):
            return out
        page += 1


def private_ip(d):
    for n in d["networks"]["v4"]:
        if n["type"] == "private":
            return n["ip_address"]
    return None


def find_one(path, key, name):
    for item in list_all(path, key):
        if item.get("name") == name:
            return item
    return None


def loadgens():
    ds = [d for d in list_all(f"/droplets?tag_name={LOADGEN_TAG}", "droplets")
          if d["region"]["slug"] == env("REGION", "nyc1")]
    return sorted(ds, key=lambda d: d["name"])


def admin_keys():
    return [f.strip() for f in env("ADMIN_SSH_KEY_FINGERPRINT", "").split(",") if f.strip()]


def ensure_loadgens():
    region = env("REGION", "nyc1")
    count = int(env("LOADGEN_COUNT", "2"))
    size = env("LOADGEN_SIZE", "c-8")
    existing = {d["name"]: d for d in loadgens()}

    # A size change (or a broken droplet) means rebuilding the pool.
    for name, d in list(existing.items()):
        if d["size_slug"] != size or d["status"] not in ("active", "new"):
            print(f"replacing {name} ({d['size_slug']}, {d['status']})", file=sys.stderr)
            call("DELETE", f"/droplets/{d['id']}")
            del existing[name]

    vpc = find_one("/vpcs", "vpcs", f"load-bear-{region}")
    if not vpc:
        raise SystemExit(f"VPC load-bear-{region} not found; run infra/deploy.sh first")
    key = find_one("/account/keys", "ssh_keys", env("CONTROLLER_KEY_NAME", "load-bear-controller"))
    if not key:
        raise SystemExit("controller SSH key not registered; run infra/deploy.sh first")
    project = find_one("/projects", "projects", env("PROJECT_NAME", "Load Bear"))

    wanted = [f"load-bear-loadgen-{i}" for i in range(count)]
    created = []
    for name in wanted:
        if name in existing:
            continue
        print(f"creating {name} ({size})", file=sys.stderr)
        d = call("POST", "/droplets", {
            "name": name, "region": region, "size": size,
            "image": env("IMAGE", "ubuntu-24-04-x64"), "vpc_uuid": vpc["id"],
            "ssh_keys": [key["id"]] + admin_keys(), "tags": [COMMON_TAG, LOADGEN_TAG], "monitoring": False,
        })["droplet"]
        created.append(d["id"])

    for name, d in existing.items():
        if name not in wanted:
            print(f"deleting surplus {name}", file=sys.stderr)
            call("DELETE", f"/droplets/{d['id']}")

    if created and project:
        call("POST", f"/projects/{project['id']}/resources",
             {"resources": [f"do:droplet:{i}" for i in created]})

    deadline = time.time() + 600
    while True:
        ds = [d for d in loadgens() if d["name"] in wanted]
        ready = [d for d in ds if d["status"] == "active" and private_ip(d)]
        if len(ready) == len(wanted):
            print(" ".join(private_ip(d) for d in sorted(ready, key=lambda d: wanted.index(d["name"]))))
            return
        if time.time() > deadline:
            raise SystemExit("load generators did not become active within 10 minutes")
        time.sleep(5)


def delete_loadgens():
    for d in loadgens():
        print(f"deleting {d['name']}", file=sys.stderr)
        if env("DRY_RUN") != "1":
            call("DELETE", f"/droplets/{d['id']}")


def bench_droplet():
    for d in list_all(f"/droplets?tag_name={BENCH_NAME}", "droplets"):
        if d["name"] == BENCH_NAME and d["region"]["slug"] == env("REGION", "nyc1"):
            return d
    return None


def wait_bench(did, minutes=10, up=True):
    """Wait until no action (create, rebuild) is running on the droplet and, with up, it's running."""
    deadline = time.time() + minutes * 60
    while True:
        d = call("GET", f"/droplets/{did}")["droplet"]
        if not d.get("locked") and (not up or (d["status"] == "active" and private_ip(d))):
            return d
        if time.time() > deadline:
            raise SystemExit(f"benchmark droplet not ready after {minutes} minutes (status {d['status']})")
        time.sleep(5)


def bench_firewall(did, locked):
    """Only the load generators and the controller can reach the droplet. Before
    lockdown it can reach anywhere (install.sh needs package mirrors); after,
    only the load generators and the controller."""
    dest = {"tags": PEERS} if locked else {"addresses": ["0.0.0.0/0", "::/0"]}
    body = {
        "name": BENCH_NAME, "droplet_ids": [did],
        "inbound_rules": [
            {"protocol": "tcp", "ports": "22", "sources": {"tags": PEERS}},
            {"protocol": "tcp", "ports": "80", "sources": {"tags": [LOADGEN_TAG]}},
            {"protocol": "icmp", "sources": {"tags": PEERS}},
        ],
        "outbound_rules": [
            {"protocol": "tcp", "ports": "1-65535", "destinations": dest},
            {"protocol": "udp", "ports": "1-65535", "destinations": dest},
            {"protocol": "icmp", "destinations": dest},
        ],
    }
    fw = find_one("/firewalls", "firewalls", BENCH_NAME)
    if fw:
        call("PUT", f"/firewalls/{fw['id']}", body)
    else:
        call("POST", "/firewalls", body)


def ensure_bench():
    region = env("REGION", "nyc1")
    size = env("BENCH_SIZE")
    image = env("IMAGE", "ubuntu-24-04-x64")
    if not size:
        raise SystemExit("set BENCH_SIZE")
    d = bench_droplet()
    if d and d["size_slug"] != size:
        print(f"replacing {BENCH_NAME} ({d['size_slug']} -> {size}): new host, old scores are not comparable",
              file=sys.stderr)
        call("DELETE", f"/droplets/{d['id']}")
        d = None
    if d:
        d = wait_bench(d["id"], up=False)
        print(f"wiping {BENCH_NAME} (rebuild, same host)", file=sys.stderr)
        call("POST", f"/droplets/{d['id']}/actions", {"type": "rebuild", "image": image})
        time.sleep(10)
    else:
        vpc = find_one("/vpcs", "vpcs", f"load-bear-{region}")
        if not vpc:
            raise SystemExit(f"VPC load-bear-{region} not found; run infra/deploy.sh first")
        key = find_one("/account/keys", "ssh_keys", env("CONTROLLER_KEY_NAME", "load-bear-controller"))
        if not key:
            raise SystemExit("controller SSH key not registered; run infra/deploy.sh first")
        print(f"creating {BENCH_NAME} ({size}): new host", file=sys.stderr)
        d = call("POST", "/droplets", {
            "name": BENCH_NAME, "region": region, "size": size, "image": image, "vpc_uuid": vpc["id"],
            "ssh_keys": [key["id"]] + admin_keys(), "tags": [COMMON_TAG, BENCH_NAME], "monitoring": False,
        })["droplet"]
        project = find_one("/projects", "projects", env("PROJECT_NAME", "Load Bear"))
        if project:
            call("POST", f"/projects/{project['id']}/resources", {"resources": [f"do:droplet:{d['id']}"]})
    d = wait_bench(d["id"])
    bench_firewall(d["id"], locked=False)   # after the wipe, so the last entry never gets the internet back
    print(private_ip(d))


def lockdown_bench():
    d = bench_droplet()
    if not d:
        raise SystemExit(f"no {BENCH_NAME} droplet")
    bench_firewall(d["id"], locked=True)


def delete_bench():
    d = bench_droplet()
    if d:
        print(f"deleting droplet {BENCH_NAME}", file=sys.stderr)
        call("DELETE", f"/droplets/{d['id']}")
    fw = find_one("/firewalls", "firewalls", BENCH_NAME)
    if fw:
        print(f"deleting firewall {BENCH_NAME}", file=sys.stderr)
        call("DELETE", f"/firewalls/{fw['id']}")


def janitor():
    """Delete per-run resources (named load-bear-<timestamp>-<n>) older than MAX_AGE_HOURS."""
    now = datetime.now(timezone.utc)
    max_age = timedelta(hours=float(env("MAX_AGE_HOURS", "6")))
    dry = env("DRY_RUN") == "1"

    def stale(name):
        m = RUN_RE.match(name or "")
        if not m:
            return False
        born = datetime.strptime(m.group(1), "%Y%m%d-%H%M%S").replace(tzinfo=timezone.utc)
        return now - born > max_age

    def delete(kind, ident, name):
        print(f"{'would delete' if dry else 'deleting'} {kind} {name}", file=sys.stderr)
        if not dry:
            try:
                call("DELETE", f"/{kind}/{ident}")
            except SystemExit as e:
                print(f"  {e}", file=sys.stderr)

    for d in list_all("/droplets?tag_name=load-bear-bench", "droplets"):
        if stale(d["name"]):
            delete("droplets", d["id"], d["name"])
    for f in list_all("/firewalls", "firewalls"):
        if stale(f["name"]):
            delete("firewalls", f["id"], f["name"])
    for k in list_all("/account/keys", "ssh_keys"):
        if stale(k["name"]):
            delete("account/keys", k["id"], k["name"])
    for t in list_all("/tags", "tags"):
        empty = t.get("resources", {}).get("count", 0) == 0
        if stale(t["name"]) or (empty and t["name"].startswith("load-bear-pr-")):
            delete("tags", t["name"], t["name"])


def main(argv):
    if argv[1:] == ["loadgens", "ensure"]:
        ensure_loadgens()
    elif argv[1:] == ["loadgens", "list"]:
        print(" ".join(private_ip(d) or "?" for d in loadgens()))
    elif argv[1:] == ["loadgens", "delete"]:
        delete_loadgens()
    elif argv[1:] == ["bench", "ensure"]:
        ensure_bench()
    elif argv[1:] == ["bench", "lockdown"]:
        lockdown_bench()
    elif argv[1:] == ["bench", "delete"]:
        delete_bench()
    elif argv[1:] == ["janitor"]:
        janitor()
    else:
        raise SystemExit(__doc__)


if __name__ == "__main__":
    main(sys.argv)
