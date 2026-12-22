"""Handing a PR to a tester (handoff.py): the form on the card, the request under a deploy,
and the answer. Slack and the store are fakes; test_cards.py has the card itself."""
import json
from unittest.mock import MagicMock, patch

import pytest
import requests

import bot
import cards
import handoff
from test_cards import MERGED_AT, PR, build, github, look, merged, put, shown, slack  # noqa: F401 (fixture)

REF = "acme/widgets#7"


@pytest.fixture
def store(slack, monkeypatch):  # noqa: F811
    """The hashes and sets of kv.py, in memory."""
    h, sets = {}, {}
    monkeypatch.setattr(bot.kv, "kv_available", lambda: True)
    monkeypatch.setattr(bot.kv, "hgetall", lambda k: dict(h.get(k, {})))
    monkeypatch.setattr(bot.kv, "hget", lambda k, f: h.get(k, {}).get(f))
    monkeypatch.setattr(bot.kv, "hset", lambda k, f, v, nx=False: h.setdefault(k, {}).update({f: v}) or 1)
    monkeypatch.setattr(bot.kv, "hset_many", lambda k, m: h.setdefault(k, {}).update(m) or len(m))
    monkeypatch.setattr(bot.kv, "expire", lambda k, s: 1)
    monkeypatch.setattr(bot.kv, "sadd", lambda k, *m: len(set(m) - sets.setdefault(k, set())) if not sets[k].update(m) else 0)
    monkeypatch.setattr(handoff, "_followers", bot.kv_get_watchers)
    monkeypatch.setattr(cards, "_tag_pr", bot.taggers(slack)[1])
    claimed = set()
    monkeypatch.setattr(bot, "kv_claim_status", lambda o, r, n, s: s not in claimed and not claimed.add(s))
    return h


@pytest.fixture
def forms(slack):  # noqa: F811
    """Forms opened in Slack, in order."""
    slack.forms = []
    slack.views_open = lambda trigger_id, view: slack.forms.append(view)
    return slack.forms


def click(handler, slack, value=REF, user="U5"):  # noqa: F811
    ack = MagicMock()
    handler(ack=ack, body={"user": {"id": user, "name": f"name.{user.lower()}"}, "trigger_id": "T1",
                           "container": {"channel_id": "C1"}, "message": {"thread_ts": "1.1"}},
            action={"value": value}, client=slack)
    ack.assert_called_once_with()


def submit(handler, slack, form, user="U5", **values):  # noqa: F811
    ack = MagicMock()
    state = {k: {"v": {"selected_users" if k == "who" else "value": v}} for k, v in values.items()}
    handler(ack=ack, body={"user": {"id": user, "name": f"name.{user.lower()}"}},
            view={**form, "state": {"values": state}}, client=slack)
    ack.assert_called_once_with()


def add_tester(slack, forms, who=("U2",), note="", user="U1"):  # noqa: F811
    click(handoff.handle_add_tester, slack, user=user)
    submit(handoff.handle_tester_form, slack, forms[-1], user=user, who=list(who), text=note)


def deployed_on_uat(slack, monkeypatch):  # noqa: F811
    """Merge the PR and let its build reach UAT, tag included."""
    github(monkeypatch, merged())
    look(slack, MERGED_AT + 5)
    msg = build("Source:ok Build:ok DeployTo-uat-us:ok", "SUCCEEDED", ts=MERGED_AT + 9, edited=MERGED_AT + 60)
    slack.now = MERGED_AT + 61
    say = lambda **kw: slack.chat_postMessage(channel="CBUILDS", **kw)
    pr = {"number": 7, "html_url": PR["html_url"], "title": PR["title"]}
    with patch.object(bot, "find_pr_for_commit", return_value=pr), patch.object(bot, "fetch_pr_body", return_value=""):
        bot.handle_message({**msg, "channel": "CBUILDS"}, say)


def buttons(message):
    out = []
    for b in message["blocks"]:
        out += [e["text"]["text"] for e in [*b.get("elements", []), b.get("accessory")] if e and e["type"] == "button"]
    return out


