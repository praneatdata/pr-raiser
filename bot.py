"""
PR Raiser — shared bot logic, host-agnostic.

Entry points:
  socket_mode.py — Socket Mode (local dev / Docker), no public URL needed.
  api/index.py   — HTTP Events API (the server).
"""
import base64
import json
import os
import re
import ssl
import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

import requests
from slack_bolt import App
from slack_sdk import WebClient

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

logging.basicConfig(level=logging.INFO, format="%(asctime)s  %(levelname)s  %(message)s")
log = logging.getLogger("pr-raiser")

import cards
import changes
import events
import handoff
import kv
import mcp_server
import promote
import releases
from approvers import APPROVERS
from repo_tokens import TOKEN_ENV_VARS

GITHUB_API = "https://api.github.com"


def _match_repo(mapping, owner, repo):
    """Look up owner/repo in a mapping, honoring an 'owner/*' wildcard (exact wins)."""
    owner, repo = owner.lower(), repo.lower()
    return mapping.get(f"{owner}/{repo}") or mapping.get(f"{owner}/*")


def approver_mentions(p):
    """Space-joined Slack @mentions for the repo's configured approvers ('' if none)."""
    ids = _match_repo(APPROVERS, p["owner"], p["repo"]) or []
    return " ".join(f"<@{uid}>" for uid in ids)


def _auth_headers(token):
    return {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }


def every_gh_headers():
    """Auth headers of every token there is, for a search: each token sees other repos."""
    return [_auth_headers(os.environ[name]) for name in token_env_names()]


def token_env_names():
    """Distinct GitHub token env vars that are actually set, GITHUB_TOKEN first.

    Candidates are GITHUB_TOKEN, anything named in repo_tokens.py, and any other
    GITHUB_TOKEN_* var in the environment — so granting the bot a new account's
    access is just setting an env var. GITHUB_TOKEN leads so repos visible to
    several tokens keep using the default one (the pre-discovery behavior).
    """
    extra = {n for n in os.environ if n.startswith("GITHUB_TOKEN_")}
    out, seen = [], set()
    for name in ["GITHUB_TOKEN"] + sorted(set(TOKEN_ENV_VARS.values()) | extra):
        if name not in seen and os.environ.get(name):
            seen.add(name)
            out.append(name)
    return out


def _list_org_repos_with(owner, token_env):
    """Repo names under `owner` visible to one token. [] if it can't see the org."""
    names, page = [], 1
    while page <= 10:
        try:
            r = requests.get(
                f"{GITHUB_API}/orgs/{owner}/repos", headers=_auth_headers(os.environ[token_env]),
                params={"per_page": 100, "page": page, "type": "all"}, timeout=30,
            )
        except requests.RequestException as e:
            log.warning("org listing for %s via %s failed: %s", owner, token_env, e)
            break
        if not r.ok or not isinstance(r.json(), list) or not r.json():
            break
        names += [x["name"] for x in r.json()]
        if len(r.json()) < 100:
            break      # a short page is the last one: skip the empty request after it
        page += 1
    return names


# Per-owner discovery cache (warm process):
#   owner -> {"repos": [...], "tokens": {repo: env}, "at": time.monotonic() of the listing}
_ORG_DISCOVERY = {}
# A repo missing from the cache (created, or shared with a token, after the last
# listing) re-lists its org, but at most this often.
REDISCOVER_AFTER = 300


def _discover_org(owner, max_age=None):
    """List `owner` with every configured token and remember the union of repos
    plus which token can see each.

    No single token sees the whole org (the accounts have different repo access),
    so a build message's repo can't be resolved — and its PR can't be read — from
    one token's listing alone.

    The cached listing is reused while younger than max_age seconds (None: any
    age). Each token's listing is 1-3 sequential GitHub pages of about a second,
    so the tokens are listed in parallel.
    """
    key = owner.lower()
    hit = _ORG_DISCOVERY.get(key)
    if hit and (max_age is None or time.monotonic() - hit.get("at", 0) < max_age):
        return hit
    envs = token_env_names()
    with ThreadPoolExecutor(max_workers=max(1, len(envs))) as pool:
        listings = list(pool.map(lambda env: _list_org_repos_with(owner, env), envs))
    repos, tokens = [], {}
    for env, names in zip(envs, listings):
        for name in names:
            low = name.lower()
            if low not in tokens:      # first token wins → GITHUB_TOKEN preferred
                tokens[low] = env
                repos.append(name)
    if hit and hit["repos"] and not repos:
        # Every listing came back empty (GitHub or network down): keep what we had.
        log.warning("org %s: re-listing found nothing; keeping the previous %d repos",
                    owner, len(hit["repos"]))
        hit["at"] = time.monotonic()
        return hit
    _ORG_DISCOVERY[key] = {"repos": repos, "tokens": tokens, "at": time.monotonic()}
    log.info("org %s: discovered %d repos across %d token(s)", owner, len(repos), len(envs))
    return _ORG_DISCOVERY[key]


def start_discovery_refresher(owners, every=1200):
    """Keep org discovery warm: list each owner now, then again every `every`
    seconds, so no Slack request waits for a listing and new repos appear without
    a restart."""
    def loop():
        while True:
            for owner in owners:
                try:
                    _discover_org(owner, max_age=0)
                except Exception:
                    log.exception("org discovery refresh for %s failed", owner)
            time.sleep(every)

    t = threading.Thread(target=loop, name="org-discovery", daemon=True)
    t.start()
    return t


def gh_headers(p):
    """Auth headers for this repo: its configured token, else the token discovered
    to have access, else GITHUB_TOKEN.

    repo_tokens.py entries are explicit overrides and win (exact "owner/repo"
    beating an "owner/*" wildcard); anything else is resolved by discovery.
    """
    owner, repo = p.get("owner", ""), p.get("repo", "")
    env_name = _match_repo(TOKEN_ENV_VARS, owner, repo)
    token = os.environ.get(env_name) if env_name else None
    if env_name and not token:
        log.warning("Env var %s from repo_tokens.py is not set; trying discovery", env_name)
    if not token and owner and repo:
        found = _discover_org(owner)["tokens"].get(repo.lower())
        if not found:
            found = _discover_org(owner, max_age=REDISCOVER_AFTER)["tokens"].get(repo.lower())
        token = os.environ.get(found) if found else None
    return _auth_headers(token or os.environ["GITHUB_TOKEN"])

# Matches github.com/<owner>/<repo>/compare/<spec>, tolerating Slack's <...|...> wrapping
COMPARE_RE = re.compile(
    r"github\.com/(?P<owner>[^/\s<>|]+)/(?P<repo>[^/\s<>|]+)/compare/(?P<spec>[^\s?#<>|]+)",
    re.IGNORECASE,
)

# A Slack entity with a display label: <target|label>. Slack escapes a literal
# ">" in message text as "&gt;", so neither half can contain a raw angle bracket.
_SLACK_LABEL_RE = re.compile(r"<([^<>|]*)\|[^<>]*>")


def _drop_link_labels(text):
    """Reduce every <target|label> to <target>, so links are read from the URL.

    A label is only display text. It may be shortened (e.g. copied from
    "github.com/o/r/compare/…/branch", with the base...head part elided), and
    matching it as if it were a link reports a parse failure for a link whose
    real URL opened its PR fine.
    """
    return _SLACK_LABEL_RE.sub(r"<\1>", text or "")


# Slack renders "@user" in message text as <@U012ABC> or <@U012ABC|display-name>.
MENTION_RE = re.compile(r"<@([UW][A-Z0-9]+)(?:\|[^>]*)?>")

# A GitHub commit URL (if a build bot happens to link one) -> owner, repo, sha.
COMMIT_URL_RE = re.compile(
    r"github\.com/([^/\s\"<>|]+)/([^/\s\"<>|]+)/commit/([0-9a-fA-F]{7,40})", re.IGNORECASE)

