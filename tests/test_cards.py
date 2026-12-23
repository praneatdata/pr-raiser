"""The live PR card (cards.py): reading build messages and GitHub's answers, what the
card says at each step, and how it is posted and kept current. No network: Slack, GitHub
and the store are fakes. The Postgres side is in test_postgres.py."""
import re
import time
from unittest.mock import MagicMock

import pytest
import requests
from slack_sdk.errors import SlackApiError

import bot
import cards

T0 = 1_797_900_000.0           # the PR is opened
SHA = "a1b2c3d" + "0" * 33      # its merge commit
LATER = "f9e8d7c" + "1" * 33    # a newer merge on the same branch
UAT, PROD = "pipeline-shop-widgets-uat", "pipeline-shop-widgets-master-Pipeline-AB12CD"


# --- fakes ----------------------------------------------------------------------------

class Slack:
    """Records what the card did to Slack."""
    def __init__(self):
        self.posts, self.edits, self.whispers, self.fail = [], [], [], None

    def _maybe_fail(self):
        if self.fail:
            raise SlackApiError("no", {"error": self.fail})

    def chat_postMessage(self, **kw):
        self._maybe_fail()
        self.posts.append(kw)
        return {"channel": kw["channel"], "ts": f"{len(self.posts)}.0"}

    def chat_update(self, **kw):
        self._maybe_fail()
        self.edits.append(kw)

    def chat_getPermalink(self, channel, message_ts):
        return {"permalink": f"https://slack.test/{channel}/{message_ts}"}

    def chat_postEphemeral(self, **kw):
        self._maybe_fail()
        self.whispers.append(kw)


@pytest.fixture
def slack(monkeypatch):
    """Cards on, with a fake Slack, a settable clock and a store that remembers saves."""
    client = Slack()
    client.now, client.saves, client.tags, client.told = T0, [], [], []
    monkeypatch.setattr(cards, "_client", client)
    monkeypatch.setattr(cards, "_headers", lambda p: {"Authorization": "Bearer t"})
    monkeypatch.setattr(cards, "_cards", {})
    monkeypatch.setattr(cards, "_recent", {})
    monkeypatch.setattr(cards, "_runs", {})
    monkeypatch.setattr(cards, "_carried", set())
    monkeypatch.setattr(cards, "_held", {})
    monkeypatch.setattr(cards, "_tag_pr", lambda s, headline, slug, channel, ts: client.told.append(
        (slug, plain(headline), ts)))
    monkeypatch.setattr(cards, "_repos", lambda: ["Widgets", "widgets-admin", "gadgets"])
    monkeypatch.setattr(cards, "_tag", lambda msg, channel: client.tags.extend(
        h for h, _ in bot._wait_for_uat(msg, bot._build_statuses(msg))))
    monkeypatch.setattr(cards.rollouts, "_releases", {})
    monkeypatch.setattr(cards, "_contained", {})
    monkeypatch.setattr(cards, "_channel", "CBUILDS")
    monkeypatch.setattr(cards, "_workspace", None)
    monkeypatch.setattr(cards, "_save", lambda card, active=True: client.saves.append(active))
    monkeypatch.setattr(cards.kv, "pg", lambda *a, **k: None)
    monkeypatch.setattr(cards.time, "time", lambda: client.now)
    return client


def build(stages, state="STARTED", sha=SHA, pipe=UAT, ts=T0 + 100, edited=None, run="run-1", repo="acme/widgets",
          extra=()):
    """A BuildBot message as Slack delivers it. stages: "Source:ok Build:run"."""
    icon = {"ok": ":white_check_mark: ", "run": ":building_construction: ", "fail": ":x: ",
            "stop": ":no_entry: ", "": ""}
    line = "\t".join(icon[r] + n for n, r in (x.split(":") for x in stages.split()))
    link = f"https://aws.test/redirect?FullRepositoryId={repo}&Commit={sha}" if repo else "https://aws.test/"
    msg = {"bot_id": "B1", "subtype": "bot_message", "ts": f"{ts:.6f}", "text": "", "attachments": [{
        "footer": run, "actions": [{"text": "View Commit", "url": link}],
        "fields": [{"title": pipe, "value": state}, {"title": "Stages", "value": line},
                   {"title": "Commit Id", "value": sha[:7]}, *({"title": t, "value": v} for t, v in extra)]}]}
    if edited:
        msg["edited"] = {"ts": f"{edited:.6f}"}
    return msg


STARTED, DONE = "Helm upgrade has started", "Helm upgrade succeeded"
FAILED = "Helm upgrade failed: pre-upgrade hooks failed: timed out waiting for the condition"


def service(name, says, at):
    """What Flux says in the build channel about a service on UAT."""
    return {"bot_id": "B9", "subtype": "bot_message", "ts": f"{at:.6f}", "text": "", "attachments": [
        {"author_name": f"helmrelease/{name}.uat-us", "text": says, "fallback": says,
         "fields": [{"title": "revision", "value": "1.0.7"}]}]}


def check(name, conclusion="SUCCESS", required=False, started="2026-12-22T10:00:00Z", status="COMPLETED"):
    return {"__typename": "CheckRun", "name": name, "status": status, "conclusion": conclusion,
            "startedAt": started, "detailsUrl": f"https://ci.test/{name}", "isRequired": required,
            "checkSuite": {"workflowRun": {"event": "pull_request", "workflow": {"name": "CI"}}}}


def running(name, **kw):
    return check(name, conclusion=None, status="IN_PROGRESS", **kw)


def node(checks=(), approved=(), changes=(), need=1, state="OPEN", **kw):
    """A PR as GitHub's GraphQL API describes it."""
    reviews = [{"state": "APPROVED", "author": {"login": x}} for x in approved] + \
        [{"state": "CHANGES_REQUESTED", "author": {"login": x}} for x in changes]
    n = {"title": "Fix the thing", "state": state, "isDraft": False, "mergeable": "MERGEABLE",
         "mergeStateStatus": "BLOCKED", "headRefOid": "h1", "baseRefName": "uat",
         "reviewDecision": "APPROVED" if len(approved) >= need else "REVIEW_REQUIRED",
         "mergedAt": None, "mergedBy": None, "mergeCommit": None,
         "baseRef": {"refUpdateRule": {"requiredApprovingReviewCount": need}} if need else None,
         "latestOpinionatedReviews": {"nodes": reviews},
         "commits": {"nodes": [{"commit": {"statusCheckRollup":
                     {"contexts": {"nodes": list(checks)}} if checks else None}}]}}
    n.update(kw)
    return n


def merged(checks=(check("test"),), approved=("ann",), at="2026-12-22T00:01:20Z", **kw):
    return node(checks, approved, state="MERGED", mergedAt=at, mergedBy={"login": "ann"},
                mergeCommit={"oid": SHA}, mergeStateStatus="UNKNOWN", mergeable="UNKNOWN", **kw)


MERGED_AT = cards._epoch("2026-12-22T00:01:20Z")
P = {"owner": "acme", "repo": "widgets", "api_head": "feature", "base_branch": "uat", "requester": "U1"}
PR = {"number": 7, "html_url": "https://github.com/acme/widgets/pull/7", "title": "Fix <the> thing"}


def put(slack, **p):
    """Post a card; returns its state."""
    assert cards.post(slack, "C1", {**P, **p}, PR, ":rocket: Opened PR #7", thread_ts="1.1")
    return next(iter(cards._cards.values())).s


