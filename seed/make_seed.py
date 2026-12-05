#!/usr/bin/env python3
"""Build the benchmark database (seed/events.db) and bearer tokens (seed/tokens.json).

Deterministic: the same script always produces the same data.
Needs only Python 3.9+ (standard library).

    python3 seed/make_seed.py            # full size (what the benchmark uses)
    python3 seed/make_seed.py --small    # tiny DB for quick local hacking
    python3 seed/make_seed.py --tokens-only   # just tokens.json (load generators)
"""
import argparse
import hashlib
import hmac
import json
import os
import random
import sqlite3
import sys
import time
from datetime import datetime, timedelta, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)

ADJECTIVES = """amber brave calm clever cosmic crisp daring eager fancy fuzzy gentle
golden happy hidden jolly keen lively lucky mellow merry misty noble odd plucky
proud quick quiet rapid rusty shy silent sleepy snowy solar spicy steady stormy
sunny swift tidy tiny vivid wild witty young zesty""".split()
ANIMALS = """otter heron lynx badger falcon gecko ibis koala lemur marten newt
ocelot panda quokka raven seal tapir urchin vole walrus yak zebra bison crane
dingo egret ferret gopher hare jackal kiwi llama moose narwhal orca puffin
salmon stoat toad viper wombat""".split()
CITIES = [  # (slug, weight)
    ("newark", 8), ("new-york", 10), ("jersey-city", 4), ("philadelphia", 5),
    ("boston", 5), ("chicago", 6), ("austin", 4), ("seattle", 4),
    ("denver", 3), ("atlanta", 3), ("toronto", 4), ("london", 6),
    ("berlin", 4), ("tokyo", 5), ("sao-paulo", 3), ("lagos", 2),
]
TOPICS = """Rust Go Python Zig Elixir Haskell Kotlin Swift TypeScript C++ SQLite
Postgres Kubernetes Linux NixOS WebAssembly GPU FPGA HPC CTF Security Robotics
Compilers Databases Distributed-Systems Machine-Learning Game-Dev Open-Source
Startups Design Accessibility Embedded Networking""".split()
KINDS = ["meetup", "workshop", "hack night", "lightning talks", "study group",
         "office hours", "panel", "social", "reading group", "build day"]
CAPACITIES = [(20, 25), (50, 25), (100, 20), (150, 12), (250, 10), (500, 6), (1000, 2)]

TOKEN_EXP = 4102444800  # 2100-01-01T00:00:00Z


