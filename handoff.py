"""
Handing a PR over to whoever tests it.

"Add tester" on a PR's card (cards.py) names them once, with a word on what to look at.
From then on the tag under each deploy (bot.handle_build_notification) asks them to test
it, with two buttons: Works and Broken. The answer goes to the PR's followers and onto
the card.

In the store, hash prtest:<owner>/<repo>#<number>:
  who, by, note        the testers' Slack ids, who added them, and what to look at
  uat, staging, prod   what was asked after that deploy and the answer, as JSON
Hash prtesters:<user id> has the testers that person picked last, per repo.
"""
import json
import logging
import threading
import time

import requests

import cards
import kv

log = logging.getLogger("pr-raiser")

WORKS_ACTION, BROKEN_ACTION = "test_works", "test_broken"
TESTER_FORM, BROKEN_FORM = "tester_form", "broken_form"
KEEP = 90 * 24 * 3600            # as long as cards.py keeps a finished card

_followers = None                # bot.kv_get_watchers
_lock = threading.Lock()         # one answer at a time: two people may click at once


def _key(ref):
    return f"prtest:{ref.lower()}"


def split(ref):
    """("acme", "widgets", 7) of "acme/widgets#7"."""
    path, number = ref.rsplit("#", 1)
    return (*path.split("/", 1), int(number))


def _tags(uids):
    return " ".join(f"<@{u}>" for u in uids)


def _quote(text):
    return "".join(f"\n> {line}" for line in cards.esc(text).splitlines())


def get(ref):
    """Who tests a PR: {"who": [ids], "by", "note", "asked": {env: {...}}}."""
    h = kv.hgetall(_key(ref))
    return {"who": (h.get("who") or "").split(), "by": h.get("by"), "note": h.get("note") or "",
            "asked": {env: json.loads(h[env]) for env in cards.ENV_LABELS if env in h}}


def set_testers(ref, who, by, note):
    key = _key(ref)
    kv.hset_many(key, {"who": " ".join(who), "by": by, "note": note})
    kv.expire(key, KEEP)
    if who:
        kv.hset(f"prtesters:{by}", split(ref)[1].lower(), " ".join(who))


# --- asking, and the answer -----------------------------------------------------------

def request(who, title, note):
    """The line of a deploy's tag that is for the testers."""
    return f"{_tags(who)} please test it: *{cards.esc(title)}*{_quote(note)}"


def blocks(text, ref, env, answer=None):
    """A request as Slack blocks: with both buttons, or with the answer and a way to
    change it."""
    button = lambda label, action: {"type": "button", "action_id": action, "value": f"{ref} {env}",
                                    "text": {"type": "plain_text", "text": label}}
    out = [{"type": "section", "expand": True, "text": {"type": "mrkdwn", "text": text[i:i + 2900]}}
           for i in range(0, len(text), 2900)]
    if not answer:
        return out + [{"type": "actions", "elements": [button("Works", WORKS_ACTION),
                                                       button("Broken", BROKEN_ACTION)]}]
    said = f"{cards.OK}  Works on {cards.ENV_LABELS[env]}" if answer["works"] else \
        f"{cards.BAD}  Broken on {cards.ENV_LABELS[env]}"
    said += f", says <@{answer['by']}>{_quote(answer['why'])}"
    return out + [{"type": "section", "text": {"type": "mrkdwn", "text": said},
                   "accessory": button("It's broken", BROKEN_ACTION) if answer["works"] else
                   button("It works now", WORKS_ACTION)}]


def asked(ref, env, who, sent, text, before=None):
    """Remember a request that was sent, so its message can show the answer. `before` is
    an earlier request for the same deploy that nobody answered."""
    known = before or {"who": [], "messages": []}
    kv.hset(_key(ref), env, json.dumps({
        "channel": sent["channel"], "who": [*known["who"], *who],
        "messages": [*known["messages"], {"ts": sent["ts"], "text": text}]}))


def _answer(client, user, ref, env, works, why=""):
    """Take in an answer: onto the request and the card, and to the PR's followers."""
    with _lock:
        a = json.loads(kv.hget(_key(ref), env) or "null")
        if not a:
            raise KeyError(f"nothing was asked about {ref} on {env}")
        if a.get("by") == user["id"] and a["works"] == works and a["why"] == why:
            return                         # clicked twice
        a.update(works=works, by=user["id"], why=why, at=time.time())
        kv.hset(_key(ref), env, json.dumps(a))
    for m in a["messages"]:
        client.chat_update(channel=a["channel"], ts=m["ts"], text=m["text"], blocks=blocks(m["text"], ref, env, a))
    owner, repo, number = split(ref)
    s = cards.amend(owner, repo, number, lambda s: s.setdefault("test", {}).update(
        {env: {"works": works, "by": user["id"], "why": why}}))
    tell = [u for u in dict.fromkeys([*_followers(owner, repo, number), get(ref)["by"]]) if u and u != user["id"]]
    if tell:
        # The name, not a mention: whoever clicked needn't be told.
        says = f"{'works' if works else 'is broken'} on {cards.ENV_LABELS[env]}, says {cards.esc(user.get('name'))}."
        link = f"<https://github.com/{owner}/{repo}/pull/{number}|#{number}>"
        text = f"{_tags(tell)} PR {link} {says}{_quote(why)}"
        onward = s and works and env == "uat" and cards.raise_button(s)
        client.chat_postMessage(channel=a["channel"], thread_ts=a["messages"][-1]["ts"], unfurl_links=False, text=text,
                                **({"blocks": [{"type": "section", "text": {"type": "mrkdwn", "text": text}},
                                               {"type": "actions", "elements": [onward]}]} if onward else {}))


