"""
The live PR card: one Slack message per PR, edited in place as the PR moves through
checks, approval, merge and then UAT, or Staging and Live.

Where a card's facts come from:
  GitHub  polled with the bot's own tokens (a webhook would need an org admin):
          every 15 s while a PR is new or has just changed, slower as it goes quiet.
  Builds  BuildBot's messages, which the bot already receives (on_build), matched on
          the PR's merge commit. When a newer merge takes over the pipeline, that
          later build deploys this PR too, so it counts once GitHub confirms it
          contains the merge commit. UAT counts once its services have switched over
          as well (rollouts.py).

start() turns cards on. They need a long-lived process and the Postgres store; without
those, or when Slack refuses the card, post() returns False and the caller sends the
plain one-line reply instead.

Cards still changing live in memory. Postgres (table pr_cards) is written only when a
card changes and read only at startup, so polling never keeps the database awake.
"""
import hashlib
import json
import logging
import re
import threading
import time
from datetime import datetime, timedelta, timezone

import requests
from slack_sdk.errors import SlackApiError

import kv
import rollouts

log = logging.getLogger("pr-raiser")

GITHUB_API = "https://api.github.com"
IST = timezone(timedelta(hours=5, minutes=30))
MINUTE, HOUR, DAY = 60, 3600, 86400

FAST = 15                    # seconds between looks at a PR that is new or just changed
CHECKS_GRACE = 90            # a new commit without checks this long after has none
CHECKS_WATCH = 45 * MINUTE   # checks may finish after the merge: watch them this long
BUILD_GRACE = 15 * MINUTE    # a build starts seconds after the merge; none this long after
                             # the merge was noticed = none (longer than SYNC_EVERY)
DEPLOY_LIMIT = 15 * DAY      # a release waits up to 7 days for approval, maybe twice
QUIET_LIMIT = 30 * DAY       # an open PR nobody touched for this long: stop looking
APPROVAL_WINDOW = 7 * DAY    # CodePipeline fails an approval nobody answered by then
OLD_NEWS = HOUR              # don't tag anyone about a deploy longer ago than this
SYNC_EVERY = 10 * MINUTE     # re-read the build channel, in case an event was lost
BATCH = 20                   # PRs per GraphQL call

OK, WAIT, BAD = ":white_check_mark:", ":hourglass_flowing_sand:", ":x:"
TODO, SKIP, STOP = ":white_circle:", ":heavy_minus_sign:", ":no_entry_sign:"
NEXT, PART = ":arrow_right:", ":link:"

FOLLOW_ACTION, UNFOLLOW_ACTION, OPEN_ACTION = "pr_follow", "pr_unfollow", "pr_open"
TESTER_ACTION, RAISE_ACTION = "pr_tester", "pr_raise_live"

ENV_LABELS = {"uat": "UAT", "staging": "Staging", "prod": "Live"}
APPROVE, LIVE_FAILED = "Waiting for approval to go Live", "Deploy to Live failed"


# --- build messages -------------------------------------------------------------------

_STAGE_RE = re.compile(r"(:[a-z_]+:|✅|❌)?\s*\b(source|build|deployto-[a-z]+(?:-[a-z]+)?)\b", re.I)
_COMMIT_RE = re.compile(r"FullRepositoryId=([\w.-]+/[\w.-]+)&(?:amp;)?Commit=([0-9a-f]{40})", re.I)
_RESULT = {":white_check_mark:": "ok", "✅": "ok", ":x:": "fail", "❌": "fail", ":no_entry:": "stop"}


def _why_failed(fields):
    """What went wrong with a build that never got to the code, or "". BuildBot gives the
    phase that failed and CodeBuild's error, if there is one. A failure in the last phase
    says nothing: that is where the images are built, so it can be the code too."""
    context = fields.get("Build Context", "").lower()
    phases = set(re.findall(r":x:\s*([A-Z_]+)", fields.get("Build", "")))
    if "installing runtimes" in context:
        return "the build server couldn't install its runtimes, before it got to the code"
    if re.search(r"executing command: (wget|curl)\b", context):
        return "a build tool couldn't be downloaded, before it got to the code"
    if phases & {"SUBMITTED", "QUEUED", "PROVISIONING", "DOWNLOAD_SOURCE"}:
        return "the build server couldn't be set up, before it got to the code"
    return ""


def parse_build(msg):
    """A BuildBot message as plain facts, or None when it is something else.

    BuildBot posts one message per pipeline run and edits it as stages finish. When a
    run moves on long after its message has scrolled away (a release approved the next
    day), it posts a second one holding only the later stages; both carry the run's id
    in the footer.
    """
    fields = {}
    for att in msg.get("attachments") or []:
        for f in att.get("fields") or []:
            fields.setdefault((f.get("title") or "").strip(), f.get("value") or "")
    pipe = next((t for t in fields if t.lower().startswith("pipeline")), None)
    ts = msg.get("ts")
    if not pipe or not ts:
        return None
    exact = _COMMIT_RE.search(json.dumps(msg))
    short = re.search(r"[0-9a-f]{7,40}", fields.get("Commit Id", ""), re.I)
    state = fields[pipe].strip().upper()
    # A finished pipeline's message can keep a stage that still looks busy: the edit
    # that would have ticked it off got lost.
    stages = {name.lower().replace("deployto-", ""): "ok" if state == "SUCCEEDED" else _RESULT.get(emoji, "run")
              for emoji, name in _STAGE_RE.findall(fields.get("Stages", ""))}
    footer = next((a.get("footer") for a in msg.get("attachments") or [] if a.get("footer")), None)
    return {
        "id": footer or ts, "msg": ts, "pipe": pipe,
        "v": float((msg.get("edited") or {}).get("ts") or ts),
        "state": state, "stages": stages,
        "why": _why_failed(fields) if stages.get("build") == "fail" else "",
        # Stages whose deploy job has started: a stage can also just sit waiting for
        # someone to approve it.
        "busy": [t.lower().replace("deployto-", "") for t in fields if t.lower().startswith("deployto-")],
        "repo": exact.group(1).lower() if exact else None,
        "sha": (exact.group(2) if exact else short.group(0) if short else "").lower(),
    }


# --- GitHub ---------------------------------------------------------------------------

_PR_FIELDS = """
  title state isDraft mergeable mergeStateStatus reviewDecision headRefOid baseRefName
  mergedAt mergedBy { login } mergeCommit { oid }
  baseRef { refUpdateRule { requiredApprovingReviewCount } }
  latestOpinionatedReviews(first: 20) { nodes { state author { login } } }
  commits(last: 1) { nodes { commit { statusCheckRollup { contexts(first: 100) { nodes {
    __typename
    ... on CheckRun { name status conclusion startedAt detailsUrl
                      isRequired(pullRequestNumber: %(n)d)
                      checkSuite { workflowRun { event workflow { name } } } }
    ... on StatusContext { context state targetUrl isRequired(pullRequestNumber: %(n)d) }
  } } } } } }
"""


