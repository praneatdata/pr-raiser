"""The store and the dashboard without a database."""
import json
from types import SimpleNamespace

import pytest

import dashboard
import kv


def test_without_a_database_there_is_no_store(monkeypatch):
    assert kv.backend() is None and not kv.kv_available()
    for call in (lambda: kv.hget("k", "f"), lambda: kv.smembers("k"), lambda: kv.sadd("k", "m")):
        with pytest.raises(kv.KVError):              # which callers catch and degrade on
            call()
    monkeypatch.setenv("DATABASE_URL", "postgresql://u:p@example.invalid/db")
    assert kv.backend() == "postgres" and kv.kv_available()


def test_dashboard_without_a_store_still_ranks_the_history(monkeypatch):
    monkeypatch.setattr(dashboard.requests, "get", lambda *a, **k: SimpleNamespace(ok=True))
    dashboard._names.clear()
    p = dashboard.compute(None)
    assert p["pipeline"] == {"available": False, "window_days": dashboard.WINDOW_DAYS}
    assert p["ranking"]["all_time"] and p["ranking"]["all_time_total"] > 0
    assert all(r["name"].startswith("Teammate ") for r in p["ranking"]["all_time"])
    assert "U08V0KSE092" not in json.dumps(p)


def test_a_failed_name_lookup_is_retried_within_minutes(monkeypatch):
    class NoScope:
        def users_info(self, user):
            raise RuntimeError("missing_scope")

    class Granted:
        def users_info(self, user):
            return {"user": {"profile": {"display_name": "Asha", "image_72": "https://avatars.slack-edge.com/a.png"}}}

    dashboard._names.clear()
    clock = [1000.0]
    monkeypatch.setattr(dashboard.time, "monotonic", lambda: clock[0])
    assert dashboard.people(NoScope(), ["U1"])["U1"]["name"] == "Teammate U1"
    assert dashboard.people(Granted(), ["U1"])["U1"]["name"] == "Teammate U1"   # still cached
    clock[0] += dashboard.ANON_TTL + 1
    assert dashboard.people(Granted(), ["U1"])["U1"] == {"name": "Asha", "avatar": "https://avatars.slack-edge.com/a.png"}
    clock[0] += dashboard.ANON_TTL + 1
    assert dashboard.people(NoScope(), ["U1"])["U1"]["name"] == "Asha"          # a real name lasts hours


def test_only_an_uploaded_photo_is_used_as_avatar():
    class Slack:
        def users_info(self, user):
            if user == "U1":       # an uploaded photo
                return {"user": {"profile": {"display_name": user,
                                             "image_72": "https://avatars.slack-edge.com/2026/u1_72.jpg"}}}
            return {"user": {"profile": {"display_name": user,   # Slack's default, no flag sent
                                         "image_72": f"https://secure.gravatar.com/avatar/{user}?d=x"}}}

    dashboard._names.clear()
    who = dashboard.people(Slack(), ["U1", "U2"])
    assert who["U1"]["avatar"] == "https://avatars.slack-edge.com/2026/u1_72.jpg"
    assert who["U2"]["avatar"] is None
