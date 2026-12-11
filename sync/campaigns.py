"""Read-only campaign sync. Failures stay inside this module."""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from config import get_settings
from db.campaign_repository import (
    load_sync_state,
    replace_period_snapshots,
    save_sync_state,
    utc_now_iso,
)
from db.database import get_connection, initialize_database
from meta.campaigns import (
    ADS_READ_MISSING,
    is_taol_ad_account,
    metric_float,
    metric_int,
    parse_results,
    summarize_budget,
)
from meta.client import MetaClient, MetaClientError, MetaRequestError

logger = logging.getLogger(__name__)

AMSTERDAM = ZoneInfo("Europe/Amsterdam")
INSIGHT_FIELDS = "campaign_id,spend,reach,impressions,clicks,results"
INSIGHT_FIELDS_FALLBACK = "campaign_id,spend,reach,impressions,clicks"
CAMPAIGN_FIELDS = "id,name,effective_status,objective,daily_budget,lifetime_budget"
ADSET_FIELDS = "campaign_id,daily_budget,lifetime_budget,promoted_object"


@dataclass(slots=True)
class CampaignSyncResult:
    campaign_count: int = 0
    error: str | None = None
    synced_at: str | None = None


def _subtract_months(value: date, months: int) -> date:
    """Match the comparison page: same calendar day, clamped to the month."""
    import calendar

    month_index = value.month - 1 - months
    year = value.year + month_index // 12
    month = month_index % 12 + 1
    last_day = calendar.monthrange(year, month)[1]
    return date(year, month, min(value.day, last_day))


def preset_periods(today: date | None = None) -> list[tuple[date, date]]:
    """Same windows as the comparison page: 7 days, 30 days, 3 months."""
    current = today or datetime.now(tz=AMSTERDAM).date()
    return [
        (current - timedelta(days=6), current),
        (current - timedelta(days=29), current),
        (_subtract_months(current, 3), current),
    ]


def _has_ads_read(client: MetaClient) -> bool:
    payload = client.get_json("me/permissions", use_page_token=False)
    for item in payload.get("data") or []:
        if not isinstance(item, dict):
            continue
        if item.get("permission") == "ads_read" and item.get("status") == "granted":
            return True
    return False


def _insights_for_period(
    client: MetaClient,
    ad_account_id: str,
    start: date,
    end: date,
) -> tuple[dict[str, dict], str | None]:
    time_range = json.dumps({"since": start.isoformat(), "until": end.isoformat()})
    params = {
        "level": "campaign",
        "fields": INSIGHT_FIELDS,
        "time_range": time_range,
        "use_account_attribution_setting": "true",
        "limit": 200,
    }
    note = "Attributie volgt de instelling van het advertentieaccount."
    try:
        rows = client.get_paginated(
            f"{ad_account_id}/insights",
            params=params,
            use_page_token=False,
            max_items=500,
        )
        return _index_insights(rows), note
    except MetaRequestError as exc:
        message = str(exc).lower()
        if "attribution" in message or "results" in message or exc.error_code == 100:
            logger.info("Campagne-insights zonder extra velden: %s", exc)
            fallback = dict(params)
            fallback.pop("use_account_attribution_setting", None)
            fallback["fields"] = INSIGHT_FIELDS_FALLBACK
            rows = client.get_paginated(
                f"{ad_account_id}/insights",
                params=fallback,
                use_page_token=False,
                max_items=500,
            )
            return (
                _index_insights(rows),
                "Resultaten of account-attributie zijn niet beschikbaar; "
                "uitgaven, bereik, impressies en klikken gebruiken de API-standaard.",
            )
        raise


def _index_insights(rows: list[dict]) -> dict[str, dict]:
    indexed: dict[str, dict] = {}
    for row in rows:
        campaign_id = row.get("campaign_id")
        if campaign_id:
            indexed[str(campaign_id)] = row
    return indexed


def _record_state(
    *,
    error: str | None,
    attribution_note: str | None,
    synced_at: str,
) -> None:
    with get_connection() as conn:
        save_sync_state(
            conn,
            synced_at=synced_at,
            error_message=error,
            attribution_note=attribution_note,
        )
        conn.commit()