def graphql(headers, query, **variables):
    """The data GitHub answers with. Raises when there is none."""
    r = requests.post(f"{GITHUB_API}/graphql", headers=headers,
                      json={"query": query, "variables": variables}, timeout=30)
    r.raise_for_status()
    answer = r.json()
    if not answer.get("data"):
        raise ValueError(f"no data: {json.dumps(answer.get('errors'))[:300]}")
    return answer["data"]


def fetch(headers, prs):
    """The GraphQL node of each (owner, repo, number), None for one that can't be read."""
    query = " ".join(
        "p%d: repository(owner: %s, name: %s) { pullRequest(number: %d) { %s } }"
        % (i, json.dumps(owner), json.dumps(repo), number, _PR_FIELDS % {"n": number})
        for i, (owner, repo, number) in enumerate(prs))
    data = graphql(headers, "query { %s }" % query)
    return [(data.get(f"p{i}") or {}).get("pullRequest") for i in range(len(prs))]


def _checks(node):
    """{total, done, failed: [[name, url, required], ...]} for the PR's latest commit, a
    re-run check counted once; None when the commit has no checks."""
    commits = (node.get("commits") or {}).get("nodes") or [{}]
    rollup = (commits[0].get("commit") or {}).get("statusCheckRollup") or {}
    latest = {}
    for c in (rollup.get("contexts") or {}).get("nodes") or []:
        if c.get("__typename") == "CheckRun":
            run = (c.get("checkSuite") or {}).get("workflowRun") or {}
            key = (c["name"], (run.get("workflow") or {}).get("name"), run.get("event"))
            started = c.get("startedAt") or "9"      # queued: newer than any date
            name, url = c["name"], c.get("detailsUrl")
            if c.get("status") != "COMPLETED":
                result = "run"
            elif c.get("conclusion") in ("SUCCESS", "NEUTRAL", "SKIPPED", "STALE"):
                result = "ok"
            else:
                result = "fail"
                if c.get("conclusion") == "CANCELLED":
                    name += " (cancelled)"
        else:
            key, started = (c.get("context"),), ""
            name, url = c.get("context"), c.get("targetUrl")
            result = {"SUCCESS": "ok", "PENDING": "run", "EXPECTED": "run"}.get(c.get("state"), "fail")
        if key not in latest or started >= latest[key][0]:
            latest[key] = (started, result, name, url, bool(c.get("isRequired")))
    if not latest:
        return None
    return {"total": len(latest),
            "done": sum(result != "run" for _, result, *_ in latest.values()),
            "failed": sorted([name, url, required] for _, result, name, url, required
                             in latest.values() if result == "fail")}


def _epoch(iso):
    return datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp() if iso else None


def snapshot(node, before=None):
    """What the card shows of a PR, from its GraphQL node. `before` is the previous
    snapshot: GitHub works out mergeability in the background and says UNKNOWN
    meanwhile, so the last answer stands until there is a new one."""
    reviews = (node.get("latestOpinionatedReviews") or {}).get("nodes") or []
    by = {state: [(r.get("author") or {}).get("login") or "someone" for r in reviews
                  if r.get("state") == state] for state in ("APPROVED", "CHANGES_REQUESTED")}
    checks = _checks(node)
    running = bool(checks and checks["done"] < checks["total"])
    status = node.get("mergeStateStatus")
    is_open = node["state"] == "OPEN"
    out = {
        "state": node["state"], "draft": bool(node.get("isDraft")), "head": node.get("headRefOid"),
        "checks": checks, "approved": by["APPROVED"], "changes": by["CHANGES_REQUESTED"],
        "needed": ((node.get("baseRef") or {}).get("refUpdateRule") or {}).get("requiredApprovingReviewCount") or 0,
        "decision": node.get("reviewDecision"),
        "conflict": is_open and node.get("mergeable") == "CONFLICTING",
        "behind": is_open and status == "BEHIND",
        "ready": is_open and (status in ("CLEAN", "HAS_HOOKS") or (status == "UNSTABLE" and not running)),
        "merged_at": _epoch(node.get("mergedAt")),
        "merged_by": (node.get("mergedBy") or {}).get("login"),
        "merge_sha": (node.get("mergeCommit") or {}).get("oid"),
    }
    if is_open and before and node.get("mergeable") == "UNKNOWN" and before["head"] == out["head"]:
        out.update({k: before[k] for k in ("conflict", "behind", "ready")})
    return out


_contained = {}


def _contains(s, sha):
    """Is this PR's merge commit part of commit `sha`? None when GitHub can't say."""
    return contains(s["owner"], s["repo"], s["gh"]["merge_sha"], sha)


def contains(owner, repo, commit, sha):
    """Is `commit` part of commit `sha`? None when GitHub can't say."""
    key = (owner, repo, commit, sha)
    if key not in _contained:
        try:
            r = requests.get(f"{GITHUB_API}/repos/{owner}/{repo}/compare/{commit}...{sha}",
                             headers=_headers({"owner": owner, "repo": repo}),
                             params={"per_page": 1}, timeout=30)
            r.raise_for_status()
        except requests.RequestException as e:
            log.info("%s/%s: compare %s...%s failed: %s", owner, repo, commit[:7], sha[:7], e)
            return None
        if len(_contained) > 2000:
            _contained.clear()
        _contained[key] = r.json().get("status") in ("ahead", "identical")
    return _contained[key]


# --- what a card says -----------------------------------------------------------------

def _name(s):
    return f"{s['owner']}/{s['repo']}#{s['number']}"


