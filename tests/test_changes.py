"""One change in several repos (changes.py): finding its PRs, how far each repo is, `/track
<branch>`, and the line on the cards. GitHub and Slack are fakes."""
import re
import time
from unittest.mock import MagicMock

import pytest
import requests

import bot
import cards
import changes
from test_cards import MERGED_AT, T0, build, github, look, merged, plain, put, shown, slack  # noqa: F401 (fixture)

STAGED = "Source:ok Build:ok DeployTo-staging-us:ok"
WAITING, LIVE = STAGED + " DeployTo-prod-uk:run", STAGED + " DeployTo-prod-uk:ok DeployTo-prod-us:ok"
iso = lambda ts: time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts))


@pytest.mark.parametrize("name, says_it", [
    ("checkout-v2", True), ("feat/checkout-v2", True), ("ticket-42", True), ("new_price_table", True),
    ("fixes", False), ("feat/new", False), ("fix-dev", False), ("uat", False)])
def test_names_that_say_which_change_it_is(name, says_it):
    assert changes.telling(name) is says_it


def pr(repo, number, base="master", state="MERGED", at=T0, sha=None, head=None):
    return {"number": number, "url": f"https://gh.test/{repo}/{number}", "state": state, "baseRefName": base,
            "headRefName": head or f"checkout-v2-{base}", "createdAt": iso(at - 600), "mergedAt": iso(at) if state == "MERGED" else None,
            "mergeCommit": {"oid": sha or f"{number:x}" * 40} if state == "MERGED" else None,
            "repository": {"name": repo, "owner": {"login": "Acme"}}}


def runs(repo, stages, state="STARTED", sha=None, branch="master", ts=None, edited=None):
    ts = ts or T0 + 60 + len(cards._runs) / 100                  # no two messages in a channel share one
    cards._remember(build(stages, state, sha=sha, pipe=f"pipeline-shop-{repo}-{branch}-Pipeline-AB12CD34EF56", ts=ts,
                          edited=edited, run=f"{repo}-{ts}", repo=f"acme/{repo}"), "CBUILDS")


@pytest.fixture
def gh(slack, monkeypatch):  # noqa: F811
    """GitHub: .sees[token] are the PRs a token's search returns, or the error it fails with."""
    class GitHub:
        sees, asked = {"t": []}, []
    g = GitHub()

    def graphql(headers, query, **v):
        g.asked.append(query)
        prs = g.sees[headers["Authorization"]]
        if isinstance(prs, Exception):
            raise prs
        names = re.findall(r'head:([^"\\]+)"', query)
        return {f"s{i}": {"nodes": [p for p in prs if p["headRefName"].lower().startswith(n)] + [None]} for i, n in enumerate(names)}
    monkeypatch.setattr(cards, "graphql", graphql)
    for name, value in dict(_owner="acme", _tokens=lambda: [{"Authorization": t} for t in g.sees], _next={}).items():
        monkeypatch.setattr(changes, name, value)
    monkeypatch.setattr(cards, "_history_read", True)
    return g


def failed(status):
    return requests.HTTPError("no", response=MagicMock(status_code=status))


def test_every_token_is_asked_and_the_whole_name_must_match(gh):
    a, b, c = pr("shop-ui", 1), pr("shop-api", 2, head="Checkout-V2-uat", base="uat"), pr("shop-ui", 3, head="checkout-v2-colors-master")
    gh.sees = {"one": [a, c], "two": [a, b], "expired": failed(401)}
    assert changes.find(["checkout-v2", "other-thing"], T0) == ({"checkout-v2": [a, b], "other-thing": []}, True)
    assert "org:acme is:pr created:>=" + iso(T0 - 14 * cards.DAY)[:10] + " head:checkout-v2" in gh.asked[0]
    gh.sees["down"] = failed(502)
    assert changes.find(["checkout-v2"], T0) == ({"checkout-v2": [a, b]}, False)


