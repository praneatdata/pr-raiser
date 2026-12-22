"""
One change in several repos: how far is it in each?

Three in ten PRs belong to a change that touches more than one repo. Its branches are
named alike, checkout-v2-uat and checkout-v2-master in every repo, so that name finds all
its PRs, also those that weren't raised through the bot. `/track checkout-v2` lists the
repos, and the card of each such PR says in how many of them the change is Live.

Where a PR is follows from BuildBot's messages, as on a card (cards.py).
"""
import json
import logging
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import requests

import cards
import promote

log = logging.getLogger("pr-raiser")

NAME_RE = re.compile(r"(?=.*[a-z])[\w.-]+(?:/[\w.-]+)*", re.I)     # what /track takes for a branch
WINDOW = 14 * cards.DAY          # PRs raised within this time are the same change; cards.runs goes back as far
SOON, LATER = 2 * cards.MINUTE, 10 * cards.MINUTE      # between looks: the PRs of a change are raised within the hour
SHOWN = 25                       # repos per list
BATCH = 10                       # names per search
_KINDS = {"feature", "feat", "fix", "bugfix", "hotfix", "chore", "revert"}

_owner = _tokens = None          # see start
_next = {}                       # name: when to look for it again


def telling(name):
    """Whether a name is specific enough to go by unasked: checkout-v2, not fixes or feat/new."""
    return len([w for w in re.split(r"[-_/.]+", name) if w and w not in _KINDS]) > 1


# --- finding the PRs ------------------------------------------------------------------

_PR = """fragment PR on PullRequest { number url state createdAt mergedAt headRefName baseRefName
  mergeCommit { oid } repository { name owner { login } } }"""


def find(names, now):
    """({name: [PRs]}, whether every token answered) for changes by promote.core's name."""
    since = time.strftime("%Y-%m-%d", time.gmtime(now - WINDOW))
    query = "query { %s } %s" % (" ".join(
        "s%d: search(type: ISSUE, first: 50, query: %s) { nodes { ...PR } }"
        % (i, json.dumps(f"org:{_owner} is:pr created:>={since} head:{name}")) for i, name in enumerate(names)), _PR)

    def ask(headers):
        try:
            return cards.graphql(headers, query)
        except (requests.RequestException, ValueError) as e:
            if getattr(getattr(e, "response", None), "status_code", None) == 401:
                return {}                  # an expired token sees nothing, now or later
            log.warning("changes: search failed: %s", e)
            return None
    tokens = _tokens()                     # each sees other repos
    with ThreadPoolExecutor(max(len(tokens), 1)) as pool:
        answers = list(pool.map(ask, tokens))
    found = {name: {} for name in names}
    for data in filter(None, answers):
        for i, name in enumerate(names):
            for pr in (data.get(f"s{i}") or {}).get("nodes") or []:
                if pr and promote.core(pr["headRefName"]) == name:     # the search goes by how it begins
                    found[name][pr["url"]] = pr
    return {name: list(prs.values()) for name, prs in found.items()}, None not in answers


# --- how far they are -----------------------------------------------------------------

def _state(pr, runs):
    """A PR as cards.py keeps one, with the builds that carry it: its own and later ones of
    the same pipeline. "to" is where it goes, "uat", "prod" or None."""
    owner, repo, base = pr["repository"]["owner"]["login"], pr["repository"]["name"], pr["baseRefName"]
    merged, carry, pipes = cards._epoch(pr["mergedAt"]), {}, set()
    if merged:
        mine = [r for r in runs if r["repo"] == f"{owner}/{repo}".lower()]
        own = [r["id"] for r in mine if r["sha"] and pr["mergeCommit"]["oid"].startswith(r["sha"])]
        pipes = {r["pipe"] for r in mine if (r["id"] in own if own else cards._builds_branch(r["pipe"], base))}
        carry = {r["id"]: {**r, "rollout": cards._rollout(repo, r), "link": cards.build_link(r)} for r in mine
                 if r["id"] in own or r["pipe"] in pipes and r["began"] >= merged}
    lives = base.lower() in promote.LIVE or any(x.startswith("prod-") for r in carry.values() for x in r["stages"])
    return {"repo": repo, "number": pr["number"], "url": pr["url"], "base": base, "runs": carry, "deploys": bool(pipes),
            "noticed": merged, "gh": {"state": pr["state"], "merged_at": merged},
            "to": "uat" if base.lower() == "uat" else "prod" if lives else None}


