#!/usr/bin/env python3
"""Reference / starter implementation of the Load Bear API.

Pure Python standard library: http.server + sqlite3. It is written to be
*correct and readable*, not fast -- it's the baseline to beat -- copy it,
port it, or ignore it entirely
"""
import hashlib
import hmac
import json
import os
import re
import sqlite3
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

SQLITE_PATH = os.environ["SQLITE_PATH"]
TOKEN_SECRET = os.environ["TOKEN_SECRET"].encode()
HOST = os.environ.get("HOST", "127.0.0.1")
PORT = int(os.environ.get("PORT", "3000"))

ID_RE = re.compile(r"[1-9][0-9]*")
EXP_RE = re.compile(r"[0-9]+")
SIG_RE = re.compile(r"[0-9a-f]{64}")
CITY_RE = re.compile(r"[a-z]+(-[a-z]+)*")
STARTS_RE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}\.[0-9]{3}Z")

EVENT_COLS = """
    e.id, e.title, e.city, e.starts_at, e.capacity,
    (SELECT count(*) FROM tickets t WHERE t.event_id = e.id) AS attending,
    u.handle
"""
EVENT_FROM = "FROM events e JOIN users u ON u.id = e.host_id"


class HttpError(Exception):
    def __init__(self, status, message):
        self.status, self.message = status, message


_local = threading.local()


def db():
    """One SQLite connection per thread."""
    conn = getattr(_local, "conn", None)
    if conn is None:
        conn = sqlite3.connect(SQLITE_PATH, isolation_level=None, check_same_thread=True)
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA synchronous = NORMAL")
        conn.execute("PRAGMA busy_timeout = 10000")
        _local.conn = conn
    return conn


def event_obj(row):
    eid, title, city, starts_at, capacity, attending, host = row
    return {
        "id": eid, "title": title, "city": city, "starts_at": starts_at,
        "capacity": capacity, "attending": attending,
        "seats_left": capacity - attending, "host": host,
    }


def load_event_detail(conn, eid):
    row = conn.execute(f"SELECT {EVENT_COLS} {EVENT_FROM} WHERE e.id = ?", (eid,)).fetchone()
    if row is None:
        raise HttpError(404, "event not found")
    ev = event_obj(row)
    ev["recent_attendees"] = [h for (h,) in conn.execute(
        "SELECT u.handle FROM tickets t JOIN users u ON u.id = t.user_id "
        "WHERE t.event_id = ? ORDER BY t.id DESC LIMIT 5", (eid,))]
    return ev


def event_exists(conn, eid):
    return conn.execute("SELECT 1 FROM events WHERE id = ?", (eid,)).fetchone() is not None


def parse_id(raw, message="invalid event id"):
    if not ID_RE.fullmatch(raw):
        raise HttpError(400, message)
    return int(raw)


def authenticate(headers):
    auth = headers.get("Authorization")
    if auth is None or not auth.startswith("Bearer "):
        raise HttpError(401, "missing token")
    parts = auth[len("Bearer "):].split(".")
    if len(parts) != 3:
        raise HttpError(401, "invalid token")
    uid, exp, sig = parts
    if not (ID_RE.fullmatch(uid) and EXP_RE.fullmatch(exp) and SIG_RE.fullmatch(sig)):
        raise HttpError(401, "invalid token")
    expected = hmac.new(TOKEN_SECRET, f"{uid}.{exp}".encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, sig) or int(exp) <= time.time():
        raise HttpError(401, "invalid token")
    return int(uid)


def query_param(qs, name):
    """Present-but-empty is treated as absent."""
    vals = qs.get(name)
    return vals[0] if vals and vals[0] != "" else None


def h_health(_req):
    try:
        db().execute("SELECT 1").fetchone()
    except Exception as e:  # noqa: BLE001
        return 503, {"ok": False, "error": str(e)}
    return 200, {"ok": True}


def h_list_events(req):
    qs = parse_qs(req.query, keep_blank_values=True)
    limit_raw, after_raw, city = (query_param(qs, k) for k in ("limit", "after", "city"))

    limit = 20
    if limit_raw is not None:
        if not ID_RE.fullmatch(limit_raw) or int(limit_raw) > 50:
            raise HttpError(400, "invalid limit")
        limit = int(limit_raw)

    conn = db()
    where, args = [], []
    if after_raw is not None:
        after = parse_id(after_raw, "invalid cursor")
        row = conn.execute("SELECT starts_at, id FROM events WHERE id = ?", (after,)).fetchone()
        if row is None:
            raise HttpError(400, "invalid cursor")
        where.append("(e.starts_at, e.id) > (?, ?)")
        args += row
    if city is not None:
        where.append("e.city = ?")
        args.append(city)

    sql = f"SELECT {EVENT_COLS} {EVENT_FROM}"
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY e.starts_at, e.id LIMIT ?"
    events = [event_obj(r) for r in conn.execute(sql, (*args, limit))]
    next_after = events[-1]["id"] if len(events) == limit else None
    return 200, {"events": events, "next_after": next_after}


def h_get_event(_req, raw_id):
    return 200, {"event": load_event_detail(db(), parse_id(raw_id))}


