"""Store selection and the dashboard without Postgres (no database needed)."""
import json
from types import SimpleNamespace

import dashboard
import kv


def test_backend_selection(monkeypatch):
    assert kv.backend() is None and not kv.kv_available()
    monkeypatch.setenv("KV_REST_API_URL", "https://example.invalid")
    monkeypatch.setenv("KV_REST_API_TOKEN", "t")
    assert kv.backend() == "upstash"
    monkeypatch.setenv("DATABASE_URL", "postgresql://u:p@example.invalid/db")
    assert kv.backend() == "postgres"                     # Postgres wins by default
    monkeypatch.setenv("PR_RAISER_STORE", "upstash")
    assert kv.backend() == "upstash"
    monkeypatch.setenv("PR_RAISER_STORE", "postgres")
    monkeypatch.delenv("DATABASE_URL")
    assert kv.backend() is None                           # asked for, not configured


def test_dashboard_without_a_store_still_ranks_the_history(monkeypatch):
    monkeypatch.setattr(dashboard.requests, "get", lambda *a, **k: SimpleNamespace(ok=True))
    dashboard._names.clear()
    p = dashboard.compute(None)
    assert p["pipeline"] == {"available": False, "window_days": dashboard.WINDOW_DAYS}
    assert p["ranking"]["all_time"] and p["ranking"]["all_time_total"] > 0
    assert all(r["name"].startswith("Teammate ") for r in p["ranking"]["all_time"])
    assert "U08V0KSE092" not in json.dumps(p)
