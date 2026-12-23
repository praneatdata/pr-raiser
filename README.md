# PR Raiser

A Slack bot that opens GitHub pull requests from Slack and then keeps you posted
as they build and deploy.

Paste a GitHub **compare link** in a channel the bot is in and it opens the PR
for you. Or use `/pr` for a guided form. Its reply is a **live card** that updates
itself through checks, approval, merge, UAT, Staging and Live, and it tags you in
**#code-builds** when the pipeline builds and deploys the PR, so you don't have to
watch the channel. At the start of each month it posts a leaderboard of who
raised the most PRs.

```
you:       https://github.com/vmockinc/resume-ui/compare/uat...my-feature
pr-raiser: PR #482  Fix score tooltip on Safari
           resume-ui  my-feature into uat
           ✅ Checks passed
           ✅ Approved by teammate
           ✅ Merged by teammate today at 14:02
           ⏳ Deploying to UAT
           [ Follow ]  [ Open in GitHub ]
   …later, in #code-builds:
pr-raiser: @you your PR #482 — ✅ Deployed on UAT
```

---

## What it does

| | |
|---|---|
| **Opens PRs from a link** | Any `github.com/<owner>/<repo>/compare/<base>...<head>` link posted in a channel becomes a PR. Several links in one message → one PR each. |
| **Live PR card** | One message per PR that edits itself as things happen: checks (and which failed), approvals still missing, conflicts, the merge, then UAT, or Staging and Live, including a release waiting for approval. **Follow** does what `/track` does in one click. |
| **Cross-fork PRs** | `forkowner:branch` and `forkowner:repo:branch` heads work. |
| **Smart titles** | A single-commit PR is titled after that commit's subject (like GitHub does); multi-commit PRs fall back to `head-owner:head → base`. |
| **Approver DMs** | @mention teammates and each gets a DM with the PR link and who asked. |
| **Deploy tracking** | Tags you in-thread in #code-builds on ✅ Deployed on UAT / Staging / Live and ❌ Build failed, whichever build carries your PR. UAT is only announced once its services really run the new version. |
| **Stuck releases** | `/track` on its own lists every release that waits for approval to go Live, when it expires, and the ones that didn't make it, with their PRs. Followers get a reminder the working day before a release expires, and hear when one was rejected or ran out of time. |
| **Handing over to a tester** | **Add tester** on a card names who tests the PR and what to look at. After each deploy the bot asks them, with **Works** and **Broken** buttons, and passes the answer on to the PR's followers and the card. |
| **Deploy notes** | Attach a message ("run the SSO regression once this is live") delivered to a teammate when the PR reaches each stage. |
| **Monthly leaderboard** | Posted automatically on the 1st: who raised how many PRs last month, plus all-time totals. |
| **Multi-token GitHub access** | Uses several GitHub accounts' tokens and figures out which one can see which repo. |

---

## Commands

### Paste a compare link (no command needed)

```
https://github.com/vmockinc/resume-ui/compare/uat...my-feature
https://github.com/vmockinc/resume-ui/compare/uat...my-feature | Custom title | Custom body
```

@mention anyone in the message to DM them for approval. Multiple compare links
in one message open one PR each, sharing the same title/body.

### `/pr` — open a PR without a compare link

```
/pr                                          → opens the guided form
/pr owner/repo base head
/pr owner/repo base...head                   → compare style
/pr owner/repo base forkowner:branch         → cross-fork PR
/pr owner/repo base head @teammate           → also DM them to approve
/pr owner/repo base head | Title | Body
/pr owner/repo base head @teammate | Title | Body | Message on deploy
```

The bare `/pr` form has: a type-ahead **Repo** picker (searches the org, and
accepts any `owner/repo` you type), **Base**, **Head**, optional **Title** and
**Body**, a native **Request approval from** people picker, and a **Message on
deploy** field.

### `/track` — follow a PR the bot didn't open

```
/track https://github.com/vmockinc/resume-ui/pull/1234
/track owner/repo 1234
/track <pr-link> @teammate
/track <pr-link> @teammate | run the SSO regression once this is live
/track checkout-v2
/track
```

