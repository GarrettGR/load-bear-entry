# python-stdlib-garrettgr

A copy of the example entry, used to measure the baseline score. Not a real entry.

The reference entry. It passes the whole test suite and makes no attempt to be
fast, so it's the baseline to beat. It's also meant to be read: `server.py` is
one file with no dependencies, and it follows [SPEC.md](../../SPEC.md) section
by section.

| | |
|---|---|
| Language | Python 3.12 (the Ubuntu 24.04 package) |
| Framework | none, just `http.server.ThreadingHTTPServer` |
| SQLite driver | `sqlite3` from the standard library |
| Dependencies | none |
| Serving | behind Nginx (`127.0.0.1:3000`) |

## Running it

From the repo root:

```sh
python3 seed/make_seed.py                            # once
bash test/run.sh submissions/python-stdlib-example   # build, start, test, stop
```

Or by hand, to poke at it with curl:

```sh
cp seed/events.db /tmp/events.db
cd submissions/python-stdlib-example
SQLITE_PATH=/tmp/events.db TOKEN_SECRET=load-bear-secret HOST=127.0.0.1 PORT=3000 bash start.sh
```

## The files

| File | What it does here |
|---|---|
| `install.sh` | Installs `python3` with apt. Yours will probably install a compiler or runtime. |
| `build.sh` | Byte-compiles `server.py`, mostly to catch syntax errors. Yours will fetch dependencies and compile. |
| `start.sh` | `exec python3 -u server.py`. The `exec` matters: the server should be the process the harness started, not a child of a shell. |
| `serving` | Contains `nginx`. Change it to `direct` to listen on port 80 yourself. |
| `.gitignore` | Keeps `__pycache__` out of git. |
| `server.py` | The whole server. |

## How it works

- One thread per connection, and one SQLite connection per thread.
- `PRAGMA journal_mode=WAL`, `synchronous=NORMAL`, `busy_timeout=10000`.
- RSVPs run inside `BEGIN IMMEDIATE`, so the capacity check and the insert
  can't interleave with another RSVP.
- No caching.

## Optimizations

None. If you fork it, a few obvious places to start:

- A thread per connection doesn't scale to thousands of idle keep-alive
  sockets. An event loop fixes that (or keep Nginx in front).
- `GET /events` counts every event's tickets again on every request.
- Every RSVP takes the write lock, even when the event is already full.
- The GIL means it only ever uses about one core. That happens to be all you
  get, but the interpreter overhead per request is still large.

[OPTIMIZING.md](../../OPTIMIZING.md) goes through these in more detail.
