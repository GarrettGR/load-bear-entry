#!/usr/bin/env python3
"""Correctness suite for the Load Bear.

Runs against a live server AND reads the same SQLite file (read-only) as
an oracle, so expected answers are computed from the real data.

    python3 test/test.py --base-url http://127.0.0.1:3000 --db /tmp/run/events.db

Use test/run.sh to build + start a submission on a fresh DB and run this.
Standard library only. Exit code 0 = every check passed.
"""
import argparse
import hashlib
import hmac
import http.client
import json
import os
import sqlite3
import sys
import threading
import time
import traceback
from urllib.parse import urlsplit

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)

EVENT_KEYS = {"id", "title", "city", "starts_at", "capacity", "attending", "seats_left", "host"}
DETAIL_KEYS = EVENT_KEYS | {"recent_attendees"}
FAR_FUTURE = 4102444800


class Resp:
    def __init__(self, status, headers, raw):
        self.status, self.headers, self.raw = status, headers, raw
        try:
            self.json = json.loads(raw) if raw else None
        except ValueError:
            self.json = "<<not json>>"

    def __repr__(self):
        return f"<{self.status} {self.raw[:300]!r}>"


class Client:
    def __init__(self, base_url, timeout=15):
        u = urlsplit(base_url)
        self.host, self.port, self.timeout = u.hostname, u.port or 80, timeout

    def conn(self):
        return http.client.HTTPConnection(self.host, self.port, timeout=self.timeout)

    def request(self, method, path, body=None, token=None, headers=None, conn=None, raw_body=None):
        h = dict(headers or {})
        if token is not None:
            h["Authorization"] = f"Bearer {token}"
        data = raw_body
        if body is not None:
            data = json.dumps(body).encode()
        if data is not None:
            h.setdefault("Content-Type", "application/json")
        own = conn is None
        c = conn or self.conn()
        try:
            c.request(method, path, body=data, headers=h)
            r = c.getresponse()
            return Resp(r.status, {k.lower(): v for k, v in r.getheaders()}, r.read())
        finally:
            if own:
                c.close()


def sign(secret, uid, exp=FAR_FUTURE):
    msg = f"{uid}.{exp}"
    return f"{msg}.{hmac.new(secret.encode(), msg.encode(), hashlib.sha256).hexdigest()}"