You (and anyone you @mention) get tagged in #code-builds as that PR builds and
deploys. Tracking is stored in a KV store keyed by `owner/repo#number`, so it
needs no write access to the repo.

`/track` **with a branch name** shows how far a change is in every repo it touches: "Live in
2 of 4 repos", and for each of the others whether it waits for approval, failed, isn't
merged or was never raised for Live. It finds every PR of the last two weeks whose branch
has that name, with or without `-uat` or `-master`, no matter who raised it. Only you see it.

`/track` **on its own** lists what is stuck on the way to Live: releases waiting for
approval, soonest to expire first, ones whose updates stopped half-way, and the ones that
didn't get there. Only you see it.

---

## Recent features

Newest first.

- **PRs from Claude Code** (Dec 2026) — type `/pr connect` once, then ask Claude to raise the
  PR. It writes the title and a description for the reviewers.
- **One change, several repos** (Dec 2026) — `/track <branch name>` shows how far it is in
  each repo, and the cards of its PRs say "Live in 2 of 4 repos" and which are missing.
- **Raise master PR** (Dec 2026) — a button on the card of a PR that was merged into `uat`.
  It finds the branch for Live and opens the `/pr` form filled in. See
  [From UAT to Live](#from-uat-to-live).
- **From Staging to Live** (Dec 2026) — `/track` on its own lists what is stuck, and
  followers hear before a release expires and why one didn't go Live. "Deployed on Live"
  also reaches PRs that went out with a later build than their own; nearly half do.
- **Handing over to a tester** (Dec 2026) — name the tester once on the card instead of
  tagging them by hand under every build. See [Testers](#testers).
- **Live PR card** (Dec 2026) — the reply to a compare link, `/pr` or the form is one
  message per PR that keeps itself up to date until the PR is on UAT or Live. See
  [The live card](#the-live-card).
- **Deploy status you can trust** (Dec 2026) — the pipeline calls UAT done when it hands
  the new version to the cluster, often minutes before the services have switched over.
  "Deployed on UAT" now waits for them, and says so when one fails to update or is rolled
  back. A build that failed before it got to the code says that too.
- **One-round-trip `/track`** (Aug 2026) — `/track` now does a single KV write
  and no GitHub read at all, so it comfortably beats Slack's 3-second command
  deadline.
- **Clearer access errors + token health** — a GitHub 404 on a private repo now
  says the token may be missing access or expired instead of looking like a typo.
  `GET /debug?tokens=1` reports each GitHub token as `ok as <login>` / `INVALID`
  / `unset`.
- **Leaderboard dry run** — `GET /cron/leaderboard?dry=1` renders the message
  without posting or consuming the month; `&month=YYYY-MM` previews a specific
  month.
- **Monthly PR leaderboard** — posted to the raising channel on the 1st at 04:00
  UTC by a timer on the server. Counts are incremented as PRs are opened (no history
  scan), bucketed in IST, and seeded with a frozen pre-counter baseline so
  all-time totals didn't restart at zero. Idempotent — a retry can't double-post.
- **Commit-derived PR titles** — a compare holding exactly one real commit is
  titled after that commit. Merge commits don't count, so `feature + "Merge
  branch 'master'"` still counts as a one-commit PR.
- **Branch-aware deploy tagging** — only PRs targeting the branch the pipeline
  actually deployed are tagged, so a master build no longer re-tags the author of
  the original UAT PR.
- **Race-safe build notifications** — each build status is claimed atomically
  (Redis `SADD`) before posting, because CodePipeline edits its message and Slack
  retries, so invocations overlap. Failed posts release the claim for a retry.
- **Correct PR for a deploy commit** — a commit can belong to several PRs; the
  bot picks the one it actually merged, not the first GitHub lists.
- **Multiple compare links per message** — one PR per *distinct* target (Slack's
  `<url|label>` wrapping used to double-match the same link).
- **Automatic repo → token discovery** — the org is listed with every configured
  `GITHUB_TOKEN_*` and the results are remembered, so granting access to more
  repos is just setting one more env var. `repo_tokens.py` is now only for
  overrides.
- **KV-backed watchers** — watcher state moved out of hidden PR-body markers into
  the KV store, so `/track` works on PRs the bot has no push access to. Body
  markers still work as a fallback when no KV is configured.
- **Per-teammate deploy messages** — `| Message` on `/pr` and `/track`, and the
  *Message on deploy* form field.
- **`/track`** — follow any PR's build and deploy progress.
- **Guided `/pr` form** — combined repo dropdown + free text in one
  `external_select`, native approver picker, `vmockinc/` pre-filled.
- **Build/deploy notifications** — including handling CodePipeline's edit-one-
  message-as-it-runs behavior, and treating `prod-us` (not `prod-uk`) as "Live".
- **Custom title and body** via `| Title | Body`.
- **Approver DMs** naming who requested the review.

---

## The live card

| Line | Says, for example |
|---|---|
| Checks | Checks running (2 of 5 done) · 2 checks failed: lint, test (required) |
| Approval | Waiting for 2 approvals · Approved by ann, 1 more needed · Changes requested by bo |
| Merge | Has conflicts with `uat` · Needs the latest `master` before it can merge · Ready to merge · Merged by ann today at 14:02 |
| UAT | Building for UAT · Deploying to UAT · Deployed on UAT today at 14:20 · Deploy to UAT failed · Not on UAT: updating `widgets-api` failed and was rolled back · Build failed: the build server couldn't install its runtimes, before it got to the code |
| Staging, Live | Deployed on Staging · Queued for Live behind an earlier release · Waiting for approval to go Live · Going Live: UK is done, US is next · Live today at 15:10 · Not Live: nobody approved the release within 7 days |

- **GitHub** is polled with the bot's own tokens, one GraphQL call per token: every 15 s
  while a PR is new or just changed, then every 1, 5 and 30 minutes as it goes quiet.
  Checks are watched for up to 45 minutes after the merge, because some finish late.
- **Builds** come from BuildBot's messages, matched on the merge commit. If a newer merge
  takes over the pipeline, its deploy counts for this PR once GitHub confirms that it
  contains the merge commit. After a restart the bot re-reads the last day of
  #code-builds, so nothing is missed.
- **Followers are tagged** in #code-builds when the PR gets somewhere, once per step,
  whichever build carries it. For a PR with a card they also hear when a release didn't go
  Live, and one working day before an approval runs out (CodePipeline allows 7 days).
- **UAT** counts once the repo's services there have switched over: Flux says in
  #code-builds when each one starts, finishes or fails. A service belongs to the repo it
  is named after (`widgets-api` → `widgets`), or else to the only repo deploying at that
  moment. A service known from an earlier deploy gets 2 minutes to start, and one that
  never reports back is let go after 30.
- **Add tester** stays on the card after the deploy; the tester is then asked right away.
  A PR into a branch that isn't deployed, such as `dev`, has no **Follow** and **Add tester**.
- A card stops updating once the PR is deployed or closed, 15 days after a merge, or
  after 30 days without a change. Edits don't notify anyone; the tags in #code-builds do.
- Cards need the Postgres store and a long-lived server (`PR_RAISER_ACK_FIRST=1`, or
  Socket Mode). Without those, or where the bot can't post, the reply is one plain line.

### Testers

1. **Add tester** opens a form: who tests the PR (up to five people) and, if you like,
   what they should look at. It is filled in with whoever you picked last in that repo.
2. When the PR reaches UAT, Staging or Live, the tag in #code-builds asks them to test it
   and carries two buttons. **Broken** asks what is wrong before passing it on.
3. The answer replaces the buttons, tags the PR's followers and whoever added the tester,
   and shows on the card. It can be changed later ("It works now").

Testers are only tagged in #code-builds, so they need to be in that channel.

---

### PRs from Claude Code

`/pr connect` answers with a command to run once in a terminal. From then on you can ask
Claude Code things like "push this and raise a PR to uat" or "how far is checkout-v2?".
Claude writes the title and the description, the PR counts as yours, and its card appears in
the channel. Testers are added on the card, as for any PR.

The key in that command is yours alone. `/pr connect` replaces it, `/pr disconnect` turns it
off, and it stops working when your Slack account is deactivated. It is good for the org's
repositories only, and for 40 PRs an hour.

### One change, several repos

When PRs in other repos have a branch of the same name, the card gets a line like "This
change is Live in 2 of 4 repos, not yet in shop-ui and shop-api". It is looked up every 10
minutes, every 2 for new PRs, and the card keeps updating until the other repos are there
too. Names that say little, such as `fixes` or `feat/new`, are not matched across repos.

### From UAT to Live

Once a PR is merged into `uat`, its card has a **Raise master PR** button. So does the
message that a tester found it working on UAT. The button opens the `/pr` form with

- the base branch the repo's latest PRs for Live used (`master`, `prod`, ...),
- the branch named like the UAT one: `widgets-master` or `widgets` for `widgets-uat`, in the
  same fork. In repos that merge `uat` itself it is `uat`; when nothing fits, it asks,
- the UAT PR's title, with "(uat)" changed to "(master)".

The new PR's card is posted next to the first one. Followers and testers of the UAT PR come
along. The UAT card then links to the new PR and drops the button, also when the PR for
Live was raised with a compare link or `/pr`.

## How it works

```
Slack ──▶ /slack/events ──▶ api/index.py (Flask under gunicorn)
                                 │
                                 ├─▶ bot.py       compare links, /pr, /track, modal
                                 ├─▶ cards.py     the live PR cards: GitHub polling, build messages, edits
                                 ├─▶ handoff.py   testers: who is asked after a deploy, and the answer
                                 ├─▶ mcp_server.py  /mcp: Claude raises PRs, and asks how far a change is
                                 ├─▶ changes.py   one change in several repos: how far is each?
                                 ├─▶ promote.py   from UAT to Live: finds the branch, links the two PRs
                                 ├─▶ releases.py  what is stuck between Staging and Live (/track alone)
                                 ├─▶ rollouts.py  have the services on UAT switched over?
                                 ├─▶ kv.py        Postgres (DATABASE_URL) — watchers, dedup, tallies
                                 ├─▶ events.py    pipeline history (raised, build and deploy stages)
                                 ├─▶ dashboard.py public dashboard data: names and counts only
                                 └─▶ leaderboard.py  monthly post (server timer → /cron/leaderboard)
```

| File | Purpose |
|---|---|
| [bot.py](bot.py) | All bot logic, host-agnostic — parsing, GitHub calls, Slack handlers. |
| [cards.py](cards.py) | The live PR card: what it says, and the background thread that keeps it current. |
| [handoff.py](handoff.py) | Testers: the form, the request under a deploy, and the answer. |
| [mcp_server.py](mcp_server.py) | PRs from Claude Code: the keys of `/pr connect`, and an MCP server at `/mcp`. |
| [changes.py](changes.py) | `/track <branch>` and the line on the cards about the same change in other repos. |
| [promote.py](promote.py) | "Raise master PR": which branch and PR go with a UAT PR, and linking their cards. |
| [releases.py](releases.py) | The list behind `/track` on its own: releases waiting for approval or not Live. |
| [rollouts.py](rollouts.py) | When the services on UAT have switched over, from Flux's messages. |
| [api/index.py](api/index.py) | HTTP entry point: Slack's events, the dashboard, `/debug` and `/cron/leaderboard`. |
| [socket_mode.py](socket_mode.py) | Socket Mode entry point for local dev / Docker (no public URL needed). |
| [kv.py](kv.py) | The store: small hashes and sets in Postgres. |
| [leaderboard.py](leaderboard.py) | Monthly leaderboard message + idempotent posting. |
| [repo_tokens.py](repo_tokens.py) | Repo → GitHub token env-var **overrides** (values are env var *names*, never tokens). |
| [approvers.py](approvers.py) | Repo → Slack member IDs to ping for approval. |
| [manifest.yaml](manifest.yaml) | Slack app manifest (scopes, commands, event subscriptions). |

**KV keys**

| Key | Type | Holds |
|---|---|---|
| `prwatch:<owner>/<repo>#<n>` | hash | `slack_uid → deploy note` (watchers) |
| `prnotif:<owner>/<repo>#<n>` | set | build statuses already reported (dedup / claims) |
| `prtest:<owner>/<repo>#<n>` | hash | testers, who added them, what to look at, and each deploy's request and answer (90 days) |
| `prtesters:<slack uid>` | hash | `repo → testers` that person picked last |
| `prlb:YYYY-MM` | hash | PRs opened that month, per user |
| `prlb:total` | hash | PRs opened all time, per user |
| `prlb:posted` | set | months already announced |
| `prcards` | hash | `build_channel`: where BuildBot posts, learned from its messages |

Postgres also has `pr_events` (pipeline history for the dashboard) and `pr_cards` (one
row per live card, written only when the card changes).

---

## Setup

1. Create the Slack app from [manifest.yaml](manifest.yaml) and install it to the
   workspace. Invite the bot to the channel where compare links are pasted and to
   **#code-builds**.
2. Copy `.env.example` to `.env` and fill in:

   | Variable | Needed for |
   |---|---|
   | `SLACK_BOT_TOKEN` | always |
   | `SLACK_SIGNING_SECRET` | HTTP mode (production) |
   | `SLACK_APP_TOKEN` | Socket Mode only |
   | `GITHUB_TOKEN` | always — classic PAT, `repo` scope |
   | `GITHUB_TOKEN_*` | extra accounts' tokens for repos the default can't reach |
   | `DATABASE_URL` | Postgres: `/track`, the leaderboard, live cards and the dashboard |
   | `CRON_SECRET` | authenticates the leaderboard cron endpoint |
   | `LEADERBOARD_CHANNEL` | optional leaderboard channel override |

3. Add approvers in [approvers.py](approvers.py) if you want automatic review
   pings per repo.

Without a database everything still works — `/track` falls back to writing
hidden markers into the PR body, which requires push access to that repo.

## Running

**Production (https://pr-raiser.vmock.fun).** `.github/workflows/deploy.yml` runs the
tests on every push and pull request; a push to `main` then deploys to our server, which
builds that commit itself and runs `api/index.py` under gunicorn. Its env comes from this
repo's Actions secrets, named as in `.env.example` except `GITHUB_TOKEN*`, stored as
`GH_TOKEN*` because GitHub reserves the `GITHUB_` prefix. After changing a secret, run
the workflow again (Actions → deploy → Run workflow).

Vercel is no longer used. `vercel.json` is only there to stop it from deploying pushes,
and can go once the old Vercel project is deleted.

**Local / Docker (Socket Mode).**

```sh
pip install -r requirements.txt
python socket_mode.py
# or
docker build -t pr-raiser . && docker run --env-file .env pr-raiser
```

**Tests.**

```sh
pip install -r requirements-dev.txt
pytest
```

## Health checks

| Endpoint | What it tells you |
|---|---|
| `GET /` | "PR Raiser is running." (or the init traceback) |
| `GET /debug` | commit, Python version, which env vars are set, whether KV is configured, init status, and whether the live cards' loop is running |
| `GET /debug?tokens=1` | validity of every GitHub token (one API call each) |
| `GET /cron/leaderboard?dry=1` | renders next post without sending it |

## Notes

- The corporate TLS proxy re-signs certificates without an Authority Key
  Identifier, which Python 3.13+ rejects; `bot.build_app()` keeps full
  verification but clears `VERIFY_X509_STRICT`. The Docker image trusts
  `vmock-ca.crt` for the same reason.
- Slack retries an event when the first response misses its 3s ack deadline
  (common on cold starts). `api/index.py` acks retries without reprocessing, since
  the first invocation still runs to completion.