def iso_ms(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M:%S.") + f"{dt.microsecond // 1000:03d}Z"


def make_token(secret: str, uid: int, exp: int = TOKEN_EXP) -> str:
    msg = f"{uid}.{exp}"
    sig = hmac.new(secret.encode(), msg.encode(), hashlib.sha256).hexdigest()
    return f"{msg}.{sig}"


def make_handles(rng, n):
    # Users are generated first, so this consumes the RNG identically in both modes.
    handles, seen = [], set()
    for _ in range(n):
        while True:
            h = f"{rng.choice(ADJECTIVES)}-{rng.choice(ANIMALS)}-{rng.randint(1, 9999)}"
            if h not in seen:
                seen.add(h)
                break
        handles.append(h)
    return handles


def write_tokens(args, handles):
    tokens = [{"uid": uid, "handle": handles[uid - 1], "token": make_token(args.secret, uid)}
              for uid in range(1, args.token_users + 1)]
    with open(args.tokens, "w") as f:
        json.dump(tokens, f)
    print(f"wrote {args.tokens}: {len(tokens)} tokens")


def weighted(rng, pairs):
    values, weights = zip(*pairs)
    return rng.choices(values, weights=weights, k=1)[0]


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--users", type=int, default=65_535)
    ap.add_argument("--events", type=int, default=30_000)
    ap.add_argument("--token-users", type=int, default=65_535,
                    help="mint tokens for users 1..N (the load test goes up to 64,000 simulated users)")
    ap.add_argument("--small", action="store_true", help="2k users / 1k events, for local hacking")
    ap.add_argument("--tokens-only", action="store_true", help="only write tokens.json (no database)")
    ap.add_argument("--out", default=os.path.join(HERE, "events.db"))
    ap.add_argument("--tokens", default=os.path.join(HERE, "tokens.json"))
    ap.add_argument("--secret", default=os.environ.get("TOKEN_SECRET", "load-bear-secret"))
    args = ap.parse_args()
    if args.small:
        args.users, args.events, args.token_users = 2_000, 1_000, 2_000
    args.token_users = min(args.token_users, args.users)

    t0 = time.time()
    rng = random.Random(20261205)
    if args.tokens_only:
        write_tokens(args, make_handles(rng, args.users))
        return 0
    tmp = args.out + ".tmp"
    for p in (tmp, tmp + "-wal", tmp + "-shm"):
        if os.path.exists(p):
            os.remove(p)

    db = sqlite3.connect(tmp, isolation_level=None)
    with open(os.path.join(ROOT, "schema.sql")) as f:
        db.executescript(f.read())
    db.execute("PRAGMA synchronous = OFF")  # seeding only; submissions may NOT do this
    db.execute("BEGIN")

    # ---- users -------------------------------------------------------------
    base = datetime(2025, 1, 1, tzinfo=timezone.utc)
    handles = make_handles(rng, args.users)
    db.executemany(
        "INSERT INTO users (id, handle, created_at) VALUES (?, ?, ?)",
        ((i + 1, h, iso_ms(base + timedelta(seconds=i * 300))) for i, h in enumerate(handles)),
    )

    # ---- events ------------------------------------------------------------
    start_lo = datetime(2027, 1, 1, tzinfo=timezone.utc)
    quarter_hours = int((datetime(2029, 1, 1, tzinfo=timezone.utc) - start_lo).total_seconds() // 900)
    events = []
    for eid in range(1, args.events + 1):
        title = f"{rng.choice(TOPICS).replace('-', ' ')} {rng.choice(KINDS)} #{rng.randint(1, 99)}"
        starts = start_lo + timedelta(seconds=900 * rng.randrange(quarter_hours))
        cap = weighted(rng, CAPACITIES)
        events.append((eid, rng.randint(1, args.users), title, weighted(rng, CITIES),
                       iso_ms(starts), cap, iso_ms(base + timedelta(seconds=eid * 700))))
    db.executemany(
        "INSERT INTO events (id, host_id, title, city, starts_at, capacity, created_at) VALUES (?,?,?,?,?,?,?)",
        events,
    )

    # ---- tickets -----------------------------------------------------------
    # NOTE: ~15% of events sold out & remaining 0-95% full
    ticket_time = datetime(2026, 1, 1, tzinfo=timezone.utc)
    population = range(1, args.users + 1)
    n_tickets = 0
    batch = []
    for (eid, _host, _t, _c, _s, cap, _ca) in events:
        fill = cap if rng.random() < 0.15 else int(cap * rng.random() * 0.95)
        for uid in rng.sample(population, min(fill, args.users)):
            ticket_time += timedelta(milliseconds=rng.randint(1, 2000))
            batch.append((uid, eid, iso_ms(ticket_time)))
        if len(batch) > 50_000:
            db.executemany("INSERT INTO tickets (user_id, event_id, created_at) VALUES (?,?,?)", batch)
            n_tickets += len(batch)
            batch.clear()
    db.executemany("INSERT INTO tickets (user_id, event_id, created_at) VALUES (?,?,?)", batch)
    n_tickets += len(batch)

    db.execute("COMMIT")
    db.execute("ANALYZE")
    db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    db.close()
    os.replace(tmp, args.out)
    for p in (tmp + "-wal", tmp + "-shm"):
        if os.path.exists(p):
            os.remove(p)

    write_tokens(args, handles)

    size_mb = os.path.getsize(args.out) / 1e6
    print(f"wrote {args.out}: {args.users} users, {args.events} events, {n_tickets} tickets "
          f"({size_mb:.0f} MB) in {time.time() - t0:.1f}s")
    return 0


if __name__ == "__main__":
    sys.exit(main())
