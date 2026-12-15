"""
Data for the public dashboard (GET /api/dashboard).

Public by design, so it carries names and counts only: never a repo name, PR
number, title or raw Slack ID. Rankings come from the leaderboard counters (so
they include the frozen pre-counter history); pipeline metrics and the activity
feed come from pr_events, which only the Postgres store has. Everyone is ranked,
the maintainer included.

One payload is computed at most every CACHE_SECONDS whatever the traffic, so the
page's polling never adds load on the database or Slack.
"""
import hashlib
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

import requests

import bot
import events
import kv
import leaderboard

CACHE_SECONDS = 10
NAME_TTL = 6 * 3600           # Slack display names and avatars
ANON_TTL = 300                # a failed lookup (no users:read yet, Slack down) is retried soon
HEALTH_TTL = 30 * 60          # GitHub token and Slack auth checks
WINDOW_DAYS = 30              # pipeline metrics window
STARTED_AT = datetime.now(timezone.utc)

_lock = threading.Lock()
_cache = {"at": 0.0, "payload": None}
_names = {}                   # uid -> (expires monotonic, {"name", "avatar"})
_health = {"at": 0.0, "github": None, "slack": None}
_last_slack_event = {"at": None}


def note_slack_event():
    """Called for every Slack request the app accepted."""
    _last_slack_event["at"] = datetime.now(timezone.utc)


def _iso(dt):
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z") if dt else None


def public_id(uid):
    return hashlib.sha256(f"pr-raiser:{uid}".encode()).hexdigest()[:10]


def _anon(uid):
    return {"name": f"Teammate {uid[-4:].upper()}", "avatar": None}


# --- people -------------------------------------------------------------------------

def _lookup(client, uid):
    try:
        user = client.users_info(user=uid)["user"]
        prof = user.get("profile") or {}
        name = (prof.get("display_name") or prof.get("real_name")
                or user.get("real_name") or user.get("name"))
        # Only a photo the person uploaded (served from avatars.slack-edge.com). Slack's
        # default avatar is a Gravatar URL that redirects to WordPress's image CDN, which
        # the page's CSP blocks, and is_custom_image is not always sent: initials stand in.
        avatar = prof.get("image_72") or ""
        if not avatar.startswith("https://avatars.slack-edge.com/") or prof.get("is_custom_image") is False:
            avatar = None
        return NAME_TTL, {"name": name or _anon(uid)["name"], "avatar": avatar}
    except Exception:   # missing_scope until users:read is granted, or Slack down
        # Short-lived, so a newly granted scope shows names within minutes.
        return ANON_TTL, _anon(uid)


def people(client, uids):
    """{uid: {"name", "avatar"}}, from cache or Slack (users:read), in parallel."""
    now = time.monotonic()
    todo = [u for u in uids if u not in _names or _names[u][0] <= now]
    if todo and client is not None:
        with ThreadPoolExecutor(max_workers=min(8, len(todo))) as pool:
            for uid, (ttl, prof) in zip(todo, pool.map(lambda u: _lookup(client, u), todo)):
                _names[uid] = (now + ttl, prof)
    return {u: (_names[u][1] if u in _names else _anon(u)) for u in uids}


# --- ranking and history ------------------------------------------------------------

def _month_counts(key):
    try:
        return leaderboard.month_counts(key)
    except (requests.RequestException, RuntimeError):   # no store, or it is down
        return dict(leaderboard.BASELINE_MONTHS.get(key, {}))


def _all_time():
    try:
        return leaderboard.all_time_totals()
    except (requests.RequestException, RuntimeError):
        return dict(leaderboard.BASELINE_TOTALS)


def _ranked(counts, who):
    rows, rank, last = [], 0, None
    for i, (uid, n) in enumerate(sorted(counts.items(), key=lambda kv_: (-kv_[1], kv_[0]))):
        if n != last:
            rank, last = i + 1, n
        rows.append({"id": public_id(uid), "rank": rank, "count": n, **who[uid]})
    return rows


def _month_keys(now, n=12):
    keys, y, m = [], now.year, now.month
    for _ in range(n):
        keys.append(f"prlb:{y:04d}-{m:02d}")
        y, m = (y, m - 1) if m > 1 else (y - 1, 12)
    return list(reversed(keys))


def _history(now):
    keys = _month_keys(now)
    sums = {k: sum(leaderboard.BASELINE_MONTHS.get(k, {}).values()) for k in keys}
    if kv.backend() == "postgres":
        rows = kv.pg("SELECT key, sum(value::bigint) FROM {s}.kv_hash h WHERE key = ANY(%(keys)s) "
                     "AND NOT EXISTS (SELECT 1 FROM {s}.kv_expiry e WHERE e.key = h.key "
                     "AND e.expires_at <= now()) GROUP BY key", {"keys": keys}, "all")
        for k, n in rows:
            sums[k] += int(n)
    else:
        for k in keys:
            sums[k] = sum(_month_counts(k).values())
    return [{"month": k[5:], "label": datetime.strptime(k[5:], "%Y-%m").strftime("%b"),
             "prs": sums[k]} for k in keys]


