"""Raising PRs from Claude (mcp_server.py): the keys, the protocol before and since
2026-07-28, the tools, and what Slack shows."""
import re
import time
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from slack_sdk.errors import SlackApiError

import api.index as idx
import bot
import mcp_server as m

NEW, OLD = "2026-07-28", "2025-11-25"
PR = {"repo": "shop-ui", "head": "price-table", "base": "uat", "title": "Show prices",
      "description": "Adds the table.\n\nTested with three currencies."}


@pytest.fixture
def world(monkeypatch):
    """A store, a Slack where UGONE has left, an org with two repos, and the PRs Claude opened."""
    store, opened, slack = {}, [], MagicMock()
    monkeypatch.setattr(m.kv, "hset", lambda k, f, v, nx=False: store.setdefault(k, {}).__setitem__(f, v))
    monkeypatch.setattr(m.kv, "hget", lambda k, f: store.get(k, {}).get(f))
    monkeypatch.setattr(m.kv, "hdel", lambda k, f: int(store.get(k, {}).pop(f, None) is not None))
    slack.users_info.side_effect = lambda user: {"user": {"id": user, "deleted": user == "UGONE"}}

    def open_pr(*a):
        opened.append(a)
        return "created", ":rocket: Opened <https://github.com/acme/shop-ui/pull/7|PR #7> — Fix &lt;b&gt;"
    for name, value in (("_slack", slack), ("_owner", "acme"), ("_repos", lambda: ["Shop-UI", "shop-api"]),
                        ("_open_pr", open_pr), ("_active", {}), ("_raised", type(m._raised)(m._raised.default_factory))):
        monkeypatch.setattr(m, name, value)
    return SimpleNamespace(store=store, opened=opened, slack=slack,
                           key=lambda user: re.search(r'Bearer (prr_[^"]+)"', m.connect(user))[1])


def post(body, key, headers):
    return idx.app.test_client().post("/mcp", json=body, headers={"Authorization": f"Bearer {key}", **headers})


def new(key, method, **params):
    """A request as clients send it since 2026-07-28."""
    headers = {"MCP-Protocol-Version": NEW, "Mcp-Method": method, **({"Mcp-Name": params["name"]} if "name" in params else {})}
    return post({"jsonrpc": "2.0", "id": 1, "method": method, "params": {**params, "_meta": {m._V: NEW}}}, key, headers)


def old(key, method, **params):
    """A request as clients sent it before that."""
    return post({"jsonrpc": "2.0", "id": "a", "method": method, "params": params}, key,
                {} if method == "initialize" else {"MCP-Protocol-Version": OLD})


def call(key, tool, ask=new, **arguments):
    """(whether it worked, what Claude reads)."""
    r = ask(key, "tools/call", name=tool, arguments=arguments).get_json()["result"]
    return not r["isError"], r["content"][0]["text"]


# --- keys ------------------------------------------------------------------------------

def test_a_key_is_shown_once_and_only_its_hash_is_stored(world):
    key = world.key("U1")
    assert new(key, "tools/list").status_code == 200
    assert list(world.store["prkeys"]) == ["U1"] and key.split("_", 2)[2] not in repr(world.store)


def test_a_new_key_replaces_the_old_one_and_disconnect_turns_it_off(world):
    first, second = world.key("U1"), world.key("U1")
    assert [new(k, "tools/list").status_code for k in (first, second)] == [401, 200]
    assert m.disconnect("U1") == "Your key is turned off."
    assert new(second, "tools/list").status_code == 401
    assert m.disconnect("U1") == "You have no key."


def test_a_key_is_good_for_its_owner_only(world):
    mine, _ = world.key("U1"), world.key("U2")
    assert new(mine.replace("U1", "U2", 1), "tools/list").status_code == 401


@pytest.mark.parametrize("authorization", [
    None, "", "Bearer", "Bearer nonsense", "Basic dTpw", "Bearer prr_U1_" + "x" * 43, "Bearer prr_U9_" + "x" * 43])
def test_without_a_good_key_nothing_happens(world, authorization):
    world.key("U1")
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "raise_pr", "arguments": PR}}
    r = idx.app.test_client().post("/mcp", json=body, headers={} if authorization is None else {"Authorization": authorization})
    assert (r.status_code, r.headers["WWW-Authenticate"], world.opened) == (401, "Bearer", [])
    assert "/pr connect" in r.get_json()["error"]["message"]


def test_a_key_dies_with_its_slack_account(world):
    assert new(world.key("UGONE"), "tools/list").status_code == 401
    world.slack.users_info.side_effect = SlackApiError("", {"error": "user_not_found"})
    assert new(world.key("U1"), "tools/list").status_code == 401