# AWS CodePipeline's "View Commit" button links to the AWS console, not GitHub,
# so instead read the short SHA from the "Commit Id" attachment field (see
# _commit_sha_from_event) and resolve the repo from the org repo list via the
# repo name embedded in the pipeline name.
_SHA_RE = re.compile(r"[0-9a-f]{7,40}", re.IGNORECASE)

# Hidden marker embedded in PR bodies recording who to tag on a build/deploy
# status, plus an optional custom note to show that person. The note is base64ed
# so arbitrary text (newlines, pipes, "-->") can't break the HTML comment.
REQUESTER_MARKER = "pr-raiser:requester="
REQUESTER_RE = re.compile(r"pr-raiser:requester=([UW][A-Z0-9]+)(?:\|([A-Za-z0-9+/=]+))?")
NOTIFIED_MARKER = "pr-raiser:notified"  # appended after we tag, to dedupe repeat build msgs


def _requester_marker(uid, note=None):
    """A hidden watcher marker for `uid`, optionally carrying a base64 note."""
    if note:
        enc = base64.b64encode(note.encode("utf-8")).decode("ascii")
        return f"<!-- {REQUESTER_MARKER}{uid}|{enc} -->"
    return f"<!-- {REQUESTER_MARKER}{uid} -->"


def watcher_notes(body):
    """Ordered {uid: note} for every watcher marker in `body` (note is "" when the
    marker carries none). A marker with a note wins over a plain one for the same
    user, so a later `/track ... | message` upgrades an existing plain watcher."""
    out = {}
    for uid, enc in REQUESTER_RE.findall(body or ""):
        note = ""
        if enc:
            try:
                note = base64.b64decode(enc).decode("utf-8")
            except Exception:
                note = ""
        if uid not in out or (note and not out[uid]):
            out[uid] = note
    return out


# --- KV-backed watcher/dedup store (keyed by PR, needs no write to that repo) ---

def _kv_watch_key(owner, repo, number):
    return f"prwatch:{owner.lower()}/{repo.lower()}#{number}"


def _kv_notif_key(owner, repo, number):
    return f"prnotif:{owner.lower()}/{repo.lower()}#{number}"


def kv_add_watchers(owner, repo, number, watchers):
    """Record {uid: note} watchers for a PR. A note overwrites (upgrades) an
    existing entry; a plain add uses HSETNX so it never downgrades an existing
    note. Returns the uids actually written (new, or upgraded from no-note).

    Deliberately avoids an upfront HGETALL: HSETNX already reports whether the
    field was absent, which is all the no-note case needs, so the common /track
    costs one round trip instead of two."""
    key = _kv_watch_key(owner, repo, number)
    written = []
    for uid, note in watchers.items():
        if kv.hset(key, uid, note or "", nx=True):
            written.append(uid)          # 1 = field was absent, so this is new
        elif note and not kv.hget(key, uid):
            kv.hset(key, uid, note)      # present but note-less: upgrade it
            written.append(uid)
    return written


def kv_get_watchers(owner, repo, number):
    """{uid: note} watchers recorded for a PR in the KV store."""
    return kv.hgetall(_kv_watch_key(owner, repo, number))


def kv_get_notified(owner, repo, number):
    return set(kv.smembers(_kv_notif_key(owner, repo, number)))


# How long a PR's per-status dedup record is worth keeping. It only guards
# against re-reporting the same build message, and a pipeline finishes in hours,
# so a month is already generous for a PR still in flight.
NOTIF_TTL_SECONDS = 30 * 24 * 3600
# Once a PR has reached the last deploy it can reach, the record is dead weight:
# keep it only long enough to absorb further edits of that same build message
# (BuildBot edits one message as the pipeline runs) and any Slack retry.
TERMINAL_TTL_SECONDS = 2 * 24 * 3600
# A PR goes either to UAT, or to staging and on to prod — so those two are the
# last states it can reach. Staging is not terminal (prod follows), and a
# failure is not terminal (a retry may still succeed).
TERMINAL_SLUGS = frozenset({"deployed-uat", "deployed-prod"})


def kv_expire_notified(owner, repo, number, slugs):
    """Bound how long a PR's dedup record lives, given the statuses just
    reported. Best-effort: failing to set a TTL only wastes a little space."""
    ttl = (TERMINAL_TTL_SECONDS if TERMINAL_SLUGS.intersection(slugs)
           else NOTIF_TTL_SECONDS)
    try:
        kv.expire(_kv_notif_key(owner, repo, number), ttl)
    except (requests.RequestException, RuntimeError) as e:
        log.info("couldn't set dedup TTL for %s/%s#%s: %s", owner, repo, number, e)


def kv_add_notified(owner, repo, number, slugs):
    if slugs:
        kv.sadd(_kv_notif_key(owner, repo, number), *slugs)
        kv_expire_notified(owner, repo, number, slugs)


# Leaderboard tallies. The team is in India, so months are bucketed in IST — a
# PR raised late on the 31st belongs to that month, not the next one. A fixed
# offset avoids depending on tzdata being present in the image.
IST = timezone(timedelta(hours=5, minutes=30))
LB_TOTAL_KEY = "prlb:total"


def lb_month_key(when=None):
    """KV key holding the per-user PR tally for `when`'s month (IST)."""
    return f"prlb:{(when or datetime.now(IST)).astimezone(IST):%Y-%m}"


def record_pr_raised(uid, when=None):
    """Count one successfully opened PR toward the leaderboard. Best-effort: a
    counter failure must never stop a PR from being reported as opened."""
    if not uid or not kv.kv_available():
        return
    try:
        kv.hincrby(LB_TOTAL_KEY, uid, 1)
        kv.hincrby(lb_month_key(when), uid, 1)
    except (requests.RequestException, RuntimeError) as e:
        log.warning("leaderboard tally failed for %s: %s", uid, e)


def kv_claim_status(owner, repo, number, slug):
    """Atomically claim one status for reporting: True only for the caller that
    actually added it. BuildBot edits its message (and Slack retries), so several
    invocations can run concurrently — checking-then-writing would let both post.
    SADD returns the number of NEW members, so exactly one racer sees 1."""
    return kv.sadd(_kv_notif_key(owner, repo, number), slug) == 1


def kv_release_status(owner, repo, number, slugs):
    """Give back claims when the notification couldn't be posted, so a later
    build message can report the status instead of it being silently lost."""
    if slugs:
        kv.srem(_kv_notif_key(owner, repo, number), *slugs)


def mentioned_user_ids(text, exclude=None):
    """Distinct Slack user IDs @mentioned in `text`, in order, minus `exclude` (the bot)."""
    seen, out = set(), []
    for uid in MENTION_RE.findall(text or ""):
        if uid != exclude and uid not in seen:
            seen.add(uid)
            out.append(uid)
    return out


def _strip_mentions(text):
    """Remove @mention tokens and tidy whitespace — for cleaning a title/body."""
    return re.sub(r"\s{2,}", " ", MENTION_RE.sub("", text or "")).strip()


def dm_approvers(client, user_ids, pr, requester=None, logger=None):
    """DM each user the PR link, asking them to approve. Best-effort, per user.

    `requester` is the Slack user ID of whoever asked to open the PR; it's shown
    as an @mention (which renders their name) so the approver knows who's asking.
    """
    link = f"<{pr['html_url']}|PR #{pr['number']}> — {pr['title']}"
    who = f"<@{requester}> asked you to" if requester else "Please"
    text = f":eyes: {who} review and approve {link}"
    for uid in user_ids:
        try:
            client.chat_postMessage(channel=uid, text=text)
        except Exception as e:  # a bad/unreachable user shouldn't sink the rest
            (logger or log).warning("Couldn't DM approver %s: %s", uid, e)


