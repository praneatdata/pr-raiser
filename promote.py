"""
From UAT to Live: "Raise master PR" on the card of a PR that was merged into `uat`.

`uat` and `master` have drifted apart, so a change has a branch and a PR for each, named
alike: widgets-uat and widgets-master, or just widgets. The button finds the branch that
was made for Live and opens the `/pr` form with it filled in. The new PR's card goes next
to the first one, and followers and testers come along.

A PR for Live that is raised in any other way is recognised by the name of its branch.
Either way the UAT card then links to it, and the button goes.
"""
import logging
import re
from collections import Counter

import requests

import cards
import handoff

log = logging.getLogger("pr-raiser")

LIVE, NOT_LIVE = ("master", "main", "prod", "production"), ("uat", "staging", "stage")
_ENV = "(?:%s)" % "|".join((*LIVE, *NOT_LIVE, "live"))
TOGETHER = 3600                  # the PR for Live may be raised first, this long before

_headers = _form = _followers = _follow = None       # from bot.py, see register


def core(branch):
    """What a branch is about, without the environment it was made for: "widgets" for
    widgets-uat, uat/Widgets and widgets_master in someone's fork."""
    name = re.sub(rf"(?:[-_/.]{_ENV})+$", "", branch.rpartition(":")[2], flags=re.I)
    return re.sub(rf"^(?:{_ENV}[-_/.])+", "", name, flags=re.I).lower()


def _made_for(branch):
    """The environment in a branch's name, or None."""
    m = re.search(rf"[-_/.]({_ENV})$", branch, re.I) or re.match(rf"({_ENV})[-_/.]", branch, re.I)
    return m and m.group(1).lower()


# --- which PR it would be -------------------------------------------------------------

_QUERY = """query($owner: String!, $repo: String!, $number: Int!, $fork: String!, $about: String!) {
  repository(owner: $owner, name: $repo) {
    defaultBranchRef { name }
    pullRequest(number: $number) { title createdAt mergedAt }
    pullRequests(first: 50, states: [OPEN, MERGED], orderBy: {field: CREATED_AT, direction: DESC}) { nodes { ...PR } }
  }
  fork: repository(owner: $fork, name: $repo) {
    refs(refPrefix: "refs/heads/", query: $about, first: 50) { nodes {
      name associatedPullRequests(first: 5, orderBy: {field: CREATED_AT, direction: DESC}) { nodes { ...PR } }
    } }
  }
}
fragment PR on PullRequest { number url state createdAt mergedAt headRefName baseRefName }"""


def look(s):
    """What goes with the UAT PR of this card: {"into", "head", "title", "raised"}. `head`
    is "" when no branch fits, `raised` is the PR for Live if there is one already."""
    owner, repo, (fork, _, head) = s["owner"], s["repo"], s["head"].rpartition(":")
    about = core(head)
    data = cards.graphql(_headers({"owner": owner, "repo": repo}), _QUERY, owner=owner, repo=repo,
                         number=s["number"], fork=fork or owner, about=about)
    this, recent = data["repository"]["pullRequest"], data["repository"]["pullRequests"]["nodes"]
    used = Counter(p["baseRefName"] for p in recent if p["baseRefName"].lower() in LIVE)
    into = used.most_common(1)[0][0] if used else data["repository"]["defaultBranchRef"]["name"]

    named = [b for b in ((data["fork"] or {}).get("refs") or {}).get("nodes") or []
             if core(b["name"]) == about and b["name"].lower() not in (head.lower(), into.lower())
             and _made_for(b["name"]) not in NOT_LIVE]
    named.sort(key=lambda b: (_made_for(b["name"]) != into.lower(), not _made_for(b["name"])))
    if named:
        best = (f"{fork}:" if fork else "") + named[0]["name"]
    else:                                      # some repos merge `uat` itself
        best = next((p["headRefName"] for p in recent
                     if p["headRefName"].lower() == "uat" and p["baseRefName"] == into), "")

    def takes_it(p):
        if p["baseRefName"].lower() not in LIVE or p["state"] not in ("OPEN", "MERGED"):
            return False
        if p["headRefName"].lower() == "uat":
            return p["state"] == "OPEN" or p["mergedAt"] > this["mergedAt"]
        return core(p["headRefName"]) == about and (     # not the one of an earlier round
            p["state"] == "OPEN" or cards._epoch(p["createdAt"]) > cards._epoch(this["createdAt"]) - TOGETHER)
    raised = [p for p in recent + [p for b in named for p in b["associatedPullRequests"]["nodes"]] if takes_it(p)]
    return {"into": into, "head": best, "title": _title(this["title"], into),
            "raised": max(raised, key=lambda p: p["number"], default=None)}


def _title(title, into):
    """The UAT PR's title for the other branch: "Fix it (uat)" becomes "Fix it (master)"."""
    if re.match(r"\S+:\S+ → \S+$", title):       # made of branch names: create_pr makes a new one
        return ""
    return re.sub(r"(?<=[\[(])uat(?=[\])])|\buat$|^uat(?=\s*[:|-])", into, title, flags=re.I)


