"""Campaign parsing, client filter, and isolated sync errors."""

from __future__ import annotations

from datetime import date
from pathlib import Path

from config import Settings
from db.campaign_repository import load_client_campaigns, load_sync_state
from db.database import get_connection, initialize_database
from meta.campaigns import (
    ADS_READ_MISSING,
    format_budget,
    is_taol_ad_account,
    parse_results,
    summarize_budget,
)
from sync.campaigns import sync_campaigns
from sync.orchestrator import SyncStats, _sync_campaigns_safe


def _settings(tmp_path: Path) -> Settings:
    return Settings(
        app_env="test",
        app_debug=False,
        database_path=tmp_path / "campaigns.db",
        meta_graph_api_version="v25.0",
        meta_app_id="",
        meta_app_secret="",
        meta_user_access_token="user-token",
        meta_page_id="page-own",
        meta_page_access_token="page-token",
        meta_instagram_business_account_id="ig-own",
        sync_page_size=25,
        discovery_media_page_size=25,
        request_timeout_seconds=5,
    )


class FakeMeta:
    def __init__(self, *, granted: bool, accounts=None, campaigns=None, adsets=None, insights=None):
        self.granted = granted
        self.accounts = accounts or []
        self.campaigns = campaigns or []
        self.adsets = adsets or []
        self.insights = insights or []

    def get_json(self, endpoint, **kwargs):
        if endpoint == "me/permissions":
            status = "granted" if self.granted else "declined"
            return {"data": [{"permission": "ads_read", "status": status}, {"permission": "pages_show_list", "status": "granted"}]}
        raise AssertionError(endpoint)

    def get_paginated(self, endpoint, **kwargs):
        if endpoint == "me/adaccounts":
            return self.accounts
        number = endpoint.split("/")[0].removeprefix("act_")
        owned = [item for item in self.accounts if str(item.get("account_id") or item.get("id") or "").removeprefix("act_") == number]
        if not owned and self.accounts:
            return []
        if endpoint.endswith("/campaigns"):
            return self.campaigns if owned or not self.accounts else []
        if endpoint.endswith("/adsets"):
            return self.adsets if owned or not self.accounts else []
        if endpoint.endswith("/insights"):
            return self.insights if owned or not self.accounts else []
        raise AssertionError(endpoint)


def test_missing_metrics_and_budgets_are_not_zero() -> None:
    budget = summarize_budget({"name": "Zonder budget"}, [])
    assert budget["budget_amount"] is None
    assert format_budget(**budget, currency="EUR") == "—"

    mixed = summarize_budget(
        {},
        [
            {"daily_budget": "1500"},
            {"lifetime_budget": "8000"},
        ],
    )
    assert mixed["budget_level"] == "advertentieset"
    assert mixed["budget_kind"] == "gemengd"
    assert mixed["budget_amount"] is None
    assert mixed["budget_daily"] == 15.0
    assert mixed["budget_lifetime"] == 80.0

    campaign_level = summarize_budget(
        {"daily_budget": "2500"},
        [{"daily_budget": "99900"}],
    )
    assert campaign_level["budget_level"] == "campagne"
    assert campaign_level["budget_amount"] == 25.0

    assert parse_results(None) == (None, None)
    assert parse_results([{"indicator": "actions:link_click", "values": [{"value": "4"}]}]) == (
        4,
        "Linkklikken",
    )


def test_other_clients_are_excluded() -> None:
    assert is_taol_ad_account("act_261262591878559") is True
    assert is_taol_ad_account("320154941918442") is True
    assert is_taol_ad_account("act_642579162525699") is False


def test_sync_stores_client_campaign_and_leaves_gaps_empty(tmp_path: Path, monkeypatch) -> None:
    settings = _settings(tmp_path)
    monkeypatch.setattr("sync.campaigns.get_settings", lambda: settings)
    monkeypatch.setattr("db.database.get_settings", lambda: settings)
    monkeypatch.setattr("db.durable_sqlite.restore_if_configured", lambda path: None)
    client = FakeMeta(
        granted=True,
        accounts=[
            {"id": "act_261262591878559", "account_id": "261262591878559", "name": "The Art of Living - Online", "currency": "EUR"},
            {"id": "act_999", "account_id": "999", "name": "Andere klant", "currency": "EUR"},
        ],
        campaigns=[
            {
                "id": "c1",
                "name": "Voorjaar",
                "effective_status": "ACTIVE",
                "objective": "OUTCOME_TRAFFIC",
                "daily_budget": "2000",
            },
        ],
        adsets=[
            {"campaign_id": "c1", "promoted_object": {"page_id": "page-own"}},
            {"campaign_id": "c2", "promoted_object": {"page_id": "page-other"}, "daily_budget": "500"},
        ],
        insights=[
            {
                "campaign_id": "c1",
                "spend": "12.50",
                "reach": "100",
                "impressions": "0",
                "clicks": "3",
                "results": [{"indicator": "actions:link_click", "values": [{"value": "3"}]}],
            }
        ],
    )
    result = sync_campaigns(client, periods=[(date(2026, 12, 4), date(2026, 12, 10))])
    assert result.error is None
    assert result.campaign_count == 1
    with get_connection() as conn:
        rows = load_client_campaigns(conn, period_start="2026-12-04", period_end="2026-12-10")
    assert [row.name for row in rows] == ["Voorjaar"]
    assert rows[0].spend == 12.5
    assert rows[0].impressions == 0
    assert rows[0].reach == 100
    assert rows[0].result_value == 3
    assert rows[0].budget_level == "campagne"
    assert rows[0].budget_amount == 20.0


def test_missing_ads_read_does_not_raise(tmp_path: Path, monkeypatch) -> None:
    settings = _settings(tmp_path)
    monkeypatch.setattr("sync.campaigns.get_settings", lambda: settings)
    monkeypatch.setattr("db.database.get_settings", lambda: settings)
    monkeypatch.setattr("db.durable_sqlite.restore_if_configured", lambda path: None)
    result = sync_campaigns(FakeMeta(granted=False), periods=[(date(2026, 12, 1), date(2026, 12, 10))])
    assert result.campaign_count == 0
    assert result.error == ADS_READ_MISSING
    with get_connection() as conn:
        state = load_sync_state(conn)
        rows = load_client_campaigns(conn, period_start="2026-12-01", period_end="2026-12-10")
    assert state.error_message == ADS_READ_MISSING
    assert rows == []


def test_campaign_failure_does_not_break_content_stats(monkeypatch) -> None:
    def _boom(client, periods=None):
        raise RuntimeError("marketing api down")

    monkeypatch.setattr("sync.campaigns.sync_campaigns", _boom)
    stats = SyncStats(instagram_posts_added=2)
    _sync_campaigns_safe(object(), stats)
    assert stats.instagram_posts_added == 2
    assert stats.errors == []
    assert "marketing api down" in (stats.campaigns_error or "")


def test_database_initializes_campaign_tables(tmp_path: Path, monkeypatch) -> None:
    settings = _settings(tmp_path)
    monkeypatch.setattr("db.database.get_settings", lambda: settings)
    monkeypatch.setattr("db.durable_sqlite.restore_if_configured", lambda path: None)
    initialize_database(settings.database_path)
    with get_connection() as conn:
        tables = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            ).fetchall()
        }
    assert "ad_campaign_snapshots" in tables
    assert "posts" in tables