def github(monkeypatch, *answers):
    """Let the loop look once per answer (the last one repeats)."""
    answers = list(answers)
    monkeypatch.setattr(cards, "fetch", lambda headers, prs: [answers.pop(0) if len(answers) > 1 else answers[0]])


def look(slack, at=None):
    slack.now = at or slack.now
    for c in list(cards._cards.values()):
        c.due = 0
    cards._tick(slack.now)


def plain(text):
    """A row without Slack's link and date markup."""
    return re.sub(r"<!date\^[^|>]*\|[^>]*>", "TIME", re.sub(r"<http[^|>]*\|([^>]*)>", r"\1", text))


def rows(s, now=None):
    return [(icon, plain(t)) for icon, t in
            [cards._checks_row(s, now or cards.time.time()), cards._approval_row(s),
             cards._merge_row(s, now or cards.time.time()), *cards._deploy_rows(s, now or cards.time.time())]]


def shown(slack):
    """The rows of the card as last drawn in Slack."""
    blocks = (slack.edits or slack.posts)[-1]["blocks"]
    return [plain(line).split("  ", 1)[1] for line in blocks[2]["text"]["text"].split("\n")]


# --- reading build messages -----------------------------------------------------------

def test_parse_build():
    b = cards.parse_build(build("Source:ok Build:ok DeployTo-staging-us:ok DeployTo-prod-uk:run",
                                pipe=PROD, edited=T0 + 130))
    assert b["stages"] == {"source": "ok", "build": "ok", "staging-us": "ok", "prod-uk": "run"}
    assert (b["id"], b["pipe"], b["state"], b["repo"], b["sha"]) == ("run-1", PROD, "STARTED", "acme/widgets", SHA)
    assert (b["msg"], b["v"]) == (f"{T0 + 100:.6f}", T0 + 130) and b["busy"] == []


def test_parse_build_other_shapes():
    escaped = build("Build:ok")
    escaped["attachments"][0]["actions"][0]["url"] = f"https://aws.test/?FullRepositoryId=acme/widgets&amp;Commit={SHA}"
    assert cards.parse_build(escaped)["sha"] == SHA
    b = cards.parse_build(build("Build:ok", repo=None))
    assert (b["repo"], b["sha"]) == (None, SHA[:7])                      # only the short commit id
    assert cards.parse_build(build("DeployTo-prod-uk:", state="STARTED"))["stages"] == {"prod-uk": "run"}
    assert cards.parse_build(build("DeployTo-prod-uk:stop", state="CANCELED"))["stages"] == {"prod-uk": "stop"}
    # A finished pipeline whose last edit got lost still counts as finished.
    assert cards.parse_build(build("Source:run Build:ok DeployTo-uat-us:ok", state="SUCCEEDED"))["stages"]["source"] == "ok"
    assert cards.parse_build(build("Build:ok", extra=[("DeployTo-prod-us", "PROVISIONING")]))["busy"] == ["prod-us"]


@pytest.mark.parametrize("msg", [
    {"bot_id": "B2", "ts": "1.0", "text": "Helm upgrade succeeded",
     "attachments": [{"fields": [{"title": "revision", "value": "1.2"}]}]},
    {"bot_id": "B2", "ts": "1.0"}, {}])
def test_parse_build_ignores_other_bots(msg):
    assert cards.parse_build(msg) is None


# --- reading GitHub -------------------------------------------------------------------

def test_checks_count_a_rerun_once():
    got = cards._checks(node([check("lint", "FAILURE", started="2026-12-22T10:00:00Z"),
                              check("lint", started="2026-12-22T10:05:00Z"),
                              running("test", required=True), check("docs", "SKIPPED"),
                              {"__typename": "StatusContext", "context": "ci/old", "state": "ERROR",
                               "targetUrl": "https://ci.test/old", "isRequired": True}]))
    assert got == {"total": 4, "done": 3, "failed": [["ci/old", "https://ci.test/old", True]]}
    assert cards._checks(node()) is None


def test_queued_rerun_replaces_the_failed_run():
    got = cards._checks(node([running("lint", started=None), check("lint", "FAILURE")]))
    assert got == {"total": 1, "done": 0, "failed": []}


def test_mergeability_keeps_its_last_answer_while_github_thinks():
    first = cards.snapshot(node(mergeable="CONFLICTING"))
    assert first["conflict"]
    assert cards.snapshot(node(mergeable="UNKNOWN"), first)["conflict"]
    assert not cards.snapshot(node(mergeable="UNKNOWN", headRefOid="h2"), first)["conflict"]   # new commits
    assert not cards.snapshot(merged(), first)["conflict"]


def test_fetch_asks_for_many_prs_at_once(monkeypatch):
    sent = {}

    def answer(url, headers, json, timeout):
        sent.update(json)
        return MagicMock(json=lambda: {"data": {"p0": {"pullRequest": {"title": "a"}}, "p1": None}, "errors": [{}]})
    monkeypatch.setattr(requests, "post", answer)
    assert cards.fetch({}, [("acme", "widgets", 7), ("acme", "gone", 8)]) == [{"title": "a"}, None]
    assert 'p1: repository(owner: "acme", name: "gone") { pullRequest(number: 8)' in sent["query"]
    assert "isRequired(pullRequestNumber: 8)" in sent["query"]
    monkeypatch.setattr(requests, "post", lambda *a, **k: MagicMock(json=lambda: {"errors": [{"message": "bad"}]}))
    with pytest.raises(ValueError):
        cards.fetch({}, [("acme", "widgets", 7)])


# --- what the card says before the merge ----------------------------------------------

@pytest.mark.parametrize("answer,expected", [
    (node([running("test"), check("lint")]),
     [(cards.WAIT, "Checks running (1 of 2 done)"), (cards.WAIT, "Waiting for approval"),
      (cards.TODO, "Merge"), (cards.TODO, "UAT")]),
    (node([check("test")], need=2, approved=["ann"]),
     [(cards.OK, "Checks passed"), (cards.WAIT, "Approved by ann, 1 more needed"),
      (cards.TODO, "Merge"), (cards.TODO, "UAT")]),
    (node([check("test")], ["ann", "bo"], need=2, mergeStateStatus="CLEAN"),
     [(cards.OK, "Checks passed"), (cards.OK, "Approved by ann and bo"),
      (cards.WAIT, "Ready to merge"), (cards.TODO, "UAT")]),
    (node([check("a", "FAILURE"), check("b", "TIMED_OUT", required=True), running("c")], changes=["bo"]),
     [(cards.BAD, "2 checks failed: a, b (required), 1 still running"), (cards.BAD, "Changes requested by bo"),
      (cards.TODO, "Merge"), (cards.TODO, "UAT")]),
    (node([check("test", "CANCELLED")], need=2, mergeable="CONFLICTING"),
     [(cards.BAD, "Check failed: test (cancelled)"), (cards.WAIT, "Waiting for 2 approvals"),
      (cards.BAD, "Has conflicts with `uat`"), (cards.TODO, "UAT")]),
    (node([check("test")], need=0, reviewDecision=None, isDraft=True),
     [(cards.OK, "Checks passed"), (cards.SKIP, "No approval needed"),
      (cards.TODO, "Still a draft"), (cards.TODO, "UAT")]),
    (node([check("test")], ["ann"], mergeStateStatus="BEHIND"),
     [(cards.OK, "Checks passed"), (cards.OK, "Approved by ann"),
      (cards.WAIT, "Needs the latest `uat` before it can merge"), (cards.TODO, "UAT")]),
    (node(approved=["ann"], reviewDecision="REVIEW_REQUIRED"),       # e.g. a code owner is still missing
     [(cards.WAIT, "Checks starting"), (cards.WAIT, "Approved by ann, 1 more needed"),
      (cards.TODO, "Merge"), (cards.TODO, "UAT")]),
])
def test_rows_while_open(slack, monkeypatch, answer, expected):
    s = put(slack)
    github(monkeypatch, answer)
    look(slack)
    assert rows(s) == expected