def test_from_the_card_to_the_answer(slack, store, forms, monkeypatch):  # noqa: F811
    s = put(slack)
    assert buttons(slack.posts[0]) == ["Follow", "Add tester", "Open in GitHub"]
    store["prwatch:acme/widgets#7"] = {"U1": ""}
    add_tester(slack, forms, note="the summary page\nboth clients")
    about = slack.edits[-1]["blocks"][1]["elements"][0]["text"]
    assert about.endswith(", tester <@U2>") and buttons(slack.edits[-1]) == ["Follow", "Change tester", "Open in GitHub"]
    assert len(slack.posts) == 1                                 # nobody is told before there is something to test

    deployed_on_uat(slack, monkeypatch)
    asked = slack.posts[-1]
    assert asked["text"] == (
        "<@U1> your PR <https://github.com/acme/widgets/pull/7|#7> — :white_check_mark: Deployed on UAT\n"
        "<@U2> please test it: *Fix the thing*\n> the summary page\n> both clients")
    assert asked["blocks"][0]["text"]["text"] == asked["text"] and buttons(asked) == ["Works", "Broken"]
    assert asked["thread_ts"] == f"{MERGED_AT + 9:.6f}"
    assert shown(slack)[-2:] == ["Deployed on UAT TIME", "Waiting for <@U2> to test it on UAT"]

    with_finished_card(monkeypatch, s)
    click(handoff.handle_works, slack, f"{REF} uat", user="U2")
    edit = next(e for e in slack.edits if e["channel"] == "CBUILDS")
    assert edit["blocks"][-1]["text"]["text"] == ":white_check_mark:  Works on UAT, says <@U2>"
    assert buttons(edit) == ["It's broken"]
    told = slack.posts[-1]
    assert told["text"] == "<@U1> PR <https://github.com/acme/widgets/pull/7|#7> works on UAT, says name.u2."
    assert told["channel"] == "CBUILDS" and told["thread_ts"] == edit["ts"]
    assert shown(slack)[-1] == "Works on UAT, says <@U2>" and not cards._cards


def test_broken_asks_what_is_wrong(slack, store, forms, monkeypatch):  # noqa: F811
    put(slack)
    add_tester(slack, forms)
    deployed_on_uat(slack, monkeypatch)
    assert slack.posts[-1]["text"].startswith("PR <https://github.com/acme/widgets/pull/7|#7> — ")   # no followers
    click(handoff.handle_broken, slack, f"{REF} uat", user="U2")
    assert forms[-1]["title"]["text"] == "Broken on UAT" and len(slack.posts) == 2
    submit(handoff.handle_broken_form, slack, forms[-1], user="U2", text="Page is blank <!channel>\nsee the console")
    assert slack.posts[-1]["text"] == ("<@U1> PR <https://github.com/acme/widgets/pull/7|#7> is broken on UAT, says "
                                       "name.u2.\n> Page is blank &lt;!channel&gt;\n> see the console")
    assert json.loads(store["prtest:acme/widgets#7"]["uat"])["works"] is False


def with_finished_card(monkeypatch, s, active=False):
    """The store still has the card after it stopped updating."""
    monkeypatch.setattr(cards.kv, "pg", lambda q, *a, **k: (s, active) if q.startswith("SELECT state, active") else None)


def test_the_card_shows_what_is_broken_after_it_stopped_updating(slack, store, forms, monkeypatch):  # noqa: F811
    s = put(slack)
    add_tester(slack, forms)
    deployed_on_uat(slack, monkeypatch)
    assert not cards._cards
    with_finished_card(monkeypatch, s)
    submit(handoff.handle_broken_form, slack, {"private_metadata": json.dumps({"ref": REF, "env": "uat"})}, user="U2",
           text="x" * 200)
    assert shown(slack)[-1] == f"Broken on UAT, says <@U2>: {'x' * 150}…"
    assert not cards._cards and slack.saves[-1] is False         # and it stays stopped
    click(handoff.handle_works, slack, f"{REF} uat", user="U2")  # fixed meanwhile
    assert shown(slack)[-1] == "Works on UAT, says <@U2>"


def test_a_tester_added_after_the_deploy_is_asked_right_away(slack, store, forms, monkeypatch):  # noqa: F811
    s = put(slack)
    deployed_on_uat(slack, monkeypatch)
    assert len(slack.posts) == 1                                 # no followers, no testers: nobody to tag
    assert buttons(slack.edits[-1]) == ["Add tester", "Raise master PR", "Open in GitHub"]
    with_finished_card(monkeypatch, s)
    add_tester(slack, forms, note="sign-in")
    asked = slack.posts[-1]
    assert asked["text"] == ("<https://github.com/acme/widgets/pull/7|PR #7> is on UAT.\n"
                             "<@U2> please test it: *Fix the thing*\n> sign-in")
    assert (asked["channel"], asked["thread_ts"]) == ("CBUILDS", f"{MERGED_AT + 9:.6f}")

    add_tester(slack, forms, who=("U2", "U3"))                   # one more: only the new one is asked
    assert slack.posts[-1]["text"].split("\n")[1].startswith("<@U3> please test it")
    assert shown(slack)[-1] == "Waiting for <@U2> and <@U3> to test it on UAT"
    n, edits = len(slack.posts), len(slack.edits)
    click(handoff.handle_works, slack, f"{REF} uat", user="U3")
    assert [e["channel"] for e in slack.edits[edits:]] == ["CBUILDS", "CBUILDS", "C1"]    # both requests, and the card
    assert len(slack.posts) == n + 1
    add_tester(slack, forms, who=("U4",))                        # answered already: nothing to ask
    assert len(slack.posts) == n + 1