# --- pipeline -----------------------------------------------------------------------

_PIPELINE_SQL = """
WITH w AS (SELECT * FROM {s}.pr_events WHERE at >= now() - make_interval(days => %(d)s)),
fails AS (SELECT * FROM w WHERE stage = 'build-failed' OR stage LIKE 'deployfail-%%'),
lead AS (
  SELECT extract(epoch FROM p.at - r.at) AS secs FROM w p
  JOIN {s}.pr_events r ON r.kind = 'raised' AND r.repo = p.repo AND r.pr = p.pr AND r.at <= p.at
  WHERE p.stage = 'deployed-prod'),
restore AS (
  SELECT extract(epoch FROM fix.at - f.at) AS secs FROM fails f
  CROSS JOIN LATERAL (SELECT min(s.at) AS at FROM {s}.pr_events s
                      WHERE s.repo = f.repo AND s.pr = f.pr AND s.stage LIKE 'deployed-%%'
                        AND s.at > f.at) fix
  WHERE fix.at IS NOT NULL),
days AS (
  SELECT d::date AS day FROM generate_series(
    (now() AT TIME ZONE 'Asia/Kolkata')::date - (%(d)s - 1),
    (now() AT TIME ZONE 'Asia/Kolkata')::date, interval '1 day') d),
daily AS (
  SELECT days.day,
         count(w.id) FILTER (WHERE w.kind = 'raised') AS raised,
         count(w.id) FILTER (WHERE w.stage LIKE 'deployed-%%') AS deploys,
         count(w.id) FILTER (WHERE w.stage = 'build-failed' OR w.stage LIKE 'deployfail-%%') AS failures
  FROM days LEFT JOIN w ON (w.at AT TIME ZONE 'Asia/Kolkata')::date = days.day
  GROUP BY days.day ORDER BY days.day),
feed AS (
  SELECT e.at, e.kind, e.stage, coalesce(e.actor, r.actor) AS who
  FROM {s}.pr_events e
  LEFT JOIN {s}.pr_events r ON e.kind = 'stage' AND r.kind = 'raised' AND r.repo = e.repo AND r.pr = e.pr
  ORDER BY e.at DESC LIMIT 8)
SELECT json_build_object(
  'since', (SELECT min(at) FROM {s}.pr_events),
  'raised', (SELECT count(*) FROM w WHERE kind = 'raised'),
  'uat', (SELECT count(*) FROM w WHERE stage = 'deployed-uat'),
  'staging', (SELECT count(*) FROM w WHERE stage = 'deployed-staging'),
  'live', (SELECT count(*) FROM w WHERE stage = 'deployed-prod'),
  'deployed', (SELECT count(*) FROM w WHERE stage LIKE 'deployed-%%'),
  'failed', (SELECT count(*) FROM fails),
  'lead_median', (SELECT percentile_cont(0.5) WITHIN GROUP (ORDER BY secs) FROM lead),
  'lead_n', (SELECT count(*) FROM lead),
  'restore_median', (SELECT percentile_cont(0.5) WITHIN GROUP (ORDER BY secs) FROM restore),
  'restore_n', (SELECT count(*) FROM restore),
  'daily', (SELECT coalesce(json_agg(json_build_object('day', day, 'raised', raised,
                    'deploys', deploys, 'failures', failures) ORDER BY day), '[]') FROM daily),
  'feed', (SELECT coalesce(json_agg(json_build_object('at', at, 'kind', kind, 'stage', stage, 'who', who)
                    ORDER BY at DESC), '[]') FROM feed))
"""

_STAGE_WORDS = {"deployed-uat": "reached UAT", "deployed-staging": "reached Staging",
                "deployed-prod": "went live", "build-failed": "failed to build"}


def _feed_text(kind, stage):
    if kind == events.RAISED:
        return "raised a PR"
    if stage in _STAGE_WORDS:
        return _STAGE_WORDS[stage]
    if stage.startswith("deployfail-"):
        env = bot.ENV_LABELS.get(stage[len("deployfail-"):], stage[len("deployfail-"):].title())
        return f"failed to deploy to {env}"
    if stage.startswith("deployed-"):
        env = bot.ENV_LABELS.get(stage[len("deployed-"):], stage[len("deployed-"):].title())
        return f"reached {env}"
    return "moved along"