def _split_top_level(text, sep="|"):
    """Split on `sep`, ignoring separators inside Slack <...> entities.

    Slack wraps links/mentions as <url|label> / <@U123|name>, so a naive split
    on '|' would tear those apart; we only split at depth 0.
    """
    parts, depth, cur = [], 0, []
    for ch in text or "":
        if ch == "<":
            depth += 1
        elif ch == ">":
            depth = max(0, depth - 1)
        if ch == sep and depth == 0:
            parts.append("".join(cur))
            cur = []
        else:
            cur.append(ch)
    parts.append("".join(cur))
    return [p.strip() for p in parts]


def split_command_title_body(text):
    """`<command> | title | body` -> (command, title|None, body|None) on top-level pipes."""
    parts = _split_top_level(text)
    title = parts[1] if len(parts) > 1 and parts[1] else None
    body = parts[2] if len(parts) > 2 and parts[2] else None
    return parts[0], title, body


def parse_compare(owner, repo, spec):
    """Turn a compare spec (base...head) into the fields GitHub's create-PR API needs."""
    sep = "..." if "..." in spec else ".." if ".." in spec else None
    if not sep:
        return None
    base_part, head_part = spec.split(sep, 1)

    base_branch = base_part.split(":")[-1]  # base is always a ref in the base repo

    hp = head_part.split(":")
    if len(hp) == 1:                 # same repo:         branch
        head_owner, head_branch = owner, hp[0]
    elif len(hp) == 2:               # fork, two-part:    owner:branch
        head_owner, head_branch = hp[0], hp[1]
    else:                            # fork, three-part:  owner:repo:branch
        head_owner, head_branch = hp[0], hp[-1]

    # A cross-fork PR needs "owner:branch"; a same-repo PR just needs "branch".
    api_head = head_branch if head_owner == owner else f"{head_owner}:{head_branch}"

    return {
        "owner": owner,
        "repo": repo,
        "base_branch": base_branch,
        "head_owner": head_owner,
        "head_branch": head_branch,
        "api_head": api_head,
    }


def find_open_pr(p):
    """Look up an already-open PR for this exact head/base pair."""
    r = requests.get(
        f"{GITHUB_API}/repos/{p['owner']}/{p['repo']}/pulls",
        headers=gh_headers(p),
        params={
            "head": f"{p['head_owner']}:{p['head_branch']}",
            "base": p["base_branch"],
            "state": "open",
        },
        timeout=30,
    )
    return r.json()[0] if r.ok and r.json() else None


def _pr_rank_for_commit(pr, sha):
    """Sort key: the PR this commit merged first, then merged PRs, then the rest."""
    if (pr.get("merge_commit_sha") or "").startswith(sha):
        return 0
    return 1 if pr.get("merged_at") else 2


def find_pr_for_commit(owner, repo, sha, branch=None):
    """The PR a commit belongs to, or None.

    A commit can belong to several PRs — a deploy's merge commit is also carried
    by any open promotion PR (e.g. uat→main) that contains it, and GitHub lists
    those too. Pick the PR this commit actually merged, not just the first.

    `branch` is the branch the pipeline builds. GitHub keeps listing the PR that
    first introduced a commit, so once uat merges into master the master build
    would otherwise re-tag the author of the original uat PR. Restrict to PRs
    targeting the branch being deployed, and report nothing rather than the
    wrong PR when none do.
    """
    r = requests.get(
        f"{GITHUB_API}/repos/{owner}/{repo}/commits/{sha}/pulls",
        headers=gh_headers({"owner": owner, "repo": repo}), timeout=30,
    )
    prs = r.json() if r.ok else []
    if not isinstance(prs, list) or not prs:
        return None
    if branch:
        # A few pipelines build another branch than their name says. There, the PR that
        # was merged as this very commit is the one.
        base = lambda pr: ((pr.get("base") or {}).get("ref") or "").lower()
        prs = [pr for pr in prs if base(pr) == branch.lower() or
               (base(pr) not in _BRANCH_TOKENS and _pr_rank_for_commit(pr, sha) == 0)]
        if not prs:
            return None
    return min(prs, key=lambda pr: _pr_rank_for_commit(pr, sha))


def list_org_repos(owner):
    """All repo names under `owner` visible to ANY configured token (cached per
    warm process). Used to resolve a build message's repo from the repo name
    embedded in its pipeline name — one token's view misses much of the org."""
    return _discover_org(owner)["repos"]


def fetch_pr_body(owner, repo, pr):
    """Full PR body (the commit->PR list may omit it, so fetch when missing)."""
    body = pr.get("body")
    if body is None:
        r = requests.get(
            f"{GITHUB_API}/repos/{owner}/{repo}/pulls/{pr['number']}",
            headers=gh_headers({"owner": owner, "repo": repo}), timeout=30,
        )
        body = (r.json().get("body") if r.ok else "") or ""
    return body or ""


def mark_pr_notified(owner, repo, pr, body, slugs):
    """Append per-status notified markers to the PR body so the same build status
    for the same PR isn't reported twice."""
    markers = "".join(f"\n<!-- {NOTIFIED_MARKER}:{s} -->" for s in slugs)
    requests.patch(
        f"{GITHUB_API}/repos/{owner}/{repo}/pulls/{pr['number']}",
        headers=gh_headers({"owner": owner, "repo": repo}),
        json={"body": f"{body}{markers}"}, timeout=30,
    )


def _watcher_map(p):
    """{uid: note} for the requester + any teammates being looped in on deploy.
    The note rides on the requester only when there's no separate teammate."""
    note = p.get("deploy_note") or ""
    watchers = [w for w in dict.fromkeys(p.get("deploy_watchers") or [])
                if w and w != p.get("requester")]
    wmap = {}
    if p.get("requester"):
        wmap[p["requester"]] = "" if watchers else note
    for w in watchers:
        wmap[w] = note
    return wmap


def _single_commit_title(p):
    """The commit's subject line when the compare holds one real commit.

    GitHub titles a one-commit PR after that commit rather than the branch names,
    which reads far better than "someone:branch → uat". Merge commits don't count
    as work of their own — a branch that's one change plus a "Merge branch
    'master' into ..." is still a single-commit PR — so they're ignored, and a
    merge is identified by having two parents rather than by its message text.

    Returns None (so the caller keeps the branch format) when the compare holds
    anything but exactly one real commit, or when it can't be read.
    """
    try:
        r = requests.get(
            f"{GITHUB_API}/repos/{p['owner']}/{p['repo']}"
            f"/compare/{p['base_branch']}...{p['api_head']}",
            headers=gh_headers(p), timeout=30,
        )
        if not r.ok:
            return None
        data = r.json()
        commits = data.get("commits") or []
        # The commits array caps at 250; if it was truncated we can't tell what
        # the branch really holds, and such a branch is never a one-commit PR.
        if data.get("total_commits") != len(commits):
            return None
        real = [c for c in commits if len(c.get("parents") or []) < 2]
        if len(real) != 1:
            return None
        message = ((real[0].get("commit") or {}).get("message") or "").strip()
        subject = message.split("\n", 1)[0].strip()
        return subject[:250] or None
    except requests.RequestException as e:
        log.info("compare lookup for PR title failed: %s", e)
        return None