def test_track_a_branch(slack, gh):  # noqa: F811
    gh.sees["t"] = [
        pr("shop-ui", 1), pr("shop-ui", 11, base="uat", at=T0 - 999),                 # the one for Live counts
        pr("shop-api", 2), pr("shop-worker", 3), pr("shop-admin", 4, base="uat"), pr("shop-colors", 5),
        pr("shop-docs", 6, state="OPEN"), pr("shop-old", 7, state="CLOSED"), pr("shop-side", 8, base="feature-x")]
    runs("shop-ui", LIVE, "SUCCEEDED", sha="1" * 40, edited=T0 + 900)
    runs("shop-api", "Source:ok", "SUPERSEDED", sha="2" * 40)
    runs("shop-api", LIVE, "SUCCEEDED", sha="0" * 40, ts=T0 - 500, edited=T0 + 50)      # was on its way before the merge
    runs("shop-api", WAITING, sha="e" * 40, ts=T0 + 300, edited=T0 + 700)               # carries it
    runs("shop-worker", "Source:ok Build:fail", "FAILED", sha="3" * 40)
    runs("shop-admin", "Source:ok Build:ok DeployTo-uat-us:ok", "SUCCEEDED", sha="4" * 40, branch="uat", edited=T0 + 400)
    slack.now = T0 + 7200
    respond = MagicMock()
    bot.handle_track_command(MagicMock(), {"text": " checkout-v2-uat ", "user_id": "U1"}, respond)
    text = respond.call_args.kwargs["text"]
    assert plain(text).split("\n") == [
        "*checkout-v2* is Live in 2 of 6 repos",
        ":white_circle:  *shop-admin* #4: on UAT since TIME, not raised for Live",
        ":hourglass_flowing_sand:  *shop-api* #2: Waiting for approval to go Live, expires TIME",
        ":white_circle:  *shop-docs* #6: not merged yet",
        ":x:  *shop-worker* #3: Build failed",
        ":white_check_mark:  *shop-colors* #5: merged TIME, nothing deploys it",
        ":white_check_mark:  *shop-ui* #1: Live since TIME"]
    assert f"<!date^{int(T0 + 700 + 7 * cards.DAY)}^" in text and "<https://gh.test/shop-ui/1|#1>" in text


def test_a_change_that_is_only_on_uat(slack, gh, monkeypatch):  # noqa: F811
    gh.sees["t"] = [pr("shop-ui", 1, base="uat"), pr("shop-api", 2, base="uat", state="OPEN")]
    runs("shop-ui", "Source:ok Build:ok DeployTo-uat-us:ok", "SUCCEEDED", sha="1" * 40, branch="uat")
    assert changes.overview("checkout-v2", T0 + 900).startswith("*checkout-v2* is on UAT in 1 of 2 repos\n")
    gh.sees["t"] = gh.sees["t"][:1]
    assert changes.overview("checkout-v2", T0 + 900).startswith("*checkout-v2* is on UAT in 1 of 1 repo\n")
    gh.sees = {"t": [], "down": failed(502)}
    monkeypatch.setattr(cards, "_history_read", False)
    none, busy, gap = changes.overview("checkout-v2", T0 + 900).split("\n")
    assert none.startswith("No PR of the last two weeks has a branch named like `checkout-v2`.")
    assert "restarted a moment ago" in busy and "some may be missing" in gap


@pytest.mark.parametrize("text", ["<@U123>", "what is this", "1234", "checkout<!channel>"])
def test_anything_else_gets_the_usage(slack, gh, text):  # noqa: F811
    respond = MagicMock()
    bot.handle_track_command(MagicMock(), {"text": text, "user_id": "U1"}, respond)
    assert "Usage" in respond.call_args.args[0] and not gh.asked


# --- the line on the cards ------------------------------------------------------------