def test_first_card_is_complete_before_github_answers(slack):
    s = put(slack, base_branch="master")
    assert rows(s) == [(cards.WAIT, "Checks starting"), (cards.TODO, "Approval"), (cards.TODO, "Merge"),
                       (cards.TODO, "Staging"), (cards.TODO, "Live")]
    post = slack.posts[0]
    assert post["thread_ts"] == "1.1" and post["text"].startswith(":rocket: Opened PR #7\n")
    assert "Fix &lt;the&gt; thing" in post["blocks"][0]["text"]["text"]
    follow, tester, link = post["blocks"][3]["elements"]
    assert (follow["action_id"], follow["value"]) == ("pr_follow", "acme/widgets#7") and link["url"] == PR["html_url"]
    assert (tester["action_id"], tester["value"]) == ("pr_tester", "acme/widgets#7")


def test_no_checks_and_not_ready_until_they_had_time_to_start(slack, monkeypatch):
    s = put(slack)
    github(monkeypatch, node(approved=["ann"], mergeStateStatus="CLEAN"))
    look(slack, T0 + 5)
    assert rows(s)[0] == (cards.WAIT, "Checks starting") and rows(s)[2] == (cards.TODO, "Merge")
    look(slack, T0 + 95)
    assert rows(s)[0] == (cards.SKIP, "No checks on this PR") and rows(s)[2] == (cards.WAIT, "Ready to merge")


def test_new_commits_start_the_checks_over(slack, monkeypatch):
    s = put(slack)
    github(monkeypatch, node([check("test")]), node(headRefOid="h2"))
    look(slack, T0 + 600)
    look(slack, T0 + 700)
    assert rows(s)[0] == (cards.WAIT, "Checks starting")


def test_long_lists_are_cut_and_names_escaped(slack, monkeypatch):
    s = put(slack)
    github(monkeypatch, node([check(f"c{i}", "FAILURE") for i in range(5)]))
    look(slack)
    assert rows(s)[0][1] == "5 checks failed: c0, c1, c2 and 2 more"
    assert cards.link("https://x", "a|b <c>") == "<https://x|a/b &lt;c&gt;>"
    assert cards.link("https://x/" + "y" * 600, "a") == "a"      # Slack caps a block's text


# --- after the merge ------------------------------------------------------------------

def merge(slack, monkeypatch, base="uat", answer=None, **kw):
    s = put(slack, base_branch=base)
    github(monkeypatch, answer or merged(baseRefName=base, **kw))
    look(slack, MERGED_AT + 5)
    return s


def test_uat_from_merge_to_deployed(slack, monkeypatch):
    s = merge(slack, monkeypatch)
    assert rows(s)[2:] == [(cards.OK, "Merged by ann TIME"), (cards.WAIT, "Waiting for the build to start")]
    for stages, says in [("Source:ok Build:run", "Building for UAT"), ("Source:ok Build:ok", "Deploying to UAT"),
                         ("Source:ok Build:ok DeployTo-uat-us:run", "Deploying to UAT")]:
        slack.now += 30
        cards.on_build(build(stages, ts=MERGED_AT + 9, edited=slack.now), "CBUILDS")
        assert shown(slack)[-1] == says
    assert "https://slack.test/CBUILDS/" in slack.edits[-1]["blocks"][2]["text"]["text"]    # to the build message
    slack.now += 30
    cards.on_build(build("Source:ok Build:ok DeployTo-uat-us:ok", "SUCCEEDED", ts=MERGED_AT + 9, edited=slack.now))
    assert shown(slack) == ["Checks passed", "Approved by ann", "Merged by ann TIME", "Deployed on UAT TIME"]
    assert [b["action_id"] for b in slack.edits[-1]["blocks"][3]["elements"]] == ["pr_tester", "pr_raise_live", "pr_open"]   # nothing left to follow
    assert cards._cards == {} and slack.saves[-1] is False


def uat(slack, stage, at, state="STARTED", **kw):
    """The pipeline reports on its UAT step at `at`."""
    slack.now = at
    kw = {"ts": MERGED_AT + 9, **kw}
    cards.on_build(build(f"Source:ok Build:ok DeployTo-uat-us:{stage}", state, edited=at, **kw), "CBUILDS")


def says(slack, name, what, at):
    slack.now = at
    cards.on_build(service(name, what, at), "CBUILDS")


DEPLOYED = ":white_check_mark: Deployed on UAT"


def test_uat_waits_for_its_services(slack, monkeypatch):
    s, t = merge(slack, monkeypatch), MERGED_AT + 200
    uat(slack, "run", t)
    says(slack, "widgets-api", STARTED, t + 10)
    says(slack, "widgets-cron", STARTED, t + 20)
    says(slack, "widgets-admin-api", STARTED, t + 20)       # another repo's, despite its name
    uat(slack, "ok", t + 60, "SUCCEEDED")
    assert rows(s)[-1] == (cards.WAIT, "Deploying to UAT") and slack.tags == []
    says(slack, "widgets-api", DONE, t + 90)
    assert rows(s)[-1] == (cards.WAIT, "Deploying to UAT") and slack.tags == [] and cards._cards
    says(slack, "widgets-cron", DONE, t + 300)
    assert shown(slack)[-1] == "Deployed on UAT TIME" and cards._cards == {}
    assert s["runs"]["run-1"]["rollout"][1] == t + 300 and slack.tags == [DEPLOYED]


def test_a_service_that_fails_to_update_means_not_deployed(slack, monkeypatch):
    s, t = merge(slack, monkeypatch), MERGED_AT + 200
    uat(slack, "run", t)
    says(slack, "widgets-api", STARTED, t + 10)
    says(slack, "widgets-cron", STARTED, t + 10)
    uat(slack, "ok", t + 60, "SUCCEEDED")
    says(slack, "widgets-cron", DONE, t + 70)
    says(slack, "widgets-api", FAILED, t + 400)
    failed = "Not on UAT: updating `widgets-api` failed"
    assert rows(s)[-1] == (cards.BAD, failed) and slack.tags == [f":x: {failed}"] and cards._cards
    says(slack, "widgets-api", "Helm rollback succeeded", t + 500)
    says(slack, "widgets-api", f"reconciliation failed: {FAILED}", t + 501)
    assert rows(s)[-1] == (cards.BAD, failed + " and was rolled back")
    says(slack, "widgets-api", STARTED, t + 502)            # it is tried again by itself
    look(slack)
    says(slack, "widgets-api", DONE, t + 560)
    assert shown(slack)[-1] == "Deployed on UAT TIME" and slack.tags[-1] == DEPLOYED and cards._cards == {}


@pytest.mark.parametrize("starts", [True, False])
def test_services_may_start_after_the_pipeline_is_done(slack, monkeypatch, starts):
    says(slack, "widgets-api", STARTED, MERGED_AT - 900)     # an earlier deploy: the service is known
    says(slack, "widgets-api", DONE, MERGED_AT - 800)
    s, t = merge(slack, monkeypatch), MERGED_AT + 200
    uat(slack, "ok", t, "SUCCEEDED")
    assert rows(s)[-1] == (cards.WAIT, "Deploying to UAT") and list(cards._held) == ["widgets"]
    if starts:
        says(slack, "widgets-api", STARTED, t + 100)
        slack.now = t + 122
        cards._tick(slack.now)                              # time to look again: not done yet
        assert slack.tags == [] and cards._held["widgets"] > slack.now
        says(slack, "widgets-api", DONE, t + 160)
    else:
        slack.now = t + 122
        cards._tick(slack.now)
        assert cards._held == {}
    assert shown(slack)[-1] == "Deployed on UAT TIME" and slack.tags == [DEPLOYED] and cards._cards == {}


