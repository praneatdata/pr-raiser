"""
The bot's small key-value store: /track watchers, build-notification dedup and
leaderboard tallies, as Redis-style hashes and sets with optional TTLs.

Why a KV store: /track used to record watchers by editing the PR body, which
needs *push* access the bot usually lacks on other people's PRs (GitHub masks
the denied write as a 404). Keying the state by owner/repo#number needs no write
to the target repo, only that the bot can *read* the PR.

It lives in Postgres (DATABASE_URL): tables kv_hash, kv_set and kv_expiry in schema
PR_RAISER_DB_SCHEMA (default pr_raiser), created on first use. Without DATABASE_URL,
kv_available() is False and callers fall back to the old PR-body markers.

Every failure raises KVError, a requests.RequestException, which callers already
catch and degrade on.
"""
import os
import threading

import requests


class KVError(requests.RequestException):
    """A store call failed."""


def backend():
    """'postgres', or None when there is no store."""
    return "postgres" if os.environ.get("DATABASE_URL") else None


def kv_available():
    return backend() is not None


# --- Postgres ---------------------------------------------------------------------

_pool = None
_pool_lock = threading.Lock()
_schema_lock = threading.Lock()
_schema_ready = False


def schema_name():
    return os.environ.get("PR_RAISER_DB_SCHEMA") or "pr_raiser"


def _q(text):
    """SQL with {s} replaced by the quoted schema name."""
    from psycopg import sql
    return sql.SQL(text).format(s=sql.Identifier(schema_name()))


_DDL = [
    """CREATE TABLE IF NOT EXISTS {s}.kv_hash (
         key text NOT NULL, field text NOT NULL, value text NOT NULL,
         PRIMARY KEY (key, field))""",
    """CREATE TABLE IF NOT EXISTS {s}.kv_set (
         key text NOT NULL, member text NOT NULL,
         PRIMARY KEY (key, member))""",
    """CREATE TABLE IF NOT EXISTS {s}.kv_expiry (
         key text PRIMARY KEY, expires_at timestamptz NOT NULL)""",
    "CREATE INDEX IF NOT EXISTS kv_expiry_expires_at ON {s}.kv_expiry (expires_at)",
    # Append-only pipeline history for the dashboard (events.py). repo and pr stay
    # in the database: the public dashboard only ever shows names and counts.
    """CREATE TABLE IF NOT EXISTS {s}.pr_events (
         id bigserial PRIMARY KEY,
         at timestamptz NOT NULL DEFAULT now(),
         kind text NOT NULL,
         stage text NOT NULL DEFAULT '',
         repo text NOT NULL,
         pr integer NOT NULL,
         actor text)""",
    "CREATE UNIQUE INDEX IF NOT EXISTS pr_events_once ON {s}.pr_events (kind, repo, pr, stage)",
    "CREATE INDEX IF NOT EXISTS pr_events_at ON {s}.pr_events (at)",
    # The live PR cards (cards.py): one row per PR, written when its card changes.
    """CREATE TABLE IF NOT EXISTS {s}.pr_cards (
         repo text NOT NULL, pr integer NOT NULL,
         channel text NOT NULL, ts text NOT NULL,
         active boolean NOT NULL,
         state jsonb NOT NULL,
         created_at timestamptz NOT NULL DEFAULT now(),
         updated_at timestamptz NOT NULL DEFAULT now(),
         PRIMARY KEY (repo, pr))""",
]

# A key whose TTL has passed reads as absent (Redis semantics); expire() purges
# such keys, so they don't linger.
_LIVE = "NOT EXISTS (SELECT 1 FROM {s}.kv_expiry e WHERE e.key = %(key)s AND e.expires_at <= now())"


def _get_pool():
    global _pool
    if _pool is None:
        with _pool_lock:
            if _pool is None:
                from psycopg_pool import ConnectionPool
                # Idle connections close after a minute, so Neon's compute can
                # scale to zero between bursts; Neon's pooler is PgBouncer in
                # transaction mode, so no server-side prepared statements.
                _pool = ConnectionPool(
                    os.environ["DATABASE_URL"], min_size=0, max_size=4, max_idle=60,
                    timeout=15, open=True, name="pr-raiser-kv",
                    kwargs={"autocommit": True, "prepare_threshold": None,
                            "connect_timeout": 10, "application_name": "pr-raiser"},
                )
    return _pool


def _ensure_schema(conn):
    global _schema_ready
    if _schema_ready:
        return
    from psycopg import sql
    with _schema_lock:   # concurrent CREATE TABLE IF NOT EXISTS can still collide
        if _schema_ready:
            return
        exists = conn.execute("SELECT 1 FROM pg_namespace WHERE nspname = %s",
                              (schema_name(),)).fetchone()
        if not exists:   # CREATE SCHEMA IF NOT EXISTS would need database-level CREATE
            conn.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema_name())))
        for stmt in _DDL:
            conn.execute(_q(stmt))
        _schema_ready = True


