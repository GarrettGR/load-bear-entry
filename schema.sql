-- Load Bear: fixed schema.
-- Submissions must NOT alter this schema (no new tables, columns,
-- indexes, triggers or views). The seed database already contains it.

PRAGMA journal_mode = WAL;

CREATE TABLE users (
  id         INTEGER PRIMARY KEY,
  handle     TEXT    NOT NULL UNIQUE,
  created_at TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);

CREATE TABLE events (
  id         INTEGER PRIMARY KEY,
  host_id    INTEGER NOT NULL REFERENCES users(id),
  title      TEXT    NOT NULL,
  city       TEXT    NOT NULL,
  starts_at  TEXT    NOT NULL,            -- UTC, 'YYYY-MM-DDTHH:MM:SS.sssZ'
  capacity   INTEGER NOT NULL CHECK (capacity BETWEEN 1 AND 10000),
  created_at TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);

CREATE INDEX events_by_start      ON events (starts_at, id);
CREATE INDEX events_by_city_start ON events (city, starts_at, id);

-- One row per RSVP. A user holds at most one ticket per event.
-- Ticket ids only ever increase, so "most recent" = highest id.
CREATE TABLE tickets (
  id         INTEGER PRIMARY KEY AUTOINCREMENT,
  user_id    INTEGER NOT NULL REFERENCES users(id),
  event_id   INTEGER NOT NULL REFERENCES events(id),
  created_at TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
  UNIQUE (user_id, event_id)
);

CREATE INDEX tickets_by_event ON tickets (event_id);
