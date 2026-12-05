#!/usr/bin/env python3
"""Load Bear benchmark controller. Runs as a systemd service on the controller
droplet (see infra/). Standard library only.

What it does, in a loop:

* Watches PR comments for `/benchmark <sha>` (provisional score: one run) and
  `/benchmark <sha> final` (final score: one full run, then FINAL_RUNS - 1
  confirm-only runs at that level, each on a fresh droplet; the score is the
  median). The commenter must have admin or
  maintain permission, and <sha> must be a prefix of the PR's current head, so
  an approval always refers to the exact code that was reviewed.
* Queues approved runs and works through them one at a time (fair, and the
  load generators are shared). A run waits until the PR's correctness CI
  ("install, build, test") is green.
* Runs bench/cloud-bench.sh from a fresh checkout of main plus ONLY the PR's
  submission folder, then posts the score as a PR comment and a `benchmark`
  commit status.
* Cancels a run if its PR is closed or gets a new commit.
* Deletes the load generators after LOADGEN_IDLE_MINUTES without work, and
  sweeps leftovers from crashed runs every hour.

Commands:
    controller.py serve              # the service
    controller.py enqueue <folder>   # benchmark an entry already on main (no PR); results stay local
    controller.py status             # print the queue

Configuration is environment variables, normally from /etc/load-bear/controller.env:
    GITHUB_TOKEN, GITHUB_REPO (owner/name), DIGITALOCEAN_TOKEN, BENCH_SIZE,
    plus optional REGION, LOADGEN_SIZE, LOADGEN_COUNT, LOADGEN_IDLE_MINUTES (10),
    K6_VERSION, START_VUS, STATE_DIR (/var/lib/load-bear), POLL_SECONDS (30),
    GITHUB_API_URL / GITHUB_GIT_URL (for GitHub Enterprise or testing), BENCH_SCRIPT,
    and BENCH_<name> to override a find-limit.sh setting (BENCH_PROBE, BENCH_HOLD,
    BENCH_MAX_VUS and so on, see FIND_LIMIT_VARS), mostly for smoke tests.

A PR's first run searches up from START_VUS. Later runs start at its previous
score (kept in the state file), which usually brackets the limit in two probes.
"""
import base64
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

STATE_DIR = os.environ.get("STATE_DIR", "/var/lib/load-bear")
STATE_FILE = os.path.join(STATE_DIR, "state.json")
SPOOL = os.path.join(STATE_DIR, "spool")
MIRROR = os.path.join(STATE_DIR, "repo.git")
JOBS = os.path.join(STATE_DIR, "jobs")
RESULTS = os.path.join(STATE_DIR, "results")
POLL = int(os.environ.get("POLL_SECONDS", "30"))
IDLE = timedelta(minutes=float(os.environ.get("LOADGEN_IDLE_MINUTES", "10")))
CI_CHECK = "check submission"
CI_WORKFLOW = "check-submission.yml"
CI_TIMEOUT = timedelta(hours=2)
CMD_RE = re.compile(r"^/benchmark\s+([0-9a-f]{7,40})(?:\s+(final))?\s*$")
SCORE_MARKER = "<!-- load-bear-score -->"
FINAL_MARKER = "<!-- load-bear-final -->"
FINAL_RUNS = int(os.environ.get("FINAL_RUNS", "3"))
FIND_LIMIT_VARS = ["STEP", "PRECISION", "GROWTH", "FIRST_GROWTH", "PROBE", "PROBE_RAMP_UP", "HOLD", "RAMP_UP",
                   "RAMP_DOWN", "WARMUP", "WARMUP_VUS", "COOLDOWN", "MAX_VUS"]
GIT_TIMEOUT = 300
API_URL = os.environ.get("GITHUB_API_URL", "https://api.github.com").rstrip("/")
GIT_URL = os.environ.get("GITHUB_GIT_URL", "https://github.com").rstrip("/")

stopping = False


def log(msg):
    print(f"[{datetime.now(timezone.utc):%Y-%m-%d %H:%M:%S}] {msg}", flush=True)


def now():
    return datetime.now(timezone.utc)


def iso(dt):
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso(s):
    return datetime.strptime(s, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)


def load_state():
    try:
        with open(STATE_FILE) as f:
            return json.load(f)
    except FileNotFoundError:
        return {"cursor": iso(now()), "seen": [], "queue": [], "running": None,
                "last_used": iso(now()), "last_janitor": iso(now())}