# --- the buttons and forms ------------------------------------------------------------

def attempt(client, place, user, what, do):
    """Run `do`, and tell the person who clicked when it didn't work."""
    try:
        return do()
    except Exception as e:                 # Slack, the store, or a request long gone
        log.warning("%s failed: %s: %s", what, type(e).__name__, e)
        cards.whisper(client, place, user, ":x: That didn't work. Try again in a minute.")


def place(body):
    """Where a click happened, for an answer only that person sees."""
    return {"channel": (body.get("container") or {}).get("channel_id"),
            "thread_ts": (body.get("message") or {}).get("thread_ts")}


def _plain(text):
    return {"type": "plain_text", "text": text}


def _form(callback, title, submit, meta, *fields):
    return {"type": "modal", "callback_id": callback, "private_metadata": json.dumps(meta),
            "title": _plain(title), "submit": _plain(submit), "close": _plain("Cancel"), "blocks": list(fields)}


def _text_field(label, hint, value=""):
    return {"type": "input", "block_id": "text", "optional": True, "label": _plain(label), "element": {
        "type": "plain_text_input", "action_id": "v", "multiline": True, "max_length": 1000,
        "placeholder": _plain(hint), **({"initial_value": value} if value else {})}}


def _field(view, block, key):
    return (((view["state"]["values"].get(block) or {}).get("v") or {}).get(key)) or ""


def handle_add_tester(ack, body, action, client):
    """The card's Add tester button: a form, filled in with whoever this person picked
    last time in this repo."""
    ack()
    ref, user = action["value"], body["user"]["id"]
    now, last = {"who": [], "note": ""}, ""
    try:
        now = get(ref)
        last = "" if now["who"] else kv.hget(f"prtesters:{user}", split(ref)[1].lower()) or ""
    except (requests.RequestException, RuntimeError) as e:
        log.info("testers of %s not read: %s", ref, e)
    who = now["who"] or last.split()
    owner, repo, number = split(ref)
    pick = {"type": "input", "block_id": "who", "optional": bool(now["who"]), "label": _plain("Who tests it?"),
            "element": {"type": "multi_users_select", "action_id": "v", "max_selected_items": 5,
                        "placeholder": _plain("Pick teammates"), **({"initial_users": who} if who else {})}}
    say = (f"<https://github.com/{owner}/{repo}/pull/{number}|PR #{number}> in `{repo}`. Each time it is deployed, "
           "I'll tag them in #code-builds and they answer with *Works* or *Broken*. They need to be in that channel.")
    attempt(client, place(body), user, f"tester form for {ref}", lambda: client.views_open(
        trigger_id=body["trigger_id"], view=_form(
            TESTER_FORM, "Who tests this PR?", "Save", {"ref": ref, **place(body)},
            {"type": "section", "text": {"type": "mrkdwn", "text": say}}, pick,
            _text_field("What should they look at?", "Which client, page or case", now["note"]))))


def handle_tester_form(ack, body, view, client):
    """Save the testers. If the PR is deployed already, ask the new ones right away."""
    ack()
    meta, user = json.loads(view["private_metadata"]), body["user"]["id"]
    ref, note = meta["ref"], _field(view, "text", "value").strip()
    who = list(_field(view, "who", "selected_users"))

    def save():
        before = get(ref)
        set_testers(ref, who, user, note)
        s = cards.amend(*split(ref), lambda s: s.setdefault("test", {}).update(who=who))
        at = s and cards.deployed(s)
        if not at:
            return
        env, channel, thread = at
        old = before["asked"].get(env)
        new = [u for u in who if not old or u not in old["who"]]
        if new and not (old and "works" in old):
            text = (f"<{s['url']}|PR #{s['number']}> is on {cards.ENV_LABELS[env]}.\n"
                    + request(new, s["title"], note))
            sent = client.chat_postMessage(channel=channel, thread_ts=thread, text=text, unfurl_links=False,
                                           blocks=blocks(text, ref, env))
            asked(ref, env, new, sent, text, old)
    attempt(client, meta, user, f"testers of {ref}", save)


def handle_works(ack, body, action, client):
    ack()
    ref, env = action["value"].split(" ")
    attempt(client, place(body), body["user"]["id"], f"answer for {ref}",
         lambda: _answer(client, body["user"], ref, env, True))


def handle_broken(ack, body, action, client):
    """Ask what is broken before passing it on."""
    ack()
    ref, env = action["value"].split(" ")
    attempt(client, place(body), body["user"]["id"], f"broken form for {ref}", lambda: client.views_open(
        trigger_id=body["trigger_id"], view=_form(
            BROKEN_FORM, f"Broken on {cards.ENV_LABELS[env]}", "Send", {"ref": ref, "env": env, **place(body)},
            _text_field("What's broken?", "What you did, and what happened instead"))))


def handle_broken_form(ack, body, view, client):
    ack()
    meta = json.loads(view["private_metadata"])
    attempt(client, meta, body["user"]["id"], f"answer for {meta['ref']}", lambda: _answer(
        client, body["user"], meta["ref"], meta["env"], False, _field(view, "text", "value").strip()))


def register(app, followers):
    """Wire up the buttons and forms. followers(owner, repo, number) are the people the
    bot tags about a PR."""
    global _followers
    _followers = followers
    app.action(cards.TESTER_ACTION)(handle_add_tester)
    app.action(WORKS_ACTION)(handle_works)
    app.action(BROKEN_ACTION)(handle_broken)
    app.view(TESTER_FORM)(handle_tester_form)
    app.view(BROKEN_FORM)(handle_broken_form)
