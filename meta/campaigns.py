"""Parse read-only Marketing API campaign payloads. No network."""

from __future__ import annotations

from typing import Any

# Only these ad accounts belong to The Art of Living. The user token can also
# read other advertisers; those campaigns must never be stored or shown.
TAOL_AD_ACCOUNT_IDS = frozenset({"261262591878559", "320154941918442"})


def ad_account_number(account_id: str | None) -> str:
    text = str(account_id or "").strip()
    if text.startswith("act_"):
        return text[4:]
    return text


def is_taol_ad_account(account_id: str | None) -> bool:
    return ad_account_number(account_id) in TAOL_AD_ACCOUNT_IDS


ADS_READ_MISSING = (
    "Campagnes lezen lukt niet: het recht ads_read ontbreekt op het huidige Meta-token. "
    "Toegekend zijn alleen pagina- en Instagram-rechten. "
    "Voeg in de Meta-app Marketing API en het recht ads_read toe, genereer een nieuw "
    "usertoken en draai scripts/refresh_all_tokens.py. "
    "De Facebook-pagina en het Instagram-account hoeven niet opnieuw gekoppeld te worden. "
    "ads_management is niet nodig; er wordt niets in Meta gewijzigd."
)

STATUS_LABELS = {
    "ACTIVE": "Actief",
    "PAUSED": "Gepauzeerd",
    "ARCHIVED": "Gearchiveerd",
    "DELETED": "Verwijderd",
    "IN_PROCESS": "In behandeling",
    "WITH_ISSUES": "Met problemen",
    "CAMPAIGN_PAUSED": "Gepauzeerd",
    "ADSET_PAUSED": "Advertentieset gepauzeerd",
    "PENDING_REVIEW": "In review",
    "DISAPPROVED": "Afgekeurd",
    "PREAPPROVED": "Vooraf goedgekeurd",
    "PENDING_BILLING_INFO": "Wacht op facturatie",
}

RESULT_LABELS = {
    "link_click": "Linkklikken",
    "landing_page_view": "Landingspaginaweergaven",
    "purchase": "Aankopen",
    "offsite_conversion.fb_pixel_purchase": "Aankopen",
    "lead": "Leads",
    "onsite_conversion.lead_grouped": "Leads",
    "onsite_conversion.messaging_conversation_started_7d": "Berichten",
    "post_engagement": "Interacties",
    "page_engagement": "Pagina-interacties",
    "video_view": "Videoweergaven",
    "reach": "Bereik",
    "impressions": "Weergaven",
}


def status_label(value: str | None) -> str:
    if not value:
        return "—"
    return STATUS_LABELS.get(value, value.replace("_", " ").capitalize())


def result_label(indicator: str | None) -> str | None:
    if not indicator:
        return None
    key = indicator.split(":", 1)[-1]
    if key in RESULT_LABELS:
        return RESULT_LABELS[key]
    return key.replace("_", " ").replace(".", " ")


def optional_int(value: Any) -> int | None:
    """Return an int when Meta sent a value. Missing stays None, never 0."""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            number = float(text)
        except ValueError:
            return None
    elif isinstance(value, (int, float)):
        number = float(value)
    else:
        return None
    return int(number)


