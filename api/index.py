"""
HTTP Events API entry point — Vercel serverless function.

vercel.json rewrites every path to /api/index/<original-path>, so this one
function serves all routes. Vercel's platform may deliver the WSGI PATH_INFO
as the original path ('/slack/events') or as the rewrite destination with the
original appended ('/api/index/slack/events'); we route on the path *suffix*
so it works either way.

Requires SLACK_BOT_TOKEN, SLACK_SIGNING_SECRET and GITHUB_TOKEN set in the
Vercel project's environment variables.
"""
import logging
import os
import re
import sys
import traceback

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from flask import Flask, jsonify, request, send_from_directory

log = logging.getLogger("pr-raiser")
app = Flask(__name__)

# Initialize guarded, so a misconfiguration (missing env var, import problem)
# surfaces as a readable error instead of an opaque FUNCTION_INVOCATION_FAILED.
_init_error = None
try:
    # NB: must not be named `handler` — Vercel's Python runtime treats a
    # module-level `handler` as a BaseHTTPRequestHandler class.
    from slack_bolt.adapter.flask import SlackRequestHandler

    import cards
    from bot import (DEFAULT_REPO_OWNER, build_app, gh_headers, list_org_repos,
                     start_discovery_refresher, tag_followers)

    # Serverless (Vercel) must finish the work before replying, or the process is
    # frozen mid-way. A long-lived server sets PR_RAISER_ACK_FIRST=1: Slack gets its
    # reply as soon as a handler calls ack(), within its 3 s deadline, and the work
    # carries on in Bolt's thread pool.
    ack_first = os.environ.get("PR_RAISER_ACK_FIRST") == "1"
    bolt_app = build_app(process_before_response=not ack_first, token_verification=False)
    slack_request_handler = SlackRequestHandler(bolt_app)
    # Long-lived server only: comma-separated orgs whose repo/token discovery is
    # listed at startup and kept fresh, so no request waits for it.
    _warm = [o.strip() for o in os.environ.get("PR_RAISER_WARM_ORGS", "").split(",") if o.strip()]
    if _warm:
        start_discovery_refresher(_warm)
    if ack_first:   # long-lived server only: live PR cards need their background thread
        cards.start(bolt_app.client, gh_headers, lambda: list_org_repos(DEFAULT_REPO_OWNER),
                    tag_followers(bolt_app.client))
    import dashboard
except Exception:
    _init_error = traceback.format_exc()

# The public dashboard: dashboard/index.html plus its assets, and /api/dashboard.
DASH_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "dashboard")
_ASSETS = set(os.listdir(DASH_DIR)) if os.path.isdir(DASH_DIR) else set()


def _debug_payload(observed_path):
    """Self-checks: what's configured and what broke. Never exposes secret values."""
    import kv
    from repo_tokens import TOKEN_ENV_VARS

    required = {"SLACK_BOT_TOKEN", "SLACK_SIGNING_SECRET", "GITHUB_TOKEN"}
    required.update(TOKEN_ENV_VARS.values())
    payload = {
        "commit": os.environ.get("VERCEL_GIT_COMMIT_SHA", "unknown")[:7],
        "python": sys.version.split()[0],
        "observed_path": observed_path,  # what Vercel actually handed Flask
        "env": {name: bool(os.environ.get(name)) for name in sorted(required)},
        "kv_configured": kv.kv_available(),  # /track uses the KV store when True
        "kv_backend": kv.backend(),          # postgres | upstash | None
        "init_ok": _init_error is None,
        "init_error": _init_error,
    }
    if _init_error is None:
        payload["cards"] = cards.status()    # live PR cards: is the loop running, how many
    if request.args.get("leaderboard"):
        # Read-only: tells "the cron hasn't run yet" apart from "it ran and the
        # post failed", which otherwise look identical from outside.
        import leaderboard as lb
        month_key, label = lb.previous_month()
        payload["leaderboard"] = {
            "due_month": month_key,
            "label": label,
            "already_announced": month_key in set(kv.smembers(lb.POSTED_KEY) or []),
            "announced_months": sorted(kv.smembers(lb.POSTED_KEY) or []),
            "invocations": lb.invocation_log(),
        }
    if request.args.get("tokens"):
        # Opt-in: one API call per token, so /debug stays fast by default. A
        # revoked token is otherwise invisible here — env presence says nothing
        # about validity, and it shows up only as 404s on that token's repos.
        payload["tokens"] = _token_health(required)
    return payload


