"""When the services on UAT have switched over (rollouts.py)."""
import pytest

import rollouts

T = 1_797_900_000.0


@pytest.fixture(autouse=True)
def clock(monkeypatch):
    monkeypatch.setattr(rollouts, "_releases", {})
    now = [T]
    monkeypatch.setattr(rollouts.time, "time", lambda: now[0])
    return now


def say(name, text, at, deploying=()):
    msg = {"ts": f"{at:.6f}", "attachments": [{"text": "x"}, {"author_name": f"helmrelease/{name}.uat-us", "text": text}]}
    return rollouts.note(msg, lambda: {"widgets", "widgets-admin"}, lambda ts: set(deploying))


@pytest.mark.parametrize("release, deploying, repo", [
    ("widgets", (), "widgets"), ("widgets-api", ("gadgets",), "widgets"), ("widgets-admin-api", (), "widgets-admin"),
    ("widgetshop", (), None), ("thumbs", ("gadgets",), "gadgets"), ("thumbs", ("gadgets", "widgets"), None)])
def test_whose_service_it_is(release, deploying, repo):
    assert rollouts._repo_of(release, {"widgets", "widgets-admin"}, set(deploying)) == repo


def test_from_start_to_done():
    assert rollouts.check("widgets", T - 100, T) is None                      # nothing heard: nothing to wait for
    assert say("widgets-api", "Helm upgrade has started", T - 50) is None
    assert rollouts.check("Widgets", T - 100, T) == ("run", None, None)
    assert say("widgets-api", "Helm upgrade succeeded", T - 20) == "widgets"
    assert say("widgets-api", "Helm upgrade succeeded", T - 20) is None       # the same message again
    assert rollouts.check("widgets", T - 100, T) == ("ok", T - 20, None)
    assert rollouts.check("widgets-admin", T - 100, T) is None


def test_events_out_of_order():
    say("widgets-api", "Helm upgrade succeeded", T - 20)
    say("widgets-api", "Helm upgrade has started", T - 50)
    assert rollouts.check("widgets", T - 100, T) == ("ok", T - 20, None)


def test_waits_for_services_that_usually_come_along_but_not_forever(clock):
    for name in ("widgets-api", "widgets-cron"):
        say(name, "Helm upgrade has started", T - 5000)
        say(name, "Helm upgrade succeeded", T - 4900)
    say("widgets-api", "Helm upgrade has started", T - 50)
    say("widgets-api", "Helm upgrade succeeded", T - 20)
    assert rollouts.check("widgets", T - 100, T)[0] == "run"                  # widgets-cron may still start
    clock[0] = T + rollouts.GRACE + 1
    assert rollouts.check("widgets", T - 100, T) == ("ok", T - 20, None)      # it had nothing to update


def test_a_service_that_never_reports_back_is_let_go(clock):
    say("widgets-api", "Helm upgrade has started", T - 50)
    clock[0] = T + rollouts.LIMIT - 60
    assert rollouts.check("widgets", T - 100, T)[0] == "run"
    clock[0] = T + rollouts.LIMIT
    assert rollouts.check("widgets", T - 100, T) is None


def test_a_broken_service_repeating_itself_is_not_news():
    stuck = "reconciliation failed: upgrade retries exhausted"
    say("widgets-api", "Helm upgrade has started", T - 90)
    assert say("widgets-api", stuck, T - 80) == "widgets"
    assert say("widgets-api", stuck, T - 60) is None
    assert rollouts.check("widgets", T - 100, T) == ("failed", T - 80, "widgets-api")
    assert say("widgets-api", "Helm rollback succeeded", T - 40) == "widgets"
    assert say("widgets-api", stuck, T - 30) is None
    assert rollouts.check("widgets", T - 100, T) == ("rolled back", T - 40, "widgets-api")


@pytest.mark.parametrize("msg", [{"ts": "1.0"}, {"ts": "1.0", "attachments": [{"text": "Helm upgrade succeeded"}]},
                                 {"ts": "1.0", "attachments": [{"author_name": "helmrelease/widgets.prod-us", "text": "x"}]}])
def test_other_messages_are_ignored(msg):
    assert rollouts.note(msg, set, set) is None and rollouts._releases == {}
