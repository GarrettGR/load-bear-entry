#!/usr/bin/env python3
"""Turn a results folder into the Markdown posted on the PR.

    report.py <results dir> <submission> <mode> <sha> [<link>] [--charts-only]

Reads summary.txt, score, meta.txt, runs.jsonl (from find-limit.sh), the k6 logs,
and metrics/*.jsonl (from monitor.py). Charts are Mermaid, which GitHub renders
in comments. Anything missing is skipped. Writes `score=<n>` to $GITHUB_OUTPUT
if that's set.
"""
import json
import os
import re
import sys

MARKER = "<!-- load-bear-score -->"
FENCE = "`" * 3
LIMIT_P95_MS = 500


def read(path):
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            return f.read()
    except OSError:
        return ""


UNIT_MS = {"ns": 1e-6, "µs": 1e-3, "us": 1e-3, "ms": 1.0, "s": 1000.0, "m": 60000.0, "h": 3600000.0}


def duration_ms(text):
    """k6 durations: 812µs, 5.16ms, 1.62s, 1m3.2s."""
    total = 0.0
    for num, unit in re.findall(r"([0-9.]+)(ns|µs|us|ms|s|m|h)", text):
        total += float(num) * UNIT_MS[unit]
    return total


def seconds(spec):
    return duration_ms(spec) / 1000.0 if spec else 0.0


def parse_k6(text):
    out = {}
    m = re.search(r"http_req_duration\.*:\s*(.*)", text)
    if m:
        for key in ("p(95)", "p(99)"):
            mm = re.search(re.escape(key) + r"=(\S+)", m.group(1))
            if mm:
                out[key] = duration_ms(mm.group(1))
    m = re.search(r"http_reqs\.*:\s*(\d+)\s+([0-9.]+)/s", text)
    if m:
        out["reqs"], out["rate"] = int(m.group(1)), float(m.group(2))
    m = re.search(r"http_req_failed\.*:\s*([0-9.]+)%", text)
    if m:
        out["failed"] = float(m.group(1))
    return out


def k6_for(res, label, vus, loadgens):
    """Combine the k6 logs of one run (one per load generator)."""
    names = [f"{label}-{vus}.log"] if loadgens <= 1 else [f"{label}-{vus}.lg{i}.log" for i in range(loadgens)]
    parts = [parse_k6(read(os.path.join(res, n))) for n in names]
    parts = [p for p in parts if p]
    if not parts:
        return {}
    total = sum(p.get("reqs", 0) for p in parts) or 1
    return {
        "rate": sum(p.get("rate", 0) for p in parts),
        "p95": max(p.get("p(95)", 0) for p in parts),
        "p99": max(p.get("p(99)", 0) for p in parts),
        "failed": sum(p.get("failed", 0) * p.get("reqs", 0) for p in parts) / total,
    }


def load_metrics(path):
    meta, samples = {}, []
    for line in read(path).splitlines():
        try:
            d = json.loads(line)
        except ValueError:
            continue
        if "meta" in d:
            meta = d["meta"]
        else:
            samples.append(d)
    return meta, samples


def window(samples, start, end):
    w = [s for s in samples if start <= s["t"] <= end]
    return w if len(w) >= 3 else samples


def resources(meta, samples, start, end):
    """Averages over the steady part of a run, plus the last sample."""
    w = window(samples, start, end)
    if len(w) < 2:
        return None
    a, b = w[0], w[-1]
    dt = b["t"] - a["t"]
    if dt <= 0:
        return None
    ncpu = len(meta.get("cpus") or [0]) or 1
    clk = meta.get("clk_tck", 100)
    budget = dt * ncpu
    entry_pct = (b["usage_usec"] - a["usage_usec"]) / 1e6 / budget * 100
    tot = b["cpu"]["total"] - a["cpu"]["total"]
    busy_pct = (b["cpu"]["busy"] - a["cpu"]["busy"]) / tot * 100 if tot > 0 else entry_pct
    procs = {}
    for name, p in b["procs"].items():
        before = a["procs"].get(name, {}).get("ticks", p["ticks"])
        procs[name] = max(0.0, (p["ticks"] - before) / clk / budget * 100)
    entry_pct = min(entry_pct, 100.0)  # sampling jitter can read slightly over
    busy_pct = min(max(busy_pct, entry_pct), 100.0)
    return {
        "entry_cpu": entry_pct,
        "busy": busy_pct,
        "procs": procs,
        "peak_mem": max(s["mem"].get("current", 0) for s in samples),
        "last": b,
        "mem_max": b.get("mem_max"),
    }


def mb(n):
    return n / 1048576


