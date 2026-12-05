# Infrastructure

This page is for organizers. Participants don't need any of it.

Benchmarks run on DigitalOcean. Everything lives in the "Load Bear" project
and carries the `load-bear` tag, and every droplet sits in one VPC
(`load-bear-nyc1`), so all traffic between them stays on the same private
network.

```mermaid
flowchart LR
    GH["GitHub<br/>PRs, comments, CI"]
    subgraph vpc ["DigitalOcean VPC load-bear-nyc1"]
        C["controller<br/>(always on)"]
        L["load generators<br/>(k6, kept warm between runs)"]
        B["benchmark droplet<br/>(one, wiped before each run)"]
    end
    C -- "polls comments, posts scores" --> GH
    C -- "wipes, sets up" --> B
    C -- "creates, sets up" --> L
    L -- "HTTP load, resets between probes" --> B
```

| Droplet | Lifetime | Job |
|---|---|---|
| `load-bear-controller` | always on (s-1vcpu-1gb) | Watches PRs for `/benchmark` approvals, queues runs, creates and deletes the other droplets, posts scores |
| `load-bear-loadgen-N` | created on demand, deleted after 10 idle minutes (two c-8: 8 dedicated vCPUs, 16 GB each) | Run k6 |
| `load-bear-bench` | created by the first run and kept for the whole event (c-2: 2 dedicated vCPUs, 4 GB, limited to 1 CPU and 2 GB) | Runs the entry being measured. Reinstalled from the image before every run |

GitHub Actions does very little: it runs the correctness tests and posts the
approval request comment. Nothing waits on a runner during a benchmark, and
the DigitalOcean token never goes to GitHub.

## How a PR gets benchmarked

```mermaid
sequenceDiagram
    participant P as Participant
    participant GH as GitHub
    participant O as Organizer
    participant C as Controller
    participant DO as Droplets
    P->>GH: push to PR
    GH->>GH: check submission (tests)
    GH->>GH: benchmark PR posts the approval command
    O->>GH: reads the diff, comments /benchmark SHA
    C->>GH: sees the comment (polls every 30 s), reacts, queues
    C->>GH: waits for the tests to pass
    C->>DO: load generators up, benchmark droplet wiped
    C->>DO: install, build, lock down, find-limit.sh
    DO-->>C: results
    C->>GH: score comment and benchmark status
```

1. Someone opens or updates a submission PR. `check submission` runs the tests.
   `benchmark PR` posts a comment with the command to approve that exact
   commit, for example `/benchmark 1a2b3c4d5e6f`.
2. You read the diff (see the checklist below) and paste the command as a
   comment. To say no, do nothing or close the PR. For final scoring, add
   `final`: `/benchmark 1a2b3c4d5e6f final` (see below).
3. Within 30 seconds the controller reacts to your comment:

   | Reaction | Meaning |
   |---|---|
   | rocket | queued |
   | eyes | that commit is already queued or running |
   | confused | the sha isn't the PR's head any more |
   | thumbs down | you're not an admin or maintainer |

   Runs go one at a time. A queued run starts once the PR's tests pass.
4. The controller checks out `main`, swaps in only the PR's submission folder,
   and runs `bench/cloud-bench.sh`, which:
   - starts the load generators if they aren't already up;
   - wipes the benchmark droplet back to a clean Ubuntu image
     (`bench/do_infra.py bench ensure`);
   - installs and builds the entry, then cuts the droplet off from everything
     except the load generators and controller;
   - runs `bench/find-limit.sh`. The droplet stays up, still cut off, until
     the next run wipes it.
5. The score goes on the PR as a comment and as a `benchmark` commit status.
   Full logs stay on the controller in `/var/lib/load-bear/results/`.

If the PR is closed or gets a new commit while its run is queued or running,
the run is cancelled.

### What to look for before approving

A submission's `install.sh` runs as root on the benchmark droplet, with
internet access, before the lockdown. The droplet is wiped before the next
run and holds no secrets, so the risk isn't to us. It's to the fairness of the
number. Things that should make you stop:

- `install.sh` leaving anything behind that keeps running: a systemd unit, a
  cron job, a background process. Only `start.sh` runs inside the 1 CPU and
  2 GB slice, so a helper started any other way gets the rest of the machine.
- sysctls, kernel parameters, `ulimit` changes outside the entry's own
  process, or CPU pinning.
- Writing outside the entry's own folder, especially to `/opt/load-bear` or
  `/etc/load-bear` (where the harness and the database path live).
- Downloading a prebuilt binary instead of building from source.
- The usual rule checks: `synchronous`, in-memory databases, caching that
  could go stale, anything keyed to the seed data or to k6.