def save_state(st):
    st["seen"] = st["seen"][-1000:]
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(st, f, indent=1)
    os.replace(tmp, STATE_FILE)


class GitHub:
    def __init__(self, token, repo):
        self.token, self.repo = token, repo

    def call(self, method, path, body=None, ok404=False):
        url = path if path.startswith("http") else f"{API_URL}{path}"
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(url, data=data, method=method, headers={
            "Authorization": f"Bearer {self.token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "load-bear-controller",
        })
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                raw = r.read()
                return json.loads(raw) if raw else None
        except urllib.error.HTTPError as e:
            if ok404 and e.code == 404:
                return None
            raise RuntimeError(f"GitHub {method} {path}: {e.code} {e.read()[:300]!r}") from None

    def r(self, path):
        return f"/repos/{self.repo}{path}"

    def comment(self, pr, body):
        self.call("POST", self.r(f"/issues/{pr}/comments"), {"body": body})

    def react(self, comment_id, content):
        try:
            self.call("POST", self.r(f"/issues/comments/{comment_id}/reactions"), {"content": content})
        except RuntimeError as e:
            log(f"reaction failed: {e}")

    def status(self, sha, state, description, url=None, context="benchmark"):
        body = {"state": state, "context": context, "description": description[:140]}
        if url:
            body["target_url"] = url
        try:
            self.call("POST", self.r(f"/statuses/{sha}"), body)
        except RuntimeError as e:
            log(f"status failed: {e}")

    def sticky(self, pr, marker, body):
        """Create or update this controller's comment that starts with `marker`."""
        if not getattr(self, "_me", None):
            self._me = self.call("GET", "/user")["login"]
        me = self._me
        page = 1
        found = None
        while True:
            cs = self.call("GET", self.r(f"/issues/{pr}/comments?per_page=100&page={page}"))
            for c in cs:
                if c["user"]["login"] == me and c["body"].startswith(marker):
                    found = c["id"]
            if len(cs) < 100:
                break
            page += 1
        if found:
            self.call("PATCH", self.r(f"/issues/comments/{found}"), {"body": body})
        else:
            self.comment(pr, body)

    def permission(self, user, association):
        try:
            return self.call("GET", self.r(f"/collaborators/{urllib.parse.quote(user)}/permission"))["permission"]
        except RuntimeError as e:
            log(f"permission lookup for {user} failed ({e}); falling back to author_association")
            return "admin" if association == "OWNER" else "none"

    def ci_state(self, sha):
        """State of the latest check-submission.yml run for this commit. Uses the
        Actions API (fine-grained tokens can't read check runs)."""
        runs = self.call("GET", self.r(f"/actions/workflows/{CI_WORKFLOW}/runs?head_sha={sha}&per_page=20"))
        runs = [r for r in runs.get("workflow_runs", []) if r["event"] == "pull_request"]
        if not runs:
            return "missing"
        last = max(runs, key=lambda r: (r.get("run_attempt", 1), r["created_at"]))
        if last["status"] != "completed" or last["conclusion"] == "action_required":
            return "pending"  # running, queued, or (fork PRs) waiting for someone to approve the CI run
        return "success" if last["conclusion"] == "success" else f"failed ({last['conclusion']})"


def git(*args, cwd=None, auth=True):
    cmd = ["git"]
    if auth:
        basic = base64.b64encode(f"x-access-token:{os.environ['GITHUB_TOKEN']}".encode()).decode()
        cmd += ["-c", f"http.extraheader=AUTHORIZATION: basic {basic}"]
    cmd += list(args)
    p = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, timeout=GIT_TIMEOUT)
    if p.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)[:200]} failed: {p.stderr.strip()[-300:]}")
    return p.stdout


def ensure_mirror():
    url = f"{GIT_URL}/{os.environ['GITHUB_REPO']}.git"
    if os.path.isdir(MIRROR):
        current = subprocess.run(["git", "config", "remote.origin.url"], cwd=MIRROR,
                                 capture_output=True, text=True).stdout.strip()
        if current == url:
            return
        log(f"GITHUB_REPO changed ({current} -> {url}); re-cloning")
        shutil.rmtree(MIRROR)
    git("clone", "--bare", url, MIRROR)


