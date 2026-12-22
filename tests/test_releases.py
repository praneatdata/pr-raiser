"""What is stuck on the way to Live (releases.py), and what /track alone says about it."""
from unittest.mock import MagicMock

import pytest
import requests

import bot
import cards
import releases
from test_cards import PROD, T0, UAT, build, plain, slack  # noqa: F401 (fixture)

DAY, HOUR = cards.DAY, cards.HOUR
STAGED, WAITING = "Source:ok Build:ok DeployTo-staging-us:ok", "Source:ok Build:ok DeployTo-staging-us:ok DeployTo-prod-uk:run"
LIVE = STAGED + " DeployTo-prod-uk:ok DeployTo-prod-us:ok"
sha = lambda c: c * 40


def feed(*messages):
    """Build messages in the order they were last edited."""
    for m in messages:
        cards._remember(m, "CBUILDS")
    return lambda now: releases.stuck(cards.runs()[0], now)


def test_the_release_that_waits_with_what_it_carries_and_what_is_behind_it(slack):  # noqa: F811
    stuck = feed(
        build(LIVE, "SUCCEEDED", sha=sha("a"), pipe=PROD, ts=T0, edited=T0 + 100, run="live"),
        build("Source:ok", "SUPERSEDED", sha=sha("b"), pipe=PROD, ts=T0 + 200, run="b"),
        build(WAITING, sha=sha("c"), pipe=PROD, ts=T0 + 300, edited=T0 + 900, run="c"),
        build(STAGED, sha=sha("d"), pipe=PROD, ts=T0 + 2000, edited=T0 + 2600, run="d"),
        build("Source:ok Build:run", sha=sha("e"), pipe=PROD, ts=T0 + 3000, run="e"),
        build("Source:ok Build:ok DeployTo-uat-us:ok", "SUCCEEDED", sha=sha("f"), pipe=UAT, ts=T0 + 400, run="u"))
    (e,) = stuck(T0 + DAY)
    assert (e["what"], e["bad"], e["at"]) == ("Waiting for approval to go Live", False, T0 + 900 + 7 * DAY)
    assert e["commits"] == [("acme/widgets", sha("c")), ("acme/widgets", sha("b"))] and e["behind"] == 2


def test_how_the_last_release_ended(slack):  # noqa: F811
    end = T0 + 900 + 7 * DAY
    stuck = feed(build(WAITING, sha=sha("c"), pipe=PROD, ts=T0, edited=T0 + 900, run="c"),
                 build("DeployTo-prod-uk:fail", "FAILED", sha=sha("c"), pipe=PROD, ts=end, run="c"))
    (e,) = stuck(end + 60)
    assert (e["what"], e["bad"], e["at"]) == ("Not Live: nobody approved the release within 7 days", True, end)
    feed(build(LIVE, "SUCCEEDED", sha=sha("d"), pipe=PROD, ts=end + 100, edited=end + 900, run="d"))
    assert stuck(end + 1000) == []                               # a later release took it along


def test_a_release_whose_last_message_got_lost(slack):  # noqa: F811
    stuck = feed(build(WAITING, sha=sha("c"), pipe=PROD, ts=T0, edited=T0 + 900, run="c"))
    end = T0 + 900 + 7 * DAY
    assert [e["bad"] for e in stuck(end + 60)] == [False] and [e["bad"] for e in stuck(end + 2 * HOUR)] == [True]


def test_going_live_is_only_stuck_when_it_takes_hours(slack):  # noqa: F811
    stuck = feed(build(STAGED + " DeployTo-prod-uk:ok DeployTo-prod-us:run", sha=sha("c"), pipe=PROD, ts=T0,
                       edited=T0 + 900, run="c"))
    assert stuck(T0 + 1000) == []
    assert [(e["what"], e["at"]) for e in stuck(T0 + DAY)] == [("Going Live: UK is done, US is next", None)]


def answer(url, headers, json, timeout):
    """GitHub: commit c merged PR 7, commit b is part of PR 8 but isn't its merge."""
    pr = lambda n, c: {"number": n, "title": f"Fix <{n}>", "url": f"https://gh.test/{n}", "mergeCommit": {"oid": sha(c)}}
    data = {}
    for i, c in enumerate(json["query"].split("expression: \"")[1:]):
        data[f"c{i}"] = {"object": {"associatedPullRequests": {"nodes": [pr(7, "c")] if c[0] == "c" else [pr(8, "x")]}}}
    return MagicMock(json=lambda: {"data": data})