def fmt(n, digits=0):
    return f"{n:,.{digits}f}"


def q(label):
    return '"' + label.replace('"', "'") + '"'


def pie(title, slices):
    slices = [(k, v) for k, v in slices if v > 0.05]
    if not slices:
        return []
    lines = [FENCE + "mermaid", f"pie showData title {title}"]
    lines += [f"    {q(k)} : {v:.1f}" for k, v in slices]
    return lines + [FENCE]


def xy(title, x_label, xs, y_label, series, kind="line", y_max=None):
    """series: list of lists of numbers, one per line/bar set."""
    if not xs or not series or not any(series):
        return []
    top = y_max if y_max is not None else max(max(s) for s in series) * 1.15 or 1
    lines = [FENCE + "mermaid", "xychart-beta", f"    title {q(title)}",
             f"    x-axis {q(x_label)} [{', '.join(q(str(x)) for x in xs)}]",
             f"    y-axis {q(y_label)} 0 --> {top:.0f}"]
    for s in series:
        lines.append(f"    {kind} [{', '.join(f'{v:.1f}' for v in s)}]")
    return lines + [FENCE]


def top_slices(items, keep=4, other="other"):
    items = sorted(items, key=lambda kv: -kv[1])
    head, tail = items[:keep], items[keep:]
    if tail:
        head.append((other, sum(v for _, v in tail)))
    return head


