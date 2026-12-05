# Load Bear

How much _load_ can your code _bear_?

Everyone builds the same small event-ticketing API on top of the same SQLite
database, in whatever language they like. We run each entry on identical
hardware and throw simulated users at it until it falls over. The entry that
keeps the most users happy wins.

You don't need to have done performance work before. The example entry is
about 300 lines of plain Python, it's slow on purpose, and
[OPTIMIZING.md](OPTIMIZING.md) walks through where the time goes and what to
try first.

| | |
|---|---|
| Submissions open | December 5th, 2026 @16:00 |
| Deadline | December 6th, 2026 @16,00 |
| Benchmark machine | 1 dedicated vCPU and 2 GB RAM, no swap, Ubuntu 24.04 x86_64 (a CPU-optimized 2 vCPU / 4 GB droplet, artificiallylimited) |
| Load generators | two CPU-optimized 8 vCPU / 16 GB machines on the same private network |
| Questions | open an issue |

Where to look:

| File | What's in it |
|---|---|
| [SPEC.md](SPEC.md) | The API: every endpoint, every error, with curl examples |
| [OPTIMIZING.md](OPTIMIZING.md) | How to measure your entry and ideas for making it faster |
| [submissions/python-stdlib-example](submissions/python-stdlib-example) | A complete, correct, slow entry to copy from |
| [schema.sql](schema.sql) | The database schema (fixed) |

## How it works

```mermaid
flowchart LR
    A["Fork, add your folder"] --> B["Open a PR"]
    B --> C{"CI: tests pass?"}
    C -- "no: fix and push" --> B
    C -- yes --> D["An organizer reads your code and approves a run"]
    D --> E["Benchmark on a fresh machine"]
    E --> F["Score posted on your PR"]
    F -- "push an improvement" --> C
```

During a benchmark your server runs alone on one machine and the simulated
users come from another:

```mermaid
flowchart LR
    subgraph lg ["Load generator"]
        K["k6: thousands of simulated users"]
    end
    subgraph bm ["Benchmark machine (1 CPU, 2 GB for everything in the box)"]
        N["Nginx on :80 (optional)"] --> S["Your server"]
        S --> D[("SQLite file")]
    end
    K -- "HTTP, private network" --> N
```

## Getting started

You need `bash` and `python3` on Linux (WSL works on Windows). On macOS the
servers themselves run fine but `test/run.sh` uses `setsid`, which macOS
doesn't ship, so a Linux VM or container is less trouble. The example's
`install.sh` uses `apt`; skip that line if you aren't on Ubuntu or Debian and
already have Python.

```sh
git clone <this repo> && cd load-bear
python3 seed/make_seed.py                            # builds seed/events.db and seed/tokens.json, about 15 s
sudo bash submissions/python-stdlib-example/install.sh
bash test/run.sh submissions/python-stdlib-example   # should print 112/112
```

`test/run.sh` builds an entry, starts it on a scratch copy of the database,
runs the tests against it and shuts it down. That's the loop you'll live in.

From there:

1. Copy the example to `submissions/<language>-<framework>-<your-github-username>/`,
   or start an empty folder if you'd rather write it from scratch.
2. Get `bash test/run.sh submissions/<your-folder>` to 112/112. If you're
   porting to another language, do this before any optimizing.
   `python3 seed/make_seed.py --small` builds a tiny database in a second or
   two if you only care about correctness for now.
3. Make it fast. Re-run the tests after every change, because the fastest way
   to lose is a quick server that oversells.