class Suite:
    def __init__(self, args):
        self.c = Client(args.base_url)
        self.db = sqlite3.connect(f"file:{args.db}?mode=ro", uri=True, isolation_level=None)
        self.db.execute("PRAGMA busy_timeout = 10000")
        self.secret = args.secret
        self.passed, self.failed = 0, []
        self.only = args.only

    def check(self, name, fn):
        if self.only and self.only not in name:
            return
        try:
            fn()
        except AssertionError as e:
            self.failed.append(name)
            print(f"  FAIL  {name}\n        {e}")
        except Exception as e:  # noqa: BLE001
            self.failed.append(name)
            print(f"  FAIL  {name}\n        {type(e).__name__}: {e}")
            if os.environ.get("TEST_DEBUG"):
                traceback.print_exc()
        else:
            self.passed += 1
            print(f"  ok    {name}")

    @staticmethod
    def expect(r, status, body=None):
        assert r.status == status, f"expected {status}, got {r!r}"
        ct = r.headers.get("content-type", "")
        assert ct.split(";")[0].strip().lower() == "application/json", f"bad Content-Type {ct!r}"
        assert r.json != "<<not json>>", f"body is not JSON: {r.raw[:200]!r}"
        if body is not None:
            assert r.json == body, f"\n        expected {json.dumps(body)[:600]}\n        got      {json.dumps(r.json)[:600]}"
        return r.json

    def err(self, r, status, message):
        self.expect(r, status, {"error": message})

    def tok(self, uid, exp=FAR_FUTURE):
        return sign(self.secret, uid, exp)

    EV_SQL = """SELECT e.id, e.title, e.city, e.starts_at, e.capacity,
                (SELECT count(*) FROM tickets t WHERE t.event_id = e.id), u.handle
                FROM events e JOIN users u ON u.id = e.host_id"""

    @staticmethod
    def _ev(r):
        return {"id": r[0], "title": r[1], "city": r[2], "starts_at": r[3], "capacity": r[4],
                "attending": r[5], "seats_left": r[4] - r[5], "host": r[6]}

    def o_list(self, limit=20, after=None, city=None):
        where, args = [], []
        if after is not None:
            where.append("(e.starts_at, e.id) > (SELECT starts_at, id FROM events WHERE id = ?)")
            args.append(after)
        if city is not None:
            where.append("e.city = ?")
            args.append(city)
        sql = self.EV_SQL + (" WHERE " + " AND ".join(where) if where else "") + " ORDER BY e.starts_at, e.id LIMIT ?"
        evs = [self._ev(r) for r in self.db.execute(sql, (*args, limit))]
        return {"events": evs, "next_after": evs[-1]["id"] if len(evs) == limit else None}

    def o_event(self, eid):
        ev = self._ev(self.db.execute(self.EV_SQL + " WHERE e.id = ?", (eid,)).fetchone())
        ev["recent_attendees"] = [h for (h,) in self.db.execute(
            "SELECT u.handle FROM tickets t JOIN users u ON u.id = t.user_id WHERE t.event_id = ? "
            "ORDER BY t.id DESC LIMIT 5", (eid,))]
        return ev

    def o_tickets(self, uid):
        rows = self.db.execute(
            "SELECT tk.id, tk.created_at, e.id, e.title, e.city, e.starts_at, e.capacity, "
            "(SELECT count(*) FROM tickets t WHERE t.event_id = e.id), u.handle "
            "FROM tickets tk JOIN events e ON e.id = tk.event_id JOIN users u ON u.id = e.host_id "
            "WHERE tk.user_id = ? ORDER BY e.starts_at, e.id LIMIT 50", (uid,)).fetchall()
        return {"tickets": [{"ticket_id": r[0], "created_at": r[1], "event": self._ev(r[2:])} for r in rows]}

    def handle(self, uid):
        return self.db.execute("SELECT handle FROM users WHERE id = ?", (uid,)).fetchone()[0]

    def one(self, sql, *args):
        row = self.db.execute(sql, args).fetchone()
        return row[0] if row else None

    def create(self, uid, **kw):
        body = {"title": "test event", "city": "test-city", "starts_at": "2027-06-01T12:00:00.000Z", "capacity": 10}
        body.update(kw)
        r = self.c.request("POST", "/events", body, token=self.tok(uid))
        return self.expect(r, 201)["event"]