def create_pr(p):
    body = p.get("body") or "Opened automatically from a compare link shared in Slack."
    wmap = _watcher_map(p)
    # Where the bot has push access (it's opening the PR) we could edit the body,
    # but the KV store is the source of truth when configured. Only fall back to
    # hidden body markers when there's no KV, so old deployments keep working.
    if wmap and not kv.kv_available():
        body += "\n\n" + "\n".join(
            _requester_marker(uid, note or None) for uid, note in wmap.items())
    # An explicit title wins; otherwise borrow a lone commit's subject the way
    # GitHub does, and fall back to the branch names only for multi-commit PRs.
    title = (p.get("title") or _single_commit_title(p)
             or f"{p['head_owner']}:{p['head_branch']} → {p['base_branch']}")
    payload = {
        "title": title,
        "head": p["api_head"],
        "base": p["base_branch"],
        "body": body,
        # Must be an explicit False: for cross-fork PRs GitHub defaults this
        # to true, and only the fork's owner may grant it — omitting the key
        # still 422s with fork_collab when the token user isn't the fork owner
        # (same bug as https://github.com/cli/cli/issues/8670).
        "maintainer_can_modify": False,
    }
    r = requests.post(
        f"{GITHUB_API}/repos/{p['owner']}/{p['repo']}/pulls",
        headers=gh_headers(p), json=payload, timeout=30,
    )
    if r.status_code == 201:
        pr = r.json()
        if wmap and kv.kv_available():
            try:
                kv_add_watchers(p["owner"], p["repo"], pr["number"], wmap)
            except (requests.RequestException, RuntimeError) as e:
                # The PR is open; a store problem must not report it as failed.
                log.warning("KV watcher write failed for PR #%s: %s", pr.get("number"), e)
        record_pr_raised(p.get("requester"))
        events.pr_raised(p["owner"], p["repo"], pr["number"], p.get("requester"))
        return "created", pr
    if r.status_code == 422:                     # usually "a PR already exists"
        existing = find_open_pr(p)
        if existing:
            return "exists", existing
    return "error", r


def _pr_result_text(status, result):
    """Slack text for a create_pr outcome (created / exists / error)."""
    if status == "created":
        return f":rocket: Opened <{result['html_url']}|PR #{result['number']}> — {cards.esc(result['title'])}"
    if status == "exists":
        return f":information_source: A PR is already open: <{result['html_url']}|PR #{result['number']}>"
    if getattr(result, "status_code", None) == 404:
        # GitHub returns a bare 404 for a private repo the token can't see, which
        # is indistinguishable from a typo unless we say so.
        m = re.search(r"/repos/([^/]+/[^/]+)/pulls", getattr(result, "url", "") or "")
        repo = f" `{m.group(1)}`" if m else ""
        return (f":x: I can't see{repo} — either it doesn't exist or none of my "
                "GitHub tokens has access to it. If the repo is real, my access "
                "needs updating (a token may have expired).")
    try:
        body = result.json()
        detail = body.get("message", "")
        for err in body.get("errors", []):
            detail += f"\n• {err.get('message', err)}"
    except Exception:
        detail = result.text[:400]
    return f":x: Couldn't open the PR (HTTP {result.status_code}).\n{detail}"


def _post_card(client, channel, p, status, pr, thread_ts=None):
    """Show a PR that was just opened, or was already open, as a live card (cards.py).
    False means send the plain reply instead: cards are off, Slack refused this one,
    there is no PR to show, or the PR has a card already."""
    if client is None or not cards.enabled():
        return False
    if status == "created":
        mentions = approver_mentions(p)
        note = f"{mentions} please review and approve when you can." if mentions else ""
    elif status == "exists" and not cards.find(p["owner"], p["repo"], pr["number"]):
        note = "This PR was already open."
    else:
        return False
    if not cards.post(client, channel, p, pr, _pr_result_text(status, pr), thread_ts, note):
        return False
    promote.pair(p, pr)
    return True


def _reply_text(client, p, status, result):
    """The plain reply for a create_pr outcome, pointing at the PR's card if it has one."""
    text = _pr_result_text(status, result)
    card = cards.find(p["owner"], p["repo"], result["number"]) if status == "exists" else None
    link = cards.permalink(client, card["channel"], card["ts"]) if card else ""
    return f"{text}. <{link}|See its card>" if link else text


def _open_and_show(client, p, channel, thread_ts=None, logger=None):
    """create_pr, with the outcome shown in the channel, or to whoever asked when the bot
    can't post there. Returns create_pr's (status, result)."""
    try:
        status, result = create_pr(p)
    except requests.RequestException as e:
        _post_modal_result(client, channel, p["requester"], f":x: GitHub request failed: {e}", logger, thread_ts)
        return "error", None
    if not any(_post_card(client, target, p, status, result, thread)
               for target, thread in ((channel, thread_ts), (p["requester"], None))):
        _post_modal_result(client, channel, p["requester"], _reply_text(client, p, status, result), logger, thread_ts)
    return status, result


def _rank_repos(blob, repos):
    """Org repos fuzzily ranked by how well their name matches the build message:
    the fraction of the repo name's tokens present as words, best first. Ties
    break toward an exact substring, then more token hits, then a longer name.
    A repo with zero matching tokens is dropped."""
    words = set(re.findall(r"[a-z0-9]+", blob))
    scored = []
    for r in repos:
        toks = [t for t in re.split(r"[-_.]", r.lower()) if len(t) >= 2]
        hits = sum(1 for t in toks if t in words)
        if toks and hits:
            scored.append(((hits / len(toks), r.lower() in blob, hits, len(r)), r))
    scored.sort(key=lambda s: s[0], reverse=True)
    return [r for _, r in scored]


def _commit_sha_from_event(event):
    """Short SHA from a build message: prefer a structured 'Commit Id' attachment
    field (Slack serializes it as value-before-title, so a plain regex misses it);
    fall back to a hex token near the words 'commit id' in either order."""
    for att in event.get("attachments", []) or []:
        for f in att.get("fields", []) or []:
            if "commit" in (f.get("title") or "").lower():
                mm = _SHA_RE.search(f.get("value") or "")
                if mm:
                    return mm.group(0).lower()
    blob = json.dumps(event).lower()
    for pat in (r"commit id.{0,60}?([0-9a-f]{7,40})", r"([0-9a-f]{7,40}).{0,60}?commit id"):
        mm = re.search(pat, blob, re.DOTALL)
        if mm:
            return mm.group(1)
    return None


# Branch names a pipeline can be built from; the pipeline name ends with one
# (e.g. "pipeline-cmc-ims-api-schedules-master", "pipeline-jobs-am-uat-Pipeline").
_BRANCH_TOKENS = ("master", "main", "uat", "staging", "stage", "prod",
                  "production", "develop", "dev", "release")


def _pipeline_name(event):
    """The CodePipeline name from a build message, or None."""
    for att in event.get("attachments", []) or []:
        for f in att.get("fields", []) or []:
            title = (f.get("title") or "").strip()
            if title.lower().startswith("pipeline"):
                return title
    m = re.search(r"pipeline[-\w]+", json.dumps(event), re.IGNORECASE)
    return m.group(0) if m else None


def _pipeline_branch(event):
    """The branch this pipeline builds, or None when it can't be told.

    Only a recognised branch token counts — an unknown suffix returns None so
    the caller falls back to matching on the commit alone rather than filtering
    every PR out.
    """
    name = _pipeline_name(event)
    if not name:
        return None
    # CloudFormation ends most names with an id: ...-<repo>-<branch>-Pipeline-1A2B3C4D.
    parts = [p for p in re.split(r"[-_]", re.sub(r"-pipeline(-[a-z0-9]+)?$", "", name.lower())) if p]
    return parts[-1] if parts and parts[-1] in _BRANCH_TOKENS else None


def _build_pr_candidates(event):
    """(owner, repo, sha) tuples to try for this build message. Prefers a direct
    github.com commit URL; otherwise uses the 'Commit Id' short SHA and fuzzily
    resolves the repo from the org repo list via the pipeline name. Each candidate
    is confirmed against GitHub by the caller, so a wrong guess just won't match."""
    raw = json.dumps(event)
    m = COMMIT_URL_RE.search(raw)
    if m:
        return [(m.group(1), m.group(2), m.group(3))]
    b = cards.parse_build(event)
    if b and b["repo"]:                   # the View Commit button names repo and commit
        return [(*b["repo"].split("/"), b["sha"])]
    sha = _commit_sha_from_event(event)
    if not sha:
        return []
    owner = DEFAULT_REPO_OWNER
    return [(owner, r, sha) for r in _rank_repos(raw.lower(), list_org_repos(owner))[:12]]


