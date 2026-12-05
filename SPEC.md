# API specification

A small event-ticketing API: browse upcoming events, look at one, RSVP,
cancel, and see your own tickets. Seven endpoints, JSON in and out, one SQLite
file underneath.

`test/test.py` checks everything in this document. If this file and the test
suite ever disagree, the test suite wins (and please open an issue so we can
fix the spec).

Contents:

- [The data](#the-data)
- [A quick tour with curl](#a-quick-tour-with-curl)
- [Runtime configuration](#runtime-configuration)
- [Correctness rules that matter under load](#correctness-rules-that-matter-under-load)
- [Response format](#response-format)
- [Endpoints](#endpoints)
- [Auth](#auth)
- [Errors](#errors)
- [Out of scope](#out-of-scope-not-tested)

---

## The data

Three tables, defined in [schema.sql](schema.sql). You can't change them.

```mermaid
erDiagram
    users ||--o{ events : "hosts"
    users ||--o{ tickets : "holds"
    events ||--o{ tickets : "has"
    users {
        integer id PK
        text handle UK
        text created_at
    }
    events {
        integer id PK
        integer host_id FK
        text title
        text city
        text starts_at
        integer capacity
        text created_at
    }
    tickets {
        integer id PK
        integer user_id FK
        integer event_id FK
        text created_at
    }
```

A ticket is one user's RSVP to one event, and `(user_id, event_id)` is unique,
so nobody holds two tickets to the same thing. Ticket ids only ever go up,
which is what "most recent" means everywhere in this document.

Notice what isn't there: no `attending` column on `events`. The number of
people going to an event is the number of rows in `tickets` for it, and every
response that includes an event has to report that number correctly.

The indexes you get:

| Index | Columns | Used for |
|---|---|---|
| `events_by_start` | `(starts_at, id)` | the calendar, in order |
| `events_by_city_start` | `(city, starts_at, id)` | the calendar for one city |
| `tickets_by_event` | `(event_id)` | counting tickets and finding recent attendees |
| (automatic, from the `UNIQUE` constraint) | `(user_id, event_id)` | "does this user have a ticket", and a user's tickets |

The seed database has 65,535 users, 30,000 events across 16 cities, and about
2.1 million tickets. About 15% of events start out full. It's around 158 MB.

---

## A quick tour with curl

Start the example (`bash test/run.sh` starts and stops it for you, so to poke
at it by hand, run it yourself):

```sh
cp seed/events.db /tmp/events.db
cd submissions/python-stdlib-example
SQLITE_PATH=/tmp/events.db TOKEN_SECRET=load-bear-secret HOST=127.0.0.1 PORT=3000 bash start.sh
```

In another terminal, make a token for user 42 (see [Auth](#auth) for what this
is doing):

```sh
msg="42.4102444800"
sig=$(printf '%s' "$msg" | openssl dgst -sha256 -hmac "load-bear-secret" | awk '{print $NF}')
TOKEN="$msg.$sig"
```

The first two events on the calendar:

```sh
curl 'localhost:3000/events?limit=2'
```
```json
{"events":[
  {"id":21079,"title":"Game Dev lightning talks #81","city":"london","starts_at":"2027-01-01T00:00:00.000Z","capacity":20,"attending":0,"seats_left":20,"host":"lively-gecko-9974"},
  {"id":112,"title":"Robotics office hours #63","city":"newark","starts_at":"2027-01-01T02:45:00.000Z","capacity":100,"attending":12,"seats_left":88,"host":"hidden-llama-7223"}
 ],"next_after":112}
```

The next page, this time only Boston. `after` is the `next_after` from the
previous response:

```sh
curl 'localhost:3000/events?limit=2&city=boston&after=112'
```
```json
{"events":[
  {"id":6546,"title":"SQLite build day #64","city":"boston","starts_at":"2027-01-01T05:30:00.000Z","capacity":20,"attending":4,"seats_left":16,"host":"witty-lynx-5770"},
  {"id":4785,"title":"Postgres study group #66","city":"boston","starts_at":"2027-01-01T08:00:00.000Z","capacity":100,"attending":17,"seats_left":83,"host":"mellow-stoat-6273"}
 ],"next_after":4785}
```

One event, with the last five people who got tickets:

```sh
curl localhost:3000/events/112
```
```json
{"event":{"id":112,"title":"Robotics office hours #63","city":"newark","starts_at":"2027-01-01T02:45:00.000Z","capacity":100,"attending":12,"seats_left":88,"host":"hidden-llama-7223",
  "recent_attendees":["tidy-wombat-7045","keen-hare-5595","eager-heron-4697","brave-salmon-6866","zesty-viper-3686"]}}
```

Host an event with two seats (note the title comes back trimmed):

```sh
curl -X POST localhost:3000/events -H "Authorization: Bearer $TOKEN" \
  -d '{"title":"  SQLite office hours ","city":"newark","starts_at":"2027-03-04T23:30:00.000Z","capacity":2}'
```
```json
{"event":{"id":30001,"title":"SQLite office hours","city":"newark","starts_at":"2027-03-04T23:30:00.000Z","capacity":2,"attending":0,"seats_left":2,"host":"lucky-seal-6204","recent_attendees":[]}}
```

RSVP to it, twice. The first is `201`, the second is `200`:

```sh
curl -X PUT localhost:3000/events/30001/rsvp -H "Authorization: Bearer $TOKEN"
curl -X PUT localhost:3000/events/30001/rsvp -H "Authorization: Bearer $TOKEN"
```
```json
{"event_id":30001,"attending":true,"created":true}
{"event_id":30001,"attending":true,"created":false}
```

The very next read has to show it:

```sh
curl localhost:3000/events/30001
```
```json
{"event":{"id":30001,"title":"SQLite office hours","city":"newark","starts_at":"2027-03-04T23:30:00.000Z","capacity":2,"attending":1,"seats_left":1,"host":"lucky-seal-6204","recent_attendees":["lucky-seal-6204"]}}
```

Your tickets, then give that one back:

```sh
curl localhost:3000/me/tickets -H "Authorization: Bearer $TOKEN"
curl -X DELETE localhost:3000/events/30001/rsvp -H "Authorization: Bearer $TOKEN"
```
```json
{"tickets":[{"ticket_id":1675339,"created_at":"2026-01-20T09:38:59.592Z","event":{"id":23309,"title":"TypeScript meetup #6","city":"boston","starts_at":"2027-02-15T04:00:00.000Z","capacity":250,"attending":250,"seats_left":0,"host":"brave-gopher-564"}}, ...]}
{"event_id":30001,"attending":false,"removed":true}
```

And a few errors:

```sh
curl -X PUT localhost:3000/events/abc/rsvp                                      # 401 {"error":"missing token"}
curl -X PUT localhost:3000/events/abc/rsvp -H "Authorization: Bearer $TOKEN"    # 400 {"error":"invalid event id"}
curl -X PUT localhost:3000/events/3/rsvp -H "Authorization: Bearer $TOKEN"      # 409 {"error":"event is full"}
curl 'localhost:3000/events?limit=99'                                           # 400 {"error":"invalid limit"}
```

---

## Runtime configuration

Your `start.sh` is configured only by these environment variables:

| Variable       | Meaning                                    | Benchmark value |
|----------------|--------------------------------------------|-----------------|
| `SQLITE_PATH`  | Path to a fresh copy of `seed/events.db`   | set by the harness |
| `TOKEN_SECRET` | HMAC key for bearer tokens (see [Auth](#auth)) | `load-bear-secret` |
| `HOST`         | Interface to bind                          | `127.0.0.1` behind Nginx, `0.0.0.0` direct |
| `PORT`         | Port to bind                               | `3000` behind Nginx, `80` direct |

Speak HTTP/1.1 with keep-alive. Compression is optional.

There are two ways to be served, and you pick one with the `serving` file in
your folder:

```mermaid
flowchart LR
    subgraph nginx ["serving = nginx (default)"]
        direction LR
        U1["simulated users"] -- "one connection each, :80" --> N["Nginx"]
        N -- "up to 64 idle connections kept, :3000" --> A1["your server"]
    end
    subgraph direct ["serving = direct"]
        direction LR
        U2["simulated users"] -- "one connection each, :80" --> A2["your server"]
    end
```

- Behind Nginx ([bench/nginx.conf](bench/nginx.conf)): Nginx holds the users'
  connections and talks to you over a small pool. Keep idle connections open
  for at least 65 s so Nginx doesn't trip over ones you've closed.
- Direct: every simulated user holds its own keep-alive connection to you, so
  expect tens of thousands of mostly idle sockets. The service runs as a
  non-root user with `LimitNOFILE=65535` and `CAP_NET_BIND_SERVICE` (so it can
  bind port 80).

Either way, Nginx and your server share the same CPU budget.

---

## Correctness rules that matter under load

1. No oversold events. The number of tickets for an event must never exceed
   its `capacity`, including when many RSVPs for the same event arrive at the
   same moment. The test suite sends 60 simultaneous RSVPs at an event with 10
   seats and expects exactly 10 tickets.
2. No stale reads. Every response must reflect every write that was
   acknowledged (response sent) before the request arrived. In-process caching
   is allowed only if it can never break this, across all of your worker
   processes and threads. No external cache services.
3. Durable writes. A write must be committed to the SQLite file before you
   respond. WAL with `synchronous=NORMAL` or stronger. No `synchronous=OFF`,
   no in-memory databases, no `journal_mode=OFF` or `MEMORY`. Group commit
   (batching several requests into one transaction) is allowed.

The tests open the SQLite file themselves to check that what you said
happened really is in there.

---

## Response format

- Bodies are JSON with `Content-Type: application/json`
  (`; charset=utf-8` is fine). Key order does not matter. Extra keys are
  not allowed.
- Timestamps are the stored strings, sent as-is
  (`YYYY-MM-DDTHH:MM:SS.sssZ`, UTC).

### Event object

```json
{
  "id": 4182,
  "title": "Rust meetup #12",
  "city": "newark",
  "starts_at": "2027-03-04T23:30:00.000Z",
  "capacity": 120,
  "attending": 87,
  "seats_left": 33,
  "host": "quiet-otter-4471"
}
```

`id`, `title`, `city`, `starts_at` and `capacity` are the columns of the
`events` row. The rest are computed:

| Field        | Source |
|--------------|--------|
| `host`       | `users.handle` of `events.host_id` |
| `attending`  | number of `tickets` rows for the event, as of the request |
| `seats_left` | `capacity - attending` |

### Event detail object

An event object plus one more key:

```json
"recent_attendees": ["brave-heron-12", "lucky-lynx-9001"]
```

Handles of the 5 most recent ticket holders, newest first (highest
`tickets.id` first). Fewer than 5 if the event has fewer tickets; `[]` if none.

---

## Endpoints

| # | Request | Auth | Success |
|---|---------|------|---------|
| 1 | `GET /healthz` | no | `200` |
| 2 | `GET /events` | no | `200` |
| 3 | `GET /events/:id` | no | `200` |
| 4 | `POST /events` | yes | `201` |
| 5 | `PUT /events/:id/rsvp` | yes | `201` new / `200` already attending |
| 6 | `DELETE /events/:id/rsvp` | yes | `200` |
| 7 | `GET /me/tickets` | yes | `200` |

The SQL shown below is one way to do each thing. It's what the example uses.
Write your own if you like, as long as the answers are the same.

### 1. `GET /healthz`

Run `SELECT 1` against the database.

- OK: `200 {"ok":true}`
- Failure: `503 {"ok":false,"error":"<anything>"}`

### 2. `GET /events`

The event calendar, ordered by `starts_at ASC, id ASC`.

Query parameters (all optional; a parameter that is present but empty,
e.g. `?city=`, is treated as absent; unknown parameters are ignored):

| Param   | Meaning | Validation |
|---------|---------|------------|
| `limit` | Page size, default `20` | integer `1` to `50` matching `^[1-9][0-9]*$`, else `400 invalid limit` |
| `city`  | Only events whose `city` equals this exactly | none; an unknown city just returns an empty page |
| `after` | Return only events that sort strictly after event `after` in the global `(starts_at, id)` order | must match `^[1-9][0-9]*$` and be an existing event id, else `400 invalid cursor` |

Response:

```json
{"events":[<event object>, ...],"next_after":4182}
```

`next_after` is the `id` of the last event in `events` if the page is full
(`events` has exactly `limit` entries), otherwise `null`. A full page may be
followed by an empty one; that's fine.

#### How paging works

This is keyset paging, not `OFFSET`. Every event has a position in one global
order: by `starts_at`, with `id` breaking ties between events that start at
the same time. `after=112` means "look up where event 112 sits in that order
and give me what comes next". To page through everything, keep passing the
last response's `next_after` as the next request's `after` until it's `null`.

```
position:   (2027-01-01T00:00, 21079)   (2027-01-01T02:45, 112)   (2027-01-01T02:45, 5128)   ...
                                                                  ^
                                                 after=112 starts here, not including 112
```

Events 112 and 5128 start at the same minute, which is why the id is part of
the order: without it, paging could skip one of them or return it twice.

`after` and `city` combine: the page is "events after that event's position,
in that city". The `after` event itself does not have to be in that city, as
in the tour above, where event 112 is in Newark and the page is Boston.

Reference SQL:

```sql
SELECT e.id, e.title, e.city, e.starts_at, e.capacity,
       (SELECT count(*) FROM tickets t WHERE t.event_id = e.id) AS attending,
       u.handle AS host
FROM events e JOIN users u ON u.id = e.host_id
WHERE (e.starts_at, e.id) > (?, ?)        -- only with `after`
  AND e.city = ?                          -- only with `city`
ORDER BY e.starts_at, e.id
LIMIT ?;
```

### 3. `GET /events/:id`

`200 {"event":<event detail object>}`, or `404 event not found`.

The event object comes from the same query as above with `WHERE e.id = ?`.
The recent attendees:

```sql
SELECT u.handle FROM tickets t JOIN users u ON u.id = t.user_id
WHERE t.event_id = ? ORDER BY t.id DESC LIMIT 5;
```

### 4. `POST /events` (auth)

Request body (extra keys are ignored):

```json
{"title":"Rust meetup #12","city":"newark","starts_at":"2027-03-04T23:30:00.000Z","capacity":120}
```

Validate in this order and stop at the first failure:

| Field       | Rule | Error (`400`) |
|-------------|------|---------------|
| *(body)*    | valid JSON object | `malformed json` |
| `title`     | string, 1 to 120 characters after trimming whitespace | `invalid title` |
| `city`      | string matching `^[a-z]+(-[a-z]+)*$`, at most 32 characters | `invalid city` |
| `starts_at` | string matching `^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}\.[0-9]{3}Z$` | `invalid starts_at` |
| `capacity`  | JSON integer (not a string, not a boolean), `1` to `10000` | `invalid capacity` |

Store the trimmed title. The host is the token's user. Any city that matches
the pattern is fine; it doesn't have to be one of the 16 in the seed data.

`201 {"event":<event detail object>}`, so `attending` is `0`, `seats_left`
equals `capacity`, and `recent_attendees` is `[]`.

### 5. `PUT /events/:id/rsvp` (auth)

Give the token's user a ticket for the event. No request body.

```mermaid
flowchart TD
    A["PUT /events/:id/rsvp"] --> B{"token valid?"}
    B -- no --> B1["401"]
    B -- yes --> C{":id well formed?"}
    C -- no --> C1["400 invalid event id"]
    C -- yes --> D{"event exists?"}
    D -- no --> D1["404 event not found"]
    D -- yes --> E{"user already has a ticket?"}
    E -- yes --> E1["200, created: false"]
    E -- no --> F{"attending >= capacity?"}
    F -- yes --> F1["409 event is full"]
    F -- no --> G["insert ticket: 201, created: true"]
```

In words, once the token and id check out:

1. Event doesn't exist: `404 event not found`
2. User already has a ticket: `200 {"event_id":<id>,"attending":true,"created":false}`
3. Event is full (`attending >= capacity`): `409 event is full`
4. Otherwise create the ticket: `201 {"event_id":<id>,"attending":true,"created":true}`

The order matters. Someone who already holds a ticket to a full event gets
`200`, not `409`.

Steps 2 to 4 must be atomic with respect to other RSVPs (see "No oversold
events"). If two requests both read "9 of 10 taken" and then both insert, you
have 11 tickets. One way to make it atomic in SQLite is a single statement:

```sql
INSERT INTO tickets (user_id, event_id)
SELECT ?1, ?2
WHERE (SELECT count(*) FROM tickets WHERE event_id = ?2)
    < (SELECT capacity FROM events WHERE id = ?2)
ON CONFLICT (user_id, event_id) DO NOTHING;
```

That tells you whether a row went in, but not which of the three outcomes you
hit when it didn't, so you still need to work that out inside the same
transaction. The example does the whole decision inside `BEGIN IMMEDIATE`.

### 6. `DELETE /events/:id/rsvp` (auth)

Remove the token's user's ticket for the event, if any.

- Event doesn't exist: `404 event not found`
- `200 {"event_id":<id>,"attending":false,"removed":<bool>}`, where
  `removed` is `true` if a ticket was deleted, `false` if there was none.

Cancelling frees the seat, so the next RSVP to a previously full event
succeeds.

### 7. `GET /me/tickets` (auth)

The token's user's tickets, ordered by the event's `starts_at ASC, id ASC`,
at most 50.

```json
{"tickets":[{"ticket_id":991,"created_at":"2026-12-05T16:01:02.345Z","event":<event object>}, ...]}
```

`ticket_id` and `created_at` come from the `tickets` row. `event` is an
event object (not the detail object), with a live `attending` count like
everywhere else.

---

## Auth

```
Authorization: Bearer <uid>.<exp>.<sig>
```

| Part  | Meaning |
|-------|---------|
| `uid` | user id, matches `^[1-9][0-9]*$` |
| `exp` | expiry, Unix seconds, matches `^[0-9]+$` |
| `sig` | lowercase hex of `HMAC-SHA256(key = TOKEN_SECRET, message = "<uid>.<exp>")`, 64 characters |

This is not a JWT, so a JWT library won't help. It's three strings joined by
dots, and your language's standard HMAC function does the rest.

A token is valid if and only if it has exactly three dot-separated parts that
match the patterns above, `sig` equals the expected value exactly, and `exp`
is greater than the current Unix time. Compare signatures in constant time
(not tested, but do it).

To check one:

1. Take the header value after `Bearer `. Split on `.` into exactly three parts.
2. Check `uid` and `exp` against their patterns.
3. Compute `HMAC-SHA256` over the bytes of `uid + "." + exp` with
   `TOKEN_SECRET` as the key, and hex-encode it in lowercase.
4. Compare with `sig`. Then check `exp` is still in the future.

A worked example you can test against, with `TOKEN_SECRET=load-bear-secret`:

| | |
|---|---|
| `uid` | `42` |
| `exp` | `4102444800` (the year 2100) |
| message | `42.4102444800` |
| `sig` | `c77ee5963ac172b3d4611c33cddf5e2dff49498cd4100a5644719aa91c0902b9` |

The same thing in shell:

```sh
msg="42.4102444800"
sig=$(printf '%s' "$msg" | openssl dgst -sha256 -hmac "load-bear-secret" | awk '{print $NF}')
echo "Authorization: Bearer $msg.$sig"
```

There is no login endpoint. `seed/make_seed.py` writes valid tokens for
every user (`1` to `65535`) to `seed/tokens.json`, and those are the users
the load test logs in as. You may trust `uid` once the signature checks out; tokens
are only ever minted for existing users.

Verify the signature on every authenticated request. Remembering that you've
seen a token before and skipping the HMAC is not allowed.

---

## Errors

Every error body is `{"error":"<message>"}`.

| Condition | Status | Message |
|-----------|--------|---------|
| Unknown path | 404 | `not found` |
| `:id` doesn't match `^[1-9][0-9]*$` (e.g. `0`, `-1`, `abc`, `1.5`, `07`) | 400 | `invalid event id` |
| Event doesn't exist (`GET`, `PUT`/`DELETE` rsvp) | 404 | `event not found` |
| `limit` invalid | 400 | `invalid limit` |
| `after` invalid or not an existing event | 400 | `invalid cursor` |
| No `Authorization` header, or it doesn't start with `Bearer ` | 401 | `missing token` |
| Token malformed, wrong signature, or expired | 401 | `invalid token` |
| Body is not valid JSON, or not a JSON object | 400 | `malformed json` |
| Field validation (`POST /events`) | 400 | see table above |
| RSVP to a full event | 409 | `event is full` |
| Anything else | 500 | `internal error` |

Order on authenticated routes: auth first, then `:id`, then everything else.
So `PUT /events/abc/rsvp` without a token is `401`; with a valid token it's
`400 invalid event id`.

If both `limit` and `after` are invalid, report `invalid limit`.

---

## Out of scope (not tested)

Use your framework's default behaviour for:

- Wrong HTTP method on a known path, trailing slashes, `HEAD`/`OPTIONS`
- Request bodies over 16 KB, repeated query parameters, percent-encoding
- IDs or `exp` values beyond 2^53
- `capacity` written as `10.0` or `1e1`
- Calendar-invalid dates that still match the `starts_at` pattern
- Non-ASCII input (load-test payloads are plain ASCII)