def run(s: Suite):
    c = s.c

    def G(path, **kw):
        return c.request("GET", path, **kw)

    def P(path, body=None, **kw):
        return c.request("POST", path, body, **kw)

    print("\n[health & routing]")
    s.check("GET /healthz -> 200 {ok:true}", lambda: s.expect(G("/healthz"), 200, {"ok": True}))
    s.check("unknown path -> 404", lambda: s.err(G("/nope"), 404, "not found"))
    s.check("GET / -> 404", lambda: s.err(G("/"), 404, "not found"))
    s.check("GET /events/1/extra -> 404", lambda: s.err(G("/events/1/extra"), 404, "not found"))

    def keepalive():
        conn = c.conn()
        try:
            for _ in range(3):
                r = c.request("GET", "/healthz", conn=conn)
                s.expect(r, 200, {"ok": True})
        finally:
            conn.close()
    s.check("HTTP/1.1 keep-alive: 3 requests on one connection", keepalive)

    def wal():
        m = s.one("PRAGMA journal_mode")
        assert m == "wal", f"journal_mode={m}"
    s.check("database is still in WAL mode", wal)

    print("\n[GET /events]")
    s.check("default page = 20 soonest events", lambda: s.expect(G("/events"), 200, s.o_list()))
    s.check("limit=5", lambda: s.expect(G("/events?limit=5"), 200, s.o_list(5)))
    s.check("limit=50", lambda: s.expect(G("/events?limit=50"), 200, s.o_list(50)))
    s.check("limit=1", lambda: s.expect(G("/events?limit=1"), 200, s.o_list(1)))
    for bad in ["0", "51", "-1", "abc", "1.5", "07", "100000000000000000000"]:
        s.check(f"limit={bad} -> 400 invalid limit", lambda bad=bad: s.err(G(f"/events?limit={bad}"), 400, "invalid limit"))

    def paging():
        p1 = s.expect(G("/events?limit=20"), 200)
        p2 = s.expect(G(f"/events?limit=20&after={p1['next_after']}"), 200)
        assert p1["events"] + p2["events"] == s.o_list(40)["events"], "page1 + page2 != first 40 events"
        assert p2["next_after"] == p2["events"][-1]["id"]
    s.check("after=<next_after> continues the calendar", paging)

    def ties():
        st = s.one("SELECT starts_at FROM events GROUP BY starts_at HAVING count(*) >= 3 ORDER BY starts_at LIMIT 1")
        ids = [r[0] for r in s.db.execute("SELECT id FROM events WHERE starts_at = ? ORDER BY id", (st,))]
        got = s.expect(G(f"/events?after={ids[0]}&limit={len(ids) - 1}"), 200)
        assert [e["id"] for e in got["events"]] == ids[1:], f"tie-break by id wrong: {ids[1:]} vs {[e['id'] for e in got['events']]}"
    s.check("events with equal starts_at are ordered by id", ties)

    def last_page():
        last2 = [r[0] for r in s.db.execute("SELECT id FROM events ORDER BY starts_at DESC, id DESC LIMIT 2")]
        s.expect(G(f"/events?after={last2[1]}"), 200, s.o_list(after=last2[1]))
        s.expect(G(f"/events?after={last2[0]}"), 200, {"events": [], "next_after": None})
    s.check("short / empty last page -> next_after null", last_page)

    s.check("city=newark", lambda: s.expect(G("/events?city=newark"), 200, s.o_list(city="newark")))
    s.check("city=sao-paulo&limit=7", lambda: s.expect(G("/events?city=sao-paulo&limit=7"), 200, s.o_list(7, city="sao-paulo")))
    s.check("unknown city -> empty page", lambda: s.expect(G("/events?city=atlantis"), 200, {"events": [], "next_after": None}))

    def city_after():
        a = s.one("SELECT id FROM events WHERE city = 'berlin' ORDER BY starts_at, id LIMIT 1 OFFSET 300")
        s.expect(G(f"/events?city=tokyo&after={a}&limit=15"), 200, s.o_list(15, after=a, city="tokyo"))
    s.check("city + after (cursor event in another city)", city_after)
    s.check("empty params treated as absent", lambda: s.expect(G("/events?limit=&after=&city="), 200, s.o_list()))
    s.check("unknown params ignored", lambda: s.expect(G("/events?foo=bar&limit=3"), 200, s.o_list(3)))
    for bad in ["0", "abc", "-5", "1.5", "07", "999999999"]:
        s.check(f"after={bad} -> 400 invalid cursor", lambda bad=bad: s.err(G(f"/events?after={bad}"), 400, "invalid cursor"))
    s.check("bad limit + bad after -> invalid limit", lambda: s.err(G("/events?after=abc&limit=0"), 400, "invalid limit"))

    print("\n[GET /events/:id]")
    full = s.one("SELECT e.id FROM events e WHERE capacity = (SELECT count(*) FROM tickets t WHERE t.event_id = e.id) "
                 "AND capacity >= 50 ORDER BY id LIMIT 1")
    partial = s.one("SELECT e.id FROM events e WHERE (SELECT count(*) FROM tickets t WHERE t.event_id = e.id) "
                    "BETWEEN 3 AND capacity - 5 ORDER BY id LIMIT 1")
    s.check("load-bear event detail", lambda: s.expect(G(f"/events/{full}"), 200, {"event": s.o_event(full)}))
    s.check("partially-full event detail", lambda: s.expect(G(f"/events/{partial}"), 200, {"event": s.o_event(partial)}))

    def detail_shape():
        ev = s.expect(G(f"/events/{full}"), 200)["event"]
        assert set(ev) == DETAIL_KEYS, f"keys {sorted(ev)}"
        assert ev["seats_left"] == 0 and len(ev["recent_attendees"]) == 5
    s.check("detail has exactly the spec'd keys", detail_shape)
    for bad in ["0", "-1", "abc", "1.5", "07"]:
        s.check(f"GET /events/{bad} -> 400", lambda bad=bad: s.err(G(f"/events/{bad}"), 400, "invalid event id"))
    s.check("GET /events/999999999 -> 404", lambda: s.err(G("/events/999999999"), 404, "event not found"))

    print("\n[auth]")
    body = {"title": "x", "city": "newark", "starts_at": "2027-01-01T00:00:00.000Z", "capacity": 5}
    s.check("no Authorization -> 401 missing token", lambda: s.err(P("/events", body), 401, "missing token"))
    s.check("Basic auth -> 401 missing token",
            lambda: s.err(P("/events", body, headers={"Authorization": "Basic Zm9vOmJhcg=="}), 401, "missing token"))
    s.check("'Bearer' with no space -> 401 missing token",
            lambda: s.err(P("/events", body, headers={"Authorization": "Bearer"}), 401, "missing token"))
    good = s.tok(7)
    uid_exp, sig = good.rsplit(".", 1)
    bad_tokens = {
        "empty token": "",
        "two parts": uid_exp,
        "four parts": good + ".x",
        "wrong signature": uid_exp + "." + ("0" * 64),
        "uppercase hex sig": uid_exp + "." + sig.upper(),
        "signed with another secret": sign("not-the-secret", 7),
        "expired": s.tok(7, int(time.time()) - 5),
        "uid 0": s.tok(0),
        "uid with leading zero": sign(s.secret, "07"),
        "non-numeric exp": sign(s.secret, 7, "soon"),
        "garbage": "not.a.token",
    }
    for label, t in bad_tokens.items():
        s.check(f"{label} -> 401 invalid token", lambda t=t: s.err(P("/events", body, token=t), 401, "invalid token"))
    s.check("auth checked before id: PUT /events/abc/rsvp (no token) -> 401",
            lambda: s.err(c.request("PUT", "/events/abc/rsvp"), 401, "missing token"))
    s.check("auth checked before id: PUT /events/abc/rsvp (token) -> 400",
            lambda: s.err(c.request("PUT", "/events/abc/rsvp", token=good), 400, "invalid event id"))
    s.check("auth checked before body: bad JSON + no token -> 401",
            lambda: s.err(c.request("POST", "/events", raw_body=b"{nope"), 401, "missing token"))

    print("\n[POST /events]")
    T = s.tok(11)
    post = lambda b: P("/events", b, token=T)  # noqa: E731
    s.check("malformed JSON -> 400", lambda: s.err(c.request("POST", "/events", raw_body=b"{nope", token=T), 400, "malformed json"))
    s.check("empty body -> 400 malformed json", lambda: s.err(c.request("POST", "/events", raw_body=b"", token=T), 400, "malformed json"))
    s.check("JSON array -> 400 malformed json", lambda: s.err(post([1, 2]), 400, "malformed json"))
    s.check("JSON string -> 400 malformed json", lambda: s.err(post("hi"), 400, "malformed json"))
    ok = {"title": "Good title", "city": "newark", "starts_at": "2027-05-05T18:00:00.000Z", "capacity": 25}
    cases = [
        ("title missing", {k: v for k, v in ok.items() if k != "title"}, "invalid title"),
        ("title not a string", {**ok, "title": 42}, "invalid title"),
        ("title whitespace only", {**ok, "title": "   \t "}, "invalid title"),
        ("title 121 chars", {**ok, "title": "x" * 121}, "invalid title"),
        ("title checked before city", {**ok, "title": "", "city": "BAD"}, "invalid title"),
        ("city missing", {k: v for k, v in ok.items() if k != "city"}, "invalid city"),
        ("city uppercase", {**ok, "city": "Newark"}, "invalid city"),
        ("city underscore", {**ok, "city": "new_york"}, "invalid city"),
        ("city leading dash", {**ok, "city": "-york"}, "invalid city"),
        ("city trailing dash", {**ok, "city": "york-"}, "invalid city"),
        ("city double dash", {**ok, "city": "new--york"}, "invalid city"),
        ("city 33 chars", {**ok, "city": "a" * 33}, "invalid city"),
        ("city not a string", {**ok, "city": 5}, "invalid city"),
        ("city checked before starts_at", {**ok, "city": "", "starts_at": "x"}, "invalid city"),
        ("starts_at missing ms", {**ok, "starts_at": "2027-05-05T18:00:00Z"}, "invalid starts_at"),
        ("starts_at space separator", {**ok, "starts_at": "2027-05-05 18:00:00.000Z"}, "invalid starts_at"),
        ("starts_at offset not Z", {**ok, "starts_at": "2027-05-05T18:00:00.000+00:00"}, "invalid starts_at"),
        ("starts_at number", {**ok, "starts_at": 1800000000}, "invalid starts_at"),
        ("starts_at checked before capacity", {**ok, "starts_at": "", "capacity": "x"}, "invalid starts_at"),
        ("capacity missing", {k: v for k, v in ok.items() if k != "capacity"}, "invalid capacity"),
        ("capacity string", {**ok, "capacity": "10"}, "invalid capacity"),
        ("capacity boolean", {**ok, "capacity": True}, "invalid capacity"),
        ("capacity null", {**ok, "capacity": None}, "invalid capacity"),
        ("capacity 0", {**ok, "capacity": 0}, "invalid capacity"),
        ("capacity 10001", {**ok, "capacity": 10001}, "invalid capacity"),
        ("capacity 2.5", {**ok, "capacity": 2.5}, "invalid capacity"),
    ]
    for label, b, msg in cases:
        s.check(f"{label} -> 400 {msg}", lambda b=b, msg=msg: s.err(post(b), 400, msg))
    def nothing_written():
        n = s.one("SELECT count(*) FROM events WHERE title = 'Good title'")
        assert n == 0, f"{n} rejected events were written to the DB"
    s.check("rejected creates wrote nothing", nothing_written)

    def create_ok():
        b = {"title": "  Load Bear Kickoff  ", "city": "jersey-city", "starts_at": "2027-02-02T19:30:00.000Z",
             "capacity": 10000, "extra": "ignored"}
        ev = s.expect(post(b), 201)["event"]
        assert set(ev) == DETAIL_KEYS, f"keys {sorted(ev)}"
        exp = {"title": "Load Bear Kickoff", "city": "jersey-city", "starts_at": "2027-02-02T19:30:00.000Z",
               "capacity": 10000, "attending": 0, "seats_left": 10000, "host": s.handle(11), "recent_attendees": []}
        assert {k: ev[k] for k in exp} == exp, f"got {ev}"
        assert s.one("SELECT host_id FROM events WHERE id = ?", ev["id"]) == 11, "row not in DB / wrong host"
        s.expect(G(f"/events/{ev['id']}"), 200, {"event": ev})
    s.check("valid create -> 201, trimmed title, host from token", create_ok)
    s.check("title of exactly 120 chars + capacity 1 accepted",
            lambda: s.create(12, title="y" * 120, capacity=1))

    def create_visible_in_list():
        ev = s.create(13, title="earliest", starts_at="2026-12-31T23:59:59.999Z", capacity=3)
        got = s.expect(G("/events?limit=1"), 200)
        assert got["events"][0]["id"] == ev["id"], "new earliest event not first in /events (stale?)"
        s.expect(G("/events?city=test-city"), 200, s.o_list(city="test-city"))
    s.check("new event shows up in /events immediately", create_visible_in_list)

    print("\n[RSVP]")
    A, B, C = 101, 102, 103
    st = {}

    def rsvp_flow():
        ev = s.create(A, title="tiny", capacity=2)
        st["eid"] = e = ev["id"]
        put = lambda u: c.request("PUT", f"/events/{e}/rsvp", token=s.tok(u))  # noqa: E731
        s.expect(put(A), 201, {"event_id": e, "attending": True, "created": True})
        s.expect(put(A), 200, {"event_id": e, "attending": True, "created": False})
        s.expect(put(B), 201, {"event_id": e, "attending": True, "created": True})
        s.err(put(C), 409, "event is full")
        s.expect(put(A), 200, {"event_id": e, "attending": True, "created": False})
    s.check("201 new / 200 repeat / 409 full / 200 repeat-when-full", rsvp_flow)

    def detail_after_rsvp():
        e = st["eid"]
        ev = s.expect(G(f"/events/{e}"), 200)["event"]
        assert (ev["attending"], ev["seats_left"]) == (2, 0), ev
        assert ev["recent_attendees"] == [s.handle(B), s.handle(A)], ev["recent_attendees"]
    s.check("detail reflects RSVPs immediately, newest attendee first", detail_after_rsvp)
    def fresh_reads():
        # Warm every read path first, then write, then read again with the
        # exact same URL: a cache that isn't invalidated will be caught here.
        q = "/events?city=fresh-city"
        s.expect(G(q), 200, {"events": [], "next_after": None})
        s.expect(G("/events?limit=2"), 200)
        ev = s.create(104, city="fresh-city", starts_at="2026-12-30T00:00:00.000Z", capacity=4)
        e = ev["id"]
        s.expect(G(q), 200, s.o_list(city="fresh-city"))
        assert s.expect(G("/events?limit=2"), 200)["events"][0]["id"] == e, "global list is stale after create"
        s.expect(G(f"/events/{e}"), 200, {"event": s.o_event(e)})
        s.expect(G("/me/tickets", token=s.tok(105)), 200)
        s.expect(c.request("PUT", f"/events/{e}/rsvp", token=s.tok(105)), 201)
        s.expect(G(q), 200, s.o_list(city="fresh-city"))
        assert s.o_list(city="fresh-city")["events"][0]["attending"] == 1
        s.expect(G("/events?limit=2"), 200, s.o_list(2))
        s.expect(G(f"/events/{e}"), 200, {"event": s.o_event(e)})
        s.expect(G("/me/tickets", token=s.tok(105)), 200, s.o_tickets(105))
        s.expect(c.request("DELETE", f"/events/{e}/rsvp", token=s.tok(105)), 200)
        s.expect(G(q), 200, s.o_list(city="fresh-city"))
        s.expect(G(f"/events/{e}"), 200, {"event": s.o_event(e)})
        s.expect(G("/me/tickets", token=s.tok(105)), 200, s.o_tickets(105))
    s.check("no stale reads: list/detail/me-tickets re-read right after writes", fresh_reads)

    def cancel_flow():
        e = st["eid"]
        dele = lambda u: c.request("DELETE", f"/events/{e}/rsvp", token=s.tok(u))  # noqa: E731
        s.expect(dele(A), 200, {"event_id": e, "attending": False, "removed": True})
        s.expect(dele(A), 200, {"event_id": e, "attending": False, "removed": False})
        s.expect(dele(C), 200, {"event_id": e, "attending": False, "removed": False})
        s.expect(c.request("PUT", f"/events/{e}/rsvp", token=s.tok(C)), 201,
                 {"event_id": e, "attending": True, "created": True})
        ev = s.expect(G(f"/events/{e}"), 200)["event"]
        assert ev["recent_attendees"] == [s.handle(C), s.handle(B)], ev["recent_attendees"]
    s.check("cancel frees a seat; removed true/false", cancel_flow)

    outsider = s.one("SELECT id FROM users WHERE id <= 20000 AND id NOT IN "
                     "(SELECT user_id FROM tickets WHERE event_id = ?) ORDER BY id DESC LIMIT 1", full)
    insider = s.one("SELECT user_id FROM tickets WHERE event_id = ? AND user_id <= 20000 LIMIT 1", full)
    s.check("RSVP to seeded load-bear event -> 409",
            lambda: s.err(c.request("PUT", f"/events/{full}/rsvp", token=s.tok(outsider)), 409, "event is full"))
    if insider:
        s.check("existing ticket holder on load-bear event -> 200",
                lambda: s.expect(c.request("PUT", f"/events/{full}/rsvp", token=s.tok(insider)), 200,
                                 {"event_id": full, "attending": True, "created": False}))
    s.check("PUT rsvp unknown event -> 404",
            lambda: s.err(c.request("PUT", "/events/999999999/rsvp", token=s.tok(A)), 404, "event not found"))
    s.check("DELETE rsvp unknown event -> 404",
            lambda: s.err(c.request("DELETE", "/events/999999999/rsvp", token=s.tok(A)), 404, "event not found"))
    s.check("DELETE rsvp bad id -> 400",
            lambda: s.err(c.request("DELETE", "/events/0/rsvp", token=s.tok(A)), 400, "invalid event id"))
    s.check("DELETE rsvp no token -> 401",
            lambda: s.err(c.request("DELETE", f"/events/{partial}/rsvp"), 401, "missing token"))

    print("\n[GET /me/tickets]")
    heavy = s.one("SELECT user_id FROM tickets WHERE user_id <= 20000 GROUP BY user_id HAVING count(*) > 50 LIMIT 1")
    light = s.one("SELECT user_id FROM tickets WHERE user_id <= 20000 GROUP BY user_id HAVING count(*) BETWEEN 1 AND 20 LIMIT 1")
    s.check("no token -> 401", lambda: s.err(G("/me/tickets"), 401, "missing token"))
    if heavy:
        s.check("user with >50 tickets gets the 50 soonest",
                lambda: s.expect(G("/me/tickets", token=s.tok(heavy)), 200, s.o_tickets(heavy)))
    if light:
        s.check("user with a few tickets", lambda: s.expect(G("/me/tickets", token=s.tok(light)), 200, s.o_tickets(light)))
    nobody = s.one("SELECT id FROM users WHERE id <= 20000 AND id NOT IN (SELECT user_id FROM tickets) LIMIT 1")
    if nobody:
        s.check("user with no tickets -> []",
                lambda: s.expect(G("/me/tickets", token=s.tok(nobody)), 200, {"tickets": []}))

    def tickets_fresh():
        e = s.create(B, title="me-first", starts_at="2026-12-31T00:00:00.000Z", capacity=5)["id"]
        s.expect(c.request("PUT", f"/events/{e}/rsvp", token=s.tok(B)), 201)
        got = s.expect(G("/me/tickets", token=s.tok(B)), 200)
        assert got["tickets"] and got["tickets"][0]["event"]["id"] == e, "new ticket not first"
        assert set(got["tickets"][0]) == {"ticket_id", "created_at", "event"}
        assert set(got["tickets"][0]["event"]) == EVENT_KEYS
        assert got == s.o_tickets(B)
        s.expect(c.request("DELETE", f"/events/{e}/rsvp", token=s.tok(B)), 200)
        assert s.expect(G("/me/tickets", token=s.tok(B)), 200) == s.o_tickets(B), "cancel not reflected"
    s.check("me/tickets reflects RSVP and cancel immediately", tickets_fresh)

    print("\n[concurrency]")

    def burst(n, fn):
        """Run fn(i) in n threads released at the same instant."""
        barrier, out, errs = threading.Barrier(n), [None] * n, []

        def worker(i):
            try:
                barrier.wait(timeout=30)
                out[i] = fn(i)
            except Exception as e:  # noqa: BLE001
                errs.append(repr(e))
        ts = [threading.Thread(target=worker, args=(i,)) for i in range(n)]
        for t in ts:
            t.start()
        for t in ts:
            t.join(60)
        assert not errs, f"request errors: {errs[:3]}"
        return out

    def no_oversell():
        e = s.create(200, title="hot ticket", capacity=10)["id"]
        res = burst(60, lambda i: c.request("PUT", f"/events/{e}/rsvp", token=s.tok(1000 + i)))
        codes = sorted(r.status for r in res)
        assert codes.count(201) == 10 and codes.count(409) == 50, f"statuses: {codes}"
        assert s.one("SELECT count(*) FROM tickets WHERE event_id = ?", e) == 10, "DB has != 10 tickets"
        ev = s.expect(G(f"/events/{e}"), 200)["event"]
        assert (ev["attending"], ev["seats_left"]) == (10, 0), ev
    s.check("60 users race for 10 seats -> exactly 10 tickets", no_oversell)

    def same_user_race():
        e = s.create(201, title="double click", capacity=5)["id"]
        res = burst(25, lambda i: c.request("PUT", f"/events/{e}/rsvp", token=s.tok(3000)))
        codes = sorted(r.status for r in res)
        assert codes.count(201) == 1 and codes.count(200) == 24, f"statuses: {codes}"
        assert s.one("SELECT count(*) FROM tickets WHERE event_id = ?", e) == 1
    s.check("same user, 25 simultaneous RSVPs -> one ticket", same_user_race)

    def churn():
        e = s.create(202, title="churn", capacity=5)["id"]

        def act(i):
            u = 4000 + (i % 15)
            m = "PUT" if i % 3 else "DELETE"
            return c.request(m, f"/events/{e}/rsvp", token=s.tok(u))
        res = burst(90, act)
        bad = [r for r in res if r.status not in (200, 201, 409)]
        assert not bad, f"unexpected responses: {bad[:3]}"
        n = s.one("SELECT count(*) FROM tickets WHERE event_id = ?", e)
        assert n <= 5, f"oversold: {n} tickets for capacity 5"
        assert s.expect(G(f"/events/{e}"), 200)["event"]["attending"] == n
    s.check("RSVP/cancel churn never oversells", churn)

    def parallel_reads():
        res = burst(40, lambda i: c.request("GET", "/events" if i % 2 else f"/events/{partial}"))
        assert all(r.status == 200 for r in res), [r for r in res if r.status != 200][:2]
    s.check("40 parallel reads all succeed", parallel_reads)

    s.check("still healthy at the end", lambda: s.expect(G("/healthz"), 200, {"ok": True}))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--base-url", default=os.environ.get("BASE_URL", "http://127.0.0.1:3000"))
    ap.add_argument("--db", required=True, help="the SQLite file the server under test is using")
    ap.add_argument("--secret", default=os.environ.get("TOKEN_SECRET", "load-bear-secret"))
    ap.add_argument("--only", help="run only checks whose name contains this")
    args = ap.parse_args()
    s = Suite(args)
    t0 = time.time()
    run(s)
    total = s.passed + len(s.failed)
    print(f"\n{s.passed}/{total} checks passed in {time.time() - t0:.1f}s")
    if s.failed:
        print("failed:\n  - " + "\n  - ".join(s.failed))
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