def sync_campaigns(
    client: MetaClient | None = None,
    *,
    periods: list[tuple[date, date]] | None = None,
) -> CampaignSyncResult:
    """Fetch campaigns for the linked page. Never writes to Meta."""
    initialize_database()
    synced_at = utc_now_iso()
    result = CampaignSyncResult(synced_at=synced_at)
    settings = get_settings()
    try:
        api = client or MetaClient.from_settings()
        if not (settings.meta_user_access_token or "").strip():
            result.error = "META_USER_ACCESS_TOKEN ontbreekt voor campagnes."
            _record_state(error=result.error, attribution_note=None, synced_at=synced_at)
            return result
        if not _has_ads_read(api):
            result.error = ADS_READ_MISSING
            _record_state(error=result.error, attribution_note=None, synced_at=synced_at)
            return result

        accounts = [
            account
            for account in api.get_paginated(
                "me/adaccounts",
                params={"fields": "id,account_id,name,currency,account_status"},
                use_page_token=False,
                max_items=50,
            )
            if is_taol_ad_account(str(account.get("account_id") or account.get("id") or ""))
        ]
        if not accounts:
            result.error = (
                "De TAOL-advertentieaccounts Online en Magazine zijn niet zichtbaar "
                "met dit token."
            )
            _record_state(error=result.error, attribution_note=None, synced_at=synced_at)
            return result
        windows = periods or preset_periods()
        attribution_note = None
        client_ids: set[str] = set()
        for start, end in windows:
            built: list[dict] = []
            for account in accounts:
                account_id = str(account.get("id") or "")
                if not account_id:
                    continue
                currency = account.get("currency")
                account_name = account.get("name") if isinstance(account.get("name"), str) else None
                campaigns = api.get_paginated(
                    f"{account_id}/campaigns",
                    params={"fields": CAMPAIGN_FIELDS, "limit": 100},
                    use_page_token=False,
                    max_items=300,
                )
                adsets = api.get_paginated(
                    f"{account_id}/adsets",
                    params={"fields": ADSET_FIELDS, "limit": 200},
                    use_page_token=False,
                    max_items=1000,
                )
                by_campaign: dict[str, list[dict]] = {}
                for adset in adsets:
                    campaign_id = str(adset.get("campaign_id") or "")
                    if campaign_id:
                        by_campaign.setdefault(campaign_id, []).append(adset)
                insights, note = _insights_for_period(api, account_id, start, end)
                if note:
                    attribution_note = note
                for campaign in campaigns:
                    status = str(campaign.get("effective_status") or "")
                    if status == "DELETED":
                        continue
                    campaign_id = str(campaign.get("id") or "")
                    if not campaign_id:
                        continue
                    sets = by_campaign.get(campaign_id, [])
                    budget = summarize_budget(campaign, sets)
                    insight = insights.get(campaign_id, {})
                    result_value, result_name = parse_results(insight.get("results"))
                    built.append(
                        {
                            "campaign_id": campaign_id,
                            "ad_account_id": account_id,
                            "ad_account_name": account_name,
                            "name": campaign.get("name"),
                            "status": status or None,
                            "objective": campaign.get("objective"),
                            "currency": currency if isinstance(currency, str) else None,
                            **budget,
                            "spend": metric_float(insight, "spend") if insight else None,
                            "reach": metric_int(insight, "reach") if insight else None,
                            "impressions": metric_int(insight, "impressions") if insight else None,
                            "clicks": metric_int(insight, "clicks") if insight else None,
                            "result_value": result_value if insight else None,
                            "result_label": result_name if insight else None,
                            "matches_client": True,
                        }
                    )
            with get_connection() as conn:
                replace_period_snapshots(
                    conn,
                    period_start=start.isoformat(),
                    period_end=end.isoformat(),
                    rows=built,
                    synced_at=synced_at,
                )
                conn.commit()
            client_ids.update(
                row["campaign_id"] for row in built if row["matches_client"]
            )
        result.campaign_count = len(client_ids)
        _record_state(error=None, attribution_note=attribution_note, synced_at=synced_at)
        return result
    except MetaClientError as exc:
        logger.exception("Campagnesynchronisatie mislukt")
        result.error = f"Campagnes ophalen mislukt: {exc}"
        result.campaign_count = 0
        _record_state(error=result.error, attribution_note=None, synced_at=synced_at)
        return result
    except Exception as exc:
        logger.exception("Campagnesynchronisatie mislukt")
        result.error = f"Campagnes ophalen mislukt: {exc}"
        _record_state(error=result.error, attribution_note=None, synced_at=synced_at)
        return result


def campaigns_synced_today(today: date | None = None) -> bool:
    current = today or datetime.now(tz=AMSTERDAM).date()
    try:
        with get_connection() as conn:
            state = load_sync_state(conn)
    except Exception:
        return False
    if not state.synced_at or state.error_message:
        return False
    try:
        parsed = datetime.fromisoformat(state.synced_at.replace("Z", "+00:00"))
    except ValueError:
        return False
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(AMSTERDAM).date() == current