def esc(text):
    return str(text or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def link(url, text):
    return f"<{url}|{esc(text).replace('|', '/')}>" if url and len(url) < 500 else esc(text)


def when(ts):
    """A time Slack shows in the reader's own time zone: "today at 14:02"."""
    shown = datetime.fromtimestamp(ts, IST).strftime("%d %b at %H:%M IST")
    return f"<!date^{int(ts)}^{{date_short_pretty}} at {{time}}|{shown}>"


def _join(names):
    return " and ".join([", ".join(names[:-1]), names[-1]] if len(names) > 1 else names)


def _names(logins):
    return _join([esc(x) for x in logins])


def _checks_over(s, now):
    """Nothing more to learn about the PR's checks."""
    gh, c = s["gh"], s["gh"]["checks"]
    if not c:
        return now - s["head_at"] >= CHECKS_GRACE
    return c["done"] == c["total"] or bool(gh["merged_at"] and now - gh["merged_at"] > CHECKS_WATCH)


def _checks_row(s, now):
    gh = s["gh"]
    c = gh and gh["checks"]
    if not c:
        waiting = not gh or (gh["state"] != "CLOSED" and not _checks_over(s, now))
        return (WAIT, "Checks starting") if waiting else (SKIP, "No checks on this PR")
    running = c["total"] - c["done"]
    if c["failed"]:
        n = len(c["failed"])
        shown = ", ".join(link(url, name) + (" (required)" if required else "")
                          for name, url, required in c["failed"][:3])
        return BAD, ((f"{n} checks failed: " if n > 1 else "Check failed: ") + shown
                     + (f" and {n - 3} more" if n > 3 else "")
                     + (f", {running} still running" if running else ""))
    if running:
        unfinished = gh["state"] == "CLOSED" or _checks_over(s, now)
        return (SKIP, f"Checks unfinished ({c['done']} of {c['total']} done)") if unfinished else \
            (WAIT, f"Checks running ({c['done']} of {c['total']} done)")
    return OK, "Checks passed"


def _approval_row(s):
    gh = s["gh"]
    if not gh:
        return TODO, "Approval"
    is_open, have, need = gh["state"] == "OPEN", len(gh["approved"]), gh["needed"]
    if gh["changes"]:
        return BAD if is_open else SKIP, f"Changes requested by {_names(gh['changes'])}"
    by = f"Approved by {_names(gh['approved'])}" if have else ""
    if have and (gh["decision"] == "APPROVED" or (have >= need and gh["decision"] != "REVIEW_REQUIRED")):
        return OK, by
    if not is_open:
        return (OK, by + (f" ({have} of {need})" if need > have else "")) if have else (SKIP, "No approval")
    if have:
        return WAIT, f"{by}, {max(need - have, 1)} more needed"
    if need or gh["decision"] == "REVIEW_REQUIRED":
        return WAIT, f"Waiting for {need} approvals" if need > 1 else "Waiting for approval"
    return SKIP, "No approval needed"


def _merge_row(s, now):
    gh, base = s["gh"], f"`{esc(s['base'])}`"
    if not gh:
        return TODO, "Merge"
    if gh["state"] == "MERGED":
        by = f" by {esc(gh['merged_by'])}" if gh["merged_by"] else ""
        return OK, f"Merged{by} {when(gh['merged_at'])}"
    if gh["state"] == "CLOSED":
        return STOP, "Closed without merging"
    if gh["conflict"]:
        return BAD, f"Has conflicts with {base}"
    if gh["draft"]:
        return TODO, "Still a draft"
    if gh["behind"]:
        return WAIT, f"Needs the latest {base} before it can merge"
    return (WAIT, "Ready to merge") if gh["ready"] and _checks_over(s, now) else (TODO, "Merge")


_REACHED = {"uat-us": 1, "staging-us": 1, "prod-uk": 2, "prod-us": 3}
_DEAD = {"FAILED", "SUPERSEDED", "CANCELED", "CANCELLED", "STOPPED"}


def _uat_failed(run):
    """(what happened, release) when UAT didn't take the new version of a service."""
    r = run.get("rollout")
    return (r[0], r[2]) if r and r[0] not in ("ok", "run") else None


def _passed(run):
    """{stage: when} for the deploy stages a run is through. UAT only counts once the
    services it upgrades there have switched over."""
    out, r = dict(run["at"]), run.get("rollout")
    if "uat-us" in out and r:
        if r[0] == "ok":
            out["uat-us"] = max(out["uat-us"], r[1])
        else:
            del out["uat-us"]
    return out


def _best_run(s):
    """The pipeline run that says most about where this PR is: the one furthest along,
    then one still going over one that failed or was superseded, then one already in the
    Live step over one queued behind it, then the newest."""
    def rank(run):
        st = run["stages"]
        return (max((_REACHED.get(x, 1) for x in _passed(run)), default=0),
                run["state"] not in _DEAD and "fail" not in st.values() and not _uat_failed(run),
                any(x.startswith("prod-") for x in st), run["began"])
    return max(s["runs"].values(), key=rank, default=None)


def got_to(run, env):
    """When a run got through `env`, in any region, or None. Production goes UK first, then
    US, and only US counts as Live (as in bot._build_statuses); a pipeline that only has a
    UK stage ends there."""
    done = _passed(run)
    if env == "prod" and ("prod-us" in run["stages"] or run["state"] != "SUCCEEDED"):
        return done.get("prod-us")
    return min((at for stage, at in done.items() if stage.split("-")[0] == env), default=None)


def _first(s, env):
    """(when, run) of the first run that took this PR to `env`, or (None, None)."""
    there = [(got_to(run, env), run) for run in s["runs"].values() if got_to(run, env)]
    return min(there, key=lambda x: x[0], default=(None, None))


def uat_failure(what, release):
    """In words, for the card and the tag."""
    return f"Not on UAT: updating `{release}` failed" + (" and was rolled back" if what == "rolled back" else "")


def deployed(s):
    """(env, channel, ts) of the furthest deploy the PR has reached and of the build
    message that says so, or None."""
    for env in ("prod", "staging", "uat"):
        _, run = _first(s, env)
        if run:
            return (env, run["channel"], run["msg"]) if run["channel"] else None
    return None


def _people(uids):
    return _join([f"<@{u}>" for u in uids])


def _test_rows(s, env):
    """What the testers say about a deploy the PR has reached (handoff.py)."""
    test, label = s.get("test") or {}, ENV_LABELS[env]
    answer = test.get(env)
    if answer:
        why = " ".join(answer["why"].split())
        why = f": {esc(why[:150])}{'…' if len(why) > 150 else ''}" if why else ""
        return [(OK, f"Works on {label}, says <@{answer['by']}>") if answer["works"] else
                (BAD, f"Broken on {label}, says <@{answer['by']}>{why}")]
    return [(WAIT, f"Waiting for {_people(test['who'])} to test it on {label}")] if test.get("who") else []


def live_step(run, now):
    """(icon, text) for the Live step of a release that isn't Live yet, or None when there
    is no such step. Production starts with a manual approval, and only one release at a
    time can be in it: the next one queues, and a newer one can take its place."""
    prod = {x: r for x, r in run["stages"].items() if x.startswith("prod-")}
    staged_at = got_to(run, "staging")
    deploying = run["answered"] or any(x in run["busy"] for x in prod)
    if "fail" in prod.values():
        took = run["v"] - run["answered"] if run["answered"] else None
        if took is not None and took >= MINUTE:
            return BAD, LIVE_FAILED
        if staged_at and run["v"] - staged_at > APPROVAL_WINDOW - HOUR:
            return BAD, "Not Live: nobody approved the release within 7 days"
        if took is not None:
            return BAD, "Not Live: the release was rejected"
        return BAD, LIVE_FAILED if deploying else "Not Live: the release was rejected, or its deploy failed"
    if run["state"] == "SUPERSEDED":
        return (WAIT, "A newer release took this one's place and will take this PR Live too") \
            if staged_at else (TODO, "Live")
    if run["state"] == "SUCCEEDED":
        return None                                # this pipeline ends at Staging
    if run["state"] in _DEAD:
        return (BAD, "Not Live: the release was stopped") if staged_at or prod else (TODO, "Live")
    if prod.get("prod-uk") == "ok":
        return WAIT, "Going Live: UK is done, US is next"
    if prod:
        return WAIT, APPROVE if staged_at and not deploying else "Going Live"
    if staged_at and now - staged_at > MINUTE:     # else it is about to enter the Live step
        return WAIT, "Queued for Live behind an earlier release"
    return TODO, "Live"


def expires(run, now):
    """When a release that waits for approval to go Live runs out of time, or None."""
    return (run.get("entered") or run["v"]) + APPROVAL_WINDOW if live_step(run, now) == (WAIT, APPROVE) else None


def _remind_at(expiry):
    """A day before a release expires, or the Friday before when that is at a weekend."""
    at = expiry - DAY
    while datetime.fromtimestamp(at, IST).weekday() > 4:
        at -= DAY
    return at


def _path(s):
    """The stages a merge into this PR's base goes through, none for a branch like `dev`."""
    base = s["base"].lower()
    return ["UAT"] if base == "uat" else \
        ["Staging", "Live"] if base in ("master", "main", "prod", "production") else []


def _deploy_rows(s, now):
    gh, run = s["gh"], _best_run(s)
    base = s["base"].lower()
    if gh and gh["state"] == "CLOSED":
        return []
    if not run:
        path = _path(s)
        if not path or not gh or gh["state"] != "MERGED":
            return [(TODO, env) for env in path]
        if now - s["noticed"] > BUILD_GRACE:
            return [(SKIP, "No build started for this merge")]
        return [(WAIT, "Waiting for the build to start")] + [(TODO, env) for env in path[1:]]

    st = run["stages"]
    prod = any(x.startswith("prod-") for x in st)
    first = "uat" if base == "uat" or "uat-us" in st else "staging"
    label = {"uat": "UAT", "staging": "Staging"}[first]
    first_result = next((r for x, r in st.items() if x.split("-")[0] == first), None)
    at, live = _first(s, first)[0], _first(s, "prod")[0]
    superseded = run["state"] == "SUPERSEDED"
    rows = []
    if at:
        rows.append((OK, f"Deployed on {label} {when(at)}"))
        if not live or first in (s.get("test") or {}):     # once it is Live, that is what's left to test
            rows += _test_rows(s, first)
    elif first == "staging" and prod and first_result is None:
        pass                                       # this pipeline goes straight to Live
    elif st.get("build") == "fail":
        why = run.get("why")
        rows.append((BAD, link(run["link"], "Build failed") + (f": {why}" if why else "")))
    elif first_result == "fail":
        rows.append((BAD, link(run["link"], f"Deploy to {label} failed")))
    elif first == "uat" and _uat_failed(run):
        rows.append((BAD, uat_failure(*_uat_failed(run))))
    elif superseded:
        rows.append((WAIT, "A newer merge took over this build and will deploy this PR too"))
    elif run["state"] in _DEAD:
        rows.append((BAD, link(run["link"], "Build stopped before it finished")))
    elif st.get("build") == "ok":
        rows.append((WAIT, link(run["link"], f"Deploying to {label}")))
    else:
        rows.append((WAIT, link(run["link"], f"Building for {label}")))
    if first == "uat":
        return rows

    if live:
        return rows + [(OK, f"Live {when(live)}"), *_test_rows(s, "prod")]
    step = live_step(run, now)
    if not step:
        return rows
    icon, text = step
    return rows + [(icon, text if icon == TODO or superseded else link(run["link"], text))]


def _news(s, now):
    """What the PR's followers should hear about its deploys: [(slug, headline, run, when)].
    Whichever build carries the PR counts: when merges follow each other closely, a later
    one's build often takes the earlier PRs along."""
    news = []
    for env, label in ENV_LABELS.items():
        at, run = _first(s, env)
        if run:
            news.append((f"deployed-{env}", f"{OK} Deployed on {label}", run, at))
    run = _best_run(s)
    if run and not _first(s, "prod")[0]:
        icon, text = live_step(run, now) or (None, "")
        expiry = expires(run, now)
        if icon == BAD:
            slug = "deployfail-prod" if text == LIVE_FAILED and run.get("own") else f"notlive-{run['id']}"
            news.append((slug, f"{BAD} {text}", run, run["v"]))
        elif expiry and now >= _remind_at(expiry):
            news.append((f"expiring-{run['id']}", f"{WAIT} Not Live yet: the release expires {when(expiry)} "
                         "unless someone approves it", run, now))
    return news


def _tell(s, now):
    """Tag the PR's followers about what is new, under the build message it comes from:
    edits to the card notify nobody. False if that has to be tried again."""
    told = s.setdefault("told", [])
    for slug, headline, run, at in _news(s, now):
        if slug in told:
            continue
        if now - at < OLD_NEWS and run["channel"]:
            try:
                _tag_pr(s, headline, slug, run["channel"], run["msg"])
            except Exception:
                log.exception("card %s: followers not tagged", _name(s))
                return False
        told.append(slug)
    return True


def finished(s, now):
    """True once nothing on the card can change any more."""
    gh = s["gh"]
    if not gh:
        return False
    if gh["state"] == "CLOSED":
        return True
    if gh["state"] == "OPEN":
        return now - s["changed"] > QUIET_LIMIT
    since, run = now - gh["merged_at"], _best_run(s)
    if run:
        deployed = _first(s, "prod")[0] or _first(s, "uat")[0] or \
            (run["state"] == "SUCCEEDED" and "uat-us" not in run["stages"])
    else:
        deployed = now - s["noticed"] > BUILD_GRACE
    waits = (s.get("also") or {}).get("not")       # for the same change in other repos
    return since > DEPLOY_LIMIT or bool(deployed and _checks_over(s, now) and not waits)


def _change_row(s):
    """In how many of its repos a change is where this PR goes: the other repos as
    changes.py last found them, this one as the card has it."""
    also, uat = s.get("also"), s["base"].lower() == "uat"
    if not also:
        return []
    there, of = also["of"] - len(also["not"]) + bool(_first(s, "uat" if uat else "prod")[0]), also["of"] + 1
    missing = [link(url, esc(repo)) for repo, url in also["not"]]
    if len(missing) > 3:
        missing = missing[:2] + [f"{len(missing) - 2} more"]
    return [(PART, f"This change is {'on UAT' if uat else 'Live'} in {'all' if there == of else f'{there} of'} {of} repos"
                   + (f", not yet in {_join(missing)}" if missing else ""))]


def raise_button(s):
    """The button that takes a change on from `uat` to Live (promote.py), None when it
    isn't merged yet or somebody did."""
    if s["base"].lower() != "uat" or not s["gh"] or s["gh"]["state"] != "MERGED" or s.get("next"):
        return None
    return {"type": "button", "action_id": RAISE_ACTION, "value": _name(s),
            "text": {"type": "plain_text", "text": "Raise master PR"}}


def render(s, now):
    """(blocks, text): the card, and the same in plain text for notifications."""
    rows = [_checks_row(s, now), _approval_row(s), _merge_row(s, now), *_deploy_rows(s, now)]
    if s.get("next"):
        rows.append((NEXT, f"Raised for `{esc(s['next']['into'])}` as {link(s['next']['url'], 'PR #%s' % s['next']['number'])}"))
    rows += _change_row(s)
    over = finished(s, now)
    about = f"`{esc(s['repo'])}`  `{esc(s['head'])}` into `{esc(s['base'])}`"
    if s["by"]:
        about += f", raised by <@{s['by']}>"
    testers = (s.get("test") or {}).get("who")
    if testers:
        about += f", tester{'s' if len(testers) > 1 else ''} {_people(testers)}"
    if s["note"] and (not s["gh"] or s["gh"]["state"] == "OPEN"):
        about += f"\n{s['note']}"
    if over and (s["gh"]["state"] == "OPEN" or now - (s["gh"]["merged_at"] or now) > DEPLOY_LIMIT):
        about += "\nThis card has stopped updating."
    buttons = [{"type": "button", "action_id": OPEN_ACTION, "url": s["url"],
                "text": {"type": "plain_text", "text": "Open in GitHub"}}]
    if raise_button(s):
        buttons.insert(0, raise_button(s))
    deploys = _path(s) or _best_run(s)             # followers and testers only hear about deploys
    if deploys and (not s["gh"] or s["gh"]["state"] != "CLOSED"):
        buttons.insert(0, {"type": "button", "action_id": TESTER_ACTION, "value": _name(s),
                           "text": {"type": "plain_text", "text": "Change tester" if testers else "Add tester"}})
    if deploys and not over:
        buttons.insert(0, {"type": "button", "action_id": FOLLOW_ACTION, "value": _name(s),
                           "text": {"type": "plain_text", "text": "Follow"}})
    lines = "\n".join(f"{icon}  {text}" for icon, text in rows)
    blocks = [
        {"type": "section", "expand": True, "text": {
            "type": "mrkdwn", "text": f"*{link(s['url'], 'PR #%s' % s['number'])}*  {esc(s['title'])}"}},
        {"type": "context", "elements": [{"type": "mrkdwn", "text": about}]},
        {"type": "section", "expand": True, "text": {"type": "mrkdwn", "text": lines}},
        {"type": "actions", "elements": buttons},
    ]
    return blocks, s["lead"] + "\n" + re.sub(r"<!date\^[^|>]*\|([^>]*)>", r"\1", lines)


# --- the cards being updated ----------------------------------------------------------

class Card:
    def __init__(self, state):
        self.s = state
        self.lock = threading.RLock()   # one change at a time, in order, Slack edit included
        self.due = 0.0                  # when the loop should look at it again
        self.fails = 0
        self.saved = None               # its row in Postgres, as last written


_client = None
_headers = None            # bot.gh_headers
_repos = None              # the org's repo names, to tell whose service is updated on UAT
_tag = None                # bot.handle_build_notification, for tags that had to wait
_tag_pr = None             # bot.tag_pr
_held = {}                 # repo -> when to look again at services still switching over
_cards = {}                # (repo in lower case, number) -> Card
_recent = {}               # build messages by ts: a build starts before its merge is noticed
_runs = {}                 # every pipeline run of the last two weeks by id, for releases.py
_history_read = False      # whether _runs goes back that far yet
_lock = threading.Lock()   # guards the three dicts above
_wake = threading.Event()
_channel = None            # where BuildBot posts, learned from its messages
_looked = 0.0              # when the loop last ran, for /debug


def enabled():
    return _client is not None


def status():
    """For /debug: whether the loop is alive, and how many cards it is updating."""
    if not enabled():
        return {"on": False}
    return {"on": True, "updating": len(_cards), "builds_seen": len(_recent),
            "last_look_seconds_ago": round(time.time() - _looked)}


def _key(owner, repo, number):
    return f"{owner}/{repo}".lower(), int(number)


def _save(card, active=True):
    s = card.s
    state = json.dumps(s, sort_keys=True)
    if (state, active) == card.saved:
        return
    repo, number = _key(s["owner"], s["repo"], s["number"])
    try:
        kv.pg("INSERT INTO {s}.pr_cards (repo, pr, channel, ts, active, state) "
              "VALUES (%(r)s, %(n)s, %(c)s, %(t)s, %(a)s, %(j)s::jsonb) "
              "ON CONFLICT (repo, pr) DO UPDATE SET channel = EXCLUDED.channel, ts = EXCLUDED.ts, "
              "active = EXCLUDED.active, state = EXCLUDED.state, updated_at = now()",
              {"r": repo, "n": number, "c": s["channel"], "t": s["ts"], "a": active, "j": state})
        card.saved = (state, active)
    except requests.RequestException as e:    # still right in memory; the next change saves it
        log.warning("card %s not saved: %s", _name(s), e)


def _signature(blocks):
    return hashlib.sha1(json.dumps(blocks, sort_keys=True).encode()).hexdigest()


def find(owner, repo, number):
    """State of the PR's card if it has one that is still updating, else None."""
    if not enabled():
        return None
    key = _key(owner, repo, number)
    card = _cards.get(key)
    if card:
        return card.s
    try:
        row = kv.pg("SELECT state FROM {s}.pr_cards WHERE repo = %(r)s AND pr = %(n)s AND active",
                    {"r": key[0], "n": key[1]}, "one")
    except requests.RequestException:
        return None
    return row[0] if row else None


def _card(owner, repo, number):
    """A PR's card, also one that has stopped updating. None if it never had one."""
    key = _key(owner, repo, number)
    card = _cards.get(key) if enabled() else None
    if card or not enabled():
        return card
    row = kv.pg("SELECT state, active FROM {s}.pr_cards WHERE repo = %(r)s AND pr = %(n)s",
                {"r": key[0], "n": key[1]}, "one")
    if not row:
        return None
    card = Card(row[0])
    if row[1]:
        with _lock:
            card = _cards.setdefault(key, card)
    return card


def load(owner, repo, number):
    """State of a PR's card, also of one that has stopped updating. None without a card."""
    card = _card(owner, repo, number)
    return card.s if card else None


def updating():
    """State of every card that is still updating."""
    with _lock:
        return [card.s for card in _cards.values()]


def recent(owner, repo):
    """State of each of the repo's cards that changed in the last two weeks."""
    rows = kv.pg("SELECT state FROM {s}.pr_cards WHERE repo = %(r)s AND updated_at > now() - interval '14 days'",
                 {"r": _key(owner, repo, 0)[0]}, "all") if enabled() else None
    return [state for state, in rows or []]


def amend(owner, repo, number, change):
    """change(state) of a PR's card for something this module can't see happen, and show
    it, even on a card that has stopped updating. Returns the state, None without a card."""
    card = _card(owner, repo, number)
    if not card:
        return None
    with card.lock:
        change(card.s)
        _show(card)
    return card.s


def whisper(client, place, user, text, blocks=None):
    """Say something only one person sees, next to what they clicked. True if it worked."""
    try:
        client.chat_postEphemeral(channel=place["channel"], thread_ts=place.get("thread_ts"), user=user,
                                  text=text, blocks=blocks)
        return True
    except Exception as e:
        log.info("ephemeral reply failed: %s", e)
        return False


def permalink(client, channel, ts):
    try:
        return client.chat_getPermalink(channel=channel, message_ts=ts)["permalink"]
    except Exception as e:
        log.info("no permalink for %s/%s: %s", channel, ts, e)
        return ""


_workspace = None          # https://<name>.slack.com


def build_link(run):
    """Permalink of a run's build message. Slack is asked once; from then on only the
    channel and the time differ."""
    global _workspace
    if not run["channel"]:
        return ""
    if _workspace:
        return f"{_workspace}/archives/{run['channel']}/p{run['msg'].replace('.', '')}"
    url = permalink(_client, run["channel"], run["msg"])
    if "/archives/" in url:
        _workspace = url.split("/archives/")[0]
    return url


def post(client, channel, p, pr, lead, thread_ts=None, note=""):
    """Post the card of a PR (`pr` as GitHub's REST API returns it) and keep it current.

    `lead` is the plain reply this card stands in for; it opens the notification text.
    `note` is an extra line shown while the PR is open. False means nothing was posted,
    and the caller should send the plain reply itself.
    """
    if not enabled() or not channel:
        return False
    now = time.time()
    s = {
        "owner": p["owner"], "repo": p["repo"], "number": pr["number"], "url": pr["html_url"],
        "title": pr["title"], "head": p["api_head"], "base": p["base_branch"], "lead": lead, "note": note,
        "thread": thread_ts,                               # where the first message says who raised it
        "by": None if thread_ts and not p.get("from") else p.get("requester"),
        "head_at": _epoch(pr.get("created_at")) or now, "changed": now, "gh": None, "runs": {},
    }
    blocks, text = render(s, now)
    try:
        sent = client.chat_postMessage(channel=channel, thread_ts=thread_ts, text=text, blocks=blocks,
                                       unfurl_links=False, unfurl_media=False)
    except Exception as e:
        log.warning("card %s not posted to %s: %s", _name(s), channel, e)
        return False
    s.update(channel=sent["channel"], ts=sent["ts"], sig=_signature(blocks))
    card = Card(s)
    with card.lock:
        with _lock:
            _cards[_key(s["owner"], s["repo"], s["number"])] = card
        _wake.set()
        _save(card)
    return True


# Slack errors after which the message can never be edited again.
_GONE = {"message_not_found", "channel_not_found", "cant_update_message", "is_archived",
         "not_in_channel", "thread_not_found", "edit_window_closed"}


def _show(card, now=None):
    """Edit the Slack message if the card reads differently now, and save it. The
    caller holds card.lock."""
    now = now or time.time()
    s = card.s
    run = _best_run(s)
    if run and run["link"] is None:
        run["link"] = build_link(run)
    over = finished(s, now)
    blocks, text = render(s, now)
    sig = _signature(blocks)
    card.due = _next_look(s, now)
    if sig != s["sig"]:
        try:
            _client.chat_update(channel=s["channel"], ts=s["ts"], text=text, blocks=blocks)
        except Exception as e:
            error = e.response.get("error") if isinstance(e, SlackApiError) else None
            if error not in _GONE:
                log.warning("card %s not updated, will retry: %s", _name(s), e)
                card.due = now + 2 * FAST
                _save(card)
                return
            log.info("card %s is gone (%s)", _name(s), error)
            over = True
        s.update(sig=sig, changed=now)
        card.due = _next_look(s, now)
    if not _tell(s, now):
        card.due, over = now + 2 * FAST, False
    _save(card, active=not over)
    if over:
        with _lock:
            key = _key(s["owner"], s["repo"], s["number"])
            if _cards.get(key) is card:
                del _cards[key]


def _next_look(s, now):
    gh = s["gh"]
    if not gh:
        return now + FAST
    if gh["state"] == "MERGED":
        if not _checks_over(s, now):
            return now + FAST
        staged, run = _first(s, "staging")[0], _best_run(s)
        if staged and now - staged <= MINUTE:      # see live_step: queued, or moving on?
            return staged + MINUTE + 1
        expiry = run and expires(run, now)
        if expiry and _remind_at(expiry) > now:
            return _remind_at(expiry)
        return 1 + (gh["merged_at"] + DEPLOY_LIMIT if s["runs"] else s["noticed"] + BUILD_GRACE)
    quiet = now - s["changed"]
    return now + (FAST if quiet < 30 * MINUTE else MINUTE if quiet < 6 * HOUR else
                  5 * MINUTE if quiet < 3 * DAY else 30 * MINUTE)


def _apply_github(card, node, now):
    """Take in a fresh look at the PR. The caller holds card.lock."""
    s, before = card.s, card.s["gh"]
    gh = s["gh"] = snapshot(node, before)
    s.update(title=node.get("title") or s["title"], base=node.get("baseRefName") or s["base"])
    if before and before["head"] != gh["head"]:
        s["head_at"] = now                 # new commits: their checks start over
    if gh["state"] == "MERGED" and not (before and before["state"] == "MERGED"):
        s["noticed"] = now
        with _lock:
            builds = [b for _, b in sorted(_recent.items())]
        for b in builds:
            _apply_build(card, b)


def _builds_branch(pipe, branch):
    """Whether a pipeline builds `branch`, by its name: ...-<repo>-<branch>[-Pipeline-<id>]."""
    return re.sub(r"-pipeline(-[a-z0-9]+)?$", "", pipe.lower()).endswith("-" + branch.lower())


def _apply_build(card, b):
    """Fold a build message into the card if that build deploys this PR; True if it
    does. The caller holds card.lock."""
    s = card.s
    sha, merged_at = s["gh"]["merge_sha"] or "", s["gh"]["merged_at"]
    run = s["runs"].get(b["id"])
    if not run:
        if not b["sha"] or (b["repo"] and b["repo"] != f"{s['owner']}/{s['repo']}".lower()):
            return False
        if not sha.startswith(b["sha"]):
            # Not the PR's own commit. A later one on the same pipeline deploys this PR
            # too; when two merges land together, it is the only one that gets a run.
            pipes = {r["pipe"] for r in s["runs"].values()}
            same = b["pipe"] in pipes if pipes else b["repo"] and _builds_branch(b["pipe"], s["base"])
            if not same or b["v"] < merged_at or not _contains(s, b["sha"]):
                return False
        run = s["runs"][b["id"]] = {**_new_run(b), "own": sha.startswith(b["sha"])}
    _fold(run, b)
    run["rollout"] = _rollout(s["repo"], run)
    return True


def _new_run(b):
    return {"id": b["id"], "pipe": b["pipe"], "repo": b["repo"], "sha": b["sha"], "began": float(b["msg"]),
            "v": 0, "msg": "", "state": "", "stages": {}, "at": {}, "busy": [], "entered": None,
            "answered": None, "channel": None, "link": None}


def _fold(run, b):
    """Take a build message into what is known of its run. Edits can be handled out of
    order, and a second message holds only the later stages: keep what is known, and let
    the newer of the two win."""
    newer = b["v"] >= run["v"]
    old, new = (run["stages"], b["stages"]) if newer else (b["stages"], run["stages"])
    if run["msg"] and b["msg"] != run["msg"] and \
            any(old.get(x) == "run" for x in new if x.startswith("prod-")):
        # It was already in the Live step, waiting. Only an answer to its approval (or
        # the 7 days running out) sets it moving again.
        run["answered"] = float(b["msg"] if newer else run["msg"])
    run["stages"] = {**old, **new}
    run["busy"] = sorted({*run["busy"], *b["busy"]})
    if not run.get("entered") and any(x.startswith("prod-") and r == "run" for x, r in b["stages"].items()):
        run["entered"] = b["v"]            # in the Live step from here on
    if newer:
        run.update(v=b["v"], state=b["state"], why=b["why"])
        if b["msg"] != run["msg"]:
            run.update(msg=b["msg"], channel=b.get("channel"), link=None)
    for stage, result in run["stages"].items():
        if result == "ok" and stage not in ("source", "build"):
            run["at"].setdefault(stage, b["v"])
        elif result != "ok":
            run["at"].pop(stage, None)


def _rollout(repo, run):
    """rollouts.check for a pipeline run, once the pipeline itself is done with UAT."""
    done = run["at"].get("uat-us")
    return rollouts.check(repo, run["began"], done) if done else None


_carried = set()           # (run, env) whose passengers were looked at already


def carried(msg, env):
    """The commits that got to `env` with a build that isn't their own: [(owner/repo, sha)]
    of the runs this one overtook since the last that got as far. Each answer is given
    once, however often the message is edited afterwards."""
    b = parse_build(msg) if enabled() else None
    with _lock:
        run = _runs.get(b["id"]) if b else None
        if not run or not run["sha"] or (b["id"], env) in _carried:
            return []
        if _history_read:                # until then, some of the earlier runs are unknown
            _carried.add((b["id"], env))
        before = sorted((r for r in _runs.values() if r["pipe"] == run["pipe"] and r["began"] < run["began"]),
                        key=lambda r: r["began"], reverse=True)
        out = []
        for r in before:
            if got_to(r, env):
                break
            if r["repo"] and r["sha"] and r["sha"] != run["sha"]:
                out.append((r["repo"], r["sha"]))
    # A branch that was reset may have lost a commit on the way.
    return [(path, sha) for path, sha in dict.fromkeys(out) if contains(*path.split("/"), sha, run["sha"])]


def uat_state(msg):
    """rollouts.check for a build message that says UAT is done, for the tag about it."""
    b = parse_build(msg) if enabled() else None
    return rollouts.check(b["repo"].split("/")[1], float(b["msg"]), b["v"]) if b and b["repo"] else None


def _switching(b):
    """Whether a build is through UAT but its services there are not."""
    return b["stages"].get("uat-us") == "ok" and (uat_state(b["raw"]) or ("",))[0] == "run"


def _known():
    """The repos a service may be named after: the org's, and any seen in a build."""
    with _lock:
        built = {b["repo"].split("/")[1] for b in _recent.values() if b["repo"]}
    try:
        return built | {r.lower() for r in _repos()}
    except requests.RequestException as e:
        log.info("cards: repo names not listed: %s", e)
        return built


def _deploying(ts):
    """The repos whose pipeline was building for UAT or deploying to it at `ts`."""
    with _lock:
        return {b["repo"].split("/")[1] for b in _recent.values()
                if b["repo"] and "uat-us" in b["stages"] and float(b["msg"]) + MINUTE < ts
                and (b["stages"]["uat-us"] == "run" or ts < b["v"] + 5)}


def on_build(msg, channel=None):
    """A message from the build channel, new or edited: remember it, and move the cards
    it is about. Never raises: the build tags that follow must go out regardless."""
    if enabled():
        try:
            _on_build(msg, channel)
        except Exception:
            log.exception("cards: a build message failed")


def _remember(msg, channel):
    """Keep a build message, for merges noticed after it and tags that have to wait.
    None if it is something else, or an older edit delivered late."""
    b = parse_build(msg)
    if not b:
        return None
    b.update(channel=channel, raw=msg)
    with _lock:
        if b["v"] < _recent.get(b["msg"], b)["v"]:
            return None
        _recent[b["msg"]] = b
        while len(_recent) > 500:
            del _recent[min(_recent)]
        _note_run(b)
    return b


def _note_run(b):
    """Keep _runs current. The caller holds _lock."""
    _fold(_runs.setdefault(b["id"], _new_run(b)), b)
    while len(_runs) > 1500:
        del _runs[min(_runs, key=lambda i: _runs[i]["began"])]


def runs():
    """(every pipeline run of the last two weeks, whether that is all of them yet)."""
    with _lock:
        return [{**r, "stages": dict(r["stages"]), "at": dict(r["at"])} for r in _runs.values()], _history_read


def _on_build(msg, channel):
    global _channel
    repo = rollouts.note(msg, _known, _deploying)
    if repo:
        _on_rollout(repo, channel)
        return
    b = _remember(msg, channel)
    if not b:
        return
    if channel and channel != _channel:
        _channel = channel
        try:
            kv.hset("prcards", "build_channel", channel)
        except requests.RequestException as e:
            log.info("build channel not saved: %s", e)
    held = _switching(b)
    if held:
        _held[b["repo"].split("/")[1]] = time.time() + rollouts.GRACE + 1
    with _lock:
        cards = [c for (repo, _), c in _cards.items() if b["repo"] in (None, repo)]
    for card in cards:
        with card.lock:
            gh = card.s["gh"]
            if gh and gh["state"] == "MERGED":
                if _apply_build(card, b):
                    _show(card)
            elif b["repo"]:                # maybe this PR's merge is what started it
                card.due = 0
    if cards or held:
        _wake.set()                        # the next look may be sooner now


def _send_tag(b, channel):
    """Tag a PR's followers under a build message. Each status is only ever sent once per
    PR, so sending it round again is harmless."""
    try:
        _tag(b["raw"], channel)
    except Exception:
        log.exception("cards: a tag under a build message failed")


def _on_rollout(repo, channel):
    """A service of `repo` finished switching over on UAT, or failed to, or it is time to
    look again: move the cards that wait for it, then send the tags that do."""
    with _lock:
        cards = [c for c in _cards.values() if c.s["repo"].lower() == repo and c.s["runs"]]
        builds = [b for b in _recent.values() if (b["repo"] or "").endswith("/" + repo)
                  and b["stages"].get("uat-us") == "ok" and time.time() - b["v"] < HOUR]
    for card in cards:
        with card.lock:
            for run in card.s["runs"].values():
                run["rollout"] = _rollout(repo, run)
            _show(card)
    waiting = [b for b in builds if _switching(b)]
    if waiting:
        _held[repo] = time.time() + rollouts.GRACE + 1
    if cards or waiting:
        _wake.set()
    for b in builds:
        if b not in waiting:
            _send_tag(b, channel)


# --- the background loop --------------------------------------------------------------

def _needs_github(s, now):
    gh = s["gh"]
    return not gh or gh["state"] == "OPEN" or (gh["state"] == "MERGED" and not _checks_over(s, now))


def _refresh(card, node=None, asked=False):
    """Show what GitHub just said about a card (nothing, if `asked` and no node), or
    what the passing of time changed. Trouble with one card must not hold up the rest."""
    with card.lock:
        try:
            if node:
                _apply_github(card, node, time.time())
            _show(card)
            card.fails = card.fails + 1 if asked and not node else 0
        except Exception:
            log.exception("card %s: update failed", _name(card.s))
            card.fails += 1
        if card.fails:
            card.due = time.time() + min(FAST * 2 ** min(card.fails, 6), 10 * MINUTE)


def _look(cards):
    """Refresh these cards from GitHub, one call per token and 20 PRs."""
    now = time.time()
    by_token = {}
    for card in cards:
        if _needs_github(card.s, now):
            try:
                headers = _headers({"owner": card.s["owner"], "repo": card.s["repo"]})
            except Exception as e:
                log.warning("card %s: no GitHub token: %s", _name(card.s), e)
                _refresh(card, asked=True)
                continue
            by_token.setdefault(headers["Authorization"], (headers, []))[1].append(card)
        else:                              # only the clock moved
            _refresh(card)
    for headers, group in by_token.values():
        for i in range(0, len(group), BATCH):
            batch = group[i:i + BATCH]
            try:
                nodes = fetch(headers, [(c.s["owner"], c.s["repo"], c.s["number"]) for c in batch])
            except (requests.RequestException, ValueError) as e:
                log.warning("cards: GitHub didn't answer for %d PR(s): %s", len(batch), e)
                nodes = [None] * len(batch)
            for card, node in zip(batch, nodes):
                _refresh(card, node, asked=True)


def _sync_builds(window):
    """Re-read the build channel, for events lost while the bot was restarting, and send
    the tags that got lost with them."""
    messages, cursor = [], None
    for _ in range(8):
        r = _client.conversations_history(channel=_channel, limit=200, cursor=cursor,
                                          oldest=f"{time.time() - window:.6f}")
        messages += r["messages"]
        cursor = (r.get("response_metadata") or {}).get("next_cursor")
        if not cursor:
            break
    messages.sort(key=lambda m: float(m["ts"]))
    for msg in messages:                   # which repos were deploying tells whose a service is,
        _remember(msg, _channel)
    for msg in messages:                   # and how the services did tells where a build is
        rollouts.note(msg, _known, _deploying)
    for msg in messages:
        on_build(msg, _channel)
    with _lock:
        recent = [b for b in _recent.values() if time.time() - b["v"] < HOUR / 2]
    for b in recent:
        _send_tag(b, _channel)


def _read_history(client):
    """Fill _runs with the builds before the ones _sync_builds reads: a release can wait
    a week for its approval, and then another. Slowly: nothing waits for this."""
    global _history_read
    builds, cursor, now = [], None, time.time()
    try:
        while _client is client:
            r = client.conversations_history(channel=_channel, limit=200, cursor=cursor,
                                             oldest=f"{now - DEPLOY_LIMIT:.6f}", latest=f"{now - DAY / 2:.6f}")
            builds += [{**b, "channel": _channel} for b in map(parse_build, r["messages"]) if b]
            cursor = (r.get("response_metadata") or {}).get("next_cursor")
            if not cursor:
                break
            time.sleep(1)
    except Exception as e:
        log.warning("cards: older builds not read: %s", e)
        return
    with _lock:
        for b in sorted(builds, key=lambda b: b["v"]):
            _note_run(b)
    _history_read = True
    log.info("cards: %d pipeline runs known", len(_runs))


def _restore():
    """Pick up the cards that were still updating when the bot last stopped."""
    global _channel
    _channel = _channel or kv.hget("prcards", "build_channel")
    kv.pg("DELETE FROM {s}.pr_cards WHERE NOT active AND updated_at < now() - interval '90 days'")
    rows = kv.pg("SELECT state FROM {s}.pr_cards WHERE active", fetch="all")
    with _lock:
        for (s,) in rows:
            card = Card(s)
            card.saved = (json.dumps(s, sort_keys=True), True)
            _cards.setdefault(_key(s["owner"], s["repo"], s["number"]), card)
    log.info("cards: %d still updating", len(rows))


def _tick(synced):
    """One pass over the cards that are due; returns when builds were last re-read."""
    now = time.time()
    with _lock:
        cards = list(_cards.values())
    # At startup in any case: a PR may have been merged, or a tag missed, meanwhile.
    if _channel and now - synced > SYNC_EVERY and \
            (not synced or any(c.s["gh"] and c.s["gh"]["state"] == "MERGED" for c in cards)):
        try:
            _sync_builds(2 * HOUR if synced else DAY)
        except Exception as e:
            log.warning("cards: couldn't re-read the build channel: %s", e)
        synced = now
    for repo in [r for r, at in list(_held.items()) if at <= now]:
        _held.pop(repo, None)
        _on_rollout(repo, _channel)
    _look([c for c in cards if c.due <= now])
    return synced


def _loop(client):
    global _looked
    restored, synced, reading = False, 0.0, None
    while _client is client:
        if not restored:
            try:
                _restore()
                restored = True
            except Exception as e:
                log.warning("cards: couldn't load the saved ones, will retry: %s", e)
        try:
            synced = _tick(synced)
        except Exception:
            log.exception("cards: a pass failed")
        if _channel and not reading:
            reading = threading.Thread(target=_read_history, args=(client,), name="pr-builds", daemon=True)
            reading.start()
        _looked = now = time.time()
        with _lock:
            due = min([*(c.due for c in _cards.values()), *_held.values()], default=now + SYNC_EVERY)
        _wake.wait(timeout=min(max(due - now, 1), SYNC_EVERY if restored else 2 * FAST))
        _wake.clear()


def start(client, headers, repos, tag, tag_pr):
    """Turn cards on and keep them current from a background thread. The rest comes from
    bot.py: headers({"owner", "repo"}) are GitHub's auth headers, repos() the org's repo
    names, tag(msg, channel) tags the followers of the PR a build message is about, and
    tag_pr(state, headline, slug, channel, ts) those of a card's PR."""
    global _client, _headers, _repos, _tag, _tag_pr, _looked
    if kv.backend() != "postgres":
        log.info("cards: off (they need the Postgres store)")
        return None
    _client, _headers, _repos, _tag, _tag_pr, _looked = client, headers, repos, tag, tag_pr, time.time()
    t = threading.Thread(target=_loop, args=(client,), name="pr-cards", daemon=True)
    t.start()
    return t