def test_when_slack_cannot_say_its_last_answer_counts(world, monkeypatch):
    known, unknown = world.key("U1"), world.key("U2")
    assert new(known, "tools/list").status_code == 200
    world.slack.users_info.side_effect = TimeoutError
    later = time.time() + m.CHECK_EVERY + 1
    monkeypatch.setattr(m.time, "time", lambda: later)
    assert [new(k, "tools/list").status_code for k in (known, unknown)] == [200, 503]


def test_slash_pr_connect_and_disconnect_answer_only_the_one_who_asked(world):
    said = []
    for text in ("connect", " Disconnect "):
        bot.handle_pr_command(lambda: None, {"text": text, "user_id": "U1", "channel_id": "C1"},
                              lambda **kw: said.append(kw))
    assert [list(kw) for kw in said] == [["text"], ["text"]]           # no response_type="in_channel"
    assert "claude mcp add" in said[0]["text"] and said[1]["text"] == "Your key is turned off."


# --- the protocol ----------------------------------------------------------------------

def test_clients_since_2026_ask_what_the_server_is(world):
    r = new(world.key("U1"), "server/discover").get_json()["result"]
    assert (r["resultType"], r["supportedVersions"][0], r["capabilities"]) == ("complete", NEW, {"tools": {}})
    assert r["ttlMs"] > 0 and r["cacheScope"] == "private" and r["_meta"][m._INFO]["name"] == "pr-raiser"


def test_clients_of_before_shake_hands(world):
    key = world.key("U1")
    r = old(key, "initialize", protocolVersion="2025-06-18", capabilities={}).get_json()["result"]
    assert (r["protocolVersion"], r["serverInfo"]["name"]) == ("2025-06-18", "pr-raiser") and "resultType" not in r
    assert old(key, "initialize", protocolVersion="1999-01-01").get_json()["result"]["protocolVersion"] == OLD
    r = post({"jsonrpc": "2.0", "method": "notifications/initialized"}, key, {"MCP-Protocol-Version": OLD})
    assert (r.status_code, r.data) == (202, b"")
    assert old(key, "ping").get_json() == {"jsonrpc": "2.0", "id": "a", "result": {}}


@pytest.mark.parametrize("ask", [new, old])
def test_the_tools_are_listed(world, ask):
    tools = ask(world.key("U1"), "tools/list").get_json()["result"]["tools"]
    assert [(t["name"], t["annotations"]["readOnlyHint"]) for t in tools] == [("raise_pr", False), ("track_change", True)]
    assert all(t["inputSchema"]["required"] == list(t["inputSchema"]["properties"]) for t in tools)


def test_what_is_refused(world):
    key, c = world.key("U1"), idx.app.test_client()
    good = {"Authorization": f"Bearer {key}", "MCP-Protocol-Version": NEW, "Mcp-Method": "tools/list"}
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {"_meta": {m._V: NEW}}}

    def refused(r):
        return r.status_code, r.get_json()["error"]["code"]
    assert c.post("/mcp", json=body, headers=good).status_code == 200
    assert refused(c.get("/mcp", headers=good)) == (405, -32600)
    assert refused(c.post("/mcp", json=body, headers={**good, "Origin": "https://elsewhere.example"})) == (403, -32600)
    assert refused(c.post("/mcp", data="{", headers=good)) == (400, -32700)
    assert refused(c.post("/mcp", data="x" * (m.MAX_BODY + 1), headers=good)) == (413, -32600)
    for wrong in ([body], {**body, "id": None}, {**body, "method": 5}, {**body, "params": [1]}, {"id": 1}, "text"):
        assert refused(c.post("/mcp", json=wrong, headers=good)) == (400, -32600), wrong
    for wrong in ({**good, "Mcp-Method": "tools/call"}, {k: v for k, v in good.items() if k != "MCP-Protocol-Version"}):
        assert refused(c.post("/mcp", json=body, headers=wrong)) == (400, -32020), wrong
    r = c.post("/mcp", json={**body, "params": {"_meta": {m._V: "2099-01-01"}}}, headers={**good, "MCP-Protocol-Version": "2099-01-01"})
    assert refused(r) == (400, -32022) and r.get_json()["error"]["data"] == {
        "supported": [NEW, OLD, "2025-06-18", "2025-03-26"], "requested": "2099-01-01"}
    assert refused(new(key, "prompts/list")) == (404, -32601) and refused(old(key, "prompts/list")) == (200, -32601)
    assert [refused(ask(key, "tools/call", name="nope")) for ask in (new, old)] == [(200, -32602)] * 2


# --- the tools -------------------------------------------------------------------------

