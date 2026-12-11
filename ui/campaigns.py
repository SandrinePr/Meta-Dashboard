"""Read-only campaign table for the linked Meta ad account."""

from __future__ import annotations

import html
from datetime import date, datetime

import streamlit as st

from config import get_settings
from db.campaign_repository import load_client_campaigns, load_sync_state
from db.comparison_repository import ROLE_OWN, get_preferences, list_comparison_accounts
from db.database import get_connection, initialize_database
from meta.campaigns import format_budget, format_money, format_result, status_label
from ui.comparison import AMSTERDAM, PERIOD_KEYS, PERIOD_LABELS, resolve_period, _custom_bounds

def _fmt_metric(value: int | None) -> str:
    if value is None:
        return "—"
    return f"{value:,}".replace(",", ".")


def _fmt_spend(value: float | None, currency: str | None) -> str:
    if value is None:
        return "—"
    return format_money(value, currency) or "—"


def _fmt_synced(value: str | None) -> str:
    if not value:
        return "nog niet"
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return value
    if parsed.tzinfo is None:
        from datetime import timezone

        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(AMSTERDAM).strftime("%d-%m-%Y %H:%M")


def _linked_account_selected(account_id: int | None) -> bool:
    if account_id is None:
        return False
    settings = get_settings()
    linked = {
        (settings.meta_page_id or "").strip(),
        (settings.meta_instagram_business_account_id or "").strip(),
    }
    linked.discard("")
    with get_connection() as conn:
        row = conn.execute(
            "SELECT external_id, page_id FROM accounts WHERE id = ?",
            (account_id,),
        ).fetchone()
    if row is None:
        return False
    return str(row["external_id"] or "") in linked or str(row["page_id"] or "") in linked


def _render_account_select() -> int | None:
    with get_connection() as conn:
        accounts = list_comparison_accounts(conn, roles=[ROLE_OWN])
        preferred, _competitors = get_preferences(conn)
    if not accounts:
        st.caption("Nog geen eigen account.")
        return None
    labels: list[str] = []
    label_to_id: dict[str, int] = {}
    for account in accounts:
        label = f"@{account.username}" if account.username else (account.name or account.external_id)
        labels.append(label)
        label_to_id[label] = account.account_id
    current = st.session_state.get("comparison_own_account_id") or preferred
    default_index = 0
    for index, label in enumerate(labels):
        if label_to_id[label] == current:
            default_index = index
            break
    selected = st.selectbox("Klant", labels, index=default_index, key="campaign_account_label")
    account_id = label_to_id[str(selected)]
    st.session_state.comparison_own_account_id = account_id
    return account_id


def _render_period() -> tuple[date, date] | None:
    period_label = st.selectbox("Periode", PERIOD_LABELS, key="campaign_period")
    period_key = PERIOD_KEYS[str(period_label)]
    custom_start = None
    custom_end = None
    if period_key == "custom":
        picked = st.date_input(
            "Aangepaste periode",
            format="YYYY/MM/DD",
            key="campaign_custom_range",
        )
        custom_start, custom_end = _custom_bounds(picked)
    today = datetime.now(tz=AMSTERDAM).date()
    bounds = resolve_period(
        period_key,
        today=today,
        custom_start=custom_start,
        custom_end=custom_end,
    )
    if bounds is None:
        st.caption("Kies een begin- en einddatum.")
        return None
    start, end = bounds
    st.caption(f"Periode: {start:%d-%m-%Y} t/m {end:%d-%m-%Y}.")
    return bounds


def _render_table(rows) -> None:
    if not rows:
        st.markdown(
            '<div class="rro-empty-state">Geen campagnes voor deze klant in deze periode.</div>',
            unsafe_allow_html=True,
        )
        return
    body: list[str] = []
    for row in rows:
        budget = format_budget(
            budget_level=row.budget_level,
            budget_kind=row.budget_kind,
            budget_amount=row.budget_amount,
            budget_daily=row.budget_daily,
            budget_lifetime=row.budget_lifetime,
            currency=row.currency,
        )
        body.append(
            "<tr>"
            f"<td class='rro-account-cell'><strong>{html.escape(row.name)}</strong>"
            + (
                f"<br><small>{html.escape(row.ad_account_name)}</small>"
                if row.ad_account_name
                else ""
            )
            + "</td>"
            f"<td>{html.escape(status_label(row.status))}</td>"
            f"<td>{html.escape(budget)}</td>"
            f"<td class='rro-num'>{html.escape(_fmt_spend(row.spend, row.currency))}</td>"
            f"<td class='rro-num'>{_fmt_metric(row.reach)}</td>"
            f"<td class='rro-num'>{_fmt_metric(row.impressions)}</td>"
            f"<td class='rro-num'>{_fmt_metric(row.clicks)}</td>"
            f"<td class='rro-num'>{html.escape(format_result(row.result_value, row.result_label))}</td>"
            "</tr>"
        )
    st.markdown(
        "<div class='rro-comparison-table-wrap'>"
        "<table class='rro-comparison-table'>"
        "<thead><tr>"
        "<th>Campagne</th><th>Status</th><th>Budget</th>"
        "<th class='rro-num'>Uitgaven</th><th class='rro-num'>Bereik</th>"
        "<th class='rro-num'>Impressies</th><th class='rro-num'>Klikken</th>"
        "<th class='rro-num'>Resultaten</th>"
        "</tr></thead>"
        f"<tbody>{''.join(body)}</tbody>"
        "</table></div>",
        unsafe_allow_html=True,
    )


def render_campaigns_page() -> None:
    """Show stored campaigns for the selected linked client."""
    initialize_database()
    st.caption(
        "Alleen-lezen overzicht voor The Art of Living - Online en Magazine. "
        "Een streepje betekent dat Meta geen waarde stuurde, niet dat de waarde 0 is. "
        "Klikken zijn alle klikken."
    )
    account_id = _render_account_select()
    bounds = _render_period()
    refresh = st.button("Campagnes bijwerken", key="campaign_refresh")
    if refresh and bounds is not None:
        from meta.client import MetaClient
        from sync.campaigns import sync_campaigns

        with st.spinner("Campagnes ophalen…"):
            outcome = sync_campaigns(MetaClient.from_settings(), periods=[bounds])
        if outcome.error:
            st.session_state.campaign_refresh_error = outcome.error
        else:
            st.session_state.campaign_refresh_error = None
            st.session_state.campaign_refresh_count = outcome.campaign_count

    with get_connection() as conn:
        state = load_sync_state(conn)
        rows = []
        if bounds is not None and _linked_account_selected(account_id):
            start, end = bounds
            rows = load_client_campaigns(
                conn,
                period_start=start.isoformat(),
                period_end=end.isoformat(),
            )

    st.caption(f"Laatst bijgewerkt: {_fmt_synced(state.synced_at)}.")
    if state.attribution_note:
        st.caption(state.attribution_note)
    error = st.session_state.get("campaign_refresh_error") or state.error_message
    if error:
        st.warning(error)
    if account_id is not None and not _linked_account_selected(account_id):
        st.markdown(
            '<div class="rro-empty-state">Campagnes worden alleen getoond voor het gekoppelde eigen account.</div>',
            unsafe_allow_html=True,
        )
        return
    if bounds is None:
        return
    if rows:
        _render_table(rows)
        return
    if error:
        return
    st.caption("Werk de campagnes bij, of gebruik Synchroniseer Meta in de zijbalk.")
    _render_table(rows)
