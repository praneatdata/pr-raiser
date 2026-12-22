"""Taking a change from UAT to Live (promote.py): finding its branch, the filled-in form,
and the cards of the two PRs. Slack, GitHub and the store are fakes."""
import json
from unittest.mock import MagicMock

import pytest
import requests

import bot
import cards
import handoff
import promote
from test_cards import MERGED_AT, github, look, merged, node, put, shown, slack  # noqa: F401 (fixture)
from test_handoff import buttons, store  # noqa: F401 (fixture)

REF = "acme/widgets#7"


@pytest.mark.parametrize("branch, about", [
    ("widgets-uat", "widgets"), ("Widgets_master", "widgets"), ("uat/widgets", "widgets"), ("widgets", "widgets"),
    ("feat/widgets.prod", "feat/widgets"), ("ann:widgets-uat-staging", "widgets"), ("production-widgets", "widgets"),
    ("uat", "uat"), ("main_uat", "main"), ("widgets-uat-2", "widgets-uat-2"), ("graduates", "graduates"), ("remaster", "remaster")])
def test_what_a_branch_is_about(branch, about):
    assert promote.core(branch) == about


@pytest.mark.parametrize("title, swapped", [
    ("Fix it (uat)", "Fix it (master)"), ("[UAT] Fix it", "[master] Fix it"), ("Fix it - uat", "Fix it - master"),
    ("uat: fix it", "master: fix it"), ("Speed up uat deploys", "Speed up uat deploys"), ("Fix graduat", "Fix graduat"),
    ("acme:widgets-uat → uat", "")])
def test_the_title_is_for_the_other_branch(title, swapped):
    assert promote._title(title, "master") == swapped


def pr(number, head, base="master", state="MERGED", created="2026-12-21T23:59:00Z", at="2026-12-22T09:00:00Z"):
    return {"number": number, "url": f"https://gh.test/{number}", "state": state, "createdAt": created,
            "mergedAt": at if state == "MERGED" else None, "headRefName": head, "baseRefName": base}


OLD = dict(created="2026-12-20T10:00:00Z", at="2026-12-20T12:00:00Z")      # an earlier round


@pytest.fixture
def gh(store, slack, monkeypatch):  # noqa: F811
    """What GitHub knows: change .branches ({name: [PRs]}), .prs and .title as needed. The
    form as last shown in Slack is .form."""
    class GitHub:
        branches, prs, title, default, fails, asked, form = {}, [], "Fix the thing (uat)", "master", None, None, None
    g = GitHub()

    def graphql(headers, query, **v):
        g.asked = v
        if g.fails:
            raise g.fails
        return {"repository": {"defaultBranchRef": {"name": g.default}, "pullRequests": {"nodes": g.prs}, "pullRequest": {
                    "title": g.title, "createdAt": "2026-12-22T00:00:00Z", "mergedAt": "2026-12-22T00:01:20Z"}},
                "fork": {"refs": {"nodes": [{"name": n, "associatedPullRequests": {"nodes": p}} for n, p in g.branches.items()]}}
                if g.branches is not None else None}
    monkeypatch.setattr(cards, "graphql", graphql)
    slack.views_open = lambda trigger_id, view: setattr(g, "form", view) or {"view": {"id": "V1"}}
    slack.views_update = lambda view_id, view: setattr(g, "form", view)
    for name, value in dict(_headers=lambda p: {}, _form=bot.build_pr_modal, _followers=bot.kv_get_watchers,
                            _follow=bot.kv_add_watchers).items():
        monkeypatch.setattr(promote, name, value)
    return g


CARD = {"owner": "acme", "repo": "widgets", "number": 7, "head": "widgets-uat"}


@pytest.mark.parametrize("head, branches, prs, into, best", [
    ("widgets-uat", ["widgets", "widgets-master", "widgets-uat", "widgets-uat-staging", "widgets-2"], [], "master", "widgets-master"),
    ("widgets-uat", ["widgets", "widgets-uat"], [], "master", "widgets"),
    ("widgets-uat", ["widgets-master", "widgets_prod"], [pr(3, "x", "prod"), pr(2, "y", "prod"), pr(1, "z")], "prod", "widgets_prod"),
    ("ann:widgets-uat", ["widgets-master"], [], "master", "ann:widgets-master"),
    ("main_uat", ["main", "main_master"], [], "master", "main_master"),
    ("widgets-uat", ["widgets-uat", "widgets-new"], [], "master", ""),
    ("dev", [], [pr(3, "uat", **OLD)], "master", "uat"),                             # this repo merges uat itself
    ("widgets-uat", ["widgets"], [pr(3, "uat", **OLD)], "master", "widgets"),
    ("widgets-uat", None, [], "master", "")])                                        # a fork nobody can read
def test_the_branch_for_live(gh, head, branches, prs, into, best):
    gh.branches, gh.prs = branches and {b: [] for b in branches} if branches is not None else None, prs
    if branches == []:
        gh.branches = {}
    found = promote.look({**CARD, "head": head})
    assert (found["into"], found["head"], found["raised"]) == (into, best, None)
    assert gh.asked["about"] == promote.core(head) and gh.asked["fork"] == ("ann" if ":" in head else "acme")