@pytest.mark.parametrize("base, missing, line", [
    ("master", [], "This change is Live in 2 of 3 repos"),
    ("master", ["shop-ui"], "This change is Live in 1 of 3 repos, not yet in shop-ui"),
    ("uat", ["shop-ui", "shop-api"], "This change is on UAT in 0 of 3 repos, not yet in shop-ui and shop-api")])
def test_the_line_counts_this_pr_in(slack, base, missing, line):  # noqa: F811
    s = put(slack, base_branch=base)
    assert cards._change_row(s) == []
    s["also"] = {"of": 2, "not": [[r, f"https://gh.test/{r}"] for r in missing]}
    assert [plain(t) for _, t in cards._change_row(s)] == [line]
    s["also"] = {"of": 9, "not": [[f"r{i}", f"https://gh.test/r{i}"] for i in range(5)]}
    assert plain(cards._change_row(s)[0][1]).endswith("in 4 of 10 repos, not yet in r0, r1 and 3 more")


def test_a_card_waits_for_the_other_repos(slack, gh, monkeypatch):  # noqa: F811
    put(slack, api_head="checkout-v2-uat")
    ui, api = pr("shop-ui", 1, base="uat"), pr("shop-api", 2, base="uat", state="OPEN")
    gh.sees["t"] = [ui, api, pr("widgets", 7, base="uat")]
    changes.refresh(slack.now)
    assert shown(slack)[-1] == "This change is on UAT in 0 of 3 repos, not yet in shop-api and shop-ui"
    edits = len(slack.edits)
    changes.refresh(slack.now + 60)                              # not due yet
    changes.refresh(slack.now + 121)                             # due, but nothing is new
    assert len(gh.asked) == 2 and len(slack.edits) == edits

    github(monkeypatch, merged())                                # this PR gets there first
    look(slack, MERGED_AT + 5)
    cards.on_build(build("Source:ok Build:ok DeployTo-uat-us:ok", "SUCCEEDED", ts=MERGED_AT + 9, edited=MERGED_AT + 60), "CBUILDS")
    look(slack, MERGED_AT + 3600)
    assert shown(slack)[-1].startswith("This change is on UAT in 1 of 3 repos, not yet in") and cards._cards

    gh.sees["t"] = failed(502)                                   # no answer is no news
    changes.refresh(slack.now)
    assert shown(slack)[-1].startswith("This change is on UAT in 1 of 3 repos, not yet in")
    gh.sees["t"] = [ui, {**api, "state": "MERGED", "mergedAt": iso(T0 + 300), "mergeCommit": {"oid": "2" * 40}}]
    for repo, sha in (("shop-ui", "1"), ("shop-api", "2")):
        runs(repo, "Source:ok Build:ok DeployTo-uat-us:ok", "SUCCEEDED", sha=sha * 40, branch="uat", ts=T0 + 400)
    changes.refresh(slack.now + 121)
    assert shown(slack)[-1] == "This change is on UAT in all 3 repos" and not cards._cards


def test_only_telling_names_are_looked_up(slack, gh, monkeypatch):  # noqa: F811
    put(slack, api_head="fixes-uat")
    put(slack, api_head="ann:checkout-v2", owner="someone-else", repo="fork")
    changes.refresh(slack.now)
    assert not gh.asked
    monkeypatch.setattr(cards, "_history_read", False)
    put(slack, api_head="checkout-v2", repo="gadgets")
    changes.refresh(slack.now)                                   # the builds aren't all known yet
    assert not gh.asked and not changes._next


def test_cards_start_with_both_their_threads(monkeypatch):
    started = []
    monkeypatch.setattr(changes, "start", lambda *a: started.append(a))
    monkeypatch.setattr(cards, "start", lambda *a: None)          # another store: cards are off
    bot.start_cards(MagicMock())
    monkeypatch.setattr(cards, "start", lambda *a: "thread")
    bot.start_cards(MagicMock())
    assert started == [(bot.DEFAULT_REPO_OWNER, bot.every_gh_headers)]