# --- the button -----------------------------------------------------------------------

def register(app, headers, form, followers, follow):
    """headers and form are bot.gh_headers and bot.build_pr_modal; followers(owner, repo,
    number) are the people tagged about a PR, follow(owner, repo, number, people) adds some."""
    global _headers, _form, _followers, _follow
    _headers, _form, _followers, _follow = headers, form, followers, follow
    app.action(cards.RAISE_ACTION)(handle_raise)


def _say(text):
    return {"type": "modal", "title": {"type": "plain_text", "text": "Open a PR"},
            "close": {"type": "plain_text", "text": "Close"},
            "blocks": [{"type": "section", "text": {"type": "mrkdwn", "text": text}}]}


def handle_raise(ack, body, action, client):
    """Open the form right away, as Slack allows only 3 seconds for that, then fill it in."""
    ack()
    ref = action["value"]
    opened = handoff.attempt(client, handoff.place(body), body["user"]["id"], f"form to take {ref} to Live",
                             lambda: client.views_open(trigger_id=body["trigger_id"], view=_say("Looking for the branch…")))
    if not opened:
        return
    try:
        view = _filled_in(ref)
    except Exception as e:                 # GitHub, the store, or an answer we didn't expect
        log.warning("nothing found to take %s to Live: %s: %s", ref, type(e).__name__, e)
        view = _say(":x: That didn't work. Try again in a minute, or use `/pr`.")
    client.views_update(view_id=opened["view"]["id"], view=view)


def _filled_in(ref):
    owner, repo, number = handoff.split(ref)
    s = cards.load(owner, repo, number)
    found = look(s)
    into, pr = found["into"], found["raised"]
    if pr:
        _link(owner, repo, number, pr["number"], pr["url"], pr["baseRefName"])
        return _say(f"{cards.link(pr['url'], 'PR #%d' % pr['number'])} takes this to `{cards.esc(pr['baseRefName'])}` already.")
    hint = f"Takes {cards.link(s['url'], f'PR #{number}')} on from `uat` to `{cards.esc(into)}`."
    if not found["head"]:
        hint += f"\nNo branch for `{cards.esc(into)}` is named like `{cards.esc(s['head'])}`. Type the one to use."
    return _form(fill={"hint": hint, "repo": f"{owner}/{repo}", "base": into, "head": found["head"], "title": found["title"],
                       "body": f"The same change as #{number}, which was merged into `uat`.",
                       "meta": {"channel": s["channel"], "thread": s.get("thread"), "from": ref}})


# --- keeping the two PRs together -------------------------------------------------------

def _link(owner, repo, number, to, url, into):
    cards.amend(owner, repo, number, lambda s: s.update(next={"number": to, "url": url, "into": into}))


def carry_over(ref, p, pr):
    """The form was sent and `pr` is open. Whoever follows or tests the UAT PR follows or
    tests this one too; they hear about it when it is deployed."""
    owner, repo, number = handoff.split(ref)
    new = f"{owner}/{repo}#{pr['number']}"
    try:
        _link(owner, repo, number, pr["number"], pr["html_url"], p["base_branch"])
        people = {u: note for u, note in _followers(owner, repo, number).items() if u != p["requester"]}
        if people:
            _follow(owner, repo, pr["number"], people)
        hand = handoff.get(ref)
        if hand["who"] and not handoff.get(new)["who"]:
            handoff.set_testers(new, hand["who"], hand["by"], hand["note"])
            cards.amend(owner, repo, pr["number"], lambda s: s.setdefault("test", {}).update(who=hand["who"]))
    except (requests.RequestException, RuntimeError) as e:
        log.warning("%s: not everything carried over from %s: %s", new, ref, e)


def pair(p, pr):
    """`pr` just got its card. If it is for UAT or for Live, link it with the card of the
    other one, so that nobody raises that again."""
    owner, repo, into, head = p["owner"], p["repo"], p["base_branch"].lower(), p["head_branch"]
    if into != "uat" and into not in LIVE:
        return
    try:
        for s in cards.recent(owner, repo):
            state, same = (s["gh"] or {}).get("state", "OPEN"), core(s["head"]) == core(head)
            if into == "uat":
                if s["base"].lower() in LIVE and same and state == "OPEN":
                    _link(owner, repo, pr["number"], s["number"], s["url"], s["base"])
            elif s["base"].lower() == "uat" and not s.get("next") and (
                    same and state != "CLOSED" or head.lower() == "uat" and state == "MERGED"):
                _link(owner, repo, s["number"], pr["number"], pr["html_url"], p["base_branch"])
    except (requests.RequestException, RuntimeError) as e:
        log.warning("%s/%s#%s: cards not linked: %s", owner, repo, pr["number"], e)