4. Open a PR (see [Submitting](#submitting)).

If you have [k6](https://grafana.com/docs/k6/latest/set-up/install-k6/)
installed you can run the real load test against your own machine:

```sh
k6 run -e BASE_URL=http://127.0.0.1:3000 -e VUS=500 -e DURATION=1m bench/load.js
```

Your laptop isn't the benchmark machine, so treat the number as "better or
worse than before", not as a score. [OPTIMIZING.md](OPTIMIZING.md) has more
on measuring.

## The API

It's a cut-down event platform: browse events, look at one, RSVP, cancel, see
your tickets. [SPEC.md](SPEC.md) has the exact JSON and every error message,
plus a curl walk-through you can paste into a terminal.

| Request | What it does |
|---|---|
| `GET /healthz` | Checks the database |
| `GET /events?limit=&city=&after=` | Upcoming events by start time, a page at a time, optionally for one city |
| `GET /events/:id` | One event and the last 5 people who got tickets |
| `POST /events` (auth) | Host an event |
| `PUT /events/:id/rsvp` (auth) | Get a ticket, or `409` if it's sold out |
| `DELETE /events/:id/rsvp` (auth) | Give your ticket back |
| `GET /me/tickets` (auth) | Your next 50 events |

Authenticated requests carry `Authorization: Bearer <uid>.<exp>.<hmac-sha256-hex>`.
It's a home-made token, not a JWT, and checking one takes about ten lines in
any language. There's no login endpoint: the seed script writes ready-made
tokens to `seed/tokens.json`.

The seed database has 65,535 users, 30,000 events in 16 cities and about 2.1
million tickets. Roughly 15% of events are already full.

Two things make this harder than it looks:

1. You can't oversell. When hundreds of people RSVP to the same event at once,
   the ticket count still can't go over capacity.
2. You can't serve stale data. Every event you return includes how many
   people are attending, and that number has to be right as of this request.
   Caching is allowed, but every response has to reflect every write you've
   already acknowledged.

## Rules

Stack
- Any language, framework and SQLite driver.
- The database is the SQLite file at `$SQLITE_PATH`, opened in-process. No other
  databases, no Redis or memcached, no response caching in Nginx.
- The schema is fixed: no new tables, columns, indexes, triggers or views.
  Connection-level pragmas (`cache_size`, `mmap_size`, `temp_store` and so on)
  are up to you.

Correctness
- Pass `test/test.py` completely.
- No overselling, no stale reads, and durable writes: WAL with
  `synchronous=NORMAL` or stronger. No `synchronous=OFF` and no in-memory
  database. Group commit is fine. Details are in
  [SPEC.md](SPEC.md#correctness-rules-that-matter-under-load).
- Check every token's signature and expiry on every authenticated request.

Fair play
- No hard-coded or precomputed responses, no special cases for the seed data,
  and no detecting the test suite or the load test.
- The judges read the code. Something that follows the letter of the rules but
  not the spirit can be disqualified. If you aren't sure whether a trick is
  allowed, open an issue and ask before you build on it.

Environment
- The benchmark machine runs Ubuntu 24.04 x86_64 and nothing else.
- Nginx is optional. Either listen on `127.0.0.1:3000` behind
  [bench/nginx.conf](bench/nginx.conf), or listen on `0.0.0.0:80` yourself.
  Serving directly means you handle tens of thousands of keep-alive
  connections.
- Your service (and Nginx, if you use it) gets one CPU core and 2 GB of RAM
  with no swap. The droplet has two vCPUs and 4 GB, so we switch the second
  CPU off before your server starts and cap memory with a systemd slice. Your
  code sees a one-CPU machine, but tools that read total memory will report
  4 GB, so don't size anything from that. The 2 GB covers everything: your
  process, Nginx, the page cache for the database and the kernel's socket
  buffers. Going over it gets you killed.
- Don't tune the machine: no sysctls, kernel parameters or CPU pinning.
  Anything inside your own process is fine (threads, workers, event loops,
  allocators). Your service runs with `LimitNOFILE=65535`.

Build
- Your `install.sh` and `build.sh` build everything from source on the machine.
  Pin your dependencies, and don't commit binaries or build output.
- The machine has internet access while it installs and builds, and none
  during the benchmark.
- `GET /healthz` has to return `200` within 60 seconds of `start.sh` starting.

## Submitting

1. Fork the repo and make a branch.
2. Add one folder, `submissions/<language>-<framework>-<github-username>/`, all
   lowercase (for example `submissions/rust-axum-octocat/`). It needs:

   | File | What it's for |
   |------|---------|
   | `install.sh` | Runs once as root on a clean Ubuntu 24.04. Install toolchains and packages here. |
   | `build.sh` | Runs as a normal user in your folder. Fetch pinned dependencies and compile. |
   | `start.sh` | Runs the server in the foreground, configured only by `SQLITE_PATH`, `TOKEN_SECRET`, `HOST` and `PORT`. |
   | `README.md` | Language, framework, driver and versions, whether you use Nginx, and what you optimized. |
   | `serving` | Optional. The word `nginx` (the default) or `direct`. |
   | `.gitignore` | Keeps build output out of git. |

   [`submissions/python-stdlib-example/`](submissions/python-stdlib-example)
   has all of these.
3. Make sure `bash test/run.sh submissions/<your-folder>` passes.
4. Open a pull request against `main` that only touches your folder. CI runs
   your `install.sh` and the test suite on Ubuntu 24.04.
5. Once CI passes, an organizer reads your code and approves a benchmark run.
   The score shows up as a comment on your PR, with charts of where your CPU
   and memory went. Runs go one at a time and take 20 to 30 minutes each, so
   there can be a queue.
6. Keep going. Every new push needs a new approval, and pushing while a run
   is in progress cancels it. Scores during the contest are provisional; see
   Scoring.

You can enter more than once (say, in two languages) with a separate folder
and PR for each, and you can keep pushing until the deadline. Submissions are
MIT-licensed.

## Scoring

Your score is the most simulated users your server holds for five minutes
with:

- p95 latency under 500 ms (95 of every 100 requests finish faster than that),
- p99 latency under 1 s,
- fewer than 1% failed requests. A `409 event is full` is a correct answer,
  not a failure. A timeout, a dropped connection or a `500` is.

Entries are benchmarked with k6 ([bench/load.js](bench/load.js)) running on
separate machines. Every run starts the same way: the database is put back to
the seed, your server is restarted from cold, and the users arrive gradually
over a ramp-up. Then the load is held steady, and only requests sent during
the hold are judged. Nothing carries over from one run to the next, including
whatever you had in memory.

Finding your score takes two kinds of run:

1. Probes: a 30-second ramp and a one-minute hold. We start at 1,000 users
   (or at your previous score, if this PR has one) and go up until a probe
   fails, then narrow it down between the last pass and the first fail until
   they're within about 7% of each other.
2. The confirm run: a one-minute ramp and a five-minute hold at the level the
   probes found. If it fails, we drop by about 7% and try again. The level
   that passes is your score.

A first run might go like this:

```
probe     1000 users   pass
probe     2000 users   pass
probe     4000 users   fail      somewhere between 2000 and 4000
probe     3000 users   pass
probe     3500 users   fail
probe     3250 users   fail      close enough
confirm   3000 users   pass      five minutes: score is 3000
```

Scores are only as fine as that narrowing, so two entries a few percent
apart can get the same number. The search goes no higher than 64,000 users 
(unless submissions go higher than that, at which point the max will be raised
to 250,000 users).

CPU utilizaion and memory usage will be the tie-breakers between submissions
that host the name number of users.

Scores during the contest come from a single run and are provisional. After
the deadline, each entry's final commit gets three runs, each on a fresh
machine: the full search above, then two more confirm runs at the level it
found (stepping down if they fail). The final score is the median of the
three.

### What a simulated user does

Each user loops forever, pausing between steps the way a person would:

```mermaid
flowchart TD
    A["Open the calendar: GET /events<br/>(30% of the time, for one city)"] --> B{"35%"}
    B -- yes --> C["Scroll to the next page:<br/>GET /events?after=..."]
    B -- no --> D
    C --> D["Open one event from the page:<br/>GET /events/:id"]
    D --> E{"then"}
    E -- "15%" --> F["RSVP to it:<br/>PUT /events/:id/rsvp"]
    E -- "4%" --> G["Cancel one of my tickets:<br/>DELETE /events/:id/rsvp"]
    E -- "81%" --> H
    F --> H{"10%"}
    G --> H
    H -- yes --> I["GET /me/tickets"]
    H -- no --> J
    I --> J{"1%"}
    J -- yes --> K["Host an event: POST /events"]
    J -- no --> L["Wait 5 to 15 s, start again"]
    K --> L
```

There are a few seconds of thinking between each step, so one user makes a
request about every 8 seconds. 1,000 users is roughly 120 requests per second,
and more than nine in ten of those are reads.

Things worth noticing about that loop:

- Everyone starts at the top of the calendar. A handful of pages and the
  events on them get nearly all of the traffic.
- Those same events get nearly all of the RSVPs, so they sell out quickly and
  then stay contested: one cancellation frees one seat and a crowd goes for it.
- Each user keeps its connection open between requests. Thousands of users
  means thousands of open, mostly idle connections.
- The writes are few, but each one changes an attendance count that the reads
  right behind it have to show.

## Leaderboard

| # | Submission | Language / framework | Serving | Users |
|---|-----------|----------------------|---------|------:|
| | [python-stdlib-example](submissions/python-stdlib-example) | Python / http.server | Nginx | TBD (baseline) |

## What's in the repo

```
SPEC.md              the API
OPTIMIZING.md        measuring, and ideas for going faster
schema.sql           the fixed schema
seed/make_seed.py    builds the seed database and tokens (same output every time)
test/                correctness tests, and run.sh to build, start and test an entry
submissions/         one folder per entry
bench/load.js        the k6 load test
bench/find-limit.sh  the probe and confirm runs that produce a score
bench/               everything else the organizers use to run benchmarks (see bench/README.md)
infra/               the DigitalOcean setup behind it (see infra/README.md)
```

## FAQ

**I've never done anything like this. Where do I start?** Run the example,
read `server.py` top to bottom (it's short), then read
[OPTIMIZING.md](OPTIMIZING.md). Porting the example to a language you like and
getting the tests green is a perfectly good first day.

**Which language should I use?** The one you can debug at 2 am. A careful
entry in a slower language will beat a sloppy one in a fast language, because
most of the gains are in how you use SQLite and how much work you do per
request.

**Can I cache?** Yes, inside your process, as long as nothing you return is
ever stale, across all your workers. If you can't show that, don't cache.
[OPTIMIZING.md](OPTIMIZING.md) has a section on how this goes wrong.

**Can I batch writes?** Yes. Each request just has to wait for its write to be
committed before it gets a response.

**Can I run several processes?** Yes. SQLite in WAL mode allows many readers
and one writer. How you coordinate them is up to you, and remember they share
one core.

**Can I use an ORM, or a framework that isn't on some list?** Yes. There's no
list.

**Should I use Nginx or serve directly?** Start behind Nginx, which is the
default: Nginx holds the users' connections and talks to you over a small
pool of its own. Going direct saves the CPU that Nginx uses, but then holding 
all those connections is your problem.

**My tests pass locally but a few fail now and then.** That's usually a real
race in your code, most often in the concurrency tests at the end. Run the
suite several times in a row before you push.

**The spec and the tests disagree.** The tests are right. Please open an issue
so we can fix the spec.

**CI fails but it works on my machine.** CI is a stock `ubuntu-24.04` GitHub
runner. `test/run.sh` prints the end of your server's log when something
fails, so the job log is the place to look. The usual cause is something
installed on your machine that `install.sh` forgot.