@pytest.mark.parametrize("others, waits", [(False, True), (True, False)])
def test_a_service_named_differently_is_whoever_is_deploying(slack, monkeypatch, others, waits):
    s, t = merge(slack, monkeypatch), MERGED_AT + 200
    if others:
        uat(slack, "run", t, repo="acme/gadgets", run="other", ts=MERGED_AT + 5, pipe="pipeline-shop-gadgets-uat")
    uat(slack, "run", t)
    says(slack, "thumbnailer", STARTED, t + 10)
    uat(slack, "ok", t + 60, "SUCCEEDED")
    assert rows(s)[-1][1] == ("Deploying to UAT" if waits else "Deployed on UAT TIME")
    if waits:
        says(slack, "thumbnailer", DONE, t + 90)
        assert shown(slack)[-1] == "Deployed on UAT TIME" and slack.tags == [DEPLOYED]


def test_after_a_restart_the_services_are_read_before_the_builds(slack, monkeypatch):
    s, t = merge(slack, monkeypatch), MERGED_AT + 200
    slack.now = t + 80
    history = [service("thumbnailer", STARTED, t + 12), service("widgets-api", STARTED, t + 10),      # newest first
               build("Source:ok Build:ok DeployTo-uat-us:ok", "SUCCEEDED", ts=MERGED_AT + 9, edited=t + 60)]
    slack.conversations_history = lambda **kw: {"messages": history}
    cards._tick(0.0)
    assert rows(s)[-1] == (cards.WAIT, "Deploying to UAT") and slack.tags == []
    says(slack, "widgets-api", DONE, t + 90)
    assert slack.tags == []
    says(slack, "thumbnailer", DONE, t + 95)
    assert shown(slack)[-1] == "Deployed on UAT TIME" and slack.tags == [DEPLOYED]


def test_a_tag_lost_in_a_restart_is_sent_and_one_that_fails_stops_nothing(slack, monkeypatch):
    slack.now = T0 + 900
    slack.conversations_history = lambda **kw: {"messages": [
        build("Source:ok Build:ok DeployTo-uat-us:ok", "SUCCEEDED", ts=T0 + 100, edited=T0 + 600, run="a"),
        build("Source:ok Build:fail", "FAILED", ts=T0 + 90, edited=T0 + 500, run="b"),
        build("Source:ok Build:fail", "FAILED", ts=T0 - 5000, edited=T0 - 4000, run="old")]}
    sent = []

    def tag(msg, channel):
        sent.append((msg["attachments"][0]["footer"], channel))
        raise SlackApiError("no", {"error": "ratelimited"})
    monkeypatch.setattr(cards, "_tag", tag)
    cards._tick(0.0)
    assert sorted(sent) == [("a", "CBUILDS"), ("b", "CBUILDS")]


@pytest.mark.parametrize("context, phase, why", [
    ("COMMAND_EXECUTION_ERROR: Error while installing runtimes.", "DOWNLOAD_SOURCE", "install its runtimes"),
    ("COMMAND_EXECUTION_ERROR: Error while executing command: wget -q https://x.test/tool. Reason: exit status 8",
     "INSTALL", "build tool couldn't be downloaded"),
    (None, "PROVISIONING", "couldn't be set up"),
    ("COMMAND_EXECUTION_ERROR: Error while executing command: make images. Reason: exit status 1", "POST_BUILD", None),
    (None, "BUILD", None),
])
def test_a_build_that_never_got_to_the_code_says_so(slack, monkeypatch, context, phase, why):
    s = merge(slack, monkeypatch)
    msg = build("Source:ok Build:fail", "FAILED", ts=MERGED_AT + 9, edited=slack.now, extra=[
        ("Build", f":white_check_mark: QUEUED (1.0)\n:x: {phase} (20.0)"), *([("Build Context", context)] if context else [])])
    cards.on_build(msg)
    headline = bot._build_statuses(msg)[0][0]
    if why:
        assert why in rows(s)[-1][1] and why in headline and headline.endswith("before it got to the code")
    else:
        assert rows(s)[-1] == (cards.BAD, "Build failed") and headline == ":x: Build failed"


def test_staging_then_live(slack, monkeypatch):
    s = merge(slack, monkeypatch, "master")
    first = dict(pipe=PROD, ts=MERGED_AT + 9)
    seen = []

    def step(stages, state="STARTED", wait=60, **kw):
        slack.now += wait
        cards.on_build(build(stages, state, edited=slack.now, **{**first, **kw}), "CBUILDS")
        seen.append(tuple(t for _, t in rows(s)[3:]))
    step("Source:ok Build:run")
    step("Source:ok Build:ok DeployTo-staging-us:run")
    step("Source:ok Build:ok DeployTo-staging-us:ok")
    step("Source:ok Build:ok DeployTo-staging-us:ok DeployTo-prod-uk:run", wait=2)
    # A day later someone approves. BuildBot's message has scrolled away: it posts a new one.
    later = dict(ts=MERGED_AT + 86400)
    step("DeployTo-prod-uk:run", "UNKNOWN", wait=86400, **later)
    step("DeployTo-prod-uk:ok DeployTo-prod-us:run", "UNKNOWN", **later)
    step("DeployTo-prod-uk:ok DeployTo-prod-us:ok", "SUCCEEDED", **later)
    staged = "Deployed on Staging TIME"
    assert seen == [("Building for Staging", "Live"), ("Deploying to Staging", "Live"), (staged, "Live"),
                    (staged, "Waiting for approval to go Live"), (staged, "Going Live"),
                    (staged, "Going Live: UK is done, US is next"), (staged, "Live TIME")]
    assert cards._cards == {}


def test_queued_behind_an_earlier_release(slack, monkeypatch):
    s = merge(slack, monkeypatch, "master")
    cards._wake.clear()
    cards.on_build(build("Source:ok Build:ok DeployTo-staging-us:ok", pipe=PROD, ts=MERGED_AT + 9,
                         edited=slack.now), "CBUILDS")
    card = next(iter(cards._cards.values()))
    assert rows(s)[-1] == (cards.TODO, "Live") and card.due == slack.now + 61    # it may still move on by itself
    assert cards._wake.is_set()                                                  # and the loop knows to come back
    slack.now = card.due
    cards._tick(slack.now)
    assert shown(slack)[-1] == "Queued for Live behind an earlier release"


@pytest.mark.parametrize("answered,ends,says", [
    (0.5 * 86400, 5, "Not Live: the release was rejected"),
    (7 * 86400, 5, "Not Live: nobody approved the release within 7 days"),
    (1 * 86400, 400, "Deploy to Live failed"),
])
def test_why_a_release_did_not_go_live(slack, monkeypatch, answered, ends, says):
    s = merge(slack, monkeypatch, "master")
    cards.on_build(build("Source:ok Build:ok DeployTo-staging-us:ok DeployTo-prod-uk:run", pipe=PROD,
                         ts=MERGED_AT + 9, edited=slack.now), "CBUILDS")
    slack.now += answered
    cards.on_build(build("DeployTo-prod-uk:run", "UNKNOWN", pipe=PROD, ts=slack.now), "CBUILDS")
    cards.on_build(build("DeployTo-prod-uk:fail", "FAILED", pipe=PROD, ts=slack.now, edited=slack.now + ends), "CBUILDS")
    assert rows(s)[-1] == (cards.BAD, says)
    assert cards._cards                                  # still updating: a retry can bring it Live


