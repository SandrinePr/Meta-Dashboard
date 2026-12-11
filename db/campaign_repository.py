"""Stored Marketing API campaign snapshots."""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone


@dataclass(frozen=True, slots=True)
class CampaignSnapshot:
    campaign_id: str
    ad_account_name: str | None
    name: str
    status: str | None
    objective: str | None
    currency: str | None
    budget_level: str | None
    budget_kind: str | None
    budget_amount: float | None
    budget_daily: float | None
    budget_lifetime: float | None
    spend: float | None
    reach: int | None
    impressions: int | None
    clicks: int | None
    result_value: int | None
    result_label: str | None
    period_start: str
    period_end: str
    synced_at: str


@dataclass(frozen=True, slots=True)
class CampaignSyncState:
    synced_at: str | None
    error_message: str | None
    attribution_note: str | None


def _opt_float(value: object) -> float | None:
    if value is None:
        return None
    return float(value)


def _opt_int(value: object) -> int | None:
    if value is None:
        return None
    return int(value)


def replace_period_snapshots(
    conn: sqlite3.Connection,
    *,
    period_start: str,
    period_end: str,
    rows: list[dict],
    synced_at: str,
) -> None:
    conn.execute(
        """
        DELETE FROM ad_campaign_snapshots
        WHERE period_start = ? AND period_end = ?
        """,
        (period_start, period_end),
    )
    for row in rows:
        conn.execute(
            """
            INSERT INTO ad_campaign_snapshots (
                campaign_id, ad_account_id, ad_account_name, name, status, objective, currency,
                budget_level, budget_kind, budget_amount, budget_daily, budget_lifetime,
                period_start, period_end, spend, reach, impressions, clicks,
                result_value, result_label, matches_client, synced_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                row["campaign_id"],
                row["ad_account_id"],
                row.get("ad_account_name"),
                row.get("name"),
                row.get("status"),
                row.get("objective"),
                row.get("currency"),
                row.get("budget_level"),
                row.get("budget_kind"),
                row.get("budget_amount"),
                row.get("budget_daily"),
                row.get("budget_lifetime"),
                period_start,
                period_end,
                row.get("spend"),
                row.get("reach"),
                row.get("impressions"),
                row.get("clicks"),
                row.get("result_value"),
                row.get("result_label"),
                1 if row.get("matches_client") else 0,
                synced_at,
            ),
        )


def save_sync_state(
    conn: sqlite3.Connection,
    *,
    synced_at: str,
    error_message: str | None,
    attribution_note: str | None,
) -> None:
    conn.execute(
        """
        INSERT INTO ad_sync_state (id, synced_at, error_message, attribution_note)
        VALUES (1, ?, ?, ?)
        ON CONFLICT(id) DO UPDATE SET
            synced_at = excluded.synced_at,
            error_message = excluded.error_message,
            attribution_note = excluded.attribution_note
        """,
        (synced_at, error_message, attribution_note),
    )


def load_sync_state(conn: sqlite3.Connection) -> CampaignSyncState:
    row = conn.execute(
        "SELECT synced_at, error_message, attribution_note FROM ad_sync_state WHERE id = 1"
    ).fetchone()
    if row is None:
        return CampaignSyncState(None, None, None)
    return CampaignSyncState(row["synced_at"], row["error_message"], row["attribution_note"])


def load_client_campaigns(
    conn: sqlite3.Connection,
    *,
    period_start: str,
    period_end: str,
) -> list[CampaignSnapshot]:
    rows = conn.execute(
        """
        SELECT campaign_id, ad_account_name, name, status, objective, currency,
               budget_level, budget_kind, budget_amount, budget_daily, budget_lifetime,
               spend, reach, impressions, clicks, result_value, result_label,
               period_start, period_end, synced_at
        FROM ad_campaign_snapshots
        WHERE period_start = ? AND period_end = ? AND matches_client = 1
        ORDER BY name COLLATE NOCASE
        """,
        (period_start, period_end),
    ).fetchall()
    return [
        CampaignSnapshot(
            campaign_id=row["campaign_id"],
            ad_account_name=row["ad_account_name"],
            name=row["name"] or "—",
            status=row["status"],
            objective=row["objective"],
            currency=row["currency"],
            budget_level=row["budget_level"],
            budget_kind=row["budget_kind"],
            budget_amount=_opt_float(row["budget_amount"]),
            budget_daily=_opt_float(row["budget_daily"]),
            budget_lifetime=_opt_float(row["budget_lifetime"]),
            spend=_opt_float(row["spend"]),
            reach=_opt_int(row["reach"]),
            impressions=_opt_int(row["impressions"]),
            clicks=_opt_int(row["clicks"]),
            result_value=_opt_int(row["result_value"]),
            result_label=row["result_label"],
            period_start=row["period_start"],
            period_end=row["period_end"],
            synced_at=row["synced_at"],
        )
        for row in rows
    ]


def utc_now_iso() -> str:
    return datetime.now(tz=timezone.utc).replace(microsecond=0).isoformat()