def _pipeline(client):
    """(pipeline dict, feed list, db round trip ms) — Postgres only."""
    t = time.monotonic()
    row = kv.pg(_PIPELINE_SQL, {"d": WINDOW_DAYS}, "one")
    db_ms = round((time.monotonic() - t) * 1000)
    p = row[0]
    rate = p["failed"] / (p["failed"] + p["deployed"]) if (p["failed"] + p["deployed"]) else None
    who = people(client, sorted({f["who"] for f in p["feed"] if f["who"]}))
    feed = [{"at": f["at"], "who": who[f["who"]]["name"] if f["who"] else None,
             "avatar": who[f["who"]]["avatar"] if f["who"] else None,
             "id": public_id(f["who"]) if f["who"] else None,
             "kind": f["kind"], "what": _feed_text(f["kind"], f["stage"]),
             "tone": ("raised" if f["kind"] == events.RAISED else "bad" if "fail" in f["stage"]
                      else "live" if f["stage"] == "deployed-prod" else "ok")}
            for f in p["feed"]]
    hours = lambda s: round(s / 3600, 1) if s is not None else None  # noqa: E731
    pipeline = {
        "available": True, "window_days": WINDOW_DAYS, "since": p["since"],
        "stages": {k: p[k] for k in ("raised", "uat", "staging", "live", "failed")},
        "dora": {
            "deploys_per_week": round(p["live"] / (WINDOW_DAYS / 7), 1),
            "lead_time_hours": hours(p["lead_median"]), "lead_samples": p["lead_n"],
            "change_failure_rate": round(rate, 3) if rate is not None else None,
            "restore_hours": hours(p["restore_median"]), "restore_samples": p["restore_n"],
        },
        "daily": p["daily"],
    }
    return pipeline, feed, db_ms


# --- health -------------------------------------------------------------------------

def _check_health(client):
    now = time.monotonic()
    if now - _health["at"] < HEALTH_TTL and _health["github"] is not None:
        return
    names = bot.token_env_names()

    def ok(env):
        try:
            return requests.get(f"{bot.GITHUB_API}/user", headers=bot._auth_headers(os.environ[env]),
                                timeout=10).ok
        except requests.RequestException:
            return False

    with ThreadPoolExecutor(max_workers=max(1, len(names))) as pool:
        good = sum(pool.map(ok, names))
    try:
        slack_ok = bool(client.auth_test().get("ok")) if client is not None else None
    except Exception:
        slack_ok = False
    _health.update(at=now, github={"tokens_ok": good, "tokens": len(names)}, slack=slack_ok)


def _health_block(client, db_ms):
    _check_health(client)
    disc = bot._ORG_DISCOVERY.get(bot.DEFAULT_REPO_OWNER.lower()) or {}
    refreshed = (datetime.now(timezone.utc) - timedelta(seconds=time.monotonic() - disc["at"])
                 if disc.get("at") else None)
    posted = []
    try:
        posted = sorted(kv.smembers(leaderboard.POSTED_KEY) or []) if kv.kv_available() else []
    except requests.RequestException:
        pass
    now = datetime.now(timezone.utc)
    nxt = now.replace(day=1, hour=4, minute=10, second=0, microsecond=0)   # pr-raiser-leaderboard.timer
    if nxt <= now:
        nxt = (nxt + timedelta(days=32)).replace(day=1)
    gh = _health["github"] or {"tokens_ok": 0, "tokens": 0}
    return {
        "bot": {"status": "ok", "version": (os.environ.get("VERCEL_GIT_COMMIT_SHA") or "")[:7] or None,
                "up_since": _iso(STARTED_AT), "store": kv.backend(), "db_ms": db_ms},
        "slack": {"status": "ok" if _health["slack"] else ("down" if _health["slack"] is False else "unknown"),
                  "last_event_at": _iso(_last_slack_event["at"])},
        "github": {"status": "ok" if gh["tokens"] and gh["tokens_ok"] == gh["tokens"]
                   else ("degraded" if gh["tokens_ok"] else "down"),
                   "tokens_ok": gh["tokens_ok"], "tokens": gh["tokens"],
                   "repos_visible": len(disc.get("repos") or []), "refreshed_at": _iso(refreshed)},
        "leaderboard": {"last_posted": posted[-1][len("prlb:"):] if posted else None,
                        "next_run": _iso(nxt)},
    }



# --- payload ------------------------------------------------------------------------

def compute(client):
    now = datetime.now(bot.IST)
    month_key = bot.lb_month_key(now)
    month = _month_counts(month_key)
    totals = _all_time()
    who = people(client, sorted(set(month) | set(totals)))
    pipeline, feed, db_ms = ({"available": False, "window_days": WINDOW_DAYS}, [], None)
    if events.enabled():
        pipeline, feed, db_ms = _pipeline(client)
    return {
        "generated_at": _iso(datetime.now(timezone.utc)),
        "month": {"key": month_key[len("prlb:"):], "label": f"{now:%B %Y}"},
        "ranking": {"month": _ranked(month, who), "all_time": _ranked(totals, who),
                    "month_total": sum(month.values()), "all_time_total": sum(totals.values())},
        "history": _history(now),
        "pipeline": pipeline,
        "feed": feed,
        "health": _health_block(client, db_ms),
    }


def payload(client):
    """The cached payload; recomputed at most every CACHE_SECONDS."""
    with _lock:
        if _cache["payload"] is None or time.monotonic() - _cache["at"] >= CACHE_SECONDS:
            _cache["payload"] = compute(client)
            _cache["at"] = time.monotonic()
        return _cache["payload"]
