"""What the catalogue shows on a Japanese One Piece / Fusion World row holding a mixed guide.

Display half of ``japanese_language_prices`` (the route that writes Japanese-language figures),
kept free of heavy imports so the catalogue readers can use it. The switches are documented
there. Both display switches off: ``scoped_query`` returns every query unchanged (same text).
"""
from __future__ import annotations

import os

SOURCE = "CARDTRADER_JAPANESE_ASKING"
ENABLED_SETTING = "TCG_JAPANESE_LANGUAGE_PRICES_ENABLED"
APPLY_SETTING = "TCG_JAPANESE_LANGUAGE_PRICES_APPLY_ENABLED"
WITHDRAW_SETTING = "TCG_JAPANESE_MIXED_GUIDES_WITHDRAWN"
ONE_PIECE = "ONE_PIECE_CARD_GAME"
FUSION = "DRAGON_BALL_SUPER_FUSION_WORLD"
MIXED_QUOTE = ("m.quotes->0->>'source'='CARDMARKET_BULK_SINGLES' "
               "and m.quotes->0->>'valuation_role'='MIXED_NON_ENGLISH_REFERENCE'")
_ON = {"1", "true", "yes", "on"}


def _flag(name: str) -> bool:
    return os.getenv(name, "false").strip().lower() in _ON


def enabled() -> bool:
    return _flag(ENABLED_SETTING)


def apply_enabled() -> bool:
    return _flag(APPLY_SETTING)


def withdraw_enabled() -> bool:
    """The mixed guide is withdrawn only once accurate figures can be written and shown."""
    return _flag(WITHDRAW_SETTING) and apply_enabled()


# --- What the catalogue shows (catalogue_browser, catalogue_r2_live, catalogue_shown_prices) ----

# Every catalogue price read joins the detail price row as ``m`` with this line (the Cardmarket
# identity guard). The rule is added beside it, so it only ever narrows which ``m`` row is used.
ANCHOR = "and (coalesce(m.quotes->0->>'source','')<>'CARDMARKET_BULK_SINGLES'"
_MIXED_JAPANESE = (f"m.language='Japanese' and m.system_code in ('{ONE_PIECE}','{FUSION}') "
                   f"and {MIXED_QUOTE}")
_JAPANESE_FIGURE = f"""exists(select 1 from tcg.reference_catalogue_prices jl
     where (jl.provider,jl.system_code,jl.language,jl.provider_id)=(m.provider,m.system_code,m.language,m.provider_id)
       and jl.quotes->0->>'source'='{SOURCE}' and coalesce(jl.market_value_minor,0)>0
       and jl.pricing_updated_at>=now()-interval '7 days' and jl.expires_at>now()
       and jl.quotes->0->'reference_identity'=m.quotes->0->'reference_identity')"""
PREFER_RULE = f"and not ({_MIXED_JAPANESE}\n      and {_JAPANESE_FIGURE})\n "
WITHDRAW_RULE = f"and not ({_MIXED_JAPANESE})\n "


def display_rule() -> str:
    """The SQL added to the ``m`` join, or '' when both display switches are off."""
    if withdraw_enabled():
        return WITHDRAW_RULE
    if apply_enabled():
        return PREFER_RULE
    return ""


def scoped_query(query):
    """A catalogue price query with the Japanese-language rule; unchanged while it is off.

    With the rule on, a fresh mixed guide on a Japanese One Piece / Fusion World row is not used
    when that row has a fresh Japanese-language figure (apply switch), or at all (withdraw
    switch); the query then falls back to the catalogue price row as it already does, which is
    the Japanese figure or nothing. Idempotent; other rows and other queries are unchanged.
    """
    rule = display_rule()
    if not rule or not isinstance(query, str) or ANCHOR not in query:
        return query
    if WITHDRAW_RULE in query or PREFER_RULE in query:
        return query
    return query.replace(ANCHOR, rule + ANCHOR)
