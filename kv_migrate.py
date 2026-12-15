"""
Copy pr-raiser's Upstash store into Postgres, once.

    python kv_migrate.py [--dry-run] [--force]

Needs both stores configured: KV_REST_API_URL / KV_REST_API_TOKEN (or the
UPSTASH_REDIS_REST_* pair) and DATABASE_URL. Meant to run right after the bot
switched to Postgres, so it merges rather than overwrites and nothing written in
between is lost:
  - counters (prlb:YYYY-MM, prlb:total, and the *_count fields of prlb:calls)
    are added to whatever Postgres already counted;
  - watcher hashes (prwatch:*) keep the Postgres value, except that a note
    replaces an empty one; other hash fields keep the Postgres value;
  - sets are unioned; a TTL is carried over (the later expiry wins).
Everything is written in one transaction, then a marker (hash pr-raiser:meta,
field kv_migrated_at) stops a second run from adding the counters again; --force
skips that check. Upstash is only read, so it stays as a backup.
"""
import re
import sys
from collections import Counter
from datetime import datetime, timezone

import kv

META_KEY = "pr-raiser:meta"
MARKER = "kv_migrated_at"
COUNTER_KEY = re.compile(r"^prlb:(\d{4}-\d{2}|total)$")


def _upstash_keys():
    cursor, keys = "0", []
    while True:
        cursor, batch = kv._command(["SCAN", cursor, "COUNT", 1000])
        keys += batch
        if str(cursor) == "0":
            return sorted(set(keys))


def read_upstash():
    """[(key, type, ttl_seconds_or_None, data)] for every key in Upstash."""
    out = []
    for key in _upstash_keys():
        kind = kv._command(["TYPE", key])
        ttl = kv._command(["TTL", key])
        ttl = int(ttl) if ttl is not None and int(ttl) > 0 else None
        if kind == "hash":
            res = kv._command(["HGETALL", key]) or []
            data = {res[i]: res[i + 1] for i in range(0, len(res) - 1, 2)}
        elif kind == "set":
            data = list(kv._command(["SMEMBERS", key]) or [])
        else:
            data = None
        out.append((key, kind, ttl, data))
    return out


def _is_counter(key, field):
    return bool(COUNTER_KEY.match(key)) or (key == "prlb:calls" and field.endswith("_count"))


def migrate(items, conn):
    """Merge `items` (from read_upstash) into Postgres on `conn`; returns stats."""
    q, stats = kv._q, Counter()
    for key, kind, ttl, data in items:
        prefix = key.split(":", 1)[0]          # prwatch, prnotif, prlb
        if kind == "hash":
            for field, value in data.items():
                params = {"key": key, "f": field, "v": value}
                if _is_counter(key, field):
                    conn.execute(q("INSERT INTO {s}.kv_hash (key, field, value) VALUES (%(key)s, %(f)s, %(v)s) "
                                   "ON CONFLICT (key, field) DO UPDATE "
                                   "SET value = (kv_hash.value::bigint + EXCLUDED.value::bigint)::text"), params)
                    stats["counters added"] += 1
                elif key.startswith("prwatch:"):
                    conn.execute(q("INSERT INTO {s}.kv_hash (key, field, value) VALUES (%(key)s, %(f)s, %(v)s) "
                                   "ON CONFLICT (key, field) DO UPDATE SET value = EXCLUDED.value "
                                   "WHERE kv_hash.value = '' AND EXCLUDED.value <> ''"), params)
                    stats["hash fields"] += 1
                else:
                    conn.execute(q("INSERT INTO {s}.kv_hash (key, field, value) VALUES (%(key)s, %(f)s, %(v)s) "
                                   "ON CONFLICT DO NOTHING"), params)
                    stats["hash fields"] += 1
        elif kind == "set":
            conn.execute(q("INSERT INTO {s}.kv_set (key, member) SELECT %(key)s, m FROM unnest(%(ms)s::text[]) AS m "
                           "ON CONFLICT DO NOTHING"), {"key": key, "ms": data})
            stats["set members"] += len(data)
        else:
            stats[f"skipped ({kind})"] += 1
            continue
        if ttl:
            conn.execute(q("INSERT INTO {s}.kv_expiry (key, expires_at) "
                           "VALUES (%(key)s, now() + make_interval(secs => %(t)s)) "
                           "ON CONFLICT (key) DO UPDATE "
                           "SET expires_at = greatest(kv_expiry.expires_at, EXCLUDED.expires_at)"),
                         {"key": key, "t": ttl})
            stats["ttls"] += 1
        stats["keys"] += 1
        stats[f"keys {prefix}"] += 1
    return stats


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    dry, force = "--dry-run" in argv, "--force" in argv
    if not kv.upstash_available() or not kv.postgres_available():
        print("needs both Upstash (KV_REST_API_URL/TOKEN) and DATABASE_URL", file=sys.stderr)
        return 2
    done = kv.pg("SELECT value FROM {s}.kv_hash WHERE key = %(key)s AND field = %(f)s",
                 {"key": META_KEY, "f": MARKER}, "one")
    if done and not force:
        print(f"already migrated at {done[0]}; --force to run again (counters would be added twice)",
              file=sys.stderr)
        return 1
    items = read_upstash()
    print(f"upstash: {len(items)} keys", Counter(k for _, k, _, _ in items))
    if dry:
        return 0
    with kv._get_pool().connection() as conn:
        kv._ensure_schema(conn)
        with conn.transaction():
            stats = migrate(items, conn)
            conn.execute(kv._q("INSERT INTO {s}.kv_hash (key, field, value) VALUES (%(key)s, %(f)s, %(v)s) "
                               "ON CONFLICT (key, field) DO UPDATE SET value = EXCLUDED.value"),
                         {"key": META_KEY, "f": MARKER,
                          "v": datetime.now(timezone.utc).isoformat(timespec="seconds")})
    for name, n in sorted(stats.items()):
        print(f"  {name}: {n}")
    print("migrated")
    return 0


if __name__ == "__main__":
    sys.exit(main())