def test_a_stopped_release_and_an_unclear_failure(slack, monkeypatch):
    s = merge(slack, monkeypatch, "master")
    msg = dict(pipe=PROD, ts=MERGED_AT + 9)
    cards.on_build(build("Source:ok Build:ok DeployTo-staging-us:ok DeployTo-prod-uk:fail", "FAILED",
                         edited=slack.now + 1, **msg))
    assert rows(s)[-1][1] == "Not Live: the release was rejected, or its deploy failed"
    cards.on_build(build("Source:ok Build:ok DeployTo-staging-us:ok DeployTo-prod-uk:stop", "CANCELED",
                         edited=slack.now + 2, **msg))
    assert rows(s)[-1][1] == "Not Live: the release was stopped"


@pytest.mark.parametrize("base,stages,state,says", [
    ("uat", "Source:ok Build:fail", "FAILED", ["Build failed"]),
    ("uat", "Source:ok Build:ok DeployTo-uat-us:fail", "FAILED", ["Deploy to UAT failed"]),
    ("uat", "Source:ok", "STOPPED", ["Build stopped before it finished"]),
    ("master", "Source:ok Build:fail", "FAILED", ["Build failed", "Live"]),
    ("master", "Source:ok Build:ok DeployTo-staging-us:ok", "SUCCEEDED", ["Deployed on Staging TIME"]),
    ("master", "Source:ok Build:ok DeployTo-prod-us:run", "STARTED", ["Going Live"]),       # no Staging step
    ("master", "Source:ok Build:ok DeployTo-prod-us:ok", "SUCCEEDED", ["Live TIME"]),
    ("master", "DeployTo-prod-uk:ok", "SUCCEEDED", ["Live TIME"]),                          # UK only
])
def test_other_pipelines(slack, monkeypatch, base, stages, state, says):
    s = merge(slack, monkeypatch, base)
    cards.on_build(build(stages, state, pipe=UAT if base == "uat" else PROD, ts=MERGED_AT + 9, edited=slack.now))
    assert [t for _, t in rows(s)[3:]] == says


def test_a_retry_after_a_failed_deploy_still_finishes_the_card(slack, monkeypatch):
    s = merge(slack, monkeypatch)
    cards.on_build(build("Source:ok Build:ok DeployTo-uat-us:fail", "FAILED", ts=MERGED_AT + 9, edited=slack.now))
    cards.on_build(build("Source:ok Build:run", ts=slack.now + 60, run="run-2"))
    assert rows(s)[-1] == (cards.WAIT, "Building for UAT")
    cards.on_build(build("Source:ok Build:ok DeployTo-uat-us:ok", "SUCCEEDED", ts=slack.now + 60,
                         edited=slack.now + 300, run="run-2"))
    assert shown(slack)[-1] == "Deployed on UAT TIME" and cards._cards == {}


def test_build_seen_before_the_merge_is_noticed(slack, monkeypatch):
    s = put(slack)
    github(monkeypatch, node([check("test")]))
    look(slack)
    card = next(iter(cards._cards.values()))
    assert card.due > slack.now
    cards._wake.clear()
    cards.on_build(build("Source:ok Build:run", ts=MERGED_AT + 9), "CBUILDS")
    assert card.due == 0 and cards._wake.is_set()          # go and see whether this PR was merged
    github(monkeypatch, merged())
    cards._tick(MERGED_AT + 10)
    assert rows(s)[-1] == (cards.WAIT, "Building for UAT")


def test_late_and_unrelated_build_messages_change_nothing(slack, monkeypatch):
    s = merge(slack, monkeypatch)
    ok = build("Source:ok Build:ok DeployTo-uat-us:run", ts=MERGED_AT + 9, edited=MERGED_AT + 90)
    cards.on_build(ok)
    edits = len(slack.edits)
    cards.on_build(build("Source:ok Build:run", ts=MERGED_AT + 9, edited=MERGED_AT + 30))         # an older edit
    cards.on_build(ok)                                                                              # the same again
    cards.on_build(build("Source:ok Build:fail", "FAILED", repo="acme/gadgets", run="x", ts=T0 + 1))  # another repo
    cards.on_build(build("Source:ok Build:fail", "FAILED", sha=LATER, pipe=PROD, run="y", ts=T0 + 2))  # another branch
    cards.on_build({"attachments": "nonsense"})
    assert rows(s)[-1] == (cards.WAIT, "Deploying to UAT") and len(slack.edits) == edits


def test_a_newer_merge_takes_over_the_build(slack, monkeypatch):
    s = merge(slack, monkeypatch)
    asked = []

    def compare(url, headers, params, timeout):
        asked.append(url.rsplit("/", 1)[1])
        return MagicMock(json=lambda: {"status": "ahead"})
    monkeypatch.setattr(requests, "get", compare)
    cards.on_build(build("Source:ok", ts=MERGED_AT + 9))
    cards.on_build(build("Source:ok", "SUPERSEDED", ts=MERGED_AT + 9, edited=MERGED_AT + 60))
    assert rows(s)[-1] == (cards.WAIT, "A newer merge took over this build and will deploy this PR too")
    newer = dict(sha=LATER, run="run-2", ts=MERGED_AT + 50)
    cards.on_build(build("Source:ok Build:run", edited=MERGED_AT + 70, **newer))
    assert rows(s)[-1] == (cards.WAIT, "Building for UAT")
    cards.on_build(build("Source:ok Build:ok DeployTo-uat-us:ok", "SUCCEEDED", edited=MERGED_AT + 300, **newer))
    assert shown(slack)[-1] == "Deployed on UAT TIME"
    assert asked == [f"{SHA}...{LATER}"]                   # GitHub was asked once


def test_only_the_later_of_two_quick_merges_gets_a_build(slack, monkeypatch):
    s = merge(slack, monkeypatch)
    status = ["diverged"]
    monkeypatch.setattr(requests, "get", lambda *a, **k: MagicMock(json=lambda: {"status": status[0]}))
    cards.on_build(build("Source:ok Build:run", sha=LATER, ts=MERGED_AT + 9))
    assert rows(s)[-1][1] == "Waiting for the build to start"      # GitHub says it doesn't hold this PR
    cards._contained.clear()
    status[0] = "ahead"
    cards.on_build(build("Source:ok Build:ok", sha=LATER, ts=MERGED_AT + 9, edited=MERGED_AT + 40))
    assert rows(s)[-1][1] == "Deploying to UAT"


def test_staging_time_is_when_the_pr_first_got_there(slack, monkeypatch):
    s = merge(slack, monkeypatch, "master")
    monkeypatch.setattr(requests, "get", lambda *a, **k: MagicMock(json=lambda: {"status": "ahead"}))
    parked = "Source:ok Build:ok DeployTo-staging-us:ok"
    cards.on_build(build(parked + " DeployTo-prod-uk:run", pipe=PROD, ts=MERGED_AT + 9, edited=MERGED_AT + 300))
    cards.on_build(build(parked, pipe=PROD, sha=LATER, run="run-2", ts=MERGED_AT + 500, edited=MERGED_AT + 900))
    assert cards._first(s, "staging")[0] == MERGED_AT + 300
    assert rows(s, MERGED_AT + 2000)[-1][1] == "Waiting for approval to go Live"   # the first is the one to approve