def test_track_alone_lists_it(slack, monkeypatch):  # noqa: F811
    monkeypatch.setattr(requests, "post", answer)
    monkeypatch.setattr(cards, "_history_read", True)
    slack.now = T0 + DAY
    feed(build("Source:ok", "SUPERSEDED", sha=sha("b"), pipe=PROD, ts=T0 + 200, run="b"),
         build(WAITING, sha=sha("c"), pipe=PROD, ts=T0 + 300, edited=T0 + 900, run="c"),
         build(STAGED, sha=sha("d"), pipe=PROD, ts=T0 + 2000, edited=T0 + 2600, run="d"),
         build("DeployTo-prod-uk:fail", "FAILED", sha=sha("e"), pipe="pipeline-shop-gadgets-master", ts=T0 + 50, run="g",
               repo="acme/gadgets"))
    ack, respond = MagicMock(), MagicMock()
    bot.handle_track_command(ack, {"text": " ", "user_id": "U1"}, respond)
    ack.assert_called_once_with()
    assert plain(respond.call_args.kwargs["text"]) == (
        "*Waiting for approval to go Live*\n"
        "• *widgets*: expires TIME\n      #7 Fix &lt;7&gt;\n      and 1 more\n      1 newer release is queued behind it\n\n"
        "*Didn't go Live*\n"
        "• *gadgets*, TIME: the release was rejected, or its deploy failed")


def test_a_release_that_went_quiet_is_not_waiting_for_approval(slack, monkeypatch):  # noqa: F811
    monkeypatch.setattr(requests, "post", answer)
    monkeypatch.setattr(cards, "_history_read", True)
    feed(build("Source:ok Build:ok DeployTo-prod-us:run", sha=sha("c"), pipe=PROD, ts=T0 + 300, edited=T0 + 900, run="c"))
    assert plain(releases.overview(T0 + DAY)) == (
        "*Stuck on the way to Live*\n• *widgets*: Going Live, last update TIME\n      #7 Fix &lt;7&gt;")


def test_nothing_stuck_and_a_bot_that_just_started(slack, monkeypatch):  # noqa: F811
    assert "Nothing is stuck" in releases.overview(T0) and "Ask again in a minute" in releases.overview(T0)
    monkeypatch.setattr(cards, "_history_read", True)
    assert "Ask again" not in releases.overview(T0)


def test_github_trouble_only_costs_the_titles(slack, monkeypatch):  # noqa: F811
    monkeypatch.setattr(requests, "post", MagicMock(side_effect=requests.ConnectionError))
    feed(build(WAITING, sha=sha("c"), pipe=PROD, ts=T0 + 300, edited=T0 + 900, run="c"))
    assert "*widgets*" in releases.overview(T0 + DAY)


@pytest.mark.parametrize("cards_on", [True, False])
def test_track_with_a_typo_still_shows_how_to_use_it(slack, monkeypatch, cards_on):  # noqa: F811
    if not cards_on:
        monkeypatch.setattr(cards, "_client", None)
    respond = MagicMock()
    bot.handle_track_command(MagicMock(), {"text": "what is this" if cards_on else "", "user_id": "U1"}, respond)
    assert "Usage" in respond.call_args.args[0]


def test_older_builds_are_read_slowly_and_in_order(slack, monkeypatch):  # noqa: F811
    waited, asked, now = [], [], T0 + 9 * DAY
    slack.now = now
    monkeypatch.setattr(cards.time, "sleep", waited.append)
    monkeypatch.setattr(cards, "_history_read", False)
    ended = T0 + 900 + 7 * DAY
    pages = [([build("DeployTo-prod-uk:fail", "FAILED", sha=sha("c"), pipe=PROD, ts=ended, run="c"), {"ts": "1.0", "text": "hi"}], "next"),
             ([build(WAITING, sha=sha("c"), pipe=PROD, ts=T0, edited=T0 + 900, run="c")], "")]

    def history(**kw):
        asked.append(kw)
        messages, cursor = pages[len(asked) - 1]
        return {"messages": messages, "response_metadata": {"next_cursor": cursor}}
    slack.conversations_history = history
    cards._read_history(slack)
    runs, complete = cards.runs()
    assert complete and waited == [1] and [k["cursor"] for k in asked] == [None, "next"]
    assert float(asked[0]["oldest"]) == now - cards.DEPLOY_LIMIT and runs[0]["answered"] == ended
    assert [e["what"] for e in releases.stuck(runs, now)] == ["Not Live: nobody approved the release within 7 days"]
    # The same the other way round, as when the newer message was read first.
    cards._runs.clear()
    for m in (pages[0][0][0], pages[1][0][0]):
        cards._remember(m, "CBUILDS")
    assert cards.runs()[0][0]["answered"] == ended