def prepare_checkout(job):
    """Fresh worktree of main with only the PR's submission folder swapped in.
    Returns (workdir, folder name, mode). Raises ValueError for an invalid PR layout."""
    ensure_mirror()
    refs = ["+refs/heads/main:refs/heads/main"]
    if job.get("pr"):
        refs.append(f"+refs/pull/{job['pr']}/head:refs/pr/{job['pr']}")
    git("fetch", "--no-tags", "origin", *refs, cwd=MIRROR)
    work = os.path.join(JOBS, job["id"])
    src = os.path.join(work, "src")
    shutil.rmtree(work, ignore_errors=True)
    os.makedirs(work)
    git("worktree", "prune", cwd=MIRROR, auth=False)
    git("worktree", "add", "--detach", src, "main", cwd=MIRROR, auth=False)

    if not job.get("pr"):
        folder = job["folder"]
        mode_file = os.path.join(src, "submissions", folder, "serving")
        mode = open(mode_file).read().strip() if os.path.exists(mode_file) else "nginx"
        if not os.path.isdir(os.path.join(src, "submissions", folder)):
            raise ValueError(f"submissions/{folder} is not on main")
        return work, folder, mode

    sha = job["sha"]
    git("cat-file", "-e", f"{sha}^{{commit}}", cwd=src, auth=False)
    shutil.rmtree(os.path.join(src, "submissions"))
    git("checkout", sha, "--", "submissions/", cwd=src, auth=False)
    p = subprocess.run([sys.executable, ".github/scripts/check_pr.py", "main", sha],
                       cwd=src, capture_output=True, text=True, timeout=120)
    out = dict(line.split("=", 1) for line in p.stdout.splitlines() if "=" in line)
    if p.returncode != 0:
        raise ValueError(p.stderr.strip() or "layout check failed")
    if out.get("harness_only") == "true":
        raise ValueError("this PR doesn't change a submission folder")
    # Keep main's version of every other entry; only this folder comes from the PR.
    folder = out["folder"]
    shutil.rmtree(os.path.join(src, "submissions"))
    git("checkout", "main", "--", "submissions/", cwd=src, auth=False)
    shutil.rmtree(os.path.join(src, folder), ignore_errors=True)
    git("checkout", sha, "--", folder, cwd=src, auth=False)
    return work, folder.split("/", 1)[1], out.get("mode", "nginx")


def remove_checkout(work):
    src = os.path.join(work, "src")
    try:
        git("worktree", "remove", "--force", src, cwd=MIRROR, auth=False)
    except Exception:  # noqa: BLE001
        pass
    shutil.rmtree(work, ignore_errors=True)