# --- telling followers ----------------------------------------------------------------

STAGED = "Source:ok Build:ok DeployTo-staging-us:ok"


def test_followers_hear_from_whichever_build_carries_their_pr(slack, monkeypatch):
    merge(slack, monkeypatch, "master")
    monkeypatch.setattr(requests, "get", lambda *a, **k: MagicMock(json=lambda: {"status": "ahead"}))
    t = MERGED_AT + 400
    cards.on_build(build("Source:ok", "SUPERSEDED", pipe=PROD, ts=MERGED_AT + 9, edited=MERGED_AT + 60), "CBUILDS")
    later = dict(pipe=PROD, sha=LATER, run="run-2", ts=MERGED_AT + 50)
    slack.now = t + 1
    cards.on_build(build(STAGED, edited=t, **later), "CBUILDS")
    where = f"{MERGED_AT + 50:.6f}"
    assert slack.told == [("deployed-staging", ":white_check_mark: Deployed on Staging", where)]
    slack.now = t + 301
    cards.on_build(build(STAGED + " DeployTo-prod-uk:ok DeployTo-prod-us:ok", "SUCCEEDED", edited=t + 300, **later), "CBUILDS")
    assert slack.told[1:] == [("deployed-prod", ":white_check_mark: Deployed on Live", where)] and cards._cards == {}


def test_followers_hear_before_a_release_expires_and_when_it_did(slack, monkeypatch):
    s, t = merge(slack, monkeypatch, "master"), MERGED_AT + 300
    slack.now = t + 1
    cards.on_build(build(STAGED + " DeployTo-prod-uk:run", pipe=PROD, ts=MERGED_AT + 9, edited=t), "CBUILDS")
    assert rows(s)[-1][1] == "Waiting for approval to go Live" and [x[0] for x in slack.told] == ["deployed-staging"]
    card = next(iter(cards._cards.values()))
    day_before = t + 6 * cards.DAY
    slack.now = t + 90
    cards._show(card)
    assert card.due == day_before                          # nothing to do until then
    look(slack, day_before - 60)
    assert len(slack.told) == 1
    look(slack, day_before + 1)
    look(slack, day_before + 500)
    assert slack.told[1:] == [("expiring-run-1", ":hourglass_flowing_sand: Not Live yet: the release expires TIME "
                               "unless someone approves it", f"{MERGED_AT + 9:.6f}")]
    slack.now = t + 7 * cards.DAY + 5
    cards.on_build(build("DeployTo-prod-uk:fail", "FAILED", pipe=PROD, ts=slack.now - 1), "CBUILDS")
    assert slack.told[2:] == [("notlive-run-1", ":x: Not Live: nobody approved the release within 7 days",
                               f"{slack.now - 1:.6f}")]


@pytest.mark.parametrize("expires,reminded", [
    ("2026-12-23T08:00:00+05:30", "2026-12-22T08:00:00+05:30"),        # Wednesday
    ("2026-12-26T15:00:00+05:30", "2026-12-25T15:00:00+05:30"),        # Saturday
    ("2026-12-27T15:00:00+05:30", "2026-12-25T15:00:00+05:30"),        # Sunday
    ("2026-12-28T15:00:00+05:30", "2026-12-25T15:00:00+05:30"),        # Monday: not on Sunday, but on Friday
])
def test_reminders_come_on_a_working_day(expires, reminded):
    assert cards._remind_at(cards._epoch(expires)) == cards._epoch(reminded)


def test_a_failed_live_deploy_is_the_dashboards_business_only_for_its_own_pr(slack, monkeypatch):
    s, t = merge(slack, monkeypatch, "master"), MERGED_AT + 300
    parts = dict(pipe=PROD, ts=MERGED_AT + 9)
    slack.now = t + 700
    cards.on_build(build(STAGED + " DeployTo-prod-uk:run", edited=t, **parts), "CBUILDS")
    cards.on_build(build("DeployTo-prod-uk:fail", "FAILED", pipe=PROD, ts=t + 600, edited=t + 690), "CBUILDS")
    assert slack.told[-1][:2] == ("deployfail-prod", ":x: Deploy to Live failed")
    s["runs"]["run-1"]["own"] = False
    assert cards._news(s, slack.now)[-1][0] == "notlive-run-1"


def test_old_news_is_not_told_and_a_failed_tag_is_tried_again(slack, monkeypatch):
    s, t = merge(slack, monkeypatch), MERGED_AT + 60
    done = build("Source:ok Build:ok DeployTo-uat-us:ok", "SUCCEEDED", ts=MERGED_AT + 9, edited=t)
    real, broken = cards._tag_pr, MagicMock(side_effect=SlackApiError("no", {"error": "ratelimited"}))
    monkeypatch.setattr(cards, "_tag_pr", broken)
    slack.now = t + 5
    cards.on_build(done, "CBUILDS")
    card = next(iter(cards._cards.values()))               # done, but kept until everyone was told
    assert broken.call_count == 1 and card.due == t + 5 + 2 * cards.FAST and s["told"] == []
    monkeypatch.setattr(cards, "_tag_pr", real)
    look(slack, card.due)
    assert [x[0] for x in slack.told] == ["deployed-uat"] and cards._cards == {}
    s["told"], slack.now = [], t + 2 * cards.HOUR
    assert cards._tell(s, slack.now) and len(slack.told) == 1 and s["told"] == ["deployed-uat"]


def test_checks_that_fail_after_the_merge_are_shown(slack, monkeypatch):
    s = merge(slack, monkeypatch, answer=merged([running("guard")]))
    cards.on_build(build("Source:ok Build:ok DeployTo-uat-us:ok", "SUCCEEDED", ts=MERGED_AT + 9, edited=MERGED_AT + 60))
    assert cards._cards and shown(slack)[0] == "Checks running (0 of 1 done)"     # deployed, but not done
    github(monkeypatch, merged([check("guard", "FAILURE")]))
    look(slack, MERGED_AT + 120)
    assert shown(slack)[0] == "Check failed: guard" and cards._cards == {}
    assert rows(s)[0][0] == cards.BAD


def test_checks_that_never_finish_do_not_hold_the_card(slack, monkeypatch):
    merge(slack, monkeypatch, answer=merged([running("stuck")]))
    cards.on_build(build("Source:ok Build:ok DeployTo-uat-us:ok", "SUCCEEDED", ts=MERGED_AT + 9, edited=MERGED_AT + 60))
    look(slack, MERGED_AT + cards.CHECKS_WATCH + 1)
    assert shown(slack)[0] == "Checks unfinished (0 of 1 done)" and cards._cards == {}


def test_merged_without_enough_approvals(slack, monkeypatch):
    assert rows(merge(slack, monkeypatch, need=2))[1] == (cards.OK, "Approved by ann (1 of 2)")
    cards._cards.clear()
    assert rows(merge(slack, monkeypatch, approved=()))[1] == (cards.SKIP, "No approval")


@pytest.mark.parametrize("base,offers", [("uat", ["Follow", "Add tester"]), ("Master", ["Follow", "Add tester"]), ("dev", [])])
def test_follow_and_tester_only_where_something_is_deployed(slack, monkeypatch, base, offers):
    """Both are about deploys: on a PR into `dev` they would promise a tag that never comes."""
    def buttons():
        return [b["text"]["text"] for b in (slack.edits or slack.posts)[-1]["blocks"][-1]["elements"]]
    put(slack, base_branch=base)
    assert buttons() == [*offers, "Open in GitHub"]              # just posted
    github(monkeypatch, node((check("test"),), ("ann",), baseRefName=base), merged(baseRefName=base))
    look(slack, T0 + 60)
    assert buttons() == [*offers, "Open in GitHub"]              # open, checks and approvals known
    look(slack, MERGED_AT + 5)
    assert shown(slack)[2].startswith("Merged by ann") and buttons()[-1] == "Open in GitHub"
    assert buttons()[:len(offers)] == offers and ("Add tester" in buttons()) == bool(offers)


