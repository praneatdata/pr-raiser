"""
Raising PRs from Claude: an MCP server at /mcp.

`/pr connect` gives someone a key and the command that adds this server to their Claude
Code. Claude can then open a PR in their name once it has pushed the branch, with a
description for the reviewers, and the PR's card goes to the channel as if they had
pasted the compare link there.

This is MCP's "streamable HTTP" at its simplest: each POST holds one JSON-RPC message and
gets one JSON answer, and nothing is remembered in between. Since version 2026-07-28 there
is no handshake; clients of before start with `initialize`.

A key is worth as much as its owner's Slack account. Only its hash is stored, a new key
replaces the old one, and it stops working when the account is deactivated.

In the store: hash prkeys has {Slack id: hash of their key}.
"""
import hashlib
import hmac
import logging
import os
import re
import secrets
import time
from collections import defaultdict, deque
from urllib.parse import urlsplit

from slack_sdk.errors import SlackApiError

import cards
import changes
import kv

log = logging.getLogger("pr-raiser")

URL = os.environ.get("PR_RAISER_URL", "https://pr-raiser.vmock.fun")
VERSIONS = ["2026-07-28"]
OLD_VERSIONS = ["2025-11-25", "2025-06-18", "2025-03-26"]
_V, _INFO = "io.modelcontextprotocol/protocolVersion", "io.modelcontextprotocol/serverInfo"
SERVER = {"name": "pr-raiser", "title": "PR Raiser", "version": "1"}
INSTRUCTIONS = "Opens pull requests in the team's repositories and follows them from review to Live."

MAX_BODY = 256 * 1024
PER_HOUR = 40                    # PRs one person can raise; the largest changes touch some 20 repos
CHECK_EVERY = 10 * cards.MINUTE  # between looks at whether someone's Slack account is active

_slack = _owner = _repos = _open_pr = None       # see setup
_active = {}                     # Slack id: (when checked, whether the account is active)
_raised = defaultdict(deque)     # Slack id: when they raised PRs


def setup(slack, owner, repos, open_pr):
    """From bot.py: the org PRs may be raised in, repos() its repo names, and open_pr(repo,
    base, head, title, body, user) -> (status, PR or GitHub's answer, text to show)."""
    global _slack, _owner, _repos, _open_pr
    _slack, _owner, _repos, _open_pr = slack, owner, repos, open_pr


# --- keys -----------------------------------------------------------------------------

def _hash(key):
    return hashlib.sha256(key.encode()).hexdigest()


def connect(user):
    """A new key for someone, in the message that says what to do with it."""
    key = f"prr_{user}_{secrets.token_urlsafe(32)}"
    kv.hset("prkeys", user, _hash(key))
    return ("Run this once in a terminal, and Claude Code can raise PRs in your name:\n"
            f"```claude mcp add --transport http --scope user pr-raiser {URL}/mcp --header \"Authorization: Bearer {key}\"```\n"
            "Then ask it, for example: _push this and raise a PR to uat_.\n"
            "The key is yours alone, so don't share it. `/pr connect` gives you a new one (run "
            "`claude mcp remove pr-raiser` before adding it), `/pr disconnect` turns it off.")


def disconnect(user):
    """Turn off someone's key, and say so."""
    return "Your key is turned off." if kv.hdel("prkeys", user) else "You have no key."


def _is_active(user):
    """Whether a Slack account still exists. When Slack can't say, its last answer counts."""
    at, active = _active.get(user, (0, None))
    if time.time() - at > CHECK_EVERY:
        try:
            active = not _slack.users_info(user=user)["user"].get("deleted")
        except Exception as e:
            if isinstance(e, SlackApiError) and e.response.get("error") == "user_not_found":
                active = False
            elif active is None:
                raise
            else:
                log.warning("mcp: is %s still active? %s", user, e)
        _active[user] = (time.time(), active)
    return active