def charts(res):
    runs = []
    for line in read(os.path.join(res, "runs.jsonl")).splitlines():
        try:
            runs.append(json.loads(line))
        except ValueError:
            pass
    runs = [r for r in runs if r.get("label") != "warmup"]
    if not runs:
        return [], []

    rows = []
    for r in runs:
        k = k6_for(res, r["label"], r["vus"], r.get("loadgens", 1))
        meta, samples = load_metrics(os.path.join(res, "metrics", f"{r['label']}-{r['vus']}.jsonl"))
        start = seconds(r.get("ramp_up")) + 5
        rs = resources(meta, samples, start, start + seconds(r.get("duration"))) if samples else None
        rows.append({**r, "k6": k, "res": rs, "samples": samples, "meta": meta, "start": start})

    out = ["| Run | Users | Result | Req/s | p95 | p99 | Errors | CPU (budget) | Peak memory |",
           "|---|---:|---|---:|---:|---:|---:|---:|---:|"]
    for r in rows:
        k, rs = r["k6"], r["res"]
        out.append("| {} | {} | {} | {} | {} | {} | {} | {} | {} |".format(
            r["label"], fmt(r["vus"]), "pass" if r["passed"] else "**fail**",
            fmt(k["rate"]) if k else "", f"{fmt(k['p95'])} ms" if k else "", f"{fmt(k['p99'])} ms" if k else "",
            f"{k['failed']:.2f}%" if k else "", f"{rs['entry_cpu']:.0f}%" if rs else "",
            f"{fmt(mb(rs['peak_mem']))} MB" if rs else ""))

    figs = []
    # where the resources went: the last passing confirm run, else the busiest passing run
    passing = [r for r in rows if r["passed"] and r["res"]]
    focus = ([r for r in passing if r["label"] == "confirm"] or sorted(passing, key=lambda r: r["vus"]))[-1:] \
        if passing else []
    if focus:
        f = focus[0]
        rs = f["res"]
        figs += ["", f"#### Where the resources went ({fmt(f['vus'])} users, {f['label']} run)", ""]
        procs = rs["procs"]
        scale = min(1.0, rs["entry_cpu"] / sum(procs.values())) if sum(procs.values()) > 0 else 1.0
        cpu = top_slices([(f"{n} (process)", v * scale) for n, v in procs.items()], keep=4, other="other processes")
        kernel = max(0.0, rs["busy"] - rs["entry_cpu"])
        cpu += [("kernel: network, interrupts", kernel), ("idle", max(0.0, 100 - rs["busy"]))]
        figs += pie("CPU budget, % of time", cpu)
        last = rs["last"]
        mem = top_slices([(f"{n} (heap)", mb(p["rss_anon"])) for n, p in last["procs"].items()], keep=4,
                         other="other processes")
        m = last["mem"]
        mem += [("page cache (SQLite file)", mb(m.get("file", 0))), ("socket buffers", mb(m.get("sock", 0))),
                ("kernel", mb(max(0, m.get("kernel", 0) - m.get("sock", 0))))]
        if rs["mem_max"]:
            mem.append(("unused budget", mb(max(0, rs["mem_max"] - m.get("current", 0)))))
        figs += [""] + pie("Memory at the end of the run, MB", mem)

    # how it scaled: the search probes are the sweep -- confirm runs only fill gaps
    by_users = {}
    for r in rows:
        if r["label"] == "probe" or r["vus"] not in by_users:
            by_users[r["vus"]] = r
    pts = [by_users[v] for v in sorted(by_users)]
    xs = [fmt(r["vus"]) for r in pts]
    have_k6 = all(r["k6"] for r in pts)
    have_res = all(r["res"] for r in pts)
    if len(pts) >= 2 and (have_k6 or have_res):
        figs += ["", "#### How it scaled", ""]
        if have_k6:
            figs += xy("Requests per second", "simulated users", xs, "req/s", [[r["k6"]["rate"] for r in pts]])
            cap = LIMIT_P95_MS * 2
            p95 = [min(r["k6"]["p95"], cap) for r in pts]
            clipped = any(r["k6"]["p95"] > cap for r in pts)
            figs += [""] + xy(f"p95 latency in ms (flat line: {LIMIT_P95_MS} ms limit"
                              + (f", clipped at {cap:,}" if clipped else "") + ")", "simulated users", xs, "ms",
                              [p95, [LIMIT_P95_MS] * len(pts)], y_max=cap if clipped else max(max(p95), LIMIT_P95_MS) * 1.15)
        if have_res:
            figs += [""] + xy("CPU used, % of the budget", "simulated users", xs, "%",
                              [[r["res"]["entry_cpu"] for r in pts]], kind="bar", y_max=100)
            figs += [""] + xy("Peak memory, MB", "simulated users", xs, "MB",
                              [[mb(r["res"]["peak_mem"]) for r in pts]], kind="bar")

    # timeline of the focus run
    if focus and len(focus[0]["samples"]) >= 4:
        f = focus[0]
        ss = f["samples"]
        step = max(1, -(-len(ss) // 20))
        pick = ss[::step]
        ncpu = len(f["meta"].get("cpus") or [0]) or 1
        cpu_t, mem_t, xs_t = [], [], []
        for a, b in zip(pick, pick[1:]):
            dt = b["t"] - a["t"]
            cpu_t.append(max(0.0, (b["usage_usec"] - a["usage_usec"]) / 1e6 / dt / ncpu * 100) if dt > 0 else 0)
            mem_t.append(mb(b["mem"].get("current", 0)))
            xs_t.append(f"{int(b['t'] // 60)}:{int(b['t'] % 60):02d}")
        figs += ["", f"<details><summary>Timeline of the {f['label']} run at {fmt(f['vus'])} users</summary>", ""]
        figs += xy("CPU used, % of the budget", "time (ramp-up, hold, ramp-down)", xs_t, "%", [cpu_t], y_max=100)
        figs += [""] + xy("Memory in use, MB", "time", xs_t, "MB", [mem_t])
        figs += ["", "</details>"]
    return out, figs


def main():
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    charts_only = "--charts-only" in sys.argv
    res, sub, mode, sha = args[:4]
    link = args[4] if len(args) > 4 else ""
    score = read(os.path.join(res, "score")).strip()
    if not re.fullmatch(r"[0-9]+", score) or int(score) == 0:
        score = ""
    try:
        table, figs = charts(res)
    except Exception as e:  # noqa: BLE001 (charts are a bonus)
        table, figs = [], [f"(charts unavailable: {e})"]

    if charts_only:
        print("\n".join(table + figs))
        return

    lines = [MARKER, f"## Benchmark: `{sub}` ({mode})", ""]
    if score:
        lines.append(f"### Score: **{int(score):,} users**")
    elif table:
        lines.append("### No score: no confirm run passed. See the logs below.")
    else:
        lines.append("### No score: the run stopped before the load test started. See the run log below.")
    lines += ["", f"Commit `{sha[:12]}`" + (f", [run log]({link})" if link else ""), ""]
    lines += table + figs
    meta = read(os.path.join(res, "meta.txt")).strip()
    if meta:
        lines += ["", "<details><summary>Environment</summary>", "", FENCE, meta, FENCE, "</details>"]
    summary = read(os.path.join(res, "summary.txt")).strip()
    if summary:
        if len(summary) > 30_000:
            summary = "...(truncated)...\n" + summary[-30_000:]
        lines += ["", "<details><summary>Probe log</summary>", "", FENCE,
                  summary.replace(FENCE, "` ` `"), FENCE, "</details>"]
    print("\n".join(lines))

    out = os.environ.get("GITHUB_OUTPUT")
    if out:
        with open(out, "a") as f:
            f.write(f"score={score}\n")


if __name__ == "__main__":
    main()