@pytest.mark.parametrize("base,says", [("uat", ["No build started for this merge"]), ("docs", [])])
def test_no_build(slack, monkeypatch, base, says):
    s = merge(slack, monkeypatch, base)
    slack.now = next(iter(cards._cards.values())).due
    cards._tick(slack.now)
    assert [t for _, t in rows(s)[3:]] == says and cards._cards == {}


def test_closed_without_merging(slack, monkeypatch):
    s = put(slack)
    github(monkeypatch, node([running("test")], state="CLOSED"))
    look(slack)
    assert rows(s) == [(cards.SKIP, "Checks unfinished (0 of 1 done)"), (cards.SKIP, "No approval"),
                       (cards.STOP, "Closed without merging")]
    assert cards._cards == {}


# --- keeping it current ---------------------------------------------------------------

def test_edits_only_when_something_changed(slack, monkeypatch):
    put(slack)
    github(monkeypatch, node([running("test")]), node([running("test")]), node([check("test")]))
    look(slack, T0 + 15)
    look(slack, T0 + 30)
    assert len(slack.edits) == 1
    look(slack, T0 + 45)
    assert len(slack.edits) == 2


def test_looks_less_often_as_a_pr_goes_quiet(slack):
    s = put(slack)
    s["gh"] = cards.snapshot(node([check("test")]))
    waits = [cards._next_look(s, T0 + age) - (T0 + age) for age in (60, 3600, 86400, 5 * 86400)]
    assert waits == [15, 60, 300, 1800]
    assert not cards.finished(s, T0 + 29 * 86400) and cards.finished(s, T0 + 31 * 86400)
    assert "This card has stopped updating." in cards.render(s, T0 + 31 * 86400)[0][1]["elements"][0]["text"]


def test_slack_trouble_is_retried_and_a_deleted_card_is_dropped(slack, monkeypatch):
    put(slack)
    github(monkeypatch, node([check("test")]))
    slack.fail = "ratelimited"
    look(slack)
    card = next(iter(cards._cards.values()))
    assert card.due == slack.now + 30 and not slack.edits
    slack.fail = None
    look(slack, slack.now + 30)
    assert len(slack.edits) == 1
    github(monkeypatch, node([check("test", "FAILURE")]))
    slack.fail = "message_not_found"
    look(slack)
    assert cards._cards == {} and slack.saves[-1] is False


def test_github_trouble_backs_off_and_one_bad_card_does_not_stop_the_rest(slack, monkeypatch):
    put(slack)
    assert cards.post(slack, "C1", {**P, "repo": "gadgets"}, PR, "x")
    bad, good = cards._cards[("acme/widgets", 7)], cards._cards[("acme/gadgets", 7)]
    monkeypatch.setattr(cards, "fetch", lambda headers, prs: [{"state": "OPEN", "commits": 3}, node([check("test")])])
    look(slack)
    assert good.s["gh"]["checks"]["done"] == 1 and bad.fails == 1
    monkeypatch.setattr(cards, "fetch", MagicMock(side_effect=requests.ConnectionError("down")))
    for wait in (60, 120, 240, 480, 600, 600):
        look(slack)
        assert bad.due == slack.now + wait
    assert good.fails == 6


def test_a_lost_build_event_is_found_again(slack, monkeypatch):
    s = merge(slack, monkeypatch)
    pages = [{"messages": [build("Source:ok Build:ok", ts=MERGED_AT + 9)], "response_metadata": {"next_cursor": "n"}},
             {"messages": [{"bot_id": "B2", "ts": "1.0"}]}]
    slack.conversations_history = lambda **kw: pages.pop(0)
    cards._tick(0.0)
    assert rows(s)[-1] == (cards.WAIT, "Deploying to UAT") and pages == []


def test_merged_and_built_while_the_bot_was_down(slack, monkeypatch):
    s = put(slack)
    github(monkeypatch, node([check("test")]))
    look(slack)
    slack.now = MERGED_AT + 3600                           # back an hour after the merge
    next(iter(cards._cards.values())).due = 0
    github(monkeypatch, merged())
    slack.conversations_history = lambda **kw: {"messages": [
        build("Source:ok Build:ok DeployTo-uat-us:ok", "SUCCEEDED", ts=MERGED_AT + 9, edited=MERGED_AT + 400)]}
    cards._tick(0.0)
    assert rows(s)[-1] == (cards.OK, "Deployed on UAT TIME") and cards._cards == {}


def test_a_merge_noticed_late_still_waits_for_its_build(slack, monkeypatch):
    s = put(slack)
    github(monkeypatch, merged())
    look(slack, MERGED_AT + 3600)
    assert rows(s)[-1] == (cards.WAIT, "Waiting for the build to start") and cards._cards


def test_an_unreadable_build_channel_does_not_stop_the_cards(slack, monkeypatch):
    s = put(slack)
    github(monkeypatch, node([check("test")]))
    slack.conversations_history = MagicMock(side_effect=SlackApiError("no", {"error": "missing_scope"}))
    assert cards._tick(0.0) == slack.now                   # and it isn't retried on every pass
    assert rows(s)[0] == (cards.OK, "Checks passed")


def test_a_pr_without_a_token_does_not_stop_the_cards(slack, monkeypatch):
    put(slack)
    monkeypatch.setattr(cards, "_headers", MagicMock(side_effect=KeyError("GITHUB_TOKEN")))
    look(slack)
    assert next(iter(cards._cards.values())).due == slack.now + 30


def test_the_loop_itself(slack, monkeypatch):
    """The real thread: a card posted while it waits is refreshed at once, even with the store down."""
    monkeypatch.undo()                                     # back to a real clock for this one
    down = MagicMock(side_effect=cards.kv.KVError("down"))
    for name, value in dict(_client=None, _headers=lambda p: {"Authorization": "t"}, _cards={}, _recent={},
                            _held={}, _repos=None, _tag=None, _channel=None,
                            fetch=lambda h, prs: [node([check("test")])]).items():
        monkeypatch.setattr(cards, name, value)
    monkeypatch.setattr(cards.kv, "backend", lambda: "postgres")
    monkeypatch.setattr(cards.kv, "pg", down)
    thread = cards.start(slack, lambda p: {"Authorization": "t"}, lambda: ["widgets"], lambda *a: None, lambda *a: None)
    try:
        assert cards.post(slack, "C1", P, PR, "x")
        deadline = time.monotonic() + 5
        while not slack.edits and time.monotonic() < deadline:
            time.sleep(0.01)
        assert shown(slack)[0] == "Checks passed" and cards.status()["updating"] == 1
    finally:
        cards._client = None
        cards._wake.set()
        thread.join(5)
    assert not thread.is_alive()


def test_off_without_postgres(monkeypatch):
    assert cards.start(MagicMock(), bot.gh_headers, list, print, print) is None
    assert not cards.enabled() and cards.status() == {"on": False}
    assert cards.post(MagicMock(), "C1", P, PR, "x") is False
    cards.on_build(build("Build:ok"))                      # quietly ignored


# --- the bot's three ways to open a PR ------------------------------------------------