@pytest.mark.parametrize("prs, raised", [
    ([pr(8, "widgets-master", state="OPEN", **OLD)], 8),
    ([pr(6, "widgets-master")], 6),                                    # raised together, this one a minute earlier
    ([pr(5, "widgets-master", **OLD)], None),
    ([pr(5, "widgets-master", state="CLOSED")], None),
    ([pr(8, "gadgets-master", state="OPEN")], None),
    ([pr(8, "widgets-uat", base="uat")], None),
    ([pr(9, "uat"), pr(8, "uat", **OLD)], 9),                          # uat was merged after this PR was
    ([pr(4, "uat", **OLD)], None),
    ([pr(8, "widgets-master"), pr(9, "widgets", state="OPEN")], 9)])
def test_a_pr_for_live_may_be_there_already(gh, prs, raised):
    gh.prs = prs
    found = promote.look(CARD)["raised"]
    assert (found and found["number"]) == raised
    gh.prs, gh.branches = [], {"widgets-master": prs}                 # or known only from its branch
    found = promote.look(CARD)["raised"]
    assert (found and found["number"]) == raised


def click(slack, user="U5"):  # noqa: F811
    ack = MagicMock()
    promote.handle_raise(ack=ack, body={"user": {"id": user}, "trigger_id": "T1", "container": {"channel_id": "CBUILDS"},
                                        "message": {"thread_ts": "9.9"}}, action={"value": REF}, client=slack)
    ack.assert_called_once_with()


def on_uat(slack, monkeypatch, **kw):  # noqa: F811
    s = put(slack, api_head="widgets-uat", **kw)
    assert "Raise master PR" not in buttons(slack.posts[-1])
    github(monkeypatch, merged())
    look(slack, MERGED_AT + 5)
    assert buttons(slack.edits[-1]) == ["Follow", "Add tester", "Raise master PR", "Open in GitHub"]
    return s


def fields(form):
    out = {}
    for b in form["blocks"]:
        e = b.get("element", {})
        out[b.get("block_id", "hint")] = e.get("initial_value") or (e.get("initial_option") or {}).get("value") or \
            b.get("text", {}).get("text")
    return out


def send(slack, form, user="U5", **typed):  # noqa: F811
    values = {**{k: v for k, v in fields(form).items() if v}, **typed}
    state = {k: {"v": {"value": v}} for k, v in values.items()}
    state["repo"] = {"v": {"selected_option": {"value": values["repo"]}}}
    bot.handle_pr_modal_submission(MagicMock(), {"user": {"id": user}}, {**form, "state": {"values": state}},
                                   client=slack, context={})


def test_from_the_button_to_the_next_card(slack, store, gh, monkeypatch):  # noqa: F811
    on_uat(slack, monkeypatch)
    store["prwatch:acme/widgets#7"] = {"U1": "run the regression", "U5": ""}
    handoff.set_testers(REF, ["U2"], "U1", "the summary page")
    gh.branches = {"widgets-master": [], "widgets-uat": []}
    click(slack)
    f = fields(gh.form)
    assert f["hint"] == "Takes <https://github.com/acme/widgets/pull/7|PR #7> on from `uat` to `master`."
    assert [f[k] for k in ("repo", "base", "head", "title", "body")] == [
        "acme/widgets", "master", "widgets-master", "Fix the thing (master)", "The same change as #7, which was merged into `uat`."]

    made = []
    new = {"number": 8, "html_url": "https://github.com/acme/widgets/pull/8", "title": "Fix the thing (master)"}
    monkeypatch.setattr(bot, "create_pr", lambda p: made.append(p) or ("created", new))
    monkeypatch.setattr(bot, "approver_mentions", lambda p: "<@U9>")
    send(slack, gh.form)
    p, card = made[0], slack.posts[-1]
    assert (p["base_branch"], p["api_head"], p["title"], p["requester"]) == ("master", "widgets-master", "Fix the thing (master)", "U5")
    assert (card["channel"], card["thread_ts"]) == ("C1", "1.1")            # next to the first card, wherever it was clicked
    assert "raised by <@U5>\n<@U9> please review" in card["blocks"][1]["elements"][0]["text"]
    assert store["prwatch:acme/widgets#8"] == {"U1": "run the regression"}  # U5 follows as the one who raised it
    assert handoff.get("acme/widgets#8")["who"] == ["U2"] and handoff.get("acme/widgets#8")["note"] == "the summary page"
    first = next(e for e in reversed(slack.edits) if e["ts"] == "1.0")
    assert first["blocks"][2]["text"]["text"].endswith(
        ":arrow_right:  Raised for `master` as <https://github.com/acme/widgets/pull/8|PR #8>")
    assert buttons(first) == ["Follow", "Add tester", "Open in GitHub"]
    second = next(e for e in reversed(slack.edits) if e["ts"] == "2.0")
    assert ", tester <@U2>" in second["blocks"][1]["elements"][0]["text"]
    assert len(slack.posts) == 2 and not slack.whispers                     # nobody else was told