ENV_LABELS = cards.ENV_LABELS
# A stage line in a build message: an emoji then a known stage name.
_STAGE_RE = re.compile(
    r"(:x:|:white_check_mark:|✅|❌)\s*(build|deployto-[a-z]+(?:-[a-z]+)?)\b", re.IGNORECASE)
_OK = {":white_check_mark:", "✅"}
_FAIL = {":x:", "❌"}


def _build_statuses(event):
    """[(headline, slug), ...] for completed stages worth reporting in this build
    message (a deploy that finished, or a failed build). Empty while in progress."""
    stages = {stage: emoji for emoji, stage in _STAGE_RE.findall(json.dumps(event).lower())}
    b = cards.parse_build(event) or {"stages": {}}
    # The edit that ticks off the last stage of a finished pipeline can get lost.
    done = [x for x, r in b["stages"].items() if r == "ok" and x not in ("source", "build")]
    stages = {**{f"deployto-{x}": "✅" for x in done}, **stages}
    out = []
    if stages.get("build") in _FAIL:
        why = b.get("why")
        out.append((":x: Build failed" + (f": {why}" if why else ""), "build-failed"))
    for stage, emoji in stages.items():
        m = re.match(r"deployto-([a-z]+)(?:-([a-z]+))?$", stage)
        if not m:
            continue
        env, region = m.group(1), m.group(2)
        # Production is region-split (prod-us / prod-uk); only the US deploy is "Live".
        if env == "prod" and region != "us":
            continue
        label = ENV_LABELS.get(env, env.title())
        if emoji in _OK:
            out.append((f":white_check_mark: Deployed on {label}", f"deployed-{env}"))
        elif emoji in _FAIL:
            out.append((f":x: Deploy to {label} failed", f"deployfail-{env}"))
    return out


def _wait_for_uat(event, statuses):
    """Hold "Deployed on UAT" back until the services there have switched over, or turn
    it into what went wrong with them (rollouts.py). cards.py brings the message back
    here when they are done."""
    if not any(slug == "deployed-uat" for _, slug in statuses):
        return statuses
    result, _, release = cards.uat_state(event) or ("ok", None, None)
    if result == "ok":
        return statuses
    rest = [(h, s) for h, s in statuses if s != "deployed-uat"]
    return rest if result == "run" else rest + [(f":x: {cards.uat_failure(result, release)}", "deployfail-uat")]


def taggers(client):
    """(tag, tag_pr) for cards.start: the followers of the PR a build message is about,
    and those of a PR with a card."""
    def say(channel):
        return lambda **kw: client.chat_postMessage(channel=channel, **kw)

    def tag_card_pr(s, headline, slug, channel, ts):
        tag_pr(s["owner"], s["repo"], {"number": s["number"], "html_url": s["url"], "title": s["title"]},
               [(headline, slug)], say(channel), ts)
    return lambda msg, channel: handle_build_notification(msg, say(channel)), tag_card_pr


def start_cards(client):
    """Turn on the live PR cards and their background threads (long-lived server only)."""
    if cards.start(client, gh_headers, lambda: list_org_repos(DEFAULT_REPO_OWNER), *taggers(client)):
        changes.start(DEFAULT_REPO_OWNER, every_gh_headers)


def handle_build_notification(event, say, logger=None):
    """If a bot's build message reports a deploy/build outcome for a PR we opened,
    reply in-thread tagging the requester with that status — once per status."""
    statuses = _wait_for_uat(event, _build_statuses(event))
    if not statuses:
        return  # nothing terminal to report yet (still building)
    branch = _pipeline_branch(event)  # only tag PRs targeting the branch deployed
    _tag_carried(event, statuses, branch, say)
    try:
        for owner, repo, sha in _build_pr_candidates(event):
            pr = find_pr_for_commit(owner, repo, sha, branch)
            if not pr:
                continue
            tag_pr(owner, repo, pr, statuses, say, event.get("ts"), fetch_pr_body(owner, repo, pr))
            return
    except requests.RequestException as e:
        (logger or log).warning("build-notif failed: %s", e)


def _tag_carried(event, statuses, branch, say):
    """Tag the followers of PRs that got somewhere with a later merge's build, because it
    took over the pipeline before their own was through."""
    for headline, slug in statuses:
        if not slug.startswith("deployed-"):
            continue
        for path, sha in cards.carried(event, slug[len("deployed-"):]):
            owner, repo = path.split("/")
            try:
                pr = find_pr_for_commit(owner, repo, sha, branch)
                if pr:
                    tag_pr(owner, repo, pr, [(headline, slug)], say, event.get("ts"))
            except Exception as e:       # the build's own PR comes next, whatever happens here
                log.warning("build-notif: %s@%s, carried by a later build, failed: %s", path, sha[:7], e)


def tag_pr(owner, repo, pr, statuses, say, thread_ts, body=""):
    """Tag a PR's followers about `statuses` [(headline, slug), ...] in a thread, each once
    per PR whoever calls first, and ask its testers to test a deploy (handoff.py). `body`
    is the PR's: hidden markers there name the followers of PRs opened before the store."""
    number = pr["number"]
    # Pipeline history for the dashboard, for every PR the pipeline
    # reports (watched or not); kept once per PR and stage.
    for _, slug in statuses:
        if slug.startswith(("build-", "deployed-", "deployfail-")):
            events.stage_reached(owner, repo, number, slug)
    watchers = watcher_notes(body)  # legacy body markers (PRs opened pre-KV)
    kv_on = kv.kv_available()
    if kv_on:  # primary source: the KV store (works without repo write)
        for uid, note in kv_get_watchers(owner, repo, number).items():
            if uid not in watchers or (note and not watchers[uid]):
                watchers[uid] = note
    ref = f"{owner}/{repo}#{number}"
    env = next((s[len("deployed-"):] for _, s in reversed(statuses) if s.startswith("deployed-")), None)
    hand = handoff.get(ref) if kv_on and env in ENV_LABELS else None
    testers = hand["who"] if hand and env not in hand["asked"] else []
    if not watchers and not testers:
        log.info("build-notif: PR #%s in %s/%s has no watchers", number, owner, repo)
        return
    # Claim each status BEFORE posting: BuildBot edits its message and
    # Slack retries, so invocations overlap — a read-then-write dedup let
    # both post the same status twice.
    fresh = []
    for h, s in statuses:
        if f"{NOTIFIED_MARKER}:{s}" in body:
            continue  # already reported via a legacy body marker
        if kv_on and not kv_claim_status(owner, repo, number, s):
            continue  # another invocation claimed it first
        fresh.append((h, s))
    if not fresh:
        return  # every status here already reported for this PR
    fresh_slugs = [s for _, s in fresh]
    summary = "  ".join(h for h, _ in fresh)
    mentions = " ".join(f"<@{u}>" for u in watchers)
    text = (f"{mentions} your " if watchers else "") + f"PR <{pr['html_url']}|#{number}> — {summary}"
    for uid, note in watchers.items():
        if note:
            text += f"\n> <@{uid}>: {note}"
    ask = testers and f"deployed-{env}" in fresh_slugs
    if ask:
        text += "\n" + handoff.request(testers, pr.get("title"), hand["note"])
    try:
        sent = say(text=text, thread_ts=thread_ts,
                   **({"blocks": handoff.blocks(text, ref, env), "unfurl_links": False} if ask else {}))
    except Exception:
        if kv_on:  # couldn't tell anyone — let a later message retry
            kv_release_status(owner, repo, number, fresh_slugs)
        raise
    if kv_on:
        # The claim is already written; bound how long it survives now
        # that we know whether this PR can deploy any further.
        kv_expire_notified(owner, repo, number, fresh_slugs)
        if ask:
            handoff.asked(ref, env, testers, sent, text)
    else:
        mark_pr_notified(owner, repo, pr, body, fresh_slugs)


