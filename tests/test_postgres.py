"""The Postgres store (kv.py), pipeline events, the Upstash -> Postgres migration
and the dashboard payload, against a real Postgres.

Set TEST_DATABASE_URL (CI runs a postgres service); each test gets its own
throwaway schema. Skipped otherwise.
"""
import json
import os
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
import requests

import bot
import dashboard
import events
import kv
import kv_migrate

TEST_DB = os.environ.get("TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(not TEST_DB, reason="set TEST_DATABASE_URL to run the Postgres tests")


@pytest.fixture(autouse=True)
def store(_no_org_discovery, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", TEST_DB)
    monkeypatch.setenv("PR_RAISER_DB_SCHEMA", "t_" + uuid.uuid4().hex[:12])
    kv._reset_for_tests()
    dashboard._cache.update(at=0.0, payload=None)
    dashboard._names.clear()
    yield
    try:
        kv.pg("DROP SCHEMA IF EXISTS {s} CASCADE")
    finally:
        kv._reset_for_tests()


# --- kv commands ----------------------------------------------------------------------

def test_backend_is_postgres():
    assert kv.backend() == "postgres" and kv.kv_available()


def test_hash_commands():
    assert kv.hset("h", "a", "1", nx=True) == 1
    assert kv.hset("h", "a", "2", nx=True) == 0          # HSETNX never clobbers
    assert kv.hget("h", "a") == "1"
    assert kv.hset("h", "a", "3") == 0                   # update: not a new field
    assert kv.hset("h", "b", "") == 1
    assert kv.hgetall("h") == {"a": "3", "b": ""}
    assert kv.hset_many("h", {"b": "x", "c": 5}) == 1    # only c is new
    assert kv.hgetall("h") == {"a": "3", "b": "x", "c": "5"}
    assert kv.hget("h", "nope") is None and kv.hgetall("missing") == {}


def test_hincrby_is_atomic_under_concurrency():
    def bump():
        for _ in range(25):
            kv.hincrby("prlb:total", "U1", 1)
    threads = [threading.Thread(target=bump) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert kv.hget("prlb:total", "U1") == "100"
    assert kv.hincrby("prlb:total", "U1", 5) == 105


def test_sadd_claim_has_exactly_one_winner():
    wins = []
    threads = [threading.Thread(target=lambda: wins.append(kv.sadd("prnotif:a/b#1", "deployed-uat")))
               for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sorted(wins) == [0] * 7 + [1]
    assert kv.sadd("prnotif:a/b#1", "deployed-uat", "deployed-prod") == 1
    assert kv.srem("prnotif:a/b#1", "deployed-uat", "nope") == 1
    assert kv.smembers("prnotif:a/b#1") == ["deployed-prod"]


def test_expired_keys_read_as_absent_and_get_purged():
    kv.sadd("old", "x")
    kv.hset("oldh", "f", "v")
    kv.expire("old", 3600)
    kv.expire("oldh", 3600)
    kv.pg("UPDATE {s}.kv_expiry SET expires_at = now() - interval '1 second'")
    assert kv.smembers("old") == [] and kv.hgetall("oldh") == {} and kv.hget("oldh", "f") is None
    kv.sadd("new", "y")
    kv.expire("new", 3600)                               # purges the expired keys' rows
    assert kv.pg("SELECT count(*) FROM {s}.kv_set WHERE key = 'old'", fetch="one")[0] == 0
    assert kv.pg("SELECT count(*) FROM {s}.kv_hash WHERE key = 'oldh'", fetch="one")[0] == 0
    assert kv.smembers("new") == ["y"]


def test_store_errors_are_request_exceptions(monkeypatch):
    import psycopg

    def down():
        raise psycopg.OperationalError("connection refused")
    with monkeypatch.context() as m:                     # undone before the schema is dropped
        m.setattr(kv, "_get_pool", down)
        with pytest.raises(requests.RequestException):
            kv.hget("h", "a")
        bot.record_pr_raised("U1")                       # degrades: logs, never raises


# --- events ---------------------------------------------------------------------------

def test_events_are_recorded_once():
    assert events.pr_raised("VMockInc", "Repo", 7, "U1") is True
    assert events.pr_raised("vmockinc", "repo", 7, "U1") is False
    assert events.stage_reached("vmockinc", "repo", 7, "deployed-uat") is True
    assert events.stage_reached("vmockinc", "repo", 7, "deployed-uat") is False
    assert kv.pg("SELECT count(*) FROM {s}.pr_events", fetch="one")[0] == 2


# --- migration ------------------------------------------------------------------------

class FakeUpstash:
    def __init__(self, data, ttls=None):
        self.data, self.ttls = data, ttls or {}

    def __call__(self, cmd, timeout=10):
        op, args = cmd[0], cmd[1:]
        if op == "SCAN":
            return ["0", list(self.data)]
        key = args[0]
        val = self.data.get(key)
        if op == "TYPE":
            return "hash" if isinstance(val, dict) else "set" if isinstance(val, set) else "none"
        if op == "TTL":
            return self.ttls.get(key, -1)
        if op == "HGETALL":
            return [x for kv_ in val.items() for x in kv_]
        if op == "SMEMBERS":
            return sorted(val)
        raise AssertionError(op)


def test_migration_merges_and_runs_once(monkeypatch, capsys):
    monkeypatch.setenv("KV_REST_API_URL", "https://example.invalid")
    monkeypatch.setenv("KV_REST_API_TOKEN", "t")
    # Written to Postgres after the switch, before the migration ran.
    kv.hincrby("prlb:total", "U1", 2)
    kv.hset("prwatch:a/b#1", "U1", "")
    kv.sadd("prlb:posted", "prlb:2026-12")
    monkeypatch.setattr(kv, "_command", FakeUpstash({
        "prlb:total": {"U1": "5", "U2": "3"},
        "prlb:2026-11": {"U1": "1"},
        "prlb:calls": {"cron_count": "4", "last_cron_at": "2026-11-01T09:30:00+05:30"},
        "prwatch:a/b#1": {"U1": "run the SSO check", "U3": ""},
        "prnotif:a/b#1": {"deployed-uat"},
        "prlb:posted": {"prlb:2026-10", "prlb:2026-11"},
        "tt:session:abc": {"another": "app"},            # shares the Upstash db: never copied
    }, ttls={"prnotif:a/b#1": 3600}))
    monkeypatch.setattr(kv_migrate, "_pipeline", lambda cmds: [kv._command(c) for c in cmds])

    assert kv_migrate.main(["--dry-run"]) == 0
    assert kv.hget("prlb:total", "U2") is None           # dry run wrote nothing

    assert kv_migrate.main([]) == 0
    assert kv.hgetall("prlb:total") == {"U1": "7", "U2": "3"}             # counters added
    assert kv.hget("prlb:calls", "cron_count") == "4"
    assert kv.hgetall("prwatch:a/b#1") == {"U1": "run the SSO check", "U3": ""}  # note replaces ""
    assert kv.smembers("prnotif:a/b#1") == ["deployed-uat"]
    assert sorted(kv.smembers("prlb:posted")) == ["prlb:2026-10", "prlb:2026-11", "prlb:2026-12"]
    assert kv.pg("SELECT count(*) FROM {s}.kv_expiry WHERE key = 'prnotif:a/b#1'", fetch="one")[0] == 1

    assert kv.hgetall("tt:session:abc") == {}
    assert kv_migrate.main([]) == 1                      # never adds the counters twice
    assert kv.hget("prlb:total", "U1") == "7"


# --- dashboard ------------------------------------------------------------------------

class FakeSlack:
    NAMES = {"U08V0KSE092": "Sagnik", "U1": "Asha"}

    def users_info(self, user):
        if user not in self.NAMES:
            raise RuntimeError("user_not_found")
        name = self.NAMES[user]
        return {"user": {"profile": {"display_name": name,
                                     "image_72": f"https://avatars.slack-edge.com/{name.lower()}.png"}}}

    def auth_test(self):
        return {"ok": True}


def _event(kind, repo, pr, at, stage="", actor=None):
    kv.pg("INSERT INTO {s}.pr_events (at, kind, stage, repo, pr, actor) "
          "VALUES (%(at)s, %(k)s, %(st)s, %(r)s, %(n)s, %(a)s)",
          {"at": at, "k": kind, "st": stage, "r": repo, "n": pr, "a": actor})


def test_dashboard_payload_is_public_safe_and_measures_the_pipeline(monkeypatch):
    monkeypatch.setattr(dashboard.requests, "get", lambda *a, **k: SimpleNamespace(ok=True))
    monkeypatch.setattr(dashboard, "_health", {"at": 0.0, "github": None, "slack": None})
    month = bot.lb_month_key()
    kv.hincrby(month, "U08V0KSE092", 4)                  # the maintainer is ranked too
    kv.hincrby(month, "U1", 2)
    kv.hincrby(month, "U2", 2)
    t0 = datetime.now(timezone.utc) - timedelta(days=2)
    secret = "vmockinc/very-secret-repo"
    _event("raised", secret, 987654, t0, actor="U1")
    _event("stage", secret, 987654, t0 + timedelta(hours=2), "deployed-prod")
    _event("stage", "vmockinc/other", 555111, t0, "build-failed")
    _event("stage", "vmockinc/other", 555111, t0 + timedelta(minutes=30), "deployed-uat")

    p = dashboard.compute(FakeSlack())
    dump = json.dumps(p)
    for leaked in ("very-secret-repo", "987654", "555111", "vmockinc", "U08V0KSE092"):
        assert leaked not in dump, leaked

    ranked = p["ranking"]["month"]
    assert [r["count"] for r in ranked] == [4, 2, 2]
    assert ranked[0]["name"] == "Sagnik"
    assert [r["rank"] for r in ranked] == [1, 2, 2]      # ties share a rank
    assert any(r["name"] == "Teammate U2" and r["avatar"] is None for r in ranked)

    pl = p["pipeline"]
    assert pl["available"] and pl["stages"] == {"raised": 1, "uat": 1, "staging": 0, "live": 1, "failed": 1}
    assert pl["dora"]["lead_time_hours"] == 2.0
    assert pl["dora"]["restore_hours"] == 0.5
    assert pl["dora"]["change_failure_rate"] == round(1 / 3, 3)
    assert len(pl["daily"]) == dashboard.WINDOW_DAYS
    assert [f["what"] for f in p["feed"]][:1] == ["went live"]
    assert p["feed"][0]["who"] == "Asha"
    assert p["health"]["github"]["status"] == "ok" and p["health"]["bot"]["store"] == "postgres"


# --- live PR cards (cards.py) ---------------------------------------------------------

@pytest.fixture
def cards_on(monkeypatch):
    """Cards on against the real store, with Slack and GitHub faked; the loop is not started."""
    import cards
    slack = SimpleNamespace(
        edits=[], chat_postMessage=lambda **kw: {"channel": kw["channel"], "ts": "10.5"},
        chat_getPermalink=lambda **kw: {"permalink": "https://slack.test/x"})
    slack.chat_update = lambda **kw: slack.edits.append(kw)
    for name, value in dict(_client=slack, _headers=lambda p: {"Authorization": "t"}, _cards={}, _recent={},
                            _held={}, _repos=lambda: ["Widgets"], _tag=bot.taggers(slack)[0], _tag_pr=bot.taggers(slack)[1],
                            _runs={}, _carried=set(), _channel=None).items():
        monkeypatch.setattr(cards, name, value)
    monkeypatch.setattr(cards.rollouts, "_releases", {})
    return SimpleNamespace(cards=cards, slack=slack)


CARD_P = {"owner": "Acme", "repo": "Widgets", "api_head": "feature", "base_branch": "uat", "requester": "U1"}
CARD_PR = {"number": 7, "html_url": "https://github.com/Acme/Widgets/pull/7", "title": "Fix “it” {now} 100%"}


def open_node(**kw):
    return {"title": CARD_PR["title"], "state": "OPEN", "headRefOid": "h1", "baseRefName": "uat", **kw}


def test_a_card_survives_a_restart(cards_on, monkeypatch):
    cards = cards_on.cards
    assert cards.post(cards_on.slack, "C1", CARD_P, CARD_PR, "Opened", thread_ts="1.1")
    before = cards._cards[("acme/widgets", 7)].s
    cards._cards.clear()                                          # the bot restarts
    assert cards.find("acme", "WIDGETS", 7)["ts"] == "10.5"       # still known, from the table
    cards._restore()
    card = cards._cards[("acme/widgets", 7)]
    assert card.s == before and card.due == 0
    writes = []
    real = kv.pg
    monkeypatch.setattr(kv, "pg", lambda q, *a, **k: writes.append(q) or real(q, *a, **k))
    monkeypatch.setattr(cards, "fetch", lambda h, prs: [open_node()])
    cards._tick(0.0)
    cards._tick(0.0)
    first = len(writes)
    for c in cards._cards.values():
        c.due = 0
    cards._tick(0.0)
    assert first == 1 and len(writes) == 1                        # polling alone never touches the database


def test_a_finished_card_is_not_picked_up_again_and_old_ones_go(cards_on, monkeypatch):
    cards = cards_on.cards
    assert cards.post(cards_on.slack, "C1", CARD_P, CARD_PR, "Opened")
    monkeypatch.setattr(cards, "fetch", lambda h, prs: [open_node(state="CLOSED")])
    cards._tick(0.0)
    assert cards._cards == {} and cards.find("acme", "widgets", 7) is None
    cards._restore()
    assert cards._cards == {}
    assert kv.pg("SELECT active FROM {s}.pr_cards", fetch="all") == [(False,)]
    kv.pg("UPDATE {s}.pr_cards SET updated_at = now() - interval '91 days'")
    cards._restore()
    assert kv.pg("SELECT count(*) FROM {s}.pr_cards", fetch="one") == (0,)


def test_the_build_channel_is_remembered(cards_on):
    cards = cards_on.cards
    cards.on_build({"ts": "20.0", "attachments": [{"fields": [{"title": "pipeline-x-uat", "value": "STARTED"}]}]}, "CB")
    cards._channel = None
    cards._restore()
    assert cards._channel == "CB"


def test_start_turns_cards_on(cards_on, monkeypatch):
    cards = cards_on.cards
    monkeypatch.setattr(cards, "_loop", lambda client: None)
    assert cards.start(cards_on.slack, bot.gh_headers, list, print, print) is not None
    assert cards.status()["on"] is True and cards.status()["updating"] == 0


def test_a_uat_tag_waits_for_the_services_and_is_sent_once(cards_on, monkeypatch):
    cards, now = cards_on.cards, time.time()
    posts = []
    cards_on.slack.chat_postMessage = lambda **kw: posts.append(kw)
    monkeypatch.setattr(bot, "find_pr_for_commit", lambda *a: {"number": 7, "html_url": "https://gh.test/7", "body": ""})
    bot.kv_add_watchers("acme", "widgets", 7, {"U1": ""})

    def service(says, at):
        return {"ts": f"{at:.6f}", "bot_id": "B9", "attachments": [
            {"author_name": "helmrelease/widgets-api.uat-us", "text": f"Helm upgrade {says}"}]}
    built = {"ts": f"{now - 300:.6f}", "edited": {"ts": f"{now - 60:.6f}"}, "bot_id": "B1", "attachments": [
        {"footer": "run-1", "actions": [{"url": f"https://aws.test/?FullRepositoryId=Acme/Widgets&Commit={'a' * 40}"}],
         "fields": [{"title": "pipeline-shop-widgets-uat", "value": "SUCCEEDED"},
                    {"title": "Stages", "value": ":white_check_mark: Build\t:white_check_mark: DeployTo-uat-us"}]}]}
    for event in (service("has started", now - 90), built):
        bot.handle_message({**event, "channel": "CB", "subtype": "bot_message"}, say=None)
    assert posts == []
    done = service("succeeded", now - 5)
    bot.handle_message({**done, "channel": "CB", "subtype": "bot_message"}, say=None)
    cards_on.slack.conversations_history = lambda **kw: {"messages": [done, built]}
    cards._sync_builds(3600)
    assert [(p["channel"], p["thread_ts"], p["text"].split(" — ")[1]) for p in posts] == \
        [("CB", built["ts"], ":white_check_mark: Deployed on UAT")]
    assert kv.pg("SELECT stage FROM {s}.pr_events", fetch="all") == [("deployed-uat",)]


def test_a_tester_answers_after_the_card_stopped_updating(cards_on, monkeypatch):
    import handoff
    cards, slack = cards_on.cards, cards_on.slack
    monkeypatch.setattr(handoff, "_followers", bot.kv_get_watchers)
    assert cards.post(slack, "C1", CARD_P, CARD_PR, "Opened")
    handoff.set_testers("Acme/Widgets#7", ["U2", "U3"], "U1", "sign-in")
    assert kv.hget("prtesters:U1", "widgets") == "U2 U3"
    s = cards.amend("Acme", "Widgets", 7, lambda s: s.update(
        test={"who": ["U2", "U3"]}, noticed=s["changed"],
        gh=cards.snapshot(open_node(state="MERGED", mergedAt="2026-11-01T10:00:00Z"))))
    assert s["test"]["who"] == ["U2", "U3"] and cards._cards == {}     # merged long ago: it stopped
    assert kv.pg("SELECT active FROM {s}.pr_cards", fetch="one") == (False,)

    handoff.asked("Acme/Widgets#7", "uat", ["U2"], {"channel": "CB", "ts": "30.1"}, "please test it")
    body = {"user": {"id": "U2", "name": "bo"}, "container": {"channel_id": "CB"}, "message": {"thread_ts": "30.0"}}
    handoff.handle_works(ack=lambda: None, body=body, action={"value": "Acme/Widgets#7 uat"}, client=slack)
    assert slack.edits[-1]["channel"] == "CB" and slack.edits[-1]["ts"] == "30.1"
    state, active = kv.pg("SELECT state, active FROM {s}.pr_cards", fetch="one")
    assert state["test"]["uat"] == {"works": True, "by": "U2", "why": ""} and active is False
    saved = handoff.get("acme/widgets#7")
    assert (saved["who"], saved["by"], saved["note"]) == (["U2", "U3"], "U1", "sign-in")
    assert saved["asked"]["uat"]["works"] is True


def test_the_two_prs_of_a_change_are_linked_through_the_store(cards_on):
    cards = cards_on.cards
    for number, head, base in ((7, "widgets-uat", "uat"), (8, "widgets", "master")):
        p = {**CARD_P, "api_head": head, "head_branch": head, "base_branch": base}
        assert bot._post_card(cards_on.slack, "C1", p, "created", {**CARD_PR, "number": number}, "1.1")
    cards._cards.clear()
    kv.pg("UPDATE {s}.pr_cards SET active = false")
    first = cards.load("acme", "Widgets", 7)
    assert first["next"]["number"] == 8 and first["thread"] == "1.1"
    assert not cards._cards                                       # a card that stopped updating stays stopped
    assert {s["number"] for s in cards.recent("Acme", "widgets")} == {7, 8}
    kv.pg("UPDATE {s}.pr_cards SET updated_at = now() - interval '15 days' WHERE pr = 7")
    assert {s["number"] for s in cards.recent("acme", "widgets")} == {8} and cards.recent("acme", "gadgets") == []
    assert cards.load("acme", "gadgets", 7) is None


def test_unfollow_removes_one_watcher():
    bot.kv_add_watchers("acme", "widgets", 7, {"U1": "", "U2": "note"})
    assert kv.hdel(bot._kv_watch_key("acme", "widgets", 7), "U1") == 1
    assert kv.hdel(bot._kv_watch_key("acme", "widgets", 7), "U1") == 0
    assert bot.kv_get_watchers("acme", "widgets", 7) == {"U2": "note"}
