"""
Rollouts on UAT: when a deploy there is really done.

The pipeline's DeployTo-uat-us step ends once the new version is handed to the cluster.
Flux then switches the services over, one Helm release each, and says in the build
channel when each upgrade starts, succeeds or fails. That is often minutes after the
pipeline is done, and now and then it ends in a rollback instead.

note() takes in those messages and check() answers for one repo. Kept in memory: after a
restart cards.py reads the last day of the channel again.
"""
import re
import time

GRACE = 2 * 60     # a service may start switching over this long after the pipeline is done
LIMIT = 30 * 60    # one that hasn't finished by then isn't going to say so

_RELEASE_RE = re.compile(r"helmrelease/([\w-]+)\.uat\b")
_releases = {}     # release -> {"repo", "start", "end", "result": "ok" | "failed" | "rolled back"}


def _repo_of(release, repos, deploying):
    """Most services are named after their repo, alone or with a component (widgets-api,
    widgets-cron); widgets-admin-api is widgets-admin's where that is a repo too. One that
    isn't belongs to the repo that is deploying as it starts, if there is only one."""
    named = [r for r in repos if release == r or release.startswith(r + "-")]
    if named:
        return max(named, key=len)
    return next(iter(deploying)) if len(deploying) == 1 else None


def note(msg, repos, deploying):
    """Take in a message from the build channel. When it says that a service finished
    switching over, or failed to, returns the service's repo; None for anything else.
    repos() are the repos there are, deploying(ts) those deploying to UAT at that time."""
    for att in msg.get("attachments") or []:
        m = _RELEASE_RE.match(att.get("author_name") or "")
        if m:
            break
    else:
        return None
    name, ts = m.group(1), float(msg["ts"])
    text = (att.get("text") or att.get("fallback") or "").lower()
    r = _releases.setdefault(name, {"repo": None, "start": 0.0, "end": 0.0, "result": None})
    if re.search(r"(upgrade|install) has started", text):
        if ts > r["start"]:
            r.update(start=ts, repo=_repo_of(name, repos(), deploying(ts)) or r["repo"])
        return None
    result = "ok" if re.search(r"(upgrade|install) succeeded", text) else \
        "rolled back" if "rollback succeeded" in text else \
        "failed" if re.search(r"(upgrade|install|rollback) failed|retries exhausted", text) else None
    if not result or ts <= r["end"]:
        return None
    # A failure is reported again after the rollback, and every 15 minutes for as long as
    # the service stays broken. That is no news, and mustn't hide that it was rolled back.
    if r["end"] > r["start"] and result == "failed":
        return None
    r.update(end=ts, result=result)
    return r["repo"]


def check(repo, since, done):
    """How the services that a pipeline run deploys are doing. The run began at `since`
    and said at `done` that UAT is done.
      None                       none of them reported: the pipeline's word is all there is
      ("run", None, None)        still switching over, or about to
      ("ok", when, None)         all done, the last one at `when`
      ("failed" | "rolled back", when, release)
    """
    now = time.time()
    mine = {name: dict(r) for name, r in list(_releases.items()) if r["repo"] == repo.lower()}
    started = {name: r for name, r in mine.items() if r["start"] >= since}
    ended = [(r["result"], r["end"], name) for name, r in started.items() if r["end"] >= r["start"]]
    bad = next((x for x in sorted(ended) if x[0] != "ok"), None)
    if bad:
        return bad
    if any(r["end"] < r["start"] and now - r["start"] < LIMIT for r in started.values()) or \
            (len(started) < len(mine) and now - done < GRACE):
        return "run", None, None
    return ("ok", max(end for _, end, _ in ended), None) if ended else None