def _token_health(names):
    """{env_var: "ok as <login>" | "INVALID" | "unset"} for each GitHub token."""
    import requests

    out = {}
    for name in sorted(n for n in names if n.startswith("GITHUB_TOKEN")):
        token = os.environ.get(name)
        if not token:
            out[name] = "unset"
            continue
        try:
            r = requests.get("https://api.github.com/user", timeout=10,
                             headers={"Authorization": f"token {token}"})
            out[name] = f"ok as {r.json().get('login')}" if r.ok else \
                f"INVALID (HTTP {r.status_code})"
        except Exception as e:
            out[name] = f"check failed: {e}"
    return out


def _run_leaderboard_cron():
    """Post last month's leaderboard (Vercel Cron hits this on the 1st).

    Guarded two ways: CRON_SECRET must match when it's set, and the post itself
    is idempotent per month, so an unauthenticated hit or a platform retry can
    at worst trigger a month that was already announced — which is a no-op.
    """
    if _init_error:
        return {"error": "app failed to initialize; see GET /"}, 500
    import leaderboard
    secret = os.environ.get("CRON_SECRET")
    authorized = not secret or request.headers.get("Authorization") == f"Bearer {secret}"
    # Recorded before the auth check, so a scheduler call that was rejected is
    # still visible rather than looking like it never happened.
    leaderboard.record_invocation(request.headers.get("User-Agent"), authorized)
    if not authorized:
        return {"error": "unauthorized"}, 401
    try:
        # ?dry=1 renders without posting, so the endpoint can be checked safely.
        dry = request.args.get("dry") in ("1", "true", "yes")
        return leaderboard.post_monthly(bolt_app.client, dry_run=dry,
                                        month=request.args.get("month"))
    except Exception:
        log.exception("leaderboard cron failed")
        return {"error": traceback.format_exc().splitlines()[-1]}, 500


@app.route("/", defaults={"subpath": ""}, methods=["GET", "POST"])
@app.route("/<path:subpath>", methods=["GET", "POST"])
def route(subpath):
    tail = "/" + subpath  # e.g. "/slack/events" or "/api/index/slack/events"

    if request.method == "POST" and tail.endswith("/slack/events"):
        if _init_error:
            return {"error": "app failed to initialize; see GET /"}, 500
        # Slack retries an event when our first response misses its 3s ack
        # deadline (common on serverless cold starts). That first invocation
        # still runs to completion and posts the reply, so ack retried event
        # deliveries without reprocessing — otherwise every slow cold start
        # posts a duplicate. Never skip url_verification (a setup handshake).
        if request.headers.get("X-Slack-Retry-Num"):
            body = request.get_json(silent=True) or {}
            if body.get("type") == "event_callback":
                log.info("Skipping Slack retry #%s (reason: %s)",
                         request.headers.get("X-Slack-Retry-Num"),
                         request.headers.get("X-Slack-Retry-Reason"))
                return "", 200
        resp = slack_request_handler.handle(request)
        if getattr(resp, "status_code", 200) < 400:
            dashboard.note_slack_event()
        return resp

    if tail.endswith("/api/dashboard"):
        if _init_error:
            return {"error": "app failed to initialize"}, 500
        try:
            resp = jsonify(dashboard.payload(bolt_app.client))
        except Exception:
            log.exception("dashboard payload failed")
            return {"error": "The dashboard data is unavailable right now. It retries in a few seconds."}, 503
        resp.headers["Cache-Control"] = "public, max-age=5"
        return resp

    asset = re.search(r"/assets/([A-Za-z0-9._-]+)$", tail)
    if asset and asset.group(1) in _ASSETS and asset.group(1) != "index.html":
        return send_from_directory(DASH_DIR, asset.group(1), max_age=3600)

    if tail.endswith("/cron/leaderboard"):
        return _run_leaderboard_cron()

    if tail.endswith("/debug"):
        return _debug_payload(tail)

    if _init_error:
        return f"<pre>init failed:\n\n{_init_error}</pre>", 500
    if tail in ("/", "/api/index", "/api/index/") and "index.html" in _ASSETS:
        resp = send_from_directory(DASH_DIR, "index.html", max_age=0)
        resp.headers["Cache-Control"] = "no-cache"
        return resp
    return "PR Raiser is running."