def h_create_event(req):
    uid = authenticate(req.headers)
    body = req.json_body()

    title = body.get("title")
    if not isinstance(title, str) or not (1 <= len(title.strip()) <= 120):
        raise HttpError(400, "invalid title")
    city = body.get("city")
    if not isinstance(city, str) or len(city) > 32 or not CITY_RE.fullmatch(city):
        raise HttpError(400, "invalid city")
    starts_at = body.get("starts_at")
    if not isinstance(starts_at, str) or not STARTS_RE.fullmatch(starts_at):
        raise HttpError(400, "invalid starts_at")
    capacity = body.get("capacity")
    if type(capacity) is not int or not (1 <= capacity <= 10000):  # bool is not int here
        raise HttpError(400, "invalid capacity")

    conn = db()
    (eid,) = conn.execute(
        "INSERT INTO events (host_id, title, city, starts_at, capacity) VALUES (?, ?, ?, ?, ?) RETURNING id",
        (uid, title.strip(), city, starts_at, capacity),
    ).fetchone()
    return 201, {"event": load_event_detail(conn, eid)}


def h_rsvp(req, raw_id):
    uid = authenticate(req.headers)
    eid = parse_id(raw_id)
    conn = db()
    # BEGIN IMMEDIATE takes SQLite's write lock up front, so the
    # check-then-insert below can't interleave with another RSVP
    conn.execute("BEGIN IMMEDIATE")
    try:
        ev = conn.execute("SELECT capacity FROM events WHERE id = ?", (eid,)).fetchone()
        if ev is None:
            raise HttpError(404, "event not found")
        if conn.execute("SELECT 1 FROM tickets WHERE user_id = ? AND event_id = ?", (uid, eid)).fetchone():
            conn.execute("COMMIT")
            return 200, {"event_id": eid, "attending": True, "created": False}
        (attending,) = conn.execute("SELECT count(*) FROM tickets WHERE event_id = ?", (eid,)).fetchone()
        if attending >= ev[0]:
            raise HttpError(409, "event is full")
        conn.execute("INSERT INTO tickets (user_id, event_id) VALUES (?, ?)", (uid, eid))
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    return 201, {"event_id": eid, "attending": True, "created": True}


def h_cancel(req, raw_id):
    uid = authenticate(req.headers)
    eid = parse_id(raw_id)
    conn = db()
    if not event_exists(conn, eid):
        raise HttpError(404, "event not found")
    cur = conn.execute("DELETE FROM tickets WHERE user_id = ? AND event_id = ?", (uid, eid))
    return 200, {"event_id": eid, "attending": False, "removed": cur.rowcount > 0}


def h_my_tickets(req):
    uid = authenticate(req.headers)
    rows = db().execute(
        f"SELECT tk.id, tk.created_at, {EVENT_COLS} {EVENT_FROM} "
        "JOIN tickets tk ON tk.event_id = e.id WHERE tk.user_id = ? "
        "ORDER BY e.starts_at, e.id LIMIT 50", (uid,)).fetchall()
    return 200, {"tickets": [
        {"ticket_id": r[0], "created_at": r[1], "event": event_obj(r[2:])} for r in rows]}


ROUTES = [  # (method, compiled path regex, handler)
    ("GET", re.compile(r"/healthz"), h_health),
    ("GET", re.compile(r"/events"), h_list_events),
    ("POST", re.compile(r"/events"), h_create_event),
    ("GET", re.compile(r"/events/([^/]+)"), h_get_event),
    ("PUT", re.compile(r"/events/([^/]+)/rsvp"), h_rsvp),
    ("DELETE", re.compile(r"/events/([^/]+)/rsvp"), h_cancel),
    ("GET", re.compile(r"/me/tickets"), h_my_tickets),
]


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"  # keep-alive
    server_version = "load-bear-example"

    def log_message(self, *args):  # silence per-request logging
        pass

    def json_body(self):
        n = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(n) if n else b""
        self._body_read = True
        try:
            body = json.loads(raw)
        except (ValueError, UnicodeDecodeError):
            raise HttpError(400, "malformed json")
        if not isinstance(body, dict):
            raise HttpError(400, "malformed json")
        return body

    def _dispatch(self, method):
        self._body_read = False
        url = urlsplit(self.path)
        self.query = url.query
        try:
            for m, rx, fn in ROUTES:
                match = rx.fullmatch(url.path)
                if match and m == method:
                    status, payload = fn(self, *match.groups())
                    break
            else:
                status, payload = 404, {"error": "not found"}
        except HttpError as e:
            status, payload = e.status, {"error": e.message}
        except Exception:  # noqa: BLE001
            import traceback
            traceback.print_exc()
            status, payload = 500, {"error": "internal error"}

        if not self._body_read:  # drain an unread body so keep-alive stays in sync
            n = int(self.headers.get("Content-Length") or 0)
            if n:
                self.rfile.read(n)
        out = json.dumps(payload, separators=(",", ":")).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(out)))
        self.end_headers()
        self.wfile.write(out)

    def do_GET(self):
        self._dispatch("GET")

    def do_POST(self):
        self._dispatch("POST")

    def do_PUT(self):
        self._dispatch("PUT")

    def do_DELETE(self):
        self._dispatch("DELETE")


class Server(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 1024


if __name__ == "__main__":
    print(f"listening on {HOST}:{PORT}", flush=True)
    Server((HOST, PORT), Handler).serve_forever()