# An ellipsis where base...head should be, as typed or as Slack percent-encodes
# it in an auto-linked URL.
_ELLIPSIS_RE = re.compile(r"…|%E2%80%A6", re.IGNORECASE)


def _unparsed_compare_text(owner, repo, spec):
    """Slack text for a compare link with no base...head to read.

    The usual cause is pasting a link's shortened display text
    ("compare/…/branch") instead of the link itself, so say that when the spec
    shows it rather than a bare "couldn't parse".
    """
    if _ELLIPSIS_RE.search(spec or ""):
        return (f":warning: The compare link for `{owner}/{repo}` looks shortened — it "
                "has `…` where the branches should be. Paste the full compare URL "
                "from GitHub (`…/compare/base...head`) and I'll open the PR.")
    return f":warning: Couldn't parse the compare link for `{owner}/{repo}`."


def handle_message(event, say, client=None, context=None, logger=None):
    subtype = event.get("subtype")
    if subtype == "message_deleted":
        return
    if subtype == "message_changed":
        # Build bots (AWS CodePipeline) post ONE message and edit it as the
        # pipeline runs, so the deploy/build outcome arrives as an edit. Process
        # the updated content (event["message"]) rather than dropping it.
        inner = event.get("message") or {}
        if inner.get("bot_id"):
            cards.on_build(inner, event.get("channel"))
            handle_build_notification(inner, say, logger)
        return

    if event.get("bot_id") or subtype == "bot_message":
        # Bot messages (e.g. BuildBot) never open PRs, but a build outcome
        # moves the PR's card and tags its requester.
        cards.on_build(event, event.get("channel"))
        handle_build_notification(event, say, logger)
        return
    if subtype:
        return  # joins / other system subtypes

    raw = event.get("text", "") or ""
    cmd_part, title, body = split_command_title_body(raw)
    # Treat pipes as title/body delimiters only when a compare link is in the
    # leading part; an incidental "|" in an ordinary message must not break
    # detection or hijack the title/body.
    if not COMPARE_RE.search(_drop_link_labels(cmd_part)):
        cmd_part, title, body = raw, None, None

    # One message may carry several compare links — open a PR for each. A shared
    # title/body applies to all (typical for the same branch across repos).
    matches = list(COMPARE_RE.finditer(_drop_link_labels(cmd_part)))
    if not matches:
        return

    thread_ts = event.get("thread_ts") or event.get("ts")
    requester = event.get("user")
    title = _strip_mentions(title) if title else None
    body = _strip_mentions(body) if body else None

    lines, created, seen = [], [], set()
    for m in matches:
        # The same link pasted twice in one message opens one PR, not two.
        ident = (m.group("owner").lower(), m.group("repo").lower(), m.group("spec"))
        if ident in seen:
            continue
        seen.add(ident)
        p = parse_compare(m.group("owner"), m.group("repo"), m.group("spec"))
        if not p:
            lines.append(_unparsed_compare_text(m.group("owner"), m.group("repo"),
                                                m.group("spec")))
            continue
        if title:
            p["title"] = title
        if body:
            p["body"] = body
        p["requester"] = requester
        log.info("Compare link from %s: %s/%s  %s -> %s",
                 requester, p["owner"], p["repo"], p["api_head"], p["base_branch"])
        try:
            status, result = create_pr(p)
        except requests.RequestException as e:
            lines.append(f":x: GitHub request failed for `{p['owner']}/{p['repo']}`: {e}")
            continue
        if _post_card(client, event.get("channel"), p, status, result, thread_ts):
            if status == "created":
                created.append(result)
            continue
        line = _reply_text(client, p, status, result)
        if status == "created":
            mentions = approver_mentions(p)
            if mentions:
                line += f"\n{mentions} — please review and approve when you can."
            created.append(result)
        lines.append(line)

    if lines:
        say(text="\n\n".join(lines), thread_ts=thread_ts)

    # DM anyone @mentioned anywhere in the message (excluding the bot) each PR
    # that was newly opened, asking them to approve.
    if created and client is not None:
        bot_id = (context or {}).get("bot_user_id")
        approver_ids = mentioned_user_ids(raw, exclude=bot_id)
        if approver_ids:
            for result in created:
                dm_approvers(client, approver_ids, result, requester=requester, logger=logger)


def parse_pr_command(text):
    """Parse `/pr` text into the fields create_pr needs, or None if malformed.

    Accepts:  <owner/repo> <base>...<head>   or   <owner/repo> <base> <head>
    Any @mentions (approvers) are ignored here — the handler pulls those out
    separately. <head> may be a cross-fork spec like someuser:repo:branch.
    """
    refs = MENTION_RE.sub("", text or "")  # drop @approvers before tokenizing
    toks = refs.split()
    if len(toks) < 2 or "/" not in toks[0]:
        return None
    owner, repo = toks[0].split("/", 1)
    rest = toks[1:]
    if len(rest) == 1:
        spec = rest[0]                       # base...head
    elif len(rest) == 2:
        spec = f"{rest[0]}...{rest[1]}"       # base head
    else:
        return None
    return parse_compare(owner, repo, spec)


def handle_pr_command(ack, command, respond, client=None, context=None, logger=None):
    text = command.get("text", "")
    if not text.strip():
        # no args → open the guided form (modal)
        ack()
        if client is not None:
            try:
                client.views_open(trigger_id=command["trigger_id"],
                                  view=build_pr_modal(command.get("channel_id", "")))
            except Exception as e:
                (logger or log).warning("views_open failed: %s", e)
                respond(":warning: Couldn't open the form. Usage: `/pr owner/repo base head`")
        return

    ack()
    key = {"connect": mcp_server.connect, "disconnect": mcp_server.disconnect}.get(text.strip().lower())
    if key:
        respond(text=key(command["user_id"]))      # only they see it
        return
    cmd_part, title, body = split_command_title_body(text)
    parts = _split_top_level(text)  # a 4th pipe segment is a deploy message
    note = parts[3] if len(parts) > 3 and parts[3] else None
    p = parse_pr_command(cmd_part)
    if not p:
        respond(":warning: Usage: `/pr owner/repo base head`\n"
                "• fork PR: `/pr owner/repo base forkowner:branch`\n"
                "• compare style also works: `/pr owner/repo base...head`\n"
                "• custom title/body: `/pr owner/repo base head | Title | Body`\n"
                "• message a teammate on deploy: `/pr … @teammate | Title | Body | Message`\n"
                "• let Claude Code raise PRs for you: `/pr connect`")
        return
    if title:
        p["title"] = _strip_mentions(title)
    if body:
        p["body"] = _strip_mentions(body)
    p["requester"] = command.get("user_id")

    # approvers may be @mentioned anywhere in the command, incl. after the
    # title/body pipes — scan the whole text, not just the command part.
    bot_id = (context or {}).get("bot_user_id")
    approver_ids = mentioned_user_ids(text, exclude=bot_id)
    if note:
        # Loop the @mentioned teammates in on deploy, tagged with this message.
        p["deploy_note"] = _strip_mentions(note)
        p["deploy_watchers"] = approver_ids

    try:
        status, result = create_pr(p)
    except requests.RequestException as e:
        respond(f":x: GitHub request failed: {e}")
        return

    if not _post_card(client, command.get("channel_id"), p, status, result):
        # in_channel so the whole channel sees the PR, matching the link flow
        respond(text=_reply_text(client, p, status, result), response_type="in_channel")

    if status == "created" and approver_ids and client is not None:
        dm_approvers(client, approver_ids, result, requester=command.get("user_id"), logger=logger)