def test_no_branch_no_guess(slack, store, gh, monkeypatch):  # noqa: F811
    on_uat(slack, monkeypatch)
    click(slack)
    f = fields(gh.form)
    assert f["head"] is None and f["hint"].endswith("\nNo branch for `master` is named like `widgets-uat`. Type the one to use.")
    monkeypatch.setattr(bot, "create_pr", lambda p: ("error", MagicMock(status_code=422, url="", json=lambda: {
        "message": "Validation Failed", "errors": [{"message": "No commits between master and nothing"}]})))
    send(slack, gh.form, head="nothing")
    said = slack.posts[-1]
    assert (said["channel"], said["thread_ts"]) == ("C1", "1.1") and "No commits between master and nothing" in said["text"]
    assert "Raise master PR" in buttons(slack.edits[-1])                    # it can be tried again


def test_raised_already(slack, store, gh, monkeypatch):  # noqa: F811
    on_uat(slack, monkeypatch)
    gh.prs = [pr(8, "widgets-master", state="OPEN")]
    click(slack)
    assert gh.form["blocks"][0]["text"]["text"] == "<https://gh.test/8|PR #8> takes this to `master` already."
    assert "submit" not in gh.form and shown(slack)[-1] == "Raised for `master` as PR #8"
    assert "Raise master PR" not in buttons(slack.edits[-1])


def test_when_the_lookup_fails_the_form_says_so(slack, store, gh, monkeypatch):  # noqa: F811
    on_uat(slack, monkeypatch)
    gh.fails = requests.ConnectionError("down")
    click(slack)
    assert gh.form["blocks"][0]["text"]["text"].startswith(":x: That didn't work.") and not slack.whispers
    slack.views_open = MagicMock(side_effect=RuntimeError("expired_trigger_id"))
    click(slack)
    assert slack.whispers[-1]["text"].startswith(":x: That didn't work.")


# --- PRs raised without the button ----------------------------------------------------

def stored_cards(monkeypatch):
    """The store finds the cards posted so far."""
    monkeypatch.setattr(cards, "recent", lambda o, r: [c.s for c in cards._cards.values()])


def raise_pr(slack, monkeypatch, number, head, base):  # noqa: F811
    p = {"owner": "acme", "repo": "widgets", "api_head": head, "head_branch": head, "base_branch": base, "requester": "U1"}
    assert bot._post_card(slack, "C1", p, "created", {"number": number, "html_url": f"https://gh.test/{number}", "title": "t"}, "1.1")


def after(number):
    return (cards.load("acme", "widgets", number).get("next") or {}).get("number")


@pytest.mark.parametrize("first, second", [((7, "widgets-uat", "uat"), (8, "widgets", "master")),
                                           ((8, "widgets", "master"), (7, "widgets-uat", "uat"))])
def test_two_prs_of_one_change_find_each_other(slack, store, monkeypatch, first, second):  # noqa: F811
    stored_cards(monkeypatch)
    raise_pr(slack, monkeypatch, *first)
    raise_pr(slack, monkeypatch, 5, "gadgets", "master")
    raise_pr(slack, monkeypatch, 6, "widgets-dev", "develop")
    raise_pr(slack, monkeypatch, *second)
    assert [after(n) for n in (5, 6, 7, 8)] == [None, None, 8, None]


def test_merging_uat_itself_takes_along_what_was_merged_into_it(slack, store, monkeypatch):  # noqa: F811
    stored_cards(monkeypatch)
    for n, head in ((1, "dev"), (2, "fixes-uat"), (3, "later-uat"), (4, "dropped-uat")):
        raise_pr(slack, monkeypatch, n, head, "uat")
    for n, state in ((1, "MERGED"), (2, "MERGED"), (4, "CLOSED")):
        cards._apply_github(cards._cards["acme/widgets", n], merged() if state == "MERGED" else node(state=state), slack.now)
    raise_pr(slack, monkeypatch, 9, "uat", "master")
    assert [after(n) for n in (1, 2, 3, 4)] == [9, 9, None, None]


def test_an_earlier_round_is_not_the_counterpart(slack, store, monkeypatch):  # noqa: F811
    stored_cards(monkeypatch)
    raise_pr(slack, monkeypatch, 8, "widgets-master", "master")
    cards._apply_github(cards._cards["acme/widgets", 8], merged(), slack.now)
    raise_pr(slack, monkeypatch, 9, "widgets-uat", "uat")
    assert after(9) is None


def test_a_store_that_is_down_costs_only_the_link(slack, store, monkeypatch):  # noqa: F811
    monkeypatch.setattr(cards, "recent", MagicMock(side_effect=requests.ConnectionError("down")))
    raise_pr(slack, monkeypatch, 7, "widgets-uat", "uat")
    assert len(slack.posts) == 1
