"""
Pipeline history for the dashboard: one row per PR the bot raised and per
build/deploy stage a PR reached (table pr_events, created by kv.py).

Postgres store only; a no-op otherwise. Best-effort: recording never raises, so
history can't break the reply it describes. Each (kind, repo, pr, stage) is kept
once, because BuildBot edits one message as its pipeline runs and Slack retries.
repo and pr stay in the database: the public dashboard shows names and counts only.
"""
import logging

import kv

log = logging.getLogger("pr-raiser")

RAISED = "raised"
STAGE = "stage"


def enabled():
    return kv.backend() == "postgres"


def record(kind, owner, repo, number, stage="", actor=None):
    """True if this event is new."""
    if not enabled():
        return False
    try:
        return kv.pg(
            "INSERT INTO {s}.pr_events (kind, stage, repo, pr, actor) "
            "VALUES (%(k)s, %(st)s, %(r)s, %(n)s, %(a)s) ON CONFLICT DO NOTHING",
            {"k": kind, "st": stage or "", "r": f"{owner}/{repo}".lower(),
             "n": int(number), "a": actor},
            retry=False) == 1
    except Exception as e:
        log.warning("dashboard event %s %s for %s/%s#%s not recorded: %s",
                    kind, stage, owner, repo, number, e)
        return False


def pr_raised(owner, repo, number, requester):
    return record(RAISED, owner, repo, number, actor=requester)


def stage_reached(owner, repo, number, slug):
    """slug as in bot._build_statuses: build-failed, deployed-<env>, deployfail-<env>."""
    return record(STAGE, owner, repo, number, stage=slug)
