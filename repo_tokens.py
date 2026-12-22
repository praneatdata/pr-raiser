"""
Repo → GitHub token OVERRIDES.

Usually you don't need an entry here: bot.token_env_names() picks up GITHUB_TOKEN
and every GITHUB_TOKEN_* env var, lists the org with each, and remembers which
token can see which repo (bot._discover_org). Granting access to more repos is
therefore just adding another token as a GH_TOKEN_* secret of this repo and deploying.

Add an entry only to force a specific token for a repo — e.g. when several tokens
can see it and you want a particular account to author the PR. Keys are
"owner/repo" or an owner-level wildcard "owner/*", in lowercase; an exact repo
entry beats the wildcard, and both beat discovery. Values are ENV VAR NAMES (not
tokens! — this repo was public), holding a token of an account with that access.

After adding an entry, add the token as this repo's secret GH_TOKEN_… (GITHUB_TOKEN_…
in .env for local use) and run the deploy workflow again.
"""
TOKEN_ENV_VARS = {
    "vmockinc/jobs-curation": "GITHUB_TOKEN_SAGNIK",
    "vmockinc/employer-api-relations": "GITHUB_TOKEN_SAGNIK",
    "vmockinc/cmc-placement-management": "GITHUB_TOKEN_SAGNIK",
    "vmockinc/ims-api-lst": "GITHUB_TOKEN_SAGNIK",
    "vmockinc/api-network-database": "GITHUB_TOKEN_SAGNIK",
    "vmockinc/dashboard-api-notifications": "GITHUB_TOKEN_SAGNIK",
    "vmockinc/jobs-api-notification": "GITHUB_TOKEN_SAGNIK",
    "vmockinc/cmc-calendar-management-system": "GITHUB_TOKEN_SAGNIK",
    "vmockinc/cmc-student-management": "GITHUB_TOKEN_SAGNIK",
    "vmockinc/cmc-student-view": "GITHUB_TOKEN_SAGNIK",
    "vmockinc/cmc-resume-management": "GITHUB_TOKEN_SAGNIK",
    "vmockinc/jobs-api-reporting": "GITHUB_TOKEN_SAGNIK",
    "vmockinc/cmc-community-user-management": "GITHUB_TOKEN_SAGNIK",
    "vmockinc/cmc-communications": "GITHUB_TOKEN_SAGNIK",
    "vmockinc/dashboard-api-survey": "GITHUB_TOKEN_SAGNIK",
    "vmockinc/jobs-api-campaigns": "GITHUB_TOKEN_SAGNIK",
    "vmockinc/cmc-community-configuration": "GITHUB_TOKEN_SAGNIK",
    "vmockinc/cmc-websockets-server": "GITHUB_TOKEN_SAGNIK",
    "vmockinc/jobs-api-es": "GITHUB_TOKEN_SAGNIK",
    "vmockinc/jobs-api-er": "GITHUB_TOKEN_SAGNIK",
    "vmockinc/employer-api-jobs": "GITHUB_TOKEN_SAGNIK",
    "vmockinc/cmc-notes": "GITHUB_TOKEN_SAGNIK",
    "vmockinc/cmc-accounts-data-sync": "GITHUB_TOKEN_SAGNIK",
    "vmockinc/jobs-api-am": "GITHUB_TOKEN_SAGNIK",
    "vmockinc/cmc-student-analytics": "GITHUB_TOKEN_SAGNIK",
    "vmockinc/jobs-api-accounts": "GITHUB_TOKEN_SAGNIK",
    "vmockinc/jobs-api-survey": "GITHUB_TOKEN_SAGNIK",
    "vmockinc/jobs-api-students": "GITHUB_TOKEN_SAGNIK",
    "vmockinc/cmc-webhook-server": "GITHUB_TOKEN_SAGNIK",
    "vmockinc/employer-api-applications": "GITHUB_TOKEN_SAGNIK",
    "vmockinc/jobs-api-newsletter": "GITHUB_TOKEN_SAGNIK",
    "vmockinc/ims-api-schedules": "GITHUB_TOKEN_SAGNIK",
    "vmockinc/jobs-api-analytics": "GITHUB_TOKEN_SAGNIK",
    "vmockinc/jobs-api-communications": "GITHUB_TOKEN_SAGNIK",
    "vmockinc/jobs-api-tracking": "GITHUB_TOKEN_SAGNIK",
    "vmockinc/jobs-api-community-config": "GITHUB_TOKEN_SAGNIK",
    "vmockinc/jobs-ui": "GITHUB_TOKEN_SUHAIL",
}