DEFAULT_REPO_OWNER = "vmockinc"  # pre-filled in the /pr form; most PRs are under this org
PR_CHANNEL = os.environ.get("LEADERBOARD_CHANNEL", "C0BHZSMFZB4")   # where PRs are raised, as in leaderboard.py


def _input_block(block_id, label, placeholder=None, multiline=False, optional=False,
                 initial_value=None):
    element = {"type": "plain_text_input", "action_id": "v", "multiline": multiline}
    if placeholder:
        element["placeholder"] = {"type": "plain_text", "text": placeholder}
    if initial_value:
        element["initial_value"] = initial_value
    return {"type": "input", "block_id": block_id, "optional": optional,
            "label": {"type": "plain_text", "text": label}, "element": element}


REPO_SELECT_ACTION = "repo_select"


def _repo_block(initial=None):
    """One field: an external_select that type-ahead-searches org repos AND accepts
    any 'owner/repo' the user types (the options handler offers it verbatim), so
    repos outside the org still work."""
    return {"type": "input", "block_id": "repo",
            "label": {"type": "plain_text", "text": "Repo"},
            "element": {"type": "external_select", "action_id": REPO_SELECT_ACTION,
                        "min_query_length": 0,
                        **({"initial_option": {"text": {"type": "plain_text", "text": initial}, "value": initial}}
                           if initial else {}),
                        "placeholder": {"type": "plain_text",
                                        "text": "Pick a repo, or type owner/repo"}}}


def handle_repo_options(ack, payload):
    """Options for the repo external_select: matching org repos, plus — if the user
    typed a full owner/repo — that value verbatim so non-org repos are selectable."""
    query = (payload.get("value") or "").strip()
    q = query.lower()
    try:
        repos = sorted(list_org_repos(DEFAULT_REPO_OWNER))
    except Exception:
        repos = []
    opts = [{"text": {"type": "plain_text", "text": f"{DEFAULT_REPO_OWNER}/{r}"[:75]},
             "value": f"{DEFAULT_REPO_OWNER}/{r}"[:75]}
            for r in repos if q in r.lower()][:50]
    if "/" in query:
        verbatim = {"text": {"type": "plain_text", "text": query[:75]}, "value": query[:75]}
        if verbatim not in opts:
            opts.insert(0, verbatim)
    ack(options=opts[:100])


def build_pr_modal(channel_id="", fill=None):
    """The guided PR form opened by a bare `/pr`. channel_id is stashed so the
    submission handler knows where to post the result.

    `fill` has values to start with, by field, a `hint` to show on top, and `meta`:
    {"channel", "thread", "from"}, the last being the UAT PR it follows up (promote.py)."""
    fill = fill or {}
    approver = {"type": "multi_users_select", "action_id": "v",
                "placeholder": {"type": "plain_text", "text": "Pick teammates (optional)"}}
    return {
        "type": "modal",
        "callback_id": "pr_modal",
        "private_metadata": json.dumps(fill["meta"]) if fill else channel_id or "",
        "title": {"type": "plain_text", "text": "Open a PR"},
        "submit": {"type": "plain_text", "text": "Open PR"},
        "close": {"type": "plain_text", "text": "Cancel"},
        "blocks": [
            *([{"type": "section", "text": {"type": "mrkdwn", "text": fill["hint"]}}] if fill else []),
            _repo_block(fill.get("repo")),
            _input_block("base", "Base branch", "main", initial_value=fill.get("base")),
            _input_block("head", "Head branch", "my-feature  or  forkowner:branch", initial_value=fill.get("head")),
            _input_block("title", "Title (optional)", optional=True, initial_value=fill.get("title")),
            _input_block("body", "Body (optional)", multiline=True, optional=True, initial_value=fill.get("body")),
            {"type": "input", "block_id": "approvers", "optional": True,
             "label": {"type": "plain_text", "text": "Request approval from"},
             "element": approver},
            _input_block("deploy_note", "Message on deploy (optional)",
                         placeholder="Tagged to the approvers above when this PR builds & deploys",
                         multiline=True, optional=True),
        ],
    }


def _modal_value(state, block, key="value"):
    """Pull one field's value from a modal's state, regardless of its action_id."""
    inner = next(iter(state.get(block, {}).values()), {})
    return inner.get(key)


def _post_modal_result(client, channel, requester, text, logger=None, thread_ts=None):
    """Post the result to the channel the form was opened from, else DM the requester."""
    if client is None:
        return
    for target, thread in ((channel, thread_ts), (requester, None)):
        if not target:
            continue
        try:
            client.chat_postMessage(channel=target, text=text, thread_ts=thread)
            return
        except Exception as e:
            (logger or log).warning("modal result to %s failed: %s", target, e)


def handle_pr_modal_submission(ack, body, view, client=None, context=None, logger=None):
    state = view["state"]["values"]
    repo_field = next(iter(state.get("repo", {}).values()), {})
    repo_full = ((repo_field.get("selected_option") or {}).get("value") or "").strip()
    base = (_modal_value(state, "base") or "").strip()
    head = (_modal_value(state, "head") or "").strip()
    if "/" not in repo_full:
        ack(response_action="errors", errors={"repo": "Pick a repo, or type owner/repo"})
        return
    ack()  # close the modal

    owner, repo = repo_full.split("/", 1)
    p = parse_compare(owner, repo, f"{base}...{head}")
    title = (_modal_value(state, "title") or "").strip()
    body_text = (_modal_value(state, "body") or "").strip()
    if title:
        p["title"] = title
    if body_text:
        p["body"] = body_text

    requester = body["user"]["id"]
    meta = view.get("private_metadata") or ""
    meta = json.loads(meta) if meta.startswith("{") else {"channel": meta}
    channel, thread_ts = meta["channel"], meta.get("thread")
    p["requester"], p["from"] = requester, meta.get("from")

    bot_id = (context or {}).get("bot_user_id")
    approvers = [a for a in (_modal_value(state, "approvers", "selected_users") or [])
                 if a and a != bot_id]
    deploy_note = (_modal_value(state, "deploy_note") or "").strip()
    if deploy_note:
        # Loop the approvers in on deploy too, each tagged with this message.
        p["deploy_note"] = deploy_note
        p["deploy_watchers"] = approvers

    status, result = _open_and_show(client, p, channel, thread_ts, logger)
    if p["from"] and status != "error":
        promote.carry_over(p["from"], p, result)

    if status == "created" and approvers and client is not None:
        dm_approvers(client, approvers, result, requester=requester, logger=logger)


# A pull request reference: a github.com/.../pull/N link, or owner/repo#N / owner/repo N.
PR_URL_RE = re.compile(r"github\.com/([^/\s<>|]+)/([^/\s<>|]+)/pull/(\d+)", re.IGNORECASE)
PR_REF_RE = re.compile(r"([\w.-]+)/([\w.-]+)[#\s]+(\d+)")


def open_pr_for_claude(client, repo, base, head, title, body, user):
    """A PR raised with someone's key (mcp_server.py): (status, what to tell Claude). Its card
    goes to the channel PRs are raised in. What went wrong is only for the one who asked."""
    p = parse_compare(DEFAULT_REPO_OWNER, repo, f"{base}...{head}")
    p.update(title=title, body=body, requester=user)
    status, result = create_pr(p)
    if status == "error":
        return status, _pr_result_text(status, result)
    if status == "created" and not any(_post_card(client, target, p, status, result) for target in (PR_CHANNEL, user)):
        _post_modal_result(client, PR_CHANNEL, user, _reply_text(client, p, status, result))
    return status, _pr_result_text(status, result)