@pytest.mark.parametrize("ask", [new, old])
def test_claude_raises_a_pr(world, ask):
    assert call(world.key("U1"), "raise_pr", ask, **PR) == (
        True, "Opened [PR #7](https://github.com/acme/shop-ui/pull/7) — Fix <b>")
    assert world.opened == [("Shop-UI", "uat", "price-table", "Show prices", PR["description"], "U1")]


def test_the_org_in_front_of_the_repo_is_fine(world):
    assert call(world.key("U1"), "raise_pr", **{**PR, "repo": "Acme/SHOP-api"})[0] and world.opened[0][0] == "shop-api"


@pytest.mark.parametrize("change, says", [
    ({"repo": "elsewhere/shop-ui"}, "no repository elsewhere/shop-ui"), ({"repo": "payroll"}, "no repository payroll"),
    ({"description": " "}, "Missing: description"), ({"title": None}, "Missing: title"), ({"draft": "yes"}, "nothing else")])
def test_a_pr_that_is_not_even_tried(world, change, says):
    ok, text = call(world.key("U1"), "raise_pr", **{**PR, **change})
    assert not ok and says in text and not world.opened


def test_claude_is_told_what_went_wrong(world, monkeypatch):
    key = world.key("U1")
    monkeypatch.setattr(m, "_open_pr", lambda *a: ("error", ":x: Couldn't open the PR (HTTP 422).\n• No commits between uat and price-table"))
    assert call(key, "raise_pr", **PR) == (False, "Couldn't open the PR (HTTP 422).\n• No commits between uat and price-table")
    monkeypatch.setattr(m, "_open_pr", MagicMock(side_effect=ConnectionError("an inner address")))
    assert call(key, "raise_pr", **PR) == (False, "That didn't work (ConnectionError). Try again in a minute.")


def test_there_is_a_limit_an_hour_for_each_person(world, monkeypatch):
    monkeypatch.setattr(m, "PER_HOUR", 2)
    key, other = world.key("U1"), world.key("U2")
    assert [call(key, "raise_pr", **PR)[0] for _ in range(3)] == [True, True, False]
    assert call(other, "raise_pr", **PR)[0] and len(world.opened) == 3
    later = time.time() + 3601
    monkeypatch.setattr(m.time, "time", lambda: later)
    assert call(key, "raise_pr", **PR)[0]


def test_claude_asks_where_a_change_is(world, monkeypatch):
    monkeypatch.setattr(m.changes, "overview", lambda branch, now: (
        f"*{branch}* is Live in 1 of 2 repos\n:white_circle:  *shop-api* <https://x.example/1|#1>: on UAT since <!date^1^{{date}}|16 Dec>"))
    key = world.key("U1")
    assert call(key, "track_change", branch="price-table") == (
        True, "*price-table* is Live in 1 of 2 repos\n*shop-api* [#1](https://x.example/1): on UAT since 16 Dec")
    assert call(key, "track_change", branch="what is this") == (False, "'what is this' is not the name of a branch.")


# --- in Slack --------------------------------------------------------------------------

@pytest.mark.parametrize("status, card_works, posted, plain", [
    ("created", True, ["channel"], 0), ("created", False, ["channel", "U1"], 1), ("exists", True, [], 0)])
def test_the_card_goes_to_the_channel(monkeypatch, status, card_works, posted, plain):
    made, cards_to, said = [], [], []
    pr = {"number": 7, "title": "Show prices", "html_url": "https://github.com/acme/shop-ui/pull/7"}
    monkeypatch.setattr(bot, "PR_CHANNEL", "channel")
    monkeypatch.setattr(bot, "create_pr", lambda p: made.append(p) or (status, pr))
    monkeypatch.setattr(bot, "_post_card", lambda client, target, *a: cards_to.append(target) or card_works)
    monkeypatch.setattr(bot, "_post_modal_result", lambda *a: said.append(a))
    got, text = bot.open_pr_for_claude("slack", "shop-ui", "uat", "someone:price-table", "Show prices", "Why.", "U1")
    assert got == status and "|PR #7>" in text and (cards_to, len(said)) == (posted, plain)
    p = made[0]
    assert (p["api_head"], p["base_branch"], p["title"], p["body"], p["requester"]) == (
        "someone:price-table", "uat", "Show prices", "Why.", "U1")


def test_a_refused_pr_is_not_shown_in_slack(monkeypatch):
    answer = SimpleNamespace(status_code=422, json=lambda: {"message": "Validation Failed", "errors": [{"message": "No commits"}]})
    monkeypatch.setattr(bot, "create_pr", lambda p: ("error", answer))
    for name in ("_post_card", "_post_modal_result"):
        monkeypatch.setattr(bot, name, MagicMock(side_effect=AssertionError))
    status, text = bot.open_pr_for_claude("slack", "shop-ui", "uat", "price-table", "Show prices", "Why.", "U1")
    assert status == "error" and "No commits" in text