LINK = "https://github.com/acme/widgets/compare/uat...feature"


def say_and_create(monkeypatch, *results):
    results = list(results)
    monkeypatch.setattr(bot, "create_pr", lambda p: results.pop(0))
    return MagicMock()


def test_pasted_links_get_one_card_each(slack, monkeypatch):
    say = say_and_create(monkeypatch, ("created", PR), ("created", {**PR, "number": 8}),
                         ("error", MagicMock(status_code=422, json=lambda: {"message": "No commits"})))
    bot.handle_message({"text": f"{LINK} {LINK}2 {LINK}3 <@U9>", "ts": "5.0", "user": "U1", "channel": "C1"},
                       say, client=slack, context={"bot_user_id": "UBOT"})
    in_channel, dms = [p for p in slack.posts if p["channel"] == "C1"], [p for p in slack.posts if p["channel"] == "U9"]
    assert [p["thread_ts"] for p in in_channel] == ["5.0", "5.0"] and len(dms) == 2
    assert "raised by" not in str(in_channel)                 # the thread's first message says who
    assert "No commits" in say.call_args.kwargs["text"] and "Opened" not in say.call_args.kwargs["text"]


def test_only_cards_means_no_extra_reply(slack, monkeypatch):
    say = say_and_create(monkeypatch, ("created", PR))
    bot.handle_message({"text": LINK, "ts": "5.0", "user": "U1", "channel": "C1"}, say, client=slack, context={})
    say.assert_not_called()


def test_configured_approvers_are_asked_on_the_card(slack, monkeypatch):
    monkeypatch.setattr(bot, "APPROVERS", {"acme/widgets": ["U7"]})
    say = say_and_create(monkeypatch, ("created", PR))
    bot.handle_message({"text": LINK, "ts": "5.0", "user": "U1", "channel": "C1"}, say, client=slack, context={})
    assert "<@U7> please review and approve when you can." in slack.posts[0]["blocks"][1]["elements"][0]["text"]


def test_a_pr_that_was_already_open(slack, monkeypatch):
    say = say_and_create(monkeypatch, ("exists", PR), ("exists", PR))
    event = {"text": LINK, "ts": "5.0", "user": "U1", "channel": "C1"}
    bot.handle_message(event, say, client=slack, context={})
    assert "This PR was already open." in slack.posts[0]["blocks"][1]["elements"][0]["text"]
    say.assert_not_called()
    bot.handle_message({**event, "ts": "6.0"}, say, client=slack, context={})
    assert len(slack.posts) == 1                              # one card per PR
    assert "already open" in say.call_args.kwargs["text"]
    assert "<https://slack.test/C1/1.0|See its card>" in say.call_args.kwargs["text"]


def test_plain_reply_when_slack_refuses_the_card(slack, monkeypatch):
    say = say_and_create(monkeypatch, ("created", PR))
    slack.fail = "invalid_blocks"
    bot.handle_message({"text": LINK, "ts": "5.0", "user": "U1", "channel": "C1"}, say, client=slack, context={})
    assert say.call_args.kwargs["text"].startswith(":rocket: Opened") and cards._cards == {}


def test_slash_command_posts_a_card_or_falls_back(slack, monkeypatch):
    say_and_create(monkeypatch, ("created", PR), ("created", {**PR, "number": 8}))
    respond, cmd = MagicMock(), {"text": "acme/widgets uat feature", "channel_id": "C1", "user_id": "U1"}
    bot.handle_pr_command(MagicMock(), cmd, respond, client=slack, context={})
    respond.assert_not_called()
    assert "raised by <@U1>" in slack.posts[0]["blocks"][1]["elements"][0]["text"]
    slack.fail = "not_in_channel"
    bot.handle_pr_command(MagicMock(), cmd, respond, client=slack, context={})
    assert respond.call_args.kwargs["response_type"] == "in_channel"


def test_form_posts_to_the_channel_or_else_to_the_requester(slack, monkeypatch):
    say_and_create(monkeypatch, ("created", PR))
    real = slack.chat_postMessage

    def not_a_member(**kw):
        if kw["channel"] == "C1":
            raise SlackApiError("no", {"error": "not_in_channel"})
        return real(**kw)
    slack.chat_postMessage = not_a_member
    values = {k: {"a": {"value": v}} for k, v in (("base", "uat"), ("head", "feature"))}
    values["repo"] = {"a": {"selected_option": {"value": "acme/widgets"}}}
    bot.handle_pr_modal_submission(MagicMock(), {"user": {"id": "U1"}},
                                   {"state": {"values": values}, "private_metadata": "C1"}, client=slack, context={})
    assert [p["channel"] for p in slack.posts] == ["U1"] and slack.posts[0]["blocks"]


# --- buttons --------------------------------------------------------------------------

def click(action, handler, slack, **kw):
    ack, respond = MagicMock(), MagicMock()
    body = {"user": {"id": "U5"}, "container": {"channel_id": "C1", "message_ts": "1.0"},
            "message": {"ts": "1.0", "thread_ts": "5.0"}}
    handler(ack=ack, body=body, action={"action_id": action, "value": "acme/widgets#7"}, respond=respond, **kw)
    ack.assert_called_once()
    return respond


def test_follow_and_stop_following(slack, monkeypatch):
    store = {}
    monkeypatch.setattr(bot.kv, "hset", lambda k, f, v, nx=False: 0 if (k, f) in store else store.update({(k, f): v}) or 1)
    monkeypatch.setattr(bot.kv, "hget", lambda k, f: store.get((k, f)))
    monkeypatch.setattr(bot.kv, "hdel", lambda k, f: 1 if store.pop((k, f), None) is not None else 0)
    click("pr_follow", bot.handle_follow, slack, client=slack)
    assert store == {("prwatch:acme/widgets#7", "U5"): ""}
    said = slack.whispers[-1]
    assert (said["user"], said["thread_ts"]) == ("U5", "5.0") and "You now follow" in said["text"]
    assert said["blocks"][1]["elements"][0]["value"] == "acme/widgets#7"
    click("pr_follow", bot.handle_follow, slack, client=slack)
    assert "You already follow" in slack.whispers[-1]["text"]
    respond = click("pr_unfollow", bot.handle_unfollow, slack)
    assert store == {} and respond.call_args.kwargs["replace_original"] is True


def test_follow_says_when_it_did_not_work(slack, monkeypatch):
    slack.fail = "user_not_in_channel"
    monkeypatch.setattr(bot.kv, "hset", MagicMock(side_effect=bot.kv.KVError("the store is down")))
    respond = click("pr_follow", bot.handle_follow, slack, client=slack)
    assert "couldn't save" in respond.call_args.kwargs["text"]
    assert len(respond.call_args.kwargs["blocks"]) == 1     # no "Stop following"


def test_build_messages_reach_the_card_and_the_tags(slack, monkeypatch):
    s = merge(slack, monkeypatch)
    tagged = MagicMock()
    monkeypatch.setattr(bot, "handle_build_notification", tagged)
    msg = build("Source:ok Build:ok", ts=MERGED_AT + 9)
    bot.handle_message({**msg, "channel": "CBUILDS"}, MagicMock())
    bot.handle_message({"subtype": "message_changed", "channel": "CBUILDS", "message": build(
        "Source:ok Build:ok DeployTo-uat-us:ok", "SUCCEEDED", ts=MERGED_AT + 9, edited=MERGED_AT + 60)}, MagicMock())
    assert rows(s)[-1][1] == "Deployed on UAT TIME" and tagged.call_count == 2
