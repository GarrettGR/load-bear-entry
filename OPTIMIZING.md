# Making it faster

Notes for people who haven't done much performance work. None of this is
required reading, and none of it is the answer: nobody has found the best
design for this problem yet, which is the point of the contest. Everything
here is allowed by the rules unless it says otherwise.

The numbers below were measured on a laptop against the seed database with
everything already in memory. They'll be different on the benchmark machine.
Use them for proportions, not absolutes.

- [Measure first](#measure-first)
- [How much time you have per request](#how-much-time-you-have-per-request)
- [Where the example spends its time](#where-the-example-spends-its-time)
- [Ideas, roughly in the order we'd try them](#ideas-roughly-in-the-order-wed-try-them)
- [Caching without lying](#caching-without-lying)
- [Why the average doesn't matter](#why-the-average-doesnt-matter)
- [Things that won't help or aren't allowed](#things-that-wont-help-or-arent-allowed)
- [Before you push](#before-you-push)

## Measure first

Guessing at what's slow is how you spend a day speeding up something that
took 2% of the time. Get a number, change one thing, get the number again.

Run the real load test locally with
[k6](https://grafana.com/docs/k6/latest/set-up/install-k6/). Start your server
on a scratch copy of the database (the same way the curl tour in
[SPEC.md](SPEC.md#a-quick-tour-with-curl) does), then:

```sh
k6 run -e BASE_URL=http://127.0.0.1:3000 -e VUS=2000 -e DURATION=2m bench/load.js
```

At the end k6 prints `http_req_duration` with p95 and p99, and
`http_req_failed`. Those are the three numbers your score is judged on. They cover the
hold only, not the ramp-up before it, the same as in a real benchmark. Raise
`VUS` until one of them fails; that's roughly your limit on this machine.
Copy a fresh `seed/events.db` between runs, since the load test writes to it.

Two things make local numbers more honest:

- Your laptop has more than one core and the benchmark gives you one. On
  Linux, `taskset -c 0 bash start.sh` holds your server to a single core.
- k6 competes with your server for CPU when both are on the same machine.
  Pin it somewhere else (`taskset -c 2,3 k6 run ...`).

While it runs, watch `top` or `htop`. If your server sits at 100% of its core,
you're CPU-bound and need to do less work per request. If it's well under
100% and requests are still slow, something is waiting: on a lock, on a
thread pool, on the disk. Those are different problems with different fixes,
so find out which one you have.

Then use a profiler. Every language has one (`py-spy`, `perf`, `pprof`,
`async-profiler`, `cargo flamegraph`, `node --prof`, and so on). A flame graph
from thirty seconds under load tells you more than an afternoon of reading
your own code.

## How much time you have per request

A simulated user sends a request about every 8 seconds, so 1,000 users is
about 120 requests per second. You have one core, which is one second of CPU
time per second, to split between all of them. That includes Nginx if you use
it, and the kernel's work to move bytes in and out.

| Users | Requests per second | CPU time per request, total |
|------:|--------------------:|----------------------------:|
| 1,000 | 120 | 8 ms |
| 5,000 | 600 | 1.6 ms |
| 20,000 | 2,400 | 400 µs |
| 50,000 | 6,000 | 160 µs |

That last column is the whole game. To double your score, halve what a
request costs.

## Where the example spends its time

Running the reference SQL from Python's `sqlite3`, per call:

| Step | Time |
|---|---:|
| `GET /events` query, 20 events | 70 µs |
| the same query without the `count(*)` per event | 22 µs |
| `GET /events/:id` recent attendees query | 4 µs |
| `GET /me/tickets` query (a user has about 30 tickets) | 450 µs |
| counting tickets for one 250-seat event | 12 µs |
| verifying a token (one HMAC-SHA256) | 1 µs |
| turning a page of 20 events into JSON (Python) | 20 µs |

A few things fall out of that:

- The queries are fast. The example doesn't top out where it does because of
  SQLite. It tops out because of everything around it: a thread per
  connection, Python's HTTP parsing, the interpreter. In a slow runtime the
  first big win is the server itself, not the SQL.
- Once the server is quick, counting tickets is most of what's left. Two
  thirds of the calendar query is the 20 little `count(*)` subqueries, and
  the cost grows with how many people are attending.
- `GET /me/tickets` is only about 4% of requests but costs as much as six
  calendar pages, for the same reason: it counts attendees for each of the
  30-odd events the user holds a ticket to, and sorts them.
- Token checking is a rounding error. Don't spend time there.

### The 40 ms that isn't work

Add those timings up and a request to the example should take well under a
millisecond. In benchmark runs its median latency was about 42 ms, and it was
42 ms at every load level, from a handful of users up to its limit. Latency
that doesn't move with load isn't the server being busy. It's the server
waiting for something.

Here it's a well-known bad interaction between two TCP features. Python's
`http.server` sends each response as two writes: the headers, then the body.

```mermaid
sequenceDiagram
    participant C as Client (or Nginx)
    participant S as Example server
    C->>S: GET /events/3
    S->>C: write 1: headers
    Note over S: write 2 (the body) is ready, but Nagle's<br/>algorithm holds a small packet back<br/>until the previous one is acknowledged
    Note over C: delayed ACK: wait up to 40 ms in case<br/>there's a reply to attach the ACK to
    C-->>S: ACK, about 40 ms later
    S->>C: write 2: body
```

Each side is waiting for the other, and the request sits there until the
client's delayed-ACK timer (40 ms on Linux) runs out. It happens on loopback
too, so having Nginx in front doesn't hide it.

You can see it with one connection and no load at all. Timing `GET /events/3`
over a keep-alive connection on a laptop:

| | Median |
|---|---:|
| the example as it is | 42.9 ms |
| the same code with `TCP_NODELAY` set on the socket | 0.09 ms |

So nearly all of the example's latency is this stall and not real work.
There are two ways out, and either one is a few lines:

- Send the whole response in one write. Build the headers and body into a
  single buffer, or use a buffered writer and flush once at the end. This is
  the better fix, because it's also one system call and one packet instead of
  two.
- Set `TCP_NODELAY` on accepted sockets, which turns Nagle's algorithm off.
  In `http.server` that's `disable_nagle_algorithm = True` on the handler
  class.

Most frameworks already do one or both, so you may never meet this. But if
you write your own HTTP layer, or your latency is suspiciously flat at around
40 ms, this is the first thing to check. It won't raise the example's score
much on its own, since 42 ms is far inside the 500 ms limit and the CPU work
per request is unchanged. It does mean that when you compare your server
against the baseline, most of the baseline's latency isn't a real cost.

## Ideas, roughly in the order we'd try them

### 1. A server that can hold a lot of connections

Every simulated user keeps one connection open and uses it once every several
seconds. A thread (or worse, a process) per connection spends most of its
effort on connections that are doing nothing. Event loops and async runtimes
exist for this: Go's net/http, Tokio, libuv/Node, asyncio with uvloop, Netty,
and so on.

Behind Nginx you're shielded from this, since Nginx holds the idle
connections and only passes you active requests. That's why it's the default.
But Nginx isn't free: it runs on your core.

### 2. Use SQLite the way it wants to be used

- Open connections once at startup and keep them. Don't open one per request.
- Prepare each statement once and reuse it. Parsing and planning SQL on every
  request can cost more than running it.
- Set your pragmas on every connection: `journal_mode=WAL`,
  `synchronous=NORMAL`, and a `busy_timeout` so a locked database waits
  instead of failing. Then look at `cache_size`, `mmap_size` and
  `temp_store`. The database is about 158 MB and you have 2 GB, so there's no
  reason for a read to touch the disk after warm-up.
- WAL mode means readers don't block the writer and the writer doesn't block
  readers. But there is only ever one writer at a time, for the whole file.

Because of that last point, lots of threads all trying to write just queue up
on SQLite's lock, and waiting on a lock by retrying is the slow way to queue.
A common design is one dedicated writer and several readers:

```mermaid
flowchart LR
    R["requests"] --> H["HTTP handlers"]
    H -- "reads" --> P["read connections<br/>(one per worker)"]
    H -- "writes" --> Q["queue"]
    Q --> W["one writer connection"]
    P --> DB[("events.db (WAL)")]
    W --> DB
```

With a single writer you also get the option of group commit: take whatever
is in the queue, run it all in one transaction, commit once, then answer
everyone. Whether it helps depends on your setup (with `synchronous=NORMAL`
a commit in WAL mode is already cheap), so measure it.

### 3. Hold the write lock for as little as possible

The example opens a write transaction for every RSVP, including the ones
that end in `409` or `200` and never write anything. Under load that's most
of them, because the popular events fill up early in a run and stay full.

A plain read can tell you that an event is full, or that the user already has
a ticket, and both answers are correct as of that read. Only when there
appears to be a seat do you need the write lock, and then you check again
inside it, because someone may have taken the seat in between. Skipping that
second check is how you oversell.

### 4. Stop counting

`attending` appears on every event in every response, and the schema has no
column to keep it in. You aren't allowed to add one. So either you count rows
every time, or you keep the counts yourself in memory, loaded from the
database when you start and adjusted whenever you commit an RSVP or a
cancellation.

This is the most valuable thing on the list and the easiest to get wrong. See
[Caching without lying](#caching-without-lying) before you try it. Remember
too that your server is restarted before every benchmark run and has to
answer `/healthz` within 60 seconds, so whatever you load at startup has to
be quick.

### 5. Do less work per response

- Select only the columns you need and write the JSON yourself rather than
  building maps and handing them to a general-purpose serializer. The shape
  never changes.
- Don't parse what you don't need. Most requests are `GET`s with no body and
  at most three query parameters.
- Reuse buffers. Allocating and freeing on every request shows up as garbage
  collection pauses, and those land in your p99.

### 6. Notice what the traffic looks like

Read the loop in [the README](README.md#what-a-simulated-user-does) again.
Every user starts at the top of the calendar. With 16 cities, that's 17
different first pages, and most requests are for one of them or for an event
listed on one. The same few hundred events get nearly every RSVP.

If you're going to cache whole responses, those are the ones. If you're
going to make one query plan perfect, it's the first page.

### 7. Then the smaller things

- Serving directly instead of through Nginx removes a hop and gives you
  Nginx's share of the core. You take on tens of thousands of open sockets
  and a limit of 65,535 file descriptors.
- Several worker processes can help a runtime that has a global lock, but
  they share one core, so they only help if you were wasting it before. They
  also make caching much harder (next section).
- The WAL file grows until it's checkpointed. A checkpoint that lands at the
  wrong moment, or one that can't finish because a reader has been holding a
  transaction open, shows up as a latency spike. `wal_autocheckpoint` is
  yours to tune.
- Know your memory. Going over 2 GB kills your server, and that budget
  includes Nginx. A cache with no size limit is a crash that takes four
  minutes to arrive.

## Caching without lying

The rule is that a response has to reflect every write that was acknowledged
before the request arrived. Not "within a second". The test suite reads, then
writes, then reads the same URL again, and expects the new answer.

Here's the simplest way to break it, with two worker processes that each keep
their own cache:

```mermaid
sequenceDiagram
    participant A as User A
    participant W1 as Worker 1
    participant W2 as Worker 2
    participant DB as SQLite
    A->>W2: GET /events/7
    W2->>DB: read
    W2-->>A: attending: 9 (and W2 caches it)
    A->>W1: PUT /events/7/rsvp
    W1->>DB: insert ticket, commit
    W1-->>A: 201 created
    Note over W1: W1 clears its own cache.<br/>W2 doesn't know anything happened.
    A->>W2: GET /events/7
    W2-->>A: attending: 9, from cache. Stale.
```

Things that keep you out of trouble:

- One process is far easier to get right than several. If every write and
  every cache live in the same process, you can update or clear the cache as
  part of the write, before you send the response.
- Change the cache after the commit succeeds and before you respond. If you
  update it first and the commit then fails, you've shown people a ticket
  that doesn't exist.
- Work out everything a write touches. An RSVP changes the event's detail
  page, every calendar page that event appears on (for every `limit`, `city`
  and `after`), and the `/me/tickets` of everyone holding a ticket to it,
  since each of those includes the attendance count. Caching a count per
  event and assembling responses from it is much easier to keep right than
  caching whole responses.
- A new event can land in the middle of any calendar page.
- If you do run several processes, they need a way to find out about each
  other's writes on every request, not eventually. SQLite's
  `PRAGMA data_version` is worth reading about.
- A time limit on cache entries doesn't make them correct. A one-second TTL
  is one second of stale reads.

If you can't explain in your README why your cache can never be stale, the
judges will assume it can be.

## Why the average doesn't matter

You're scored on p95 and p99: the slowest 5% and 1% of requests. An entry
with a 3 ms average and a 1.2 s p99 fails. Most of the work past the first
few optimizations is about the slow tail rather than the typical request.

What usually causes it:

- Running out of CPU. Below 100% of your core, requests are served as they
  arrive. At 100%, they queue, and the queue grows for as long as the load
  stays. Latency doesn't degrade gently. It falls off a cliff, which is why a
  server that's fine at 4,000 users can be hopeless at 4,500.
- Waiting for the write lock behind a slow transaction.
- A fixed-size thread or connection pool with everything checked out.
- Garbage collection pauses.
- WAL checkpoints.
- One expensive endpoint (`/me/tickets`, say) hogging the core while cheap
  requests wait behind it.

The 1% error budget is there for bad luck. Don't plan to spend it: a server
that starts refusing requests is usually a few hundred users from falling
over completely.

## Things that won't help or aren't allowed

- Skipping token verification for tokens you've seen before. Not allowed, and
  at a microsecond per check it wouldn't matter.
- `synchronous=OFF`, an in-memory database, or answering before the commit.
  Not allowed.
- Adding an index or a counter column. The schema is fixed.
- Response caching in Nginx, or any cache outside your process. Not allowed.
- Tuning sysctls or pinning CPUs on the benchmark machine. Not allowed, and
  you already have exactly one core.
- More threads than you need. With one core, threads beyond the few that are
  actually busy only add switching.
- Hard-coding anything about the seed data. The judges read the code.

## Before you push

- `bash test/run.sh submissions/<your-folder>` passes, several times in a
  row. Races don't show up every time.
- You ran the load test for a couple of minutes and memory use levelled off.
- It starts from a cold boot and answers `/healthz` in well under 60 seconds.
- Your README says what you did and why any caching is safe.