def _who(authorization):
    """The Slack id whose key this is, or None."""
    m = re.fullmatch(r"(?i:bearer) (prr_([A-Z0-9]+)_[\w-]{43})", authorization or "", re.ASCII)
    stored = kv.hget("prkeys", m[2]) if m else None
    return m[2] if stored and hmac.compare_digest(stored, _hash(m[1])) and _is_active(m[2]) else None


# --- tools ----------------------------------------------------------------------------

def _tool(name, title, description, hints, /, **fields):
    return {"name": name, "title": title, "description": description, "annotations": {**hints, "openWorldHint": True},
            "inputSchema": {"type": "object", "additionalProperties": False, "required": list(fields),
                            "properties": {k: {"type": "string", "description": v} for k, v in fields.items()}}}


TOOLS = [
    _tool("raise_pr", "Raise a pull request",
          "Open a GitHub pull request in one of the team's repositories, in the name of the person you work for. Its card is "
          "posted in the team's Slack channel, where the approvers are asked to review it. Push the branch first. A branch "
          "that has an open PR for the same base gets no second one: that PR is returned, unchanged.",
          {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": True},
          repo="The repository's name, such as shop-ui.",
          head="The branch with the change, already pushed. In a fork: forkowner:branch.",
          base="The branch to merge into: uat for UAT; master, in some repositories prod, for Live. Ask when it isn't clear.",
          title="What the PR does, in one line.",
          description="For the reviewers, in Markdown: what changes and why, how it was tested, and what to watch when it is "
                      "deployed. Write it from the commits and the diff."),
    _tool("track_change", "Where is a change?",
          "How far a change is in every repository it touches: not merged, on UAT, waiting for approval, Live, or failed. "
          "Finds the pull requests of the last two weeks by the name of their branch, whoever raised them.",
          {"readOnlyHint": True},
          branch="The branch's name, with or without -uat or -master at the end."),
]


def _plain(text):
    """Slack's markup as Markdown that Claude reads well."""
    text = re.sub(r"<!date\^[^|>]*\|([^>]*)>", r"\1", text)
    text = re.sub(r"<(https?://[^|>]+)\|([^>]*)>", r"[\2](\1)", text)
    text = re.sub(r"(?m)^:[a-z_]+:\s*", "", text)          # the icon a line starts with
    return text.replace("&lt;", "<").replace("&gt;", ">").replace("&amp;", "&")


def _raise_pr(user, repo, head, base, title, description):
    owner, _, name = repo.rpartition("/")
    name = next((r for r in _repos() if r.lower() == name.lower()), None) if (owner or _owner).lower() == _owner.lower() else None
    if not name:
        return False, f"There is no repository {repo} that I can open pull requests in."
    recent = _raised[user]
    while recent and time.time() - recent[0] > cards.HOUR:
        recent.popleft()
    if len(recent) >= PER_HOUR:
        return False, f"That's {PER_HOUR} pull requests within an hour. Wait a while, or raise the rest in Slack."
    recent.append(time.time())
    status, text = _open_pr(name, base, head, title, description, user)
    return status != "error", _plain(text)


def _track_change(user, branch):
    if not changes.NAME_RE.fullmatch(branch):
        return False, f"{branch!r} is not the name of a branch."
    return True, _plain(changes.overview(branch, time.time()))


_RUN = {"raise_pr": _raise_pr, "track_change": _track_change}


def _call(user, name, given):
    """The result of a tools/call. What goes wrong is told to Claude, who can often fix it."""
    wanted = next(t for t in TOOLS if t["name"] == name)["inputSchema"]["required"]
    given = given if isinstance(given, dict) else {}
    missing = [k for k in wanted if not isinstance(given.get(k), str) or not given[k].strip()]
    if missing or len(given) > len(wanted):
        ok, text = False, (f"{name} takes {', '.join(wanted)}, all as text"
                           + (f". Missing: {', '.join(missing)}." if missing else ", and nothing else."))
    else:
        try:
            ok, text = _RUN[name](user, **{k: given[k].strip() for k in wanted})
        except Exception as e:             # GitHub, Slack or the store is down
            log.exception("mcp: %s failed", name)
            ok, text = False, f"That didn't work ({type(e).__name__}). Try again in a minute."
    log.info("mcp: %s by %s: %s", name, user, "ok" if ok else text[:200])
    return {"content": [{"type": "text", "text": text}], "isError": not ok}


# --- the protocol ---------------------------------------------------------------------

def _error(code, message, status, id_=None, headers=None, **data):
    error = {"code": code, "message": message, **({"data": data} if data else {})}
    return {"jsonrpc": "2.0", **({} if id_ is None else {"id": id_}), "error": error}, status, headers or {}


def handle(req):
    """Answer an HTTP request to /mcp: (JSON body or None, status, headers)."""
    origin = req.headers.get("Origin")
    if origin and urlsplit(origin).netloc != req.host:
        return _error(-32600, "Not for web pages.", 403)
    if req.method != "POST":
        return _error(-32600, "Send JSON-RPC messages with POST.", 405, headers={"Allow": "POST"})
    try:
        user = _who(req.headers.get("Authorization"))
    except Exception:                      # the store or Slack is down
        log.exception("mcp: a key couldn't be checked")
        return _error(-32603, "Your key can't be checked right now. Try again in a minute.", 503)
    if not user:
        return _error(-32600, "This key doesn't work (any more). Type /pr connect in Slack for a new one.", 401,
                      headers={"WWW-Authenticate": "Bearer"})
    if (req.content_length or 0) > MAX_BODY:
        return _error(-32600, "Too long.", 413)
    msg = req.get_json(force=True, silent=True)
    if msg is None:
        return _error(-32700, "Not JSON.", 400)
    params = (msg.get("params") or {}) if isinstance(msg, dict) else None
    if (not isinstance(params, dict) or msg.get("jsonrpc") != "2.0" or not isinstance(msg.get("method"), str)
            or not isinstance(msg.get("id", 0), (str, int))):
        return _error(-32600, "Not a JSON-RPC request.", 400)
    if "id" not in msg:
        return None, 202, {}               # a notification; none needs anything done
    return _answer(req, user, msg["id"], msg["method"], params)


def _answer(req, user, id_, method, params):
    meta, header = params.get("_meta"), req.headers.get("MCP-Protocol-Version")
    said = meta.get(_V) if isinstance(meta, dict) else None
    version = said or header
    new = version is not None and version not in OLD_VERSIONS
    if new and version not in VERSIONS:
        return _error(-32022, "Unsupported protocol version", 400, id_,
                      supported=VERSIONS + OLD_VERSIONS, requested=version)
    if new and (header != said or req.headers.get("Mcp-Method") != method
                or method == "tools/call" and req.headers.get("Mcp-Name") != params.get("name")):
        return _error(-32020, "The headers don't match the message.", 400, id_)

    cached = {"ttlMs": cards.HOUR * 1000, "cacheScope": "private"} if new else {}
    if method == "server/discover" and new:
        result = {"supportedVersions": VERSIONS + OLD_VERSIONS, "capabilities": {"tools": {}},
                  "instructions": INSTRUCTIONS, **cached}
    elif method == "initialize" and not new:
        wants = params.get("protocolVersion")
        result = {"protocolVersion": wants if wants in OLD_VERSIONS else OLD_VERSIONS[0],
                  "capabilities": {"tools": {}}, "serverInfo": SERVER, "instructions": INSTRUCTIONS}
    elif method == "ping" and not new:
        result = {}
    elif method == "tools/list":
        result = {"tools": TOOLS, **cached}
    elif method == "tools/call" and str(params.get("name")) in _RUN:
        result = _call(user, params["name"], params.get("arguments"))
    elif method == "tools/call":
        return _error(-32602, f"Unknown tool: {params.get('name')}", 200, id_)
    else:
        return _error(-32601, f"Unknown method: {method}", 404 if new else 200, id_)
    if new:
        result = {"resultType": "complete", "_meta": {_INFO: SERVER}, **result}
    return {"jsonrpc": "2.0", "id": id_, "result": result}, 200, {}