def pg(query, params=None, fetch=None, retry=True):
    """Run one statement on the Postgres store: fetch None -> rowcount, 'one' ->
    first row, 'all' -> rows. A dropped connection (Neon scaled to zero, network
    blip) is retried once on a fresh one, unless retry=False: a counter or a claim
    must not run twice if the first attempt landed and only its reply was lost.
    Raises KVError."""
    if backend() is None:
        raise KVError("no store: DATABASE_URL is not set")
    import psycopg
    for attempt in ((1, 2) if retry else (2,)):
        try:
            with _get_pool().connection() as conn:
                _ensure_schema(conn)
                cur = conn.execute(_q(query), params)
                if fetch == "one":
                    return cur.fetchone()
                if fetch == "all":
                    return cur.fetchall()
                return cur.rowcount
        except psycopg.OperationalError as e:
            if attempt == 2:
                raise KVError(f"postgres: {e}") from e
        except psycopg.Error as e:
            raise KVError(f"postgres: {e}") from e


def _reset_for_tests():
    global _pool, _schema_ready
    if _pool is not None:
        _pool.close()
    _pool, _schema_ready = None, False


# --- the store's commands ---------------------------------------------------------

def hset(key, field, value, nx=False):
    """Set hash field; 1 if the field is new, else 0. nx=True (HSETNX) only sets
    when the field is absent, so a plain re-add never clobbers an existing note."""
    if nx:
        return pg("INSERT INTO {s}.kv_hash (key, field, value) VALUES (%(key)s, %(f)s, %(v)s) "
                  "ON CONFLICT DO NOTHING", {"key": key, "f": str(field), "v": str(value)})
    row = pg("INSERT INTO {s}.kv_hash (key, field, value) VALUES (%(key)s, %(f)s, %(v)s) "
             "ON CONFLICT (key, field) DO UPDATE SET value = EXCLUDED.value "
             "RETURNING (xmax = 0)", {"key": key, "f": str(field), "v": str(value)}, "one")
    return 1 if row and row[0] else 0


def hget(key, field):
    """One hash field's value, or None when absent."""
    row = pg("SELECT value FROM {s}.kv_hash WHERE key = %(key)s AND field = %(f)s AND " + _LIVE,
             {"key": key, "f": str(field)}, "one")
    return row[0] if row else None


def hgetall(key):
    """The hash as a dict of strings ({} when absent)."""
    rows = pg("SELECT field, value FROM {s}.kv_hash WHERE key = %(key)s AND " + _LIVE,
              {"key": key}, "all")
    return {f: v for f, v in rows}


def hdel(key, field):
    """Remove a hash field; returns how many were removed (0 or 1)."""
    return pg("DELETE FROM {s}.kv_hash WHERE key = %(key)s AND field = %(f)s",
              {"key": key, "f": str(field)})


def hset_many(key, mapping):
    """Set several hash fields in one round trip; returns how many were new."""
    if not mapping:
        return 0
    rows = pg("INSERT INTO {s}.kv_hash (key, field, value) "
              "SELECT %(key)s, f, v FROM unnest(%(fs)s::text[], %(vs)s::text[]) AS t(f, v) "
              "ON CONFLICT (key, field) DO UPDATE SET value = EXCLUDED.value "
              "RETURNING (xmax = 0)",
              {"key": key, "fs": [str(k) for k in mapping], "vs": [str(v) for v in mapping.values()]},
              "all")
    return sum(1 for (new,) in rows if new)


def hincrby(key, field, amount=1):
    """Add to a hash field (creating it at 0 first) and return the new value.
    Atomic, so concurrent PR opens can't lose a count the way read-modify-write would."""
    row = pg("INSERT INTO {s}.kv_hash (key, field, value) VALUES (%(key)s, %(f)s, %(n)s::text) "
             "ON CONFLICT (key, field) DO UPDATE "
             "SET value = (kv_hash.value::bigint + %(n)s)::text RETURNING value::bigint",
             {"key": key, "f": str(field), "n": int(amount)}, "one", retry=False)
    return row[0]


def expire(key, seconds):
    """Give a key a TTL so it cleans itself up instead of living forever."""
    # Also purge every other key whose TTL has passed: this runs on each reported
    # build status, which is often enough to keep the tables small.
    pg("""WITH gone AS (
            DELETE FROM {s}.kv_expiry WHERE expires_at <= now() AND key <> %(key)s RETURNING key),
          h AS (DELETE FROM {s}.kv_hash WHERE key IN (SELECT key FROM gone)),
          st AS (DELETE FROM {s}.kv_set WHERE key IN (SELECT key FROM gone))
          SELECT count(*) FROM gone""", {"key": key}, "one")
    pg("INSERT INTO {s}.kv_expiry (key, expires_at) "
       "VALUES (%(key)s, now() + make_interval(secs => %(t)s)) "
       "ON CONFLICT (key) DO UPDATE SET expires_at = EXCLUDED.expires_at",
       {"key": key, "t": int(seconds)})
    return 1


def sadd(key, *members):
    """Add members to a set; returns how many were NEW. That count is what makes
    an atomic claim possible: exactly one racing caller sees 1 for a member."""
    if not members:
        return 0
    return pg("INSERT INTO {s}.kv_set (key, member) SELECT %(key)s, m FROM unnest(%(ms)s::text[]) AS m "
              "ON CONFLICT DO NOTHING", {"key": key, "ms": [str(m) for m in members]}, retry=False)


def srem(key, *members):
    if not members:
        return 0
    return pg("DELETE FROM {s}.kv_set WHERE key = %(key)s AND member = ANY(%(ms)s::text[])",
              {"key": key, "ms": [str(m) for m in members]})


def smembers(key):
    rows = pg("SELECT member FROM {s}.kv_set WHERE key = %(key)s AND " + _LIVE, {"key": key}, "all")
    return [m for (m,) in rows]
