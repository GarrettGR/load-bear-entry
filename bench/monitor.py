#!/usr/bin/env python3
"""Sample the entry's CPU and memory while a load test runs (benchmark machine).

    python3 bench/monitor.py <out.jsonl> [cgroup dir] [interval seconds]

Writes one JSON object per line until killed. The cgroup defaults to
/sys/fs/cgroup/load.slice/load-bear.slice (the entry and Nginx, see deploy.sh;
systemd nests a slice called load-bear under one called load). Run it
outside that slice, pinned to another CPU, so it doesn't use the entry's budget;
cloud-bench.sh does that with systemd-run.

Each sample:
  t            seconds since start
  usage_usec   cgroup cpu.stat usage_usec (CPU time used by the entry)
  cpu          {"busy": ticks, "total": ticks} for the CPUs in the budget,
               from /proc/stat (busy includes kernel time such as network
               interrupts that the cgroup isn't charged for)
  mem          memory.current plus memory.stat anon/file/kernel/sock (bytes)
  mem_max      memory.max (bytes, or null)
  procs        {name: {"ticks": utime+stime, "rss_anon": bytes, "n": count}}
"""
import json
import os
import sys
import time

CLK = os.sysconf("SC_CLK_TCK")


SLICE_DIRS = ["/sys/fs/cgroup/load.slice/load-bear.slice", "/sys/fs/cgroup/load-bear.slice"]


def read(path):
    try:
        with open(path) as f:
            return f.read()
    except OSError:
        return ""


def cpus_of(cg):
    spec = read(os.path.join(cg, "cpuset.cpus.effective")).strip() or read(
        os.path.join(cg, "cpuset.cpus")).strip()
    if not spec:
        return None
    out = set()
    for part in spec.split(","):
        if "-" in part:
            a, b = part.split("-")
            out.update(range(int(a), int(b) + 1))
        elif part:
            out.add(int(part))
    return out


def proc_stat(cpus):
    busy = total = 0
    for line in read("/proc/stat").splitlines():
        if not line.startswith("cpu") or line.startswith("cpu "):
            continue
        name, *vals = line.split()
        if cpus is not None and int(name[3:]) not in cpus:
            continue
        v = [int(x) for x in vals]
        idle = v[3] + (v[4] if len(v) > 4 else 0)
        t = sum(v[:8])
        busy += t - idle
        total += t
    return {"busy": busy, "total": total}


def pids_in(cg):
    pids = []
    for root, _dirs, files in os.walk(cg):
        if "cgroup.procs" in files:
            pids += [int(p) for p in read(os.path.join(root, "cgroup.procs")).split()]
    return pids


def proc_info(pid):
    stat = read(f"/proc/{pid}/stat")
    if not stat:
        return None
    # comm is in parentheses and may contain spaces
    comm = stat[stat.index("(") + 1:stat.rindex(")")]
    fields = stat[stat.rindex(")") + 2:].split()
    ticks = int(fields[11]) + int(fields[12])  # utime + stime
    rss_anon = 0
    for line in read(f"/proc/{pid}/status").splitlines():
        if line.startswith("RssAnon:"):
            rss_anon = int(line.split()[1]) * 1024
    return comm, ticks, rss_anon


def sample(cg, cpus, t0):
    usage = 0
    for line in read(os.path.join(cg, "cpu.stat")).splitlines():
        if line.startswith("usage_usec"):
            usage = int(line.split()[1])
    stat = {}
    for line in read(os.path.join(cg, "memory.stat")).splitlines():
        k, _, v = line.partition(" ")
        if k in ("anon", "file", "kernel", "sock"):
            stat[k] = int(v)
    cur = read(os.path.join(cg, "memory.current")).strip()
    mx = read(os.path.join(cg, "memory.max")).strip()
    procs = {}
    for pid in pids_in(cg):
        info = proc_info(pid)
        if not info:
            continue
        comm, ticks, rss = info
        p = procs.setdefault(comm, {"ticks": 0, "rss_anon": 0, "n": 0})
        p["ticks"] += ticks
        p["rss_anon"] += rss
        p["n"] += 1
    return {
        "t": round(time.monotonic() - t0, 2),
        "usage_usec": usage,
        "cpu": proc_stat(cpus),
        "mem": dict(stat, current=int(cur) if cur.isdigit() else 0),
        "mem_max": int(mx) if mx.isdigit() else None,
        "procs": procs,
    }


def main():
    out = sys.argv[1]
    cg = sys.argv[2] if len(sys.argv) > 2 else next(
        (d for d in SLICE_DIRS if os.path.isdir(d)), SLICE_DIRS[0])
    interval = float(sys.argv[3]) if len(sys.argv) > 3 else 2.0
    cpus = cpus_of(cg)
    t0 = time.monotonic()
    with open(out, "a") as f:
        f.write(json.dumps({"meta": {"clk_tck": CLK, "cpus": sorted(cpus) if cpus else None,
                                     "interval": interval}}) + "\n")
        while True:
            f.write(json.dumps(sample(cg, cpus, t0)) + "\n")
            f.flush()
            time.sleep(interval)


if __name__ == "__main__":
    main()
