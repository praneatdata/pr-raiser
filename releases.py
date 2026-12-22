"""
What is stuck on the way to Live, for a bare /track.

After Staging a release waits for someone to approve it, one at a time per pipeline, and
fails when nobody has within 7 days. For each pipeline this takes the releases since the
last one that went Live (cards.runs, from BuildBot's messages) and shows the one that is
waiting, or else how the last one ended, with the PRs it holds up.
"""
import json
import logging

import requests

import cards

log = logging.getLogger("pr-raiser")

SLOW = 2 * cards.HOUR     # going Live takes minutes; longer than this is worth showing
SHOWN = 15                # releases per list
PRS = 3                   # PRs named per release


def stuck(runs, now):
    """[{"run", "bad", "what", "at", "commits", "behind"}] for every pipeline whose latest
    release isn't Live. `at`: when it expires, or when it failed."""
    pipes, out = {}, []
    for run in runs:
        pipes.setdefault(run["pipe"], []).append(run)
    for line in pipes.values():
        line.sort(key=lambda r: r["began"])
        last = max((i for i, r in enumerate(line) if cards.got_to(r, "prod")), default=-1)
        since = line[last + 1:]
        found = None
        for i, run in enumerate(since):
            if not any(x.split("-")[0] in ("staging", "prod") for x in run["stages"]):
                continue                   # hasn't got that far, or never will
            icon, what = cards.live_step(run, now) or (None, "")
            expiry = cards.expires(run, now)
            if expiry and now > expiry + cards.HOUR:       # it ended, and the message about it got lost
                icon, what, run = cards.BAD, "Not Live: nobody approved the release within 7 days", {**run, "v": expiry}
                expiry = None
            if icon == cards.BAD:
                found = {"run": run, "bad": True, "what": what, "at": run["v"], "i": i}
            elif expiry or (icon == cards.WAIT and run["state"] != "SUPERSEDED" and now - run["v"] > SLOW):
                found = {"run": run, "bad": False, "what": what, "at": expiry, "i": i}
                if expiry:
                    break                  # the ones after it are queued
        if found:
            i = found.pop("i")
            commits = [(r["repo"], r["sha"]) for r in reversed(since[:i + 1]) if r["repo"] and r["sha"]]
            out.append({**found, "commits": list(dict.fromkeys(commits)), "behind": len(since) - i - 1})
    return sorted(out, key=lambda e: (e["bad"], -e["at"] if e["bad"] else e["at"] or 0))


def pull_requests(commits):
    """{(repo, sha): {"number", "title", "url"}} for the commits that merged a PR."""
    out, by_token = {}, {}
    for repo, sha in commits:
        owner, name = repo.split("/")
        headers = cards._headers({"owner": owner, "repo": name})
        by_token.setdefault(headers["Authorization"], (headers, []))[1].append((repo, sha))
    for headers, group in by_token.values():
        for n in range(0, len(group), 40):
            batch = group[n:n + 40]
            query = " ".join(
                "c%d: repository(owner: %s, name: %s) { object(expression: %s) { ... on Commit { associatedPullRequests"
                "(first: 5) { nodes { number title url mergeCommit { oid } } } } } }"
                % (i, *map(json.dumps, repo.split("/")), json.dumps(sha)) for i, (repo, sha) in enumerate(batch))
            try:
                data = cards.graphql(headers, "query { %s }" % query)
            except (requests.RequestException, ValueError) as e:
                log.warning("releases: PRs not looked up: %s", e)
                continue
            for i, key in enumerate(batch):
                found = (((data.get(f"c{i}") or {}).get("object") or {}).get("associatedPullRequests") or {}).get("nodes")
                pr = next((p for p in found or [] if ((p.get("mergeCommit") or {}).get("oid") or "").startswith(key[1])), None)
                if pr:
                    out[key] = pr
    return out


def _entry(e, prs):
    run = e["run"]
    repo = f"*{cards.esc((run['repo'] or run['pipe']).split('/')[-1])}*"
    link = cards.build_link(run)
    if e["bad"]:
        head = f"{repo}, {cards.when(e['at'])}: {cards.link(link, e['what'].replace('Not Live: ', ''))}"
    else:
        head = f"{repo}: " + (cards.link(link, "expires") + f" {cards.when(e['at'])}" if e["at"] else
                              f"{cards.link(link, e['what'])}, last update {cards.when(run['v'])}")
    named = [prs[c] for c in e["commits"] if c in prs]
    lines = [f"{cards.link(p['url'], '#%s' % p['number'])} {cards.esc(p['title'][:70])}" for p in named[:PRS]]
    more = len(e["commits"]) - len(lines)
    if more and lines:
        lines.append(f"and {more} more")
    if e["behind"]:
        lines.append(f"{e['behind']} newer {'release is' if e['behind'] == 1 else 'releases are'} queued behind it"
                     if not e["bad"] else f"{e['behind']} newer {'build' if e['behind'] == 1 else 'builds'} since")
    return "• " + head + "".join(f"\n      {x}" for x in lines)


def overview(now):
    """The list as Slack text."""
    runs, complete = cards.runs()
    found = stuck(runs, now)
    failed = [e for e in found if e["bad"]][:SHOWN]
    waiting = [e for e in found if e["at"] and not e["bad"]][:SHOWN]
    quiet = [e for e in found if not e["at"]][:SHOWN]          # their messages stopped changing half-way
    prs = pull_requests([c for e in waiting + quiet + failed for c in e["commits"][:PRS]])
    parts = []
    if waiting:
        parts.append("*Waiting for approval to go Live*\n" + "\n".join(_entry(e, prs) for e in waiting))
    if quiet:
        parts.append("*Stuck on the way to Live*\n" + "\n".join(_entry(e, prs) for e in quiet))
    if failed:
        parts.append("*Didn't go Live*\n" + "\n".join(_entry(e, prs) for e in failed))
    if not parts:
        parts.append("Nothing is stuck: every release of the last two weeks is Live or on its way.")
    if not complete:
        parts.append("_I restarted a moment ago and am still reading older builds. Ask again in a minute for all of it._")
    return "\n\n".join(parts)