### Final scores

`/benchmark <sha> final` runs the full search once, then `FINAL_RUNS - 1` more
five-minute holds at the level it found (default 3 runs in total), each after
a fresh wipe, and reports the median. These runs go to the front of the
queue so they happen back to back. The result is a separate comment and a
separate `benchmark-final` status, so the provisional score stays visible.

## Setup (once)

### 1. DigitalOcean token

Create a personal access token (API, then Tokens), not an OAuth application.
Choose custom scopes:

- `droplet`: create, read, update, delete
- `firewall`: create, read, update, delete
- `ssh_key`: create, read, update, delete
- `tag`: create, read, delete
- `vpc`: create, read, update, delete
- `project`: create, read, update
- `actions`, `regions`, `sizes`, `image`: read

### 2. GitHub token

Create a fine-grained personal access token limited to this one repository,
with:

- Contents: read
- Issues: read and write (comments, reactions)
- Pull requests: read and write
- Commit statuses: read and write
- Actions: read (to see whether the PR's tests passed)
- Metadata: read (always included)

### 3. Config file

```sh
mkdir -p ~/.config/load-bear
cp infra/controller.env.example ~/.config/load-bear/controller.env
chmod 600 ~/.config/load-bear/controller.env
vi ~/.config/load-bear/controller.env   # add both tokens
```

### 4. Deploy

```sh
bash infra/deploy.sh
```

This creates the project, VPC, tags, firewalls and the controller droplet with
Terraform, then installs the controller as a systemd service. The Terraform
state and the controller's SSH key live in `~/.config/load-bear/`. 

Re-run `deploy.sh` after changing `bench/controller/`, `bench/do_infra.py` or
the config file. Changes to the rest of `bench/` take effect on the next run,
because the controller checks out `main` every time.

If "Load Bear" already exists as a project, run
`CREATE_PROJECT=false bash infra/deploy.sh`.

SSH into the controller is only allowed from the IP you deployed from. If
yours changes, run `deploy.sh` again, or use the droplet console in the
DigitalOcean dashboard.

### 5. GitHub settings

- PRs from forks by first-time contributors don't run workflows until someone
  clicks "Approve and run". Either expect to do that for every new
  participant, or relax it under Settings, Actions, General. A benchmark that
  has been approved waits up to 2 hours for the tests, then gives up.
- While the repo is private, participants need read access to fork it, and
  "Run workflows from fork pull requests" has to be switched on.

## Day to day

On the controller (`ssh root@<controller-ip>`):

```sh
load-bear status                          # what's running and queued
load-bear logs                            # follow the controller log
load-bear enqueue python-stdlib-example   # benchmark an entry that's on main (no PR comment)
```

Results for every run are in `/var/lib/load-bear/results/<job>/`: `summary.txt`,
every k6 log, the entry's server log and the controller's run log.

## Costs and cleanup

- The controller runs all the time.
- Load generators run while there's work and for 10 minutes after
  (`LOADGEN_IDLE_MINUTES`).
- The benchmark droplet runs all the time once the first run has created it.
  Nothing deletes it automatically. After the event, delete it with
  `python3 bench/do_infra.py bench delete` on the controller.
- Once an hour the controller deletes anything from a crashed run that's more
  than 6 hours old.

## Hardware

### One benchmark droplet for everyone

Every entry is measured on the same droplet. That's deliberate. Two `c-2`
droplets can land on hosts with different CPUs (we've seen a Xeon Platinum
8168 and an 8280 in the same region on the same day), and the same commit of
the example scored 9,000, 6,250 and 6,000 users on three separate droplets.
On one droplet the scores are comparable with each other, whichever host it
happens to be.

Before each run the controller wipes it with DigitalOcean's rebuild action.
That reinstalls the Ubuntu image, so nothing from the previous entry
survives, but the droplet stays on the same physical host. It takes about
half a minute.

So don't delete `load-bear-bench` or change `BENCH_SIZE` during the event. A
new droplet is a new host, and scores from before and after can't be
compared. If it does have to be replaced, re-run everything that matters. The
CPU model is printed in each run's log and in the Environment section of the
score comment, so a change shows up.

The benchmark droplet is a `c-2`: 2 dedicated vCPUs and 4 GB. DigitalOcean's
dedicated sizes start there, and dedicated CPUs keep the numbers steady (on
shared CPUs the same code can score very differently from one hour to the
next). The entry is held to 1 CPU and 2 GB (`BENCH_CPUS`, `BENCH_MEMORY`) by
`bench/deploy.sh`, in two layers:

1. After the build, the second vCPU is taken offline. This matters more than
   it looks. A cpuset on its own only confines the entry's processes, and the
   kernel would keep handling network interrupts on the other vCPU. For a
   busy HTTP server that's a big share of the total work, so "one CPU" would
   be worth well over one. With the vCPU offline the droplet really is a
   one-CPU machine: interrupts, sshd, journald and the entry all share it,
   and `nproc` says 1. The two vCPUs are normally hyperthreads of the same
   core, so the one that's left gets the whole core.
2. A systemd slice (`load-bear.slice`) with `AllowedCPUs`, `MemoryMax=2G` and
   `MemorySwapMax=0` holds the entry and Nginx. The memory limit counts the
   entry's heap, the page cache for its database and kernel socket buffers,
   which is what 2 GB of RAM would have to hold on a small machine. Going
   over gets the entry OOM-killed, and it isn't restarted.

`deploy.sh` then checks the running service: its CPU list, that it and Nginx
are inside the slice, and the swap limit. A failed check stops the run. The
line `CPUs online: 0 (budget: 1)` in the run log is the one to look for.
If taking the vCPU offline fails, the run carries on with only the slice and
logs a warning. Scores from such a run aren't comparable with the rest.

The build (`install.sh`, `build.sh`) runs before any of this, with both vCPUs
and all 4 GB.

Use the same settings for every run, practice and final alike, so provisional
scores predict final ones. Re-run the example at the start and end of each
final-scoring session to catch drift.

## Capacity

How long a run takes. Creating the droplet, seeding, installing and building
takes 5 to 8 minutes, more for entries with a slow compile. Each probe is a
reset, a 30 s ramp, a 60 s hold and a few seconds of wind-down: a little
under 2 minutes. The confirm run is about 6.5 minutes.

| Run | Probes | Total |
|---|---|---|
| First run of a PR, entry around 3,000 users | 6 | about 25 minutes |
| First run of a PR, entry around 20,000 users | 10 | about 32 minutes |
| Re-run of a PR whose score hasn't moved much | 4 | about 20 minutes |
| Each extra confirm, when one fails | | 6.5 minutes |

Re-runs are shorter because the controller remembers each PR's last score
and starts the search there. Runs go one at a time, so that's 50 to 70 a day.

If that still isn't enough near the deadline: set `START_VUS` to about what
the example scores; raise `BENCH_PRECISION` (7 to 12 saves a probe, at the
cost of coarser scores); or stop approving every push and benchmark each
team's last commit after the deadline.

What was given up for the speed. Probes hold for one minute, not two, so
they're a bit more optimistic than the five-minute confirm, and a confirm
will fail and step down more often than it used to. Scores are within about
7% of the true limit, not within 250 users. Neither changes what a score
means: it's still a level that passed a five-minute hold.

How many users the load generators can produce. k6 needs about 0.35 MB of RAM
per simulated user, so a 16 GB load generator holds around 40,000 and two
cover the whole search up to `MAX_VUS` (64,000). With one, cap
`BENCH_MAX_VUS` at 40000. When a load generator runs short, k6 slows down or
gets killed and the probe fails, and that looks exactly like the entry
failing, so watch load generator memory and CPU in the first real runs.

Where scores stop. Three separate things cap a score, and it's better to
know which one an entry hit:

| Limit | Value | Applies to |
|---|---|---|
| `MAX_VUS` in `find-limit.sh` | 64,000 users | everyone; the search doesn't go higher |
| `LimitNOFILE` on the service | 65,535 open files | entries serving directly (one socket per user) |
| `worker_connections` in `nginx.conf` | 65,535 | entries behind Nginx |

If entries start reaching 64,000 you'll have a tie at the top, and the rules
don't currently say how to break one. Decide that before it happens (lowest
p99 in the confirm run would be the obvious choice) and tell participants.

There's a token for every one of the 65,535 seeded users, so no two
simulated users share an account at any level the search reaches.

## Before the event

- [x] Run `infra/deploy.sh` and benchmark the example end to end on real
      droplets. Check that the lockdown message appears in the run log.
- [x] Check the run log shows `CPUs online: 0 (budget: 1)`.
- [ ] Put the example's score on the leaderboard and set `START_VUS` from it.
- [ ] Watch load generator memory and CPU during a run near 64,000 users.
- [ ] Do one `final` run of the example and check the three results agree.
      If they don't, the hardware is too noisy to separate close entries at
      this precision.
- [x] Sort out the GitHub settings for fork PRs (Setup, step 5).
- [x] Fill in the dates in the main README.