def test_the_form_remembers_who_you_picked(slack, store, forms):  # noqa: F811
    put(slack)
    click(handoff.handle_add_tester, slack, user="U1")
    assert "initial_users" not in forms[-1]["blocks"][1]["element"] and forms[-1]["blocks"][1]["optional"] is False
    submit(handoff.handle_tester_form, slack, forms[-1], user="U1", who=["U2"], text="")
    click(handoff.handle_add_tester, slack, "acme/widgets#8", user="U1")            # the next PR in this repo
    assert forms[-1]["blocks"][1]["element"]["initial_users"] == ["U2"]
    click(handoff.handle_add_tester, slack, "acme/gadgets#9", user="U1")            # not in another
    assert "initial_users" not in forms[-1]["blocks"][1]["element"]
    click(handoff.handle_add_tester, slack, user="U9")                              # the PR's own testers win
    assert forms[-1]["blocks"][1]["element"]["initial_users"] == ["U2"] and forms[-1]["blocks"][1]["optional"] is True
    submit(handoff.handle_tester_form, slack, forms[-1], user="U9", who=[], text="")
    assert store["prtest:acme/widgets#7"]["who"] == "" and "tester" not in slack.edits[-1]["blocks"][1]["elements"][0]["text"]


def test_clicking_twice_answers_once(slack, store, forms, monkeypatch):  # noqa: F811
    put(slack)
    add_tester(slack, forms)
    deployed_on_uat(slack, monkeypatch)
    click(handoff.handle_works, slack, f"{REF} uat", user="U2")
    n = len(slack.posts)
    click(handoff.handle_works, slack, f"{REF} uat", user="U2")
    assert len(slack.posts) == n


def test_staging_then_live(slack, store, forms, monkeypatch):  # noqa: F811
    s = put(slack, base_branch="master")
    s["test"] = {"who": ["U2"]}
    s["gh"] = cards.snapshot(merged(baseRefName="master"))
    s["noticed"] = MERGED_AT
    run = {"pipe": "p", "began": MERGED_AT, "v": MERGED_AT + 60, "msg": "2.0", "state": "STARTED", "busy": [],
           "stages": {"build": "ok", "staging-us": "ok"}, "at": {"staging-us": MERGED_AT + 60}, "answered": None,
           "channel": "CBUILDS", "link": ""}
    s["runs"] = {"r": run}
    says = lambda: [t for _, t in cards._deploy_rows(s, MERGED_AT + 90)]
    assert says()[1] == "Waiting for <@U2> to test it on Staging" and cards.deployed(s) == ("staging", "CBUILDS", "2.0")
    run["stages"].update({"prod-uk": "ok", "prod-us": "ok"})
    run["at"].update({"prod-uk": MERGED_AT + 70, "prod-us": MERGED_AT + 80})
    assert [t.split("<!")[0] for t in says()] == ["Deployed on Staging ", "Live ", "Waiting for <@U2> to test it on Live"]
    assert cards.deployed(s)[0] == "prod"
    s["test"]["staging"] = {"works": True, "by": "U2", "why": ""}
    assert says()[1] == "Works on Staging, says <@U2>"


def test_a_click_that_fails_says_so(slack, store, forms, monkeypatch):  # noqa: F811
    put(slack)
    click(handoff.handle_works, slack, f"{REF} uat")             # nothing was asked: the store lost it
    assert "didn't work" in slack.whispers[-1]["text"] and slack.whispers[-1]["user"] == "U5"
    monkeypatch.setattr(bot.kv, "hset_many", MagicMock(side_effect=requests.ConnectionError))
    add_tester(slack, forms)
    assert "didn't work" in slack.whispers[-1]["text"] and slack.whispers[-1]["channel"] == "C1"


def test_no_testers_leaves_the_tag_as_it_was(slack, store, monkeypatch):  # noqa: F811
    put(slack)
    store["prwatch:acme/widgets#7"] = {"U1": ""}
    deployed_on_uat(slack, monkeypatch)
    assert "blocks" not in slack.posts[-1]
    assert slack.posts[-1]["text"].endswith("— :white_check_mark: Deployed on UAT")