def optional_float(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            return float(text)
        except ValueError:
            return None
    if isinstance(value, (int, float)):
        return float(value)
    return None


def budget_major(raw: Any) -> float | None:
    """Campaign and ad set budgets are minor units. Absent or 0 means no budget."""
    amount = optional_int(raw)
    if amount is None or amount == 0:
        return None
    return amount / 100.0


def parse_results(raw: Any) -> tuple[int | None, str | None]:
    """Primary result for the campaign objective. Missing is not zero."""
    if not isinstance(raw, list):
        return None, None
    for item in raw:
        if not isinstance(item, dict):
            continue
        indicator = item.get("indicator")
        label = result_label(indicator if isinstance(indicator, str) else None)
        values = item.get("values")
        if isinstance(values, list):
            for entry in values:
                if not isinstance(entry, dict):
                    continue
                parsed = optional_int(entry.get("value"))
                if parsed is not None:
                    return parsed, label
        parsed = optional_int(item.get("value"))
        if parsed is not None:
            return parsed, label
    return None, None


def metric_int(row: dict[str, Any], key: str) -> int | None:
    if key not in row:
        return None
    return optional_int(row.get(key))


def metric_float(row: dict[str, Any], key: str) -> float | None:
    if key not in row:
        return None
    return optional_float(row.get(key))


def summarize_budget(
    campaign: dict[str, Any],
    adsets: list[dict[str, Any]],
) -> dict[str, Any]:
    """Prefer the campaign budget. Otherwise sum ad set budgets of one kind."""
    campaign_daily = budget_major(campaign.get("daily_budget"))
    campaign_lifetime = budget_major(campaign.get("lifetime_budget"))
    if campaign_daily is not None or campaign_lifetime is not None:
        kind = "dagelijks" if campaign_daily is not None else "looptijd"
        amount = campaign_daily if campaign_daily is not None else campaign_lifetime
        return {
            "budget_level": "campagne",
            "budget_kind": kind,
            "budget_amount": amount,
            "budget_daily": campaign_daily,
            "budget_lifetime": campaign_lifetime,
        }

    daily_values = [budget_major(item.get("daily_budget")) for item in adsets]
    lifetime_values = [budget_major(item.get("lifetime_budget")) for item in adsets]
    daily = [value for value in daily_values if value is not None]
    lifetime = [value for value in lifetime_values if value is not None]
    if not daily and not lifetime:
        return {
            "budget_level": None,
            "budget_kind": None,
            "budget_amount": None,
            "budget_daily": None,
            "budget_lifetime": None,
        }
    if daily and lifetime:
        return {
            "budget_level": "advertentieset",
            "budget_kind": "gemengd",
            "budget_amount": None,
            "budget_daily": sum(daily),
            "budget_lifetime": sum(lifetime),
        }
    if daily:
        return {
            "budget_level": "advertentieset",
            "budget_kind": "dagelijks",
            "budget_amount": sum(daily),
            "budget_daily": sum(daily),
            "budget_lifetime": None,
        }
    return {
        "budget_level": "advertentieset",
        "budget_kind": "looptijd",
        "budget_amount": sum(lifetime),
        "budget_daily": None,
        "budget_lifetime": sum(lifetime),
    }


def promoted_ids(adsets: list[dict[str, Any]]) -> tuple[set[str], set[str]]:
    pages: set[str] = set()
    instagram: set[str] = set()
    for item in adsets:
        promoted = item.get("promoted_object")
        if not isinstance(promoted, dict):
            continue
        page_id = promoted.get("page_id")
        if page_id:
            pages.add(str(page_id))
        for key in ("instagram_actor_id", "instagram_user_id"):
            ig_id = promoted.get(key)
            if ig_id:
                instagram.add(str(ig_id))
    return pages, instagram


def matches_linked_client(
    page_ids: set[str],
    instagram_ids: set[str],
    *,
    linked_page_id: str,
    linked_instagram_id: str,
    allow_unscoped: bool,
) -> bool:
    """Keep campaigns for the linked page or Instagram account only."""
    if linked_page_id and linked_page_id in page_ids:
        return True
    if linked_instagram_id and linked_instagram_id in instagram_ids:
        return True
    if not page_ids and not instagram_ids and allow_unscoped:
        return True
    return False


def format_money(amount: float | None, currency: str | None) -> str | None:
    if amount is None:
        return None
    formatted = f"{amount:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")
    code = (currency or "").upper()
    symbol = {"EUR": "€", "USD": "$", "GBP": "£"}.get(code)
    if symbol:
        return f"{symbol} {formatted}"
    if code:
        return f"{code} {formatted}"
    return formatted


def format_budget(
    *,
    budget_level: str | None,
    budget_kind: str | None,
    budget_amount: float | None,
    budget_daily: float | None,
    budget_lifetime: float | None,
    currency: str | None,
) -> str:
    if not budget_level:
        return "—"
    level = "Campagne" if budget_level == "campagne" else "Advertentieset"
    if budget_kind == "gemengd":
        daily = format_money(budget_daily, currency) or "—"
        lifetime = format_money(budget_lifetime, currency) or "—"
        return f"{level} · dagelijks {daily} en looptijd {lifetime}"
    amount = format_money(budget_amount, currency)
    if amount is None:
        return "—"
    kind = budget_kind or "budget"
    return f"{level} · {kind} {amount}"


def format_result(value: int | None, label: str | None) -> str:
    if value is None:
        return "—"
    text = f"{value:,}".replace(",", ".")
    if label:
        return f"{text} · {label}"
    return text