def handle_track_command(ack, command, respond, context=None, logger=None):
    """`/track` alone lists what is stuck on the way to Live (releases.py), and
    `/track <branch>` shows how far a change is in each of its repos (changes.py).

    `/track <PR> [@people] [| message]` — record watchers for a PR so the caller
    (and anyone @mentioned) get the same #code-builds build/deploy tags, even for
    PRs not opened through me. Watchers live in the KV store (needs only read
    access to the PR); without a KV, falls back to hidden PR-body markers, which
    require push access to that repo."""
    ack()
    text = command.get("text", "") or ""
    if not text.strip() and cards.enabled():
        respond(text=releases.overview(time.time()), unfurl_links=False)
        return
    parts = _split_top_level(text)  # "<PR> @teammates | custom message"
    head = parts[0]
    note = parts[1] if len(parts) > 1 and parts[1] else None
    m = PR_URL_RE.search(head) or PR_REF_RE.search(head)
    if not m and cards.enabled() and changes.NAME_RE.fullmatch(head):
        respond(text=changes.overview(head, time.time()), unfurl_links=False)
        return
    if not m:
        respond(":warning: Usage: `/track <pull-request link> [@teammates] [| message]`  "
                "(or `/track owner/repo 123`). `/track <branch name>` shows how far a change is in each repo, "
                "and `/track` on its own lists the releases waiting to go Live.")
        return
    owner, repo, number = m.group(1), m.group(2), m.group(3)
    bot_id = (context or {}).get("bot_user_id")
    mentioned = mentioned_user_ids(head, exclude=bot_id)  # scan before the pipe only
    caller = command.get("user_id")
    watchers = [w for w in dict.fromkeys([caller] + mentioned) if w]
    # The message is for the teammates being looped in; with none, it's a self-note.
    noted = set(mentioned or ([caller] if caller else []))
    p = {"owner": owner, "repo": repo}
    # Each watcher's note ("" = none); the message is only for the `noted` set.
    wmap = {w: (note if w in noted else "") for w in watchers}
    pr_url = f"https://github.com/{owner}/{repo}/pull/{number}"
    try:
        if kv.kv_available():
            # No GitHub call at all: the watcher write needs nothing from the PR,
            # and every round trip here counts against Slack's 3s deadline. The
            # cost is that a mistyped number is accepted — the entry is inert
            # (no build ever references it) and the link 404s when clicked.
            new = kv_add_watchers(owner, repo, number, wmap)  # no write to the target repo
        else:
            # Legacy fallback: stamp hidden markers into the PR body (needs push
            # access), which does need the current body, so fetch the PR first.
            r = requests.get(f"{GITHUB_API}/repos/{owner}/{repo}/pulls/{number}",
                             headers=gh_headers(p), timeout=30)
            if not r.ok:
                respond(f":x: Couldn't find PR #{number} in {owner}/{repo} (HTTP {r.status_code}).")
                return
            pr = r.json()
            pr_url = pr.get("html_url") or pr_url
            body = pr.get("body") or ""
            to_add = []
            for w in watchers:
                msg = wmap[w] or None
                marker = _requester_marker(w, msg)
                already = (marker in body) if msg else (f"{REQUESTER_MARKER}{w}" in body)
                if not already:
                    to_add.append((w, marker))
            new = [w for w, _ in to_add]
            if to_add:
                pr_r = requests.patch(
                    f"{GITHUB_API}/repos/{owner}/{repo}/pulls/{number}", headers=gh_headers(p),
                    json={"body": body + "".join(f"\n{mk}" for _, mk in to_add)}, timeout=30)
                if not pr_r.ok:
                    respond(f":x: I don't have write access to `{owner}/{repo}`, so I can't "
                            f"track PR #{number} there (HTTP {pr_r.status_code}).")
                    return
        if not new:
            respond(f":information_source: Already tracking <{pr_url}|#{number}>.")
            return
        who = " ".join(f"<@{w}>" for w in new)
        extra = " with your message" if note else ""
        respond(f":eyes: Tracking <{pr_url}|#{number}> for {who}{extra} — "
                "I'll tag them in #code-builds as it builds and deploys.")
    except requests.RequestException as e:
        respond(f":x: Request failed: {e}")


def _whisper(client, body, respond, text, blocks):
    """Answer a click so that only the person who clicked sees it, next to the card."""
    place = {"channel": (body.get("container") or {}).get("channel_id"),
             "thread_ts": (body.get("message") or {}).get("thread_ts")}
    if not cards.whisper(client, place, body["user"]["id"], text, blocks):
        respond(text=text, blocks=blocks, response_type="ephemeral", replace_original=False)


def handle_follow(ack, body, action, client, respond):
    """The card's Follow button: what /track does, for the person who clicked."""
    ack()
    m = PR_REF_RE.fullmatch(action.get("value") or "")
    if not m:
        return
    owner, repo, number = m.groups()
    pr = f"<https://github.com/{owner}/{repo}/pull/{number}|PR #{number}>"
    buttons = []
    try:
        new = kv_add_watchers(owner, repo, number, {body["user"]["id"]: ""})
        text = (f":bell: You {'now' if new else 'already'} follow {pr}. "
                "I'll tag you in #code-builds when it builds and deploys.")
        buttons = [{"type": "actions", "elements": [
            {"type": "button", "action_id": cards.UNFOLLOW_ACTION, "value": action["value"],
             "text": {"type": "plain_text", "text": "Stop following"}}]}]
    except (requests.RequestException, RuntimeError) as e:
        log.warning("follow %s failed: %s", action["value"], e)
        text = f":x: I couldn't save that you follow {pr}. Try again in a minute."
    _whisper(client, body, respond, text,
             [{"type": "section", "text": {"type": "mrkdwn", "text": text}}, *buttons])


def handle_unfollow(ack, body, action, respond):
    """Stop following, from the reply handle_follow sent."""
    ack()
    m = PR_REF_RE.fullmatch(action.get("value") or "")
    if not m:
        return
    owner, repo, number = m.groups()
    pr = f"<https://github.com/{owner}/{repo}/pull/{number}|PR #{number}>"
    try:
        kv.hdel(_kv_watch_key(owner, repo, number), body["user"]["id"])
    except (requests.RequestException, RuntimeError) as e:
        log.warning("unfollow %s failed: %s", action["value"], e)
        respond(text=f":x: I couldn't change that for {pr}. Try again in a minute.",
                response_type="ephemeral", replace_original=False)
        return
    respond(text=f":no_bell: You no longer follow {pr}. I won't tag you about it.", replace_original=True)


def build_app(process_before_response=False, token_verification=True):
    """Build a Bolt App wired with the message listener.

    process_before_response=True finishes a listener's work before the HTTP
    response. The server runs without it: Slack hears back at ack().
    """
    # The corporate TLS proxy (VMock CA) re-signs certificates without the
    # Authority Key Identifier extension, which Python 3.13+'s strict
    # verification rejects. Keep full verification but drop the strict flag.
    ssl_context = ssl.create_default_context()
    ssl_context.verify_flags &= ~ssl.VERIFY_X509_STRICT

    app = App(
        client=WebClient(token=os.environ["SLACK_BOT_TOKEN"], ssl=ssl_context),
        signing_secret=os.environ.get("SLACK_SIGNING_SECRET"),
        process_before_response=process_before_response,
        token_verification_enabled=token_verification,
    )
    app.event("message")(handle_message)
    app.command("/pr")(handle_pr_command)
    app.command("/track")(handle_track_command)
    app.view("pr_modal")(handle_pr_modal_submission)
    app.options(REPO_SELECT_ACTION)(handle_repo_options)
    app.action(cards.FOLLOW_ACTION)(handle_follow)
    app.action(cards.UNFOLLOW_ACTION)(handle_unfollow)
    app.action(cards.OPEN_ACTION)(lambda ack: ack())   # a link button reports its clicks too
    handoff.register(app, kv_get_watchers)
    promote.register(app, gh_headers, build_pr_modal, kv_get_watchers, kv_add_watchers)
    mcp_server.setup(app.client, DEFAULT_REPO_OWNER, lambda: list_org_repos(DEFAULT_REPO_OWNER),
                     lambda *a: open_pr_for_claude(app.client, *a))
    return app
