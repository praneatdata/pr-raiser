"""Org discovery speed and freshness: parallel listing, short-page stop,
re-listing for unknown repos, and the long-lived-server refresher."""
import time

import bot

# conftest stubs _list_org_repos_with for every test; keep the real one.
REAL_LIST = bot._list_org_repos_with


class _Resp:
    def __init__(self, items):
        self.ok, self._items = True, items

    def json(self):
        return self._items


def test_listing_stops_after_a_short_page(monkeypatch):
    pages = {1: [{"name": f"r{i}"} for i in range(100)], 2: [{"name": "last"}]}
    asked = []

    def fake_get(url, headers, params, timeout):
        asked.append(params["page"])
        return _Resp(pages.get(params["page"], []))

    monkeypatch.setattr(bot.requests, "get", fake_get)
    names = REAL_LIST("vmockinc", "GITHUB_TOKEN")
    assert len(names) == 101
    assert asked == [1, 2]          # no third request for an empty page


def test_first_token_still_wins_with_parallel_listing(monkeypatch):
    monkeypatch.setattr(bot, "TOKEN_ENV_VARS", {})
    monkeypatch.setenv("GITHUB_TOKEN_SAGNIK", "ghp_sagnik")

    def slow_default(owner, env):
        if env == "GITHUB_TOKEN":
            time.sleep(0.05)        # finishes last, must still win shared repos
            return ["shared"]
        return ["shared", "only-sagnik"]

    monkeypatch.setattr(bot, "_list_org_repos_with", slow_default)
    tokens = bot._discover_org("vmockinc")["tokens"]
    assert tokens == {"shared": "GITHUB_TOKEN", "only-sagnik": "GITHUB_TOKEN_SAGNIK"}


def test_unknown_repo_relists_an_old_cache(monkeypatch):
    monkeypatch.setattr(bot, "TOKEN_ENV_VARS", {})
    monkeypatch.setenv("GITHUB_TOKEN_SAGNIK", "ghp_sagnik")
    views = {"GITHUB_TOKEN_SAGNIK": ["old-repo"]}
    monkeypatch.setattr(bot, "_list_org_repos_with", lambda owner, env: views.get(env, []))
    bot._discover_org("vmockinc")

    views["GITHUB_TOKEN_SAGNIK"] = ["old-repo", "new-repo"]   # created after the listing
    # Fresh cache: an unknown repo does not re-list (no GitHub storm on typos).
    assert bot.gh_headers({"owner": "vmockinc", "repo": "new-repo"})["Authorization"] \
        == "Bearer ghp_default_token"
    # Older than REDISCOVER_AFTER: it re-lists and finds the new repo.
    bot._ORG_DISCOVERY["vmockinc"]["at"] -= bot.REDISCOVER_AFTER + 1
    assert bot.gh_headers({"owner": "vmockinc", "repo": "new-repo"})["Authorization"] \
        == "Bearer ghp_sagnik"


def test_empty_relisting_keeps_the_previous_cache(monkeypatch):
    monkeypatch.setattr(bot, "TOKEN_ENV_VARS", {})
    views = {"GITHUB_TOKEN": ["dashboard-ui"]}
    monkeypatch.setattr(bot, "_list_org_repos_with", lambda owner, env: views.get(env, []))
    bot._discover_org("vmockinc")
    views.clear()                                              # GitHub unreachable
    assert bot._discover_org("vmockinc", max_age=0)["repos"] == ["dashboard-ui"]


def test_refresher_warms_the_cache(monkeypatch):
    monkeypatch.setattr(bot, "TOKEN_ENV_VARS", {})
    monkeypatch.setattr(bot, "_list_org_repos_with", lambda owner, env: ["dashboard-ui"])
    bot.start_discovery_refresher(["vmockinc"], every=3600)
    deadline = time.time() + 2
    while "vmockinc" not in bot._ORG_DISCOVERY and time.time() < deadline:
        time.sleep(0.01)
    assert bot._ORG_DISCOVERY["vmockinc"]["repos"] == ["dashboard-ui"]