class Controller:
    def __init__(self):
        for v in ("GITHUB_TOKEN", "GITHUB_REPO", "DIGITALOCEAN_TOKEN", "BENCH_SIZE"):
            if not os.environ.get(v):
                raise SystemExit(f"{v} is not set")
        self.gh = GitHub(os.environ["GITHUB_TOKEN"], os.environ["GITHUB_REPO"])
        for d in (STATE_DIR, SPOOL, JOBS, RESULTS):
            os.makedirs(d, exist_ok=True)
        self.st = load_state()
        self.proc = None
        self.last_check = 0.0
        self.last_loadgen_check = 0.0
        self.loadgens_up = True  # assume yes until checked
        if self.st.get("running"):
            job = self.st["running"]
            log(f"requeueing {job['id']} after a restart")
            job.pop("started_at", None)
            self.st["queue"].insert(0, job)
            self.st["running"] = None
            save_state(self.st)

    def poll_comments(self):
        start = now()
        since = parse_iso(self.st["cursor"]) - timedelta(seconds=10)
        comments = self.gh.call("GET", self.gh.r(
            f"/issues/comments?since={iso(since)}&sort=created&direction=asc&per_page=100"))
        self.st["cursor"] = iso(start)
        for c in comments:
            if c["id"] in self.st["seen"]:
                continue
            self.st["seen"].append(c["id"])
            first = (c["body"] or "").strip().splitlines()[0] if (c["body"] or "").strip() else ""
            if first.startswith("/benchmark"):
                try:
                    self.handle_command(c, first)
                except Exception as e:  # noqa: BLE001
                    log(f"error handling comment {c['id']}: {e}")
        save_state(self.st)

    def handle_command(self, c, line):
        pr = int(c["issue_url"].rsplit("/", 1)[1])
        user = c["user"]["login"]
        perm = self.gh.permission(user, c.get("author_association"))
        if perm not in ("admin", "maintain"):
            log(f"ignoring /benchmark from {user} ({perm}) on #{pr}")
            self.gh.react(c["id"], "-1")
            return
        m = CMD_RE.match(line)
        if not m:
            self.gh.comment(pr, "Usage: `/benchmark <commit sha>`, or `/benchmark <commit sha> final` "
                                "for a final score (copy the sha from the approval request comment).")
            return
        info = self.gh.call("GET", self.gh.r(f"/pulls/{pr}"), ok404=True)
        if not info:
            return  # an issue, not a PR
        head = info["head"]["sha"]
        if info["state"] != "open" or not head.startswith(m.group(1)):
            self.gh.react(c["id"], "confused")
            self.gh.comment(pr, f"Not starting: `{m.group(1)}` isn't the head of this open PR "
                                f"(head is `{head[:12]}`). Review the latest commit and approve that one.")
            return
        final = m.group(2) == "final"
        if any(j.get("pr") == pr and j["sha"] == head and j.get("final", False) == final
               for j in self.all_jobs()):
            self.gh.react(c["id"], "eyes")
            return
        self.st["queue"] = [j for j in self.st["queue"] if j.get("pr") != pr or j.get("attempt", 1) > 1]
        base = f"pr{pr}-{head[:12]}-{int(time.time())}"
        job = {"id": base, "base": base, "pr": pr, "sha": head, "by": user, "queued_at": iso(now()),
               "final": final, "attempt": 1, "scores": []}
        self.st["queue"].append(job)
        self.gh.react(c["id"], "rocket")
        self.gh.status(head, "pending", f"Queued (position {len(self.st['queue'])}), approved by {user}",
                       context=status_context(job))
        log(f"queued {job['id']}{' (final)' if final else ''} (approved by {user})")

    def poll_spool(self):
        for name in sorted(os.listdir(SPOOL)):
            path = os.path.join(SPOOL, name)
            try:
                with open(path) as f:
                    job = json.load(f)
                self.st["queue"].append(job)
                log(f"queued local job {job['id']}")
            except Exception as e:  # noqa: BLE001
                log(f"bad spool file {name}: {e}")
            os.remove(path)
        save_state(self.st)

    def all_jobs(self):
        return self.st["queue"] + ([self.st["running"]] if self.st["running"] else [])

    def pr_still_valid(self, job):
        """None if the PR is still open at the same commit, else a reason."""
        info = self.gh.call("GET", self.gh.r(f"/pulls/{job['pr']}"), ok404=True)
        if not info or info["state"] != "open":
            return "the PR was closed"
        if info["head"]["sha"] != job["sha"]:
            return f"a new commit (`{info['head']['sha'][:12]}`) was pushed"
        return None

    def pick_next(self):
        """Start the first queued job whose CI has passed. Drops jobs that can't run."""
        for job in list(self.st["queue"]):
            if not job.get("pr"):
                return job
            reason = self.pr_still_valid(job)
            if reason:
                self.drop(job, f"Benchmark for `{job['sha'][:12]}` cancelled: {reason}.", "error")
                continue
            ci = self.gh.ci_state(job["sha"])
            if ci == "success":
                return job
            if ci.startswith("failed"):
                self.drop(job, f"Not benchmarking `{job['sha'][:12]}`: the `{CI_CHECK}` check {ci}. "
                               "Fix the tests, push, and ask for a new approval.", "failure")
            elif now() - parse_iso(job["queued_at"]) > CI_TIMEOUT:
                self.drop(job, f"Not benchmarking `{job['sha'][:12]}`: `{CI_CHECK}` hasn't finished "
                               "after 2 hours (fork PRs may need their CI workflow approved first).", "error")
        return None

    def drop(self, job, message, state):
        self.st["queue"].remove(job)
        if job.get("pr"):
            try:
                self.gh.comment(job["pr"], message)
                self.gh.status(job["sha"], state, message.split(":")[0], context=status_context(job))
            except RuntimeError as e:
                log(f"could not report drop: {e}")
        log(f"dropped {job['id']}: {message}")
        save_state(self.st)

    def start(self, job):
        self.st["queue"].remove(job)
        try:
            work, name, mode = prepare_checkout(job)
        except ValueError as e:
            remove_checkout(os.path.join(JOBS, job["id"]))
            self.drop_started(job, f"Can't benchmark `{job.get('sha', 'main')[:12]}`: {e}")
            return
        except Exception as e:  # noqa: BLE001
            remove_checkout(os.path.join(JOBS, job["id"]))
            job["checkout_failures"] = job.get("checkout_failures", 0) + 1
            if job["checkout_failures"] >= 5:
                self.drop_started(job, f"Can't benchmark `{job.get('sha', 'main')[:12]}`: "
                                       f"couldn't check it out after 5 tries ({e}).")
                return
            log(f"checkout failed for {job['id']} (try {job['checkout_failures']}): {e}")
            self.st["queue"].insert(0, job)
            return
        job.update({"work": work, "name": name, "mode": mode, "started_at": iso(now())})
        env = dict(os.environ)
        for v in FIND_LIMIT_VARS:
            if os.environ.get(f"BENCH_{v}"):
                env[v] = os.environ[f"BENCH_{v}"]
        env.update({"RESULTS_DIR": os.path.join(work, "results"), "WORK_DIR": os.path.join(work, "run"),
                    "PR": str(job.get("pr") or "")})
        if job.get("confirm_at"):
            env["CONFIRM_AT"] = str(job["confirm_at"])
        else:
            last = self.st.get("last_scores", {}).get(str(job.get("pr")))
            if last:  # start where this PR got to last time (with a small first step up)
                env["START_VUS"] = str(last)
                env.setdefault("FIRST_GROWTH", "125")
        logf = open(os.path.join(work, "run.log"), "w")
        script = os.environ.get("BENCH_SCRIPT", "bench/cloud-bench.sh")  # override for dry runs
        self.proc = subprocess.Popen(["bash", script, name, mode], cwd=os.path.join(work, "src"),
                                     env=env, stdout=logf, stderr=subprocess.STDOUT, start_new_session=True)
        self.st["running"] = job
        save_state(self.st)
        log(f"started {job['id']}: {name} ({mode}), pid {self.proc.pid}")
        if job.get("pr"):
            what = f"Final run {job['attempt']}/{FINAL_RUNS} running" if job.get("final") else "Benchmark running"
            self.gh.status(job["sha"], "pending", what, context=status_context(job))

    def drop_started(self, job, message):
        if job.get("pr"):
            self.gh.comment(job["pr"], message)
            self.gh.status(job["sha"], "error", "Benchmark could not start", context=status_context(job))
        log(message)
        save_state(self.st)

    def cancel_running(self, reason):
        job = self.st["running"]
        log(f"cancelling {job['id']}: {reason}")
        job["cancelled"] = reason
        try:
            os.killpg(self.proc.pid, signal.SIGTERM)  # cloud-bench's trap destroys the droplet
        except ProcessLookupError:
            pass

    def check_running(self):
        job = self.st["running"]
        rc = self.proc.poll()
        if rc is None:
            if job.get("pr") and time.time() - self.last_check > 60 and not job.get("cancelled"):
                self.last_check = time.time()
                reason = self.pr_still_valid(job)
                if reason:
                    self.cancel_running(reason)
            return
        self.finish(job, rc)

    def finish(self, job, rc):
        self.proc = None
        self.st["running"] = None
        self.st["last_used"] = iso(now())
        work = job["work"]
        keep = os.path.join(RESULTS, job["id"])
        shutil.rmtree(keep, ignore_errors=True)
        if os.path.isdir(os.path.join(work, "results")):
            shutil.copytree(os.path.join(work, "results"), keep)
        else:
            os.makedirs(keep)
        shutil.copy(os.path.join(work, "run.log"), os.path.join(keep, "run.log"))
        log(f"finished {job['id']} (exit {rc}); results in {keep}")

        next_job = None
        if job.get("final") and not job.get("cancelled"):
            next_job = self.final_step(job, keep)
        elif job.get("pr"):
            try:
                self.report(job, keep)
            except Exception as e:  # noqa: BLE001
                log(f"report failed: {e}")
        remove_checkout(work)
        if next_job:
            self.st["queue"].insert(0, next_job)
        save_state(self.st)

    def remember_score(self, job, keep):
        """Keep each PR's latest full-search score; its next search starts there."""
        path = os.path.join(keep, "score")
        if not job.get("pr") or job.get("cancelled") or job.get("confirm_at") or not os.path.exists(path):
            return
        try:
            score = int(open(path).read().strip())
        except ValueError:
            return
        if score > 0:
            self.st.setdefault("last_scores", {})[str(job["pr"])] = score

    def final_step(self, job, keep):
        """Record one final-mode run. Returns the next run's job, or None when done."""
        self.remember_score(job, keep)
        score_file = os.path.join(keep, "score")
        score = int(open(score_file).read().strip()) if os.path.exists(score_file) else None
        job["scores"].append({"run": job["attempt"], "score": score, "results": keep})
        done = (score is None and job["attempt"] == 1) or job["attempt"] >= FINAL_RUNS
        try:
            self.report_final(job, done)
        except Exception as e:  # noqa: BLE001
            log(f"final report failed: {e}")
        if done:
            return None
        nxt = {k: v for k, v in job.items() if k not in ("work", "name", "mode", "started_at", "cancelled")}
        nxt["attempt"] = job["attempt"] + 1
        nxt["confirm_at"] = job["scores"][0]["score"]
        nxt["id"] = f"{job['base']}-final{nxt['attempt']}"
        nxt["queued_at"] = iso(now())
        return nxt

    def report_final(self, job, done):
        scores = [s["score"] or 0 for s in job["scores"]]
        if not job.get("pr"):
            log(f"final {job['base']}: runs {scores}")
            return
        pr, sha = job["pr"], job["sha"]
        if done and job["scores"][0]["score"] is None:
            headline = "### Final score: none (the first run didn't produce a score)"
            state, desc = "failure", "Final: no score"
        elif done:
            median = sorted(scores)[len(scores) // 2]
            headline = f"### Final score: **{median:,} users** (median of {len(scores)} runs)"
            state, desc = "success", f"Final: {median} users (median of {', '.join(map(str, scores))})"
        else:
            headline = f"### Final scoring in progress: run {job['attempt']} of {FINAL_RUNS} done"
            state, desc = "pending", f"Final run {job['attempt']}/{FINAL_RUNS} done"
        fence = "`" * 3
        lines = [FINAL_MARKER, f"## Final benchmark: `{job['name']}` ({job['mode']})", "", headline, "",
                 f"Commit `{sha[:12]}`. Run 1 searches for the limit. The other runs confirm at run 1's "
                 "level (stepping down if needed), each on a fresh droplet.", "",
                 "| Run | Users |", "|---|---:|"]
        lines += [f"| {s['run']} | {s['score'] if s['score'] is not None else 'no score'} |"
                  for s in job["scores"]]
        charts = subprocess.run([sys.executable, os.path.join(job["work"], "src", "bench", "report.py"),
                                 job["scores"][0]["results"], job["name"], job["mode"], sha, "--charts-only"],
                                capture_output=True, text=True).stdout.strip()
        if charts:
            lines += ["", "### Run 1 in detail", "", charts]
        for s in job["scores"]:
            summary = os.path.join(s["results"], "summary.txt")
            text = open(summary, errors="replace").read().strip() if os.path.exists(summary) else "(no summary)"
            lines += ["", f"<details><summary>Run {s['run']} log</summary>", "", fence,
                      text[-15000:].replace(fence, "` ` `"), fence, "</details>"]
        self.gh.sticky(pr, FINAL_MARKER, "\n".join(lines))
        self.gh.status(sha, state, desc, context="benchmark-final")

    def report(self, job, keep):
        self.remember_score(job, keep)
        pr, sha = job["pr"], job["sha"]
        if job.get("cancelled"):
            self.gh.comment(pr, f"Benchmark for `{sha[:12]}` cancelled: {job['cancelled']}.")
            self.gh.status(sha, "error", "Benchmark cancelled", context=status_context(job))
            return
        p = subprocess.run([sys.executable, os.path.join(job["work"], "src", "bench", "report.py"),
                            keep, job["name"], job["mode"], sha, ""], capture_output=True, text=True,
                           env={**os.environ, "GITHUB_OUTPUT": ""})
        body = p.stdout
        score = (open(os.path.join(keep, "score")).read().strip()
                 if os.path.exists(os.path.join(keep, "score")) else "")
        if not score:
            tail = open(os.path.join(keep, "run.log"), errors="replace").read().splitlines()[-40:]
            body += "\n\n<details><summary>Last lines of the run log</summary>\n\n```\n" + \
                    "\n".join(tail).replace("```", "'''") + "\n```\n</details>"
        self.gh.sticky(pr, SCORE_MARKER, body)
        if score:
            self.gh.status(sha, "success", f"Score: {score} users")
        else:
            self.gh.status(sha, "failure", "No score, see the PR comment")

    def infra(self, *args):
        return subprocess.run([sys.executable, os.path.join(os.path.dirname(__file__), "..", "do_infra.py"), *args],
                              capture_output=True, text=True, timeout=600)

    def reap_idle_loadgens(self):
        if self.st["running"] or time.time() - self.last_loadgen_check < 60:
            return
        self.last_loadgen_check = time.time()
        if now() - parse_iso(self.st["last_used"]) < IDLE:
            return
        if self.st["queue"]:
            return  # work is waiting (e.g. on CI); keep them warm
        if not self.loadgens_up:
            return
        listed = self.infra("loadgens", "list")
        if listed.returncode == 0 and not listed.stdout.strip():
            self.loadgens_up = False
            return
        log(f"load generators idle for {IDLE}; deleting them")
        r = self.infra("loadgens", "delete")
        log((r.stdout + r.stderr).strip())
        self.loadgens_up = r.returncode != 0

    def janitor(self):
        if now() - parse_iso(self.st["last_janitor"]) < timedelta(hours=1):
            return
        self.st["last_janitor"] = iso(now())
        r = self.infra("janitor")
        if r.stdout.strip() or r.stderr.strip():
            log((r.stdout + r.stderr).strip())
        # Old local results: keep 60 days.
        cutoff = time.time() - 60 * 86400
        for d in os.listdir(RESULTS):
            p = os.path.join(RESULTS, d)
            if os.path.getmtime(p) < cutoff:
                shutil.rmtree(p, ignore_errors=True)
        save_state(self.st)

    def serve(self):
        log(f"controller for {os.environ['GITHUB_REPO']} started")
        next_poll = 0.0
        while not stopping:
            try:
                self.poll_spool()
                if time.time() >= next_poll:
                    next_poll = time.time() + POLL
                    self.poll_comments()
                    if not self.st["running"]:
                        job = self.pick_next()
                        if job:
                            self.loadgens_up = True
                            self.start(job)
                if self.st["running"] and self.proc:
                    self.check_running()
                self.reap_idle_loadgens()
                self.janitor()
            except Exception as e:  # noqa: BLE001
                log(f"loop error: {e}")
                time.sleep(10)
            time.sleep(2)
        if self.proc and self.proc.poll() is None:
            log("stopping: terminating the running benchmark (its droplet gets destroyed)")
            os.killpg(self.proc.pid, signal.SIGTERM)
            try:
                self.proc.wait(timeout=540)
            except subprocess.TimeoutExpired:
                pass
        save_state(self.st)


def status_context(job):
    return "benchmark-final" if job.get("final") else "benchmark"


def on_signal(*_):
    global stopping
    stopping = True


def main(argv):
    cmd = argv[1] if len(argv) > 1 else ""
    if cmd == "serve":
        signal.signal(signal.SIGTERM, on_signal)
        signal.signal(signal.SIGINT, on_signal)
        Controller().serve()
    elif cmd == "enqueue" and len(argv) == 3:
        folder = argv[2].removeprefix("submissions/").strip("/")
        if not re.fullmatch(r"[a-z0-9]+(?:[-.][a-z0-9]+)*", folder):
            raise SystemExit("bad folder name")
        os.makedirs(SPOOL, exist_ok=True)
        job = {"id": f"main-{folder}-{int(time.time())}", "pr": None, "sha": "main",
               "folder": folder, "queued_at": iso(now())}
        with open(os.path.join(SPOOL, job["id"] + ".json"), "w") as f:
            json.dump(job, f)
        print(f"queued {job['id']}; results will be in {os.path.join(RESULTS, job['id'])}")
    elif cmd == "status":
        st = load_state()
        r = st.get("running")
        print("running:", f"{r['id']} since {r.get('started_at')}" if r else "nothing")
        for i, j in enumerate(st.get("queue", []), 1):
            print(f"queued {i}: {j['id']} (since {j['queued_at']})")
        print("load generators last used:", st.get("last_used"))
    else:
        raise SystemExit(__doc__)


if __name__ == "__main__":
    main(sys.argv)