def _progress(s, now):
    """(whether a PR is where it goes, icon, words)."""
    if s["gh"]["state"] == "OPEN":
        return False, cards.TODO, "not merged yet"
    at = cards._first(s, s["to"])[0]
    if at:
        return True, cards.OK, f"{'on UAT' if s['to'] == 'uat' else 'Live'} since {cards.when(at)}"
    if not s["deploys"] and now - s["noticed"] > cards.BUILD_GRACE:
        return True, cards.OK, f"merged {cards.when(s['noticed'])}, nothing deploys it"
    rows, run = cards._deploy_rows(s, now), cards._best_run(s)
    icon, text = next((r for r in rows if r[0] not in (cards.OK, cards.TODO)), rows[0])
    expiry = run and cards.expires(run, now)
    return False, icon, text + (f", expires {cards.when(expiry)}" if expiry else "")


def by_repo(prs, runs, now, to):
    """How far each repo is on the way to `to`, by its latest PR; those not there first.
    For Live, a repo that only has a PR for UAT counts as well: the other one is missing."""
    latest = {}
    for pr in sorted(prs, key=lambda p: p["createdAt"]):
        if pr["state"] != "CLOSED":
            s = _state(pr, runs)
            latest.setdefault(s["repo"], {})[s["to"]] = s
    out = []
    for repo, prs_to in latest.items():
        s = prs_to.get(to) or (prs_to.get("uat") if to == "prod" else None)
        if s:
            there, icon, text = _progress(s, now)
            if s["to"] != to:
                there, icon, text = False, cards.TODO if there else icon, f"{text}, not raised for Live"
            out.append({"repo": repo, "number": s["number"], "url": s["url"], "there": there, "icon": icon, "text": text})
    return sorted(out, key=lambda r: (r["there"], r["repo"]))


# --- /track <branch> ------------------------------------------------------------------

def overview(branch, now):
    """Where a change is, as Slack text."""
    name = promote.core(branch)
    found, complete = find([name], now)
    runs, known = cards.runs()
    to = "prod" if any(_state(p, runs)["to"] == "prod" for p in found[name] if p["state"] != "CLOSED") else "uat"
    repos = by_repo(found[name], runs, now, to)
    there, of = sum(r["there"] for r in repos), len(repos)
    if not repos:
        parts = [f"No PR of the last two weeks has a branch named like `{cards.esc(name)}`. "
                 "To follow a PR, use `/track` with its link."]
    else:
        count = f"all {of} repos" if there == of > 1 else f"{there} of {of} repo{'' if of == 1 else 's'}"
        parts = [f"*{cards.esc(name)}* is {'Live' if to == 'prod' else 'on UAT'} in {count}"]
        parts += [f"{r['icon']}  *{cards.esc(r['repo'])}* {cards.link(r['url'], '#%d' % r['number'])}: {r['text']}" for r in repos[:SHOWN]]
        if of > SHOWN:
            parts.append(f"and {of - SHOWN} more")
    if not known:
        parts.append("_I restarted a moment ago and am still reading older builds. Ask again in a minute for all of it._")
    if not complete:
        parts.append("_GitHub didn't answer for all repos, so some may be missing._")
    return "\n".join(parts)


# --- the line on the cards ------------------------------------------------------------

def start(owner, tokens):
    """Keep the cards' line about the other repos current. tokens() are the auth headers of
    every GitHub token there is, owner is the org to search."""
    global _owner, _tokens
    _owner, _tokens = owner, tokens
    threading.Thread(target=_loop, args=(cards._client,), name="pr-changes", daemon=True).start()


def _loop(client):
    while cards._client is client:
        time.sleep(cards.MINUTE)
        try:
            refresh(time.time())
        except Exception:
            log.exception("changes: a pass failed")


def refresh(now):
    """Look up the changes that are due, and update the cards that are part of them."""
    by_name = {}
    for s in cards.updating():
        name = promote.core(s["head"])
        if telling(name) and s["owner"].lower() == _owner.lower():
            by_name.setdefault(name, []).append(s)
    for name in set(_next) - set(by_name):
        del _next[name]
    due, (runs, known) = sorted(n for n in by_name if _next.get(n, 0) <= now), cards.runs()
    if not known:
        return
    for batch in (due[i:i + BATCH] for i in range(0, len(due), BATCH)):
        found, complete = find(batch, now)
        for name in batch:
            new = any(now - s["head_at"] < 30 * cards.MINUTE for s in by_name[name])
            _next[name] = now + (SOON if new or not complete else LATER)
            for s in by_name[name] if complete else []:      # else a repo may only seem to be gone
                to = "uat" if s["base"].lower() == "uat" else "prod"
                others = [r for r in by_repo(found[name], runs, now, to) if r["repo"].lower() != s["repo"].lower()]
                also = {"of": len(others), "not": [[r["repo"], r["url"]] for r in others if not r["there"]]} if others else None
                if also != s.get("also"):
                    cards.amend(s["owner"], s["repo"], s["number"], lambda s, also=also: s.update(also=also))
