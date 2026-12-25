from __future__ import annotations

import logging

import os
import re
from dataclasses import dataclass
from functools import lru_cache

# Deployment marker: eBay Production RuName configured.


def _required(name: str) -> str:
    value = os.getenv(name, "").strip()
    if not value:
        raise RuntimeError(f"Missing required environment variable: {name}")
    return value


def _optional(name: str) -> str | None:
    value = os.getenv(name, "").strip()
    return value or None


def _positive_int(name: str, default: int) -> int:
    raw = os.getenv(name, str(default))
    try:
        value = int(raw)
    except ValueError as exc:
        raise RuntimeError(f"{name} must be an integer") from exc
    if value < 1:
        raise RuntimeError(f"{name} must be positive")
    return value


def _bounded_int(name: str, default: int, *, minimum: int, maximum: int) -> int:
    raw = os.getenv(name, str(default))
    try:
        value = int(raw)
    except ValueError as exc:
        raise RuntimeError(f"{name} must be an integer") from exc
    if value < minimum or value > maximum:
        raise RuntimeError(f"{name} must be between {minimum} and {maximum}")
    return value


RECOGNITION_IMAGE_DETAILS = ("high", "auto", "low")
# Values the OpenAI Responses API documents for reasoning.effort. Whether the
# configured model takes the parameter at all is checked where the request is
# built (recognition_vision.model_accepts_reasoning_effort).
RECOGNITION_REASONING_EFFORTS = ("none", "minimal", "low", "medium", "high")


def _uuid_list(name: str) -> tuple[str, ...]:
    """Comma-separated UUIDs (lower case, de-duplicated); empty when unset. A bad id refuses start-up."""
    from uuid import UUID

    values = []
    for part in os.getenv(name, "").split(","):
        part = part.strip()
        if not part:
            continue
        try:
            values.append(str(UUID(part)))
        except ValueError:
            raise RuntimeError(f"{name} must be a comma-separated list of UUIDs") from None
    return tuple(dict.fromkeys(values))


def _failsafe_boolean(name: str, default: bool = False) -> bool:
    """A switch that never stops start-up (7 Dec 2026, capture trial): a malformed value logs a warning
    naming the variable and falls back to its default; valid values read exactly as _boolean."""
    try:
        return _boolean(name, default)
    except RuntimeError:
        logging.getLogger(__name__).warning("SETTING_INVALID_FALLBACK name=%s fallback=%s", name, default)
        return default


def _failsafe_int(name: str, default: int, *, minimum: int, maximum: int) -> int:
    """A bounded number that never stops start-up: malformed or out of range logs a warning naming the
    variable and falls back to its default; valid values read exactly as _bounded_int."""
    try:
        return _bounded_int(name, default, minimum=minimum, maximum=maximum)
    except RuntimeError:
        logging.getLogger(__name__).warning("SETTING_INVALID_FALLBACK name=%s fallback=%s", name, default)
        return default


def _failsafe_choice(name: str, default: str, allowed: set[str]) -> str:
    """One word from ``allowed`` (case and spaces ignored); anything else logs a warning, then the default."""
    raw = (_optional(name) or "").strip().lower()
    if not raw:
        return default
    if raw in allowed:
        return raw
    logging.getLogger(__name__).warning("SETTING_INVALID_FALLBACK name=%s fallback=%s", name, default)
    return default


def _lenient_uuid_list(name: str) -> tuple[str, ...]:
    """Comma-separated UUIDs; a mistyped entry is skipped, never a reason to refuse start-up."""
    from uuid import UUID

    values = []
    for part in os.getenv(name, "").split(","):
        try:
            values.append(str(UUID(part.strip())))
        except ValueError:
            continue
    return tuple(dict.fromkeys(values))


def _choice(name: str, default: str, allowed: tuple[str, ...]) -> str:
    value = os.getenv(name, "").strip().casefold() or default
    if value not in allowed:
        raise RuntimeError(f"{name} must be one of: {', '.join(allowed)}")
    return value


def _optional_choice(name: str, allowed: tuple[str, ...]) -> str | None:
    value = os.getenv(name, "").strip().casefold()
    if not value:
        return None
    if value not in allowed:
        raise RuntimeError(f"{name} must be empty or one of: {', '.join(allowed)}")
    return value


_SHOPIFY_DOMAIN_RE = re.compile(r"^[a-z0-9][a-z0-9-]*\.myshopify\.com$", re.IGNORECASE)
_SHOPIFY_API_VERSION_RE = re.compile(r"^\d{4}-(?:01|04|07|10)$")


def _shopify_domain(name: str) -> str | None:
    value = _optional(name)
    if value is None:
        return None
    normalized = value.casefold()
    if not _SHOPIFY_DOMAIN_RE.fullmatch(normalized):
        raise RuntimeError(
            f"{name} must be a canonical *.myshopify.com domain without a scheme or path"
        )
    return normalized


def _shopify_api_version(name: str, default: str) -> str:
    value = os.getenv(name, default).strip()
    if not _SHOPIFY_API_VERSION_RE.fullmatch(value):
        raise RuntimeError(f"{name} must use Shopify YYYY-MM quarterly version format")
    return value


def _https_endpoint(name: str) -> str | None:
    value = _optional(name)
    if value is None:
        return None
    if not value.startswith("https://"):
        raise RuntimeError(f"{name} must be an https:// URL")
    if "?" in value or "#" in value:
        raise RuntimeError(f"{name} must not include query parameters or fragments")
    return value.rstrip("/")


def _boolean(name: str, default: bool = False) -> bool:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    value = raw.strip().casefold()
    if value in {"1", "true", "yes", "on"}:
        return True
    if value in {"0", "false", "no", "off"}:
        return False
    raise RuntimeError(f"{name} must be a boolean")


@dataclass(frozen=True, slots=True)
class Settings:
    database_url: str
    auth_issuer: str
    auth_audience: str
    jwks_url: str
    supabase_url: str
    supabase_publishable_key: str
    environment: str
    db_pool_min: int
    db_pool_max: int
    parse_api_key: str | None
    ebay_client_id: str | None
    ebay_client_secret: str | None
    ebay_marketplace_id: str
    # DR-OPS-1: background jobs use their own pool plus one advisory-lock
    # session. Server connections per replica = db_pool_max + db_job_pool_max + 1.
    db_job_pool_max: int = 4
    db_job_acquire_timeout_seconds: float = 30.0
    public_app_url: str | None = None
    resend_api_key: str | None = None
    seller_invite_from_email: str | None = None
    seller_invite_reply_to: str | None = None
    resend_webhook_secret: str | None = None
    trawl_api_key: str | None = None
    ebay_market_refresh_enabled: bool = False
    ebay_market_refresh_actor_user_id: str | None = None
    ebay_market_refresh_max_groups: int = 500
    history_r2_archive_enabled: bool = False
    history_r2_archive_cleanup_enabled: bool = False
    import_preview_rebuild_enabled: bool = False
    catalogue_source_archive_enabled: bool = False
    catalogue_r2_cache_build_enabled: bool = False
    catalogue_daily_refresh_enabled: bool = False
    one_piece_base_recovery_enabled: bool = False
    catalogue_maintenance_actor_user_id: str | None = None
    catalogue_price_refresh_limit: int = 20000
    tcgcsv_free_enabled: bool = False
    pokewallet_api_key: str | None = None
    # Master switch (owner decision 4 Dec 2026: prices come from eBay then
    # Cardmarket only). Off: no PokeWallet request and no receipt, key or not.
    pokewallet_enabled: bool = False
    # One Piece PokeWallet job (POKEWALLET_PRICES). Off by default, so turning the
    # master switch on brings back only the jobs whose own switch is on.
    pokewallet_one_piece_enabled: bool = False
    pokewallet_pricing_apply_enabled: bool = False
    pokewallet_one_piece_artwork_matching_enabled: bool = False
    pokewallet_pricing_coverage_first_enabled: bool = False
    pokewallet_pricing_request_limit: int = 60
    pokewallet_dragon_ball_enabled: bool = False
    pokewallet_dragon_ball_apply_enabled: bool = False
    pokewallet_dragon_ball_request_limit: int = 35
    # Refresh only the Dragon Ball feed's own guides (no searches for unpriced cards).
    pokewallet_dragon_ball_refresh_only_enabled: bool = False
    pokewallet_pokemon_enabled: bool = False
    pokewallet_pokemon_apply_enabled: bool = False
    shopify_auto_sync_enabled: bool = False
    shopify_waitlist_sync_enabled: bool = False
    ebay_deletion_verification_token: str | None = None
    ebay_deletion_endpoint: str | None = None
    ebay_user_refresh_token: str | None = None
    ebay_runame: str | None = None
    ebay_oauth_callback_endpoint: str | None = None
    ebay_oauth_encryption_key: str | None = None
    ebay_payment_policy_id: str | None = None
    ebay_return_policy_id: str | None = None
    ebay_fulfillment_policy_id: str | None = None
    ebay_merchant_location_key: str | None = None
    ebay_notification_endpoint: str | None = None
    ebay_notification_verification_token: str | None = None
    ebay_shared_store_owner_id: str | None = None
    shopify_seller_sync_enabled: bool = False
    shopify_join_existing_pool_enabled: bool = False
    ebay_seller_sync_enabled: bool = False
    ebay_publish_enabled: bool = False
    ebay_price_markup_bps: int = 0
    # Whatnot sales channel (whatnot_client.py, whatnot_sales.py). Everything is
    # off until the owner sets the credentials and the switches in Railway.
    whatnot_api_token: str | None = None
    whatnot_webhook_secret: str | None = None
    whatnot_seller_id: str | None = None
    whatnot_dimension_profile_id: str | None = None
    whatnot_publish_enabled: bool = False
    whatnot_seller_sync_enabled: bool = False
    whatnot_fee_recording_enabled: bool = False
    whatnot_price_markup_bps: int = 0
    # eBay price covers eBay's selling fees so the Store Price is what the
    # seller nets (owner decision 29 Nov 2026). Rates from eBay UK business
    # fees: Collectables final value fee 10.9% + regulatory 0.35% on item +
    # postage, a per-order fee, and the monthly 30p fixed-price listing fee.
    ebay_fee_cover_enabled: bool = True
    ebay_fee_variable_bps: int = 1125
    ebay_per_order_fee_minor: int = 30
    ebay_per_order_fee_large_minor: int = 40
    ebay_per_order_fee_threshold_minor: int = 1000
    ebay_listing_fee_minor: int = 30
    # Record eBay's own fee for each eBay sale in the ledger (ebay_fees.py).
    # Off until the owner switches it on; the backfill routes work either way.
    ebay_fee_recording_enabled: bool = False
    ebay_origin_postcode: str | None = None
    ebay_alert_email: str | None = None
    ebay_standard_shipping_minor: int = 499
    ebay_handling_days: int = 2
    ebay_shipping_carrier_code: str = "RoyalMail"
    ebay_shipping_service_code: str = "UK_RoyalMailTracked"
    market_ingestion_enabled: bool = False
    # Display-only official eBay listing context. This never supplies sold
    # observations, physical-copy values, portfolio totals or retail prices.
    book_ebay_context_enabled: bool = False
    book_ebay_context_daily_call_limit: int = 500
    book_ebay_context_probe_isbn: str | None = None
    # Hourly UK asking-price collection for stock and high-value catalogue
    # cards. On by default; it still needs the eBay application and postcode.
    ebay_asking_schedule_enabled: bool = True
    # Owner rule 7 Dec 2026: also ask about held DRAFT cards, cards under GBP 3 and library-made
    # Masters cards, with the day capped at 2,500 Browse calls (reference_asking_schedule.py).
    asking_wide_stock_enabled: bool = False
    # Owner, 11 Dec 2026: the wide asking day's Browse ceiling, 2,500 to 4,500 (eBay's 5,000 less
    # the 500 headroom). Above 2,500 the other ledger callers keep a reserve until 20:00 UTC and a
    # 429 from eBay steps the day back down to 2,500 (reference_asking_schedule.daily_cap).
    asking_wide_daily_cap: int = 2500
    # Plan 28 stage 2 (11 Dec 2026), each default off: read a card's selected eBay listings with one
    # getItems call instead of one getItem each; and rest dead-end cards (2+ tries, never priced)
    # 14 days, or 30 after 3+ tries, outside stock and asked-for (reference_asking_schedule.py).
    asking_batch_details_enabled: bool = False
    asking_dead_end_backoff_enabled: bool = False
    # 14 Dec 2026, default off: feed the NO_CARDMARKET claim (Naruto held stock first, then a slow
    # rotation through the Naruto reference cards) inside the same daily cap (no_cardmarket_asking.py).
    asking_no_cardmarket_feed_enabled: bool = False
    # 15 Dec 2026, default off, and only with the feed above on: held football cards take the first
    # NO_CARDMARKET slots and are priced from UK eBay asks into tcg.catalogue_asking_prices
    # (catalogue_asking.py).
    asking_sports_cards_enabled: bool = False
    # 19 Dec 2026, all default off (figure_market.py). figure_market_enabled (with the feed above on):
    # sweep UK eBay for Funko Pop! listings, admit exact variants 3 sellers agree on, store asking
    # observations and prices. figure_market_display_enabled: publish the admitted products as a
    # catalogue partition and show their asking price. figure_market_pictures_enabled: also show
    # one priced eBay listing's picture, linked to that listing.
    figure_market_enabled: bool = False
    figure_market_display_enabled: bool = False
    figure_market_pictures_enabled: bool = False
    # 19 Dec 2026, default off: collect UK eBay football card listings a product line at a time
    # (200 a call) into tcg.football_listing_observations for the own-price model
    # (football_listing_sweep.py). Shares the asking ledger and its daily ceiling.
    football_listing_sweep_enabled: bool = False
    football_listing_sweep_daily_calls: int = 300
    # Plan 28 stage 0 (11 Dec 2026): a daily whole-catalogue coverage receipt for the founders
    # page (library_coverage.py). Read-only queries; off until the lead switches it on.
    library_coverage_enabled: bool = False
    # 19 Dec 2026: sealed Cardmarket guides daily instead of weekly (their written expiry is short).
    sealed_prices_daily_enabled: bool = False
    # "Worth grading" marker for raw stock (owner decision 29 Nov 2026).
    # Built on UK eBay ASKING prices for graded copies; off until the owner
    # approves the migration and the switch. Money amounts are pence, rates
    # are basis points (1300 = 13%).
    grading_check_enabled: bool = False
    grading_cost_minor: int = 3800
    grading_selling_fee_bps: int = 1300
    grading_asking_discount_bps: int = 1500
    grading_min_profit_minor: int = 4000
    grading_daily_calls: int = 200
    grading_refresh_days: int = 7
    grading_stale_days: int = 14
    shopify_shop_domain: str | None = None
    shopify_client_id: str | None = None
    shopify_client_secret: str | None = None
    shopify_api_version: str = "2026-07"
    shopify_webhook_endpoint: str | None = None
    shopify_location_gid: str | None = None
    shopify_publication_gid: str | None = None
    # Google & YouTube sales channel. Unset = the backend leaves that channel alone.
    shopify_google_publication_gid: str | None = None
    # Whatnot's Shopify sales-channel app publication (4 Dec 2026). Unset: the
    # publisher behaves exactly as before.
    shopify_whatnot_publication_id: str | None = None
    shopify_test_publish_enabled: bool = False
    shopify_publish_enabled: bool = False
    automation_command_secret: str | None = None
    # Bulk reference caching is deliberately independent of licensed media
    # publication, and off until provider reproduction terms are assessed.
    r2_reference_cache_apply_enabled: bool = False
    shopify_catalogue_bootstrap_enabled: bool = False
    shopify_catalogue_bootstrap_actor_user_id: str | None = None
    shopify_linked_draft_reconciliation_enabled: bool = False
    shopify_linked_draft_reconciliation_apply: bool = False
    shopify_linked_draft_reconciliation_batch_id: str | None = None
    shopify_linked_draft_language_map_json: str | None = None
    shopify_linked_draft_reconciliation_limit: int = 500
    media_physical_photo_threshold_minor: int = 5_000
    tcggraph_api_key: str | None = None
    tcggraph_max_concurrency: int = 8
    cardtrader_api_token: str | None = None
    cardtrader_max_concurrency: int = 8
    cardtrader_bulk_guides_enabled: bool = False
    cardtrader_bulk_guides_apply_enabled: bool = False
    # Owner price rule (decision of 4 Dec 2026): CardTrader identifies cards
    # and links them to Cardmarket products; it never supplies a price. The
    # expansion job writes no price unless this master switch is on.
    cardtrader_prices_enabled: bool = False
    cardtrader_bulk_guides_expansion_limit: int = 15
    drop_rate_daily_model_enabled: bool = False
    drop_rate_daily_model_apply_enabled: bool = False
    drop_rate_daily_model_batch_limit: int = 1000
    psa_public_api_token: str | None = None
    stripe_secret_key: str | None = None
    stripe_webhook_secret: str | None = None
    stripe_connect_country: str = "GB"
    stripe_connect_return_url: str | None = None
    stripe_connect_refresh_url: str | None = None
    stripe_connect_live_enabled: bool = False
    stripe_payout_execution_enabled: bool = False
    openai_api_key: str | None = None
    # Marketing specialists only (Claude). Recognition still reads openai_api_key.
    anthropic_api_key: str | None = None
    recognition_model: str = "gpt-5.6-sol"
    recognition_exact_threshold_bps: int = 8200
    recognition_min_margin_bps: int = 1000
    recognition_high_value_review_minor: int = 50_000
    recognition_max_image_bytes: int = 8_000_000
    # Scan-speed settings (task 17c). Each default is exactly the behaviour
    # before the setting existed; docs/RECOGNITION_SCAN_SPEED.md lists them.
    recognition_image_detail: str = "high"
    recognition_max_output_tokens: int = 3000
    recognition_reasoning_effort: str | None = None
    recognition_fast_model: str | None = None
    recognition_fast_model_timeout_seconds: int = 20
    recognition_client_concurrency: int = 2
    recognition_per_user_max_in_flight: int = 4
    recognition_db_connections_per_scan: int = 2
    recognition_reference_downloads_per_scan: int = 24
    recognition_quick_match_enabled: bool = True
    # Plan 25 stage 0 (5 Dec 2026): free number reader, shadow only. The reader is the
    # internal ocr-reader service on private networking; the key is a Railway reference.
    ocr_shadow_enabled: bool = True     # inert until the reader URL and key are set
    ocr_reader_url: str | None = None
    ocr_reader_secret: str | None = None
    # Recall step 2 (6 Dec 2026): the picture as second signal among cards with the number read
    # (the reader service's /v1/pick). Off by default; thresholds in basis points, set from the replay.
    ocr_picture_signal_enabled: bool = False
    ocr_picture_margin_bps: int = 800
    ocr_picture_floor_bps: int = 5000      # replay 7 Dec 2026, rule "distinct + ORB"
    # Speed check 7 Dec 2026: one card's printings only -> the card on the one-card floor with its version
    # decided as today (art margin + ORB). Off until RECALL_REPLAY's "one_card_version" passes the gate.
    ocr_picture_one_card_versions: bool = False
    # Overnight part 2, section C (7 Dec 2026): a free-reader branch that passed the replay gate may
    # show its card first (founder and listed test accounts; free_first.py). One setting per branch,
    # off by default; off leaves the scanner exactly as on 6 December.
    ocr_free_first_number_picture: bool = False
    # 12 Dec 2026 (bench b05e769, run 9455f753: BT13-126 read as BT13-125, one digit off, and the picture accepted
    # the misread card): the number + picture branch answers only when the number was read exactly.
    ocr_picture_exact_number: bool = False
    # 12 Dec 2026 (scoring 2's dev run: 9455f753 read "BT13-125" EXACTLY, a misread digit, so the exact-number rule could
    # not catch it): the number + picture branch answers only when the picture also beats the cards of the read number's
    # look-alike-digit neighbours (BT13-126, BT13-128 ...).
    ocr_picture_neighbour_check: bool = False
    ocr_free_first_number_name: bool = False
    # 7 Dec 2026 (#1444): on a scan nothing else answered, numbers from any strip variant, picture decides.
    ocr_free_first_variant_picture: bool = False
    # 7 Dec 2026 (phone test): the picture check on the paid answer (paid_picture_check.py), off by
    # default. The version margin (art-region lead, basis points) is set from VERSION_ART_REPLAY.
    paid_picture_check_enabled: bool = False
    paid_picture_version_margin_bps: int = 300
    # 7 Dec 2026 (phone test): the free-reader watch (free_reader_speed_check.py): reader-error alert and
    # the live-speed check after each API or reader deploy. Off by default.
    free_reader_watch_enabled: bool = False
    # 8 Dec 2026 (NAME_PLACE replay): on a scan whose number snapped but whose name did not agree, one late
    # small read of the name where Dragon Ball Super Masters / Fusion World print it (free_number_reader
    # NAME_BANDS). Off by default: off leaves the free reader exactly as before. The detector size of that
    # read ("960" as every other cut, or "2000") is chosen from NAME_BAND_REPLAY.
    free_reader_name_band_enabled: bool = False
    free_reader_name_band_det: str = "960"
    # "band" (the name cut at the game's band) or "whole" (the whole photo, detector 2000: the read NAME_PLACE
    # found the gain with). Chosen from NAME_BAND_REPLAY.
    free_reader_name_band_mode: str = "band"
    # 8 Dec 2026 (Fable, R6): the paid-answer check, silent, in the free reader's shadow (paid_check_shadow.py). Off.
    paid_check_shadow_enabled: bool = False
    # 12 Dec 2026 (R7c live, part 3): the free scanner's own recipe R7c, run silently after a founder or test scan's
    # answer is sent, kept as provider_evidence.r7c_shadow (r7c_shadow.py). Off by default: off, nothing runs.
    r7c_shadow_enabled: bool = False
    # 20 Dec 2026 (owner): the R7c shadow for EVERY account's scans, not only founder and listed test accounts. Only
    # the silent shadow widens; the live pre-read, free-first, kept photos and every other founder/test feature keep
    # their own list (live_pre_read.pre_read_allowed). Off by default; needs TCG_R7C_SHADOW.
    r7c_shadow_all_accounts: bool = False
    # 12 Dec 2026 (R7c live, part 1): the founder route that asks the reader to build and keep one nearest-picture
    # index per game (reader_indexes.py). Off by default: off, nothing is sent and the reader keeps no list.
    r7c_reader_indexes_enabled: bool = False
    # 19 Dec 2026: the trained number reader as an EXTRA read inside the R7c shadow (r7c_shadow.py; the reader loads
    # it only with OCR_TRAINED_STRIP_MODEL/_SHA256). Off by default: off, the shadow is exactly R7c v2.
    r7c_trained_strip_enabled: bool = False
    # 8 Dec 2026 (route_health.py): founder alert when a route fails on >20% of >=20 calls in 15 min. On by default.
    route_error_watch_enabled: bool = True
    # 11 Dec 2026 (job_health.py): founder alert when a scheduled job has failed 2 days running. On by default.
    job_failure_watch_enabled: bool = True
    # 8 Dec 2026: the early sheet (plan "free-first early sheet"): the free reader's accepted card is streamed to
    # the phone as soon as it is read, before the paid answer. Founder and test accounts only. Off by default.
    free_first_early_sheet_enabled: bool = False
    # 8 Dec 2026 (early-sheet spike): the stream probe route (stream_probe.py). Off by default; timings only.
    stream_probe_enabled: bool = False
    # Owner, 7 Dec 2026: Korean cards may be kept in a collection (never sold, never priced). Off by
    # default: off keeps Korean recognise-only (named, never added), as on 6 December.
    korean_collection_enabled: bool = False
    # Plan 25 step (c): live number pre-read in the scanner, founder accounts only. Off by default.
    live_pre_read_enabled: bool = False
    # 6 Dec 2026: owners (besides founders) who get the live pre-read, e.g. the owner's test
    # seller account. TCG_LIVE_PRE_READ_OWNER_IDS, comma-separated owner ids; empty = founders only.
    live_pre_read_owner_ids: tuple[str, ...] = ()
    # Plan 27 (11 Dec 2026, scan_sell.py): "Sell for £X" on the phone scanner's result tile. Off by default;
    # when on, founders and the owners listed in TCG_SCAN_SELL_OWNER_IDS get it.
    scan_sell_enabled: bool = False
    # UI-3 (23 Dec 2026): the light app shell on the seller page (ui_shell.py). Look and navigation only.
    ui_shell_enabled: bool = False
    # UI-4 (23 Dec 2026): the collect screens (summary, collection, item, search) in the approved layout.
    # Look and navigation only. Has no effect unless the shell above is also on.
    ui_collect_enabled: bool = False
    # UI-6 (23 Dec 2026): Orders, For sale and Payouts as three tabs of one Selling area. Look and
    # navigation only. Has no effect unless the shell above is also on.
    ui_sell_enabled: bool = False
    # 11 Dec 2026 (slab_cert_verify.py, owner's option A): a PSA/ACE record agreeing on certificate, card and grade
    # verifies a seller's slab without a founder. Off by default.
    slab_cert_verifies_enabled: bool = False
    scan_sell_owner_ids: tuple[str, ...] = ()
    # 11 Dec 2026 (owner's yes): with scan_sell_enabled, every seller gets "Sell for £X", not only founders and the
    # listed owners. Off by default; switched on only after Sunny's own real scan works.
    scan_sell_all_sellers: bool = False
    # 7 Dec 2026 (Fable step C): the capture gate in the scanner (sharpness and card size from the
    # preview, one cue, a ready state), founder and listed test accounts only. Off by default.
    # CAPTURE_MEASURES (106 current-size scans): blur held most misses; card width share >= 1.035
    # overfilled. Fable (7 Dec): the phone's measure differs from the server's, so the photo is taken at
    # the RELATIVELY sharpest preview (within relative_pct of the best of the last window frames);
    # absolute floors are 0 (off) until the 20-card trial calibrates them. zoom_pct: the raw-card zoom
    # (200 = today's 2x; the trial compares 100, since 2x may switch an iPhone to its telephoto lens).
    capture_gate_enabled: bool = False
    capture_gate_owner_ids: tuple[str, ...] = ()
    capture_gate_bottom_min: int = 0
    capture_gate_guide_min: int = 0
    capture_gate_relative_pct: int = 90
    capture_gate_window: int = 6
    capture_gate_zoom_pct: int = 200
    # 7 Dec 2026 (trial): "default" (as the browser chooses), "virtual" (the multi-lens back camera, which
    # can switch to the ultra-wide close up) or "wide" (the main camera alone).
    capture_gate_lens: str = "default"
    capture_gate_fill_max_pct: int = 103
    capture_gate_fill_min_pct: int = 70
    capture_gate_ready_ms: int = 300
    capture_gate_auto_anyway_ms: int = 4000
    # Scanner capture (plan 25 stage one, 4 Dec 2026). Basis points / pixels / percent.
    capture_blur_limit_bps: int = 3200
    capture_number_detail_limit_bps: int = 4000
    capture_output_long_edge: int = 2800
    capture_jpeg_quality_pct: int = 92
    capture_still_long_edge: int = 2560
    capture_use_anyway_after: int = 2
    capture_sharp_number_detail_bps: int = 4000
    cardsight_image_max_side: int = 1024
    # Free-path benchmark (4 Dec 2026): owners besides the caller's own whose kept scan photos a
    # founder may measure (e.g. the owner's own test account). Empty: only the caller's own.
    benchmark_photo_owner_ids: tuple[str, ...] = ()
    # Strict scan auto-accept (owner test 4 Dec 2026, part C;
    # docs/RECOGNITION_AUTO_ACCEPT.md). OFF until the owner has seen the
    # founder replay report. Every threshold is a setting.
    recognition_auto_accept_enabled: bool = False
    recognition_auto_accept_max_value_minor: int = 2_000
    recognition_auto_accept_min_number_confidence_bps: int = 8000
    recognition_auto_accept_min_name_confidence_bps: int = 9500
    recognition_auto_accept_min_language_confidence_bps: int = 9500
    recognition_auto_accept_min_visual_bps: int = 9000
    recognition_auto_accept_min_visual_gap_bps: int = 800
    # Package 24-D: the instant guess searches the whole stored picture index.
    # The thresholds are today's values (0.94 similarity, 0.10 margin).
    recognition_quick_match_min_similarity_bps: int = 9400
    recognition_quick_match_min_margin_bps: int = 1000
    recognition_quick_index_enabled: bool = True
    recognition_quick_index_max_rows: int = 100_000

    @classmethod
    def from_env(cls) -> "Settings":
        issuer = _required("TCG_AUTH_ISSUER").rstrip("/")
        pool_min = _positive_int("TCG_DB_POOL_MIN", 1)
        pool_max = _positive_int("TCG_DB_POOL_MAX", 5)
        if pool_min > pool_max:
            raise RuntimeError("TCG_DB_POOL_MIN cannot exceed TCG_DB_POOL_MAX")
        if not issuer.endswith("/auth/v1"):
            raise RuntimeError("TCG_AUTH_ISSUER must end with /auth/v1")
        return cls(
            database_url=_required("TCG_DATABASE_URL"),
            auth_issuer=issuer,
            auth_audience=_required("TCG_AUTH_AUDIENCE"),
            jwks_url=os.getenv("TCG_JWKS_URL", f"{issuer}/.well-known/jwks.json").strip(),
            supabase_url=issuer.removesuffix("/auth/v1"),
            supabase_publishable_key=_required("TCG_SUPABASE_PUBLISHABLE_KEY"),
            environment=os.getenv("TCG_ENVIRONMENT", "development").strip(),
            db_pool_min=pool_min,
            db_pool_max=pool_max,
            db_job_pool_max=_bounded_int("TCG_DB_JOB_POOL_MAX", 4, minimum=1, maximum=8),
            db_job_acquire_timeout_seconds=float(
                _bounded_int("TCG_DB_JOB_ACQUIRE_TIMEOUT_SECONDS", 30, minimum=1, maximum=300)
            ),
            public_app_url=_https_endpoint("TCG_PUBLIC_APP_URL"),
            resend_api_key=_optional("TCG_RESEND_API_KEY"),
            seller_invite_from_email=_optional("TCG_SELLER_INVITE_FROM_EMAIL"),
            seller_invite_reply_to=_optional("TCG_SELLER_INVITE_REPLY_TO"),
            resend_webhook_secret=_optional("TCG_RESEND_WEBHOOK_SECRET"),
            parse_api_key=_optional("TCG_PARSE_API_KEY"),
            ebay_client_id=_optional("TCG_EBAY_CLIENT_ID"),
            ebay_client_secret=_optional("TCG_EBAY_CLIENT_SECRET"),
            ebay_marketplace_id=os.getenv("TCG_EBAY_MARKETPLACE_ID", "EBAY_GB").strip() or "EBAY_GB",
            trawl_api_key=_optional("TCG_TRAWL_API_KEY"),
            ebay_market_refresh_enabled=_boolean("TCG_EBAY_MARKET_REFRESH_ENABLED", False),
            ebay_market_refresh_actor_user_id=_optional("TCG_EBAY_MARKET_REFRESH_ACTOR_USER_ID"),
            ebay_market_refresh_max_groups=_bounded_int("TCG_EBAY_MARKET_REFRESH_MAX_GROUPS", 500, minimum=1, maximum=1000),
            history_r2_archive_enabled=_boolean("TCG_HISTORY_R2_ARCHIVE_ENABLED", False),
            history_r2_archive_cleanup_enabled=_boolean("TCG_HISTORY_R2_ARCHIVE_CLEANUP_ENABLED", False),
            import_preview_rebuild_enabled=_boolean("TCG_IMPORT_PREVIEW_REBUILD_ENABLED", False),
            catalogue_source_archive_enabled=_boolean("TCG_CATALOGUE_SOURCE_ARCHIVE_ENABLED", False),
            catalogue_r2_cache_build_enabled=_boolean("TCG_R2_CATALOGUE_CACHE_BUILD_ENABLED", False),
            catalogue_daily_refresh_enabled=_boolean("TCG_CATALOGUE_DAILY_REFRESH_ENABLED", False),
            one_piece_base_recovery_enabled=_boolean("TCG_ONE_PIECE_BASE_RECOVERY_ENABLED", False),
            catalogue_maintenance_actor_user_id=_optional("TCG_CATALOGUE_MAINTENANCE_ACTOR_USER_ID"),
            catalogue_price_refresh_limit=_bounded_int("TCG_CATALOGUE_PRICE_REFRESH_LIMIT", 20000, minimum=1, maximum=30000),
            tcgcsv_free_enabled=_boolean("TCG_TCGCSV_FREE_ENABLED", False),
            pokewallet_api_key=_optional("TCG_POKEWALLET_API_KEY"),
            pokewallet_enabled=_boolean("TCG_POKEWALLET_ENABLED", False),
            pokewallet_one_piece_enabled=_boolean("TCG_POKEWALLET_ONE_PIECE_ENABLED", False),
            pokewallet_pricing_apply_enabled=_boolean("TCG_POKEWALLET_PRICING_APPLY_ENABLED", False),
            pokewallet_one_piece_artwork_matching_enabled=_boolean(
                "TCG_POKEWALLET_ONE_PIECE_ARTWORK_MATCH_ENABLED", False),
            pokewallet_pricing_coverage_first_enabled=_boolean(
                "TCG_POKEWALLET_PRICING_COVERAGE_FIRST_ENABLED", False),
            pokewallet_pricing_request_limit=_bounded_int(
                "TCG_POKEWALLET_PRICING_REQUEST_LIMIT", 60, minimum=3, maximum=60
            ),
            pokewallet_dragon_ball_enabled=_boolean("TCG_POKEWALLET_DBS_ENABLED", False),
            pokewallet_dragon_ball_apply_enabled=_boolean("TCG_POKEWALLET_DBS_APPLY_ENABLED", False),
            pokewallet_dragon_ball_refresh_only_enabled=_boolean(
                "TCG_POKEWALLET_DBS_REFRESH_ONLY_ENABLED", False),
            pokewallet_dragon_ball_request_limit=_bounded_int(
                "TCG_POKEWALLET_DBS_REQUEST_LIMIT", 35, minimum=1, maximum=35
            ),
            pokewallet_pokemon_enabled=_boolean("TCG_POKEWALLET_POKEMON_ENABLED", False),
            pokewallet_pokemon_apply_enabled=_boolean("TCG_POKEWALLET_POKEMON_APPLY_ENABLED", False),
            shopify_auto_sync_enabled=_boolean("TCG_SHOPIFY_AUTO_SYNC_ENABLED", False),
            shopify_waitlist_sync_enabled=_boolean("TCG_SHOPIFY_WAITLIST_SYNC_ENABLED", False),
            ebay_deletion_verification_token=_optional("TCG_EBAY_DELETION_VERIFICATION_TOKEN"),
            ebay_deletion_endpoint=_optional("TCG_EBAY_DELETION_ENDPOINT"),
            ebay_user_refresh_token=_optional("TCG_EBAY_USER_REFRESH_TOKEN"),
            ebay_runame=_optional("TCG_EBAY_RUNAME"),
            ebay_oauth_callback_endpoint=_https_endpoint("TCG_EBAY_OAUTH_CALLBACK_ENDPOINT"),
            ebay_oauth_encryption_key=_optional("TCG_EBAY_OAUTH_ENCRYPTION_KEY"),
            ebay_payment_policy_id=_optional("TCG_EBAY_PAYMENT_POLICY_ID"),
            ebay_return_policy_id=_optional("TCG_EBAY_RETURN_POLICY_ID"),
            ebay_fulfillment_policy_id=_optional("TCG_EBAY_FULFILLMENT_POLICY_ID"),
            ebay_merchant_location_key=_optional("TCG_EBAY_MERCHANT_LOCATION_KEY"),
            ebay_notification_endpoint=_https_endpoint("TCG_EBAY_NOTIFICATION_ENDPOINT"),
            ebay_notification_verification_token=_optional(
                "TCG_EBAY_NOTIFICATION_VERIFICATION_TOKEN"
            ),
            ebay_shared_store_owner_id=_optional("TCG_EBAY_SHARED_STORE_OWNER_ID"),
            shopify_seller_sync_enabled=_boolean("TCG_SHOPIFY_SELLER_SYNC_ENABLED", False),
            shopify_join_existing_pool_enabled=_boolean(
                "TCG_SHOPIFY_JOIN_EXISTING_POOL_ENABLED", False
            ),
            ebay_seller_sync_enabled=_boolean("TCG_EBAY_SELLER_SYNC_ENABLED", False),
            ebay_publish_enabled=_boolean("TCG_EBAY_PUBLISH_ENABLED", False),
            whatnot_api_token=_optional("TCG_WHATNOT_API_TOKEN"),
            whatnot_webhook_secret=_optional("TCG_WHATNOT_WEBHOOK_SECRET"),
            whatnot_seller_id=_optional("TCG_WHATNOT_SELLER_ID"),
            whatnot_dimension_profile_id=_optional("TCG_WHATNOT_DIMENSION_PROFILE_ID"),
            whatnot_publish_enabled=_boolean("TCG_WHATNOT_PUBLISH_ENABLED", False),
            whatnot_seller_sync_enabled=_boolean("TCG_WHATNOT_SELLER_SYNC_ENABLED", False),
            whatnot_fee_recording_enabled=_boolean("TCG_WHATNOT_FEE_RECORDING_ENABLED", False),
            whatnot_price_markup_bps=_bounded_int(
                "TCG_WHATNOT_PRICE_MARKUP_BPS", 0, minimum=0, maximum=10000
            ),
            ebay_price_markup_bps=_bounded_int(
                "TCG_EBAY_PRICE_MARKUP_BPS", 0, minimum=0, maximum=10000
            ),
            ebay_fee_cover_enabled=_boolean("TCG_EBAY_FEE_COVER_ENABLED", True),
            ebay_fee_recording_enabled=_boolean("TCG_EBAY_FEE_RECORDING_ENABLED", False),
            ebay_fee_variable_bps=_bounded_int(
                "TCG_EBAY_FEE_VARIABLE_BPS", 1125, minimum=0, maximum=5000
            ),
            ebay_per_order_fee_minor=_bounded_int(
                "TCG_EBAY_PER_ORDER_FEE_MINOR", 30, minimum=0, maximum=500
            ),
            ebay_per_order_fee_large_minor=_bounded_int(
                "TCG_EBAY_PER_ORDER_FEE_LARGE_MINOR", 40, minimum=0, maximum=500
            ),
            ebay_per_order_fee_threshold_minor=_bounded_int(
                "TCG_EBAY_PER_ORDER_FEE_THRESHOLD_MINOR", 1000, minimum=0, maximum=100000
            ),
            ebay_listing_fee_minor=_bounded_int(
                "TCG_EBAY_LISTING_FEE_MINOR", 30, minimum=0, maximum=500
            ),
            ebay_origin_postcode=_optional("TCG_EBAY_ORIGIN_POSTCODE"),
            ebay_alert_email=_optional("TCG_EBAY_ALERT_EMAIL"),
            ebay_standard_shipping_minor=_bounded_int(
                "TCG_EBAY_STANDARD_SHIPPING_MINOR", 499, minimum=0, maximum=50000
            ),
            ebay_handling_days=_bounded_int(
                "TCG_EBAY_HANDLING_DAYS", 2, minimum=0, maximum=30
            ),
            ebay_shipping_carrier_code=(
                os.getenv("TCG_EBAY_SHIPPING_CARRIER_CODE", "RoyalMail").strip()
                or "RoyalMail"
            ),
            ebay_shipping_service_code=(
                os.getenv("TCG_EBAY_SHIPPING_SERVICE_CODE", "UK_RoyalMailTracked").strip()
                or "UK_RoyalMailTracked"
            ),
            market_ingestion_enabled=_boolean("TCG_MARKET_INGESTION_ENABLED", False),
            book_ebay_context_enabled=_boolean("TCG_BOOK_EBAY_CONTEXT_ENABLED", False),
            book_ebay_context_daily_call_limit=_bounded_int(
                "TCG_BOOK_EBAY_CONTEXT_DAILY_CALL_LIMIT", 500, minimum=1, maximum=4000
            ),
            book_ebay_context_probe_isbn=_optional("TCG_BOOK_EBAY_CONTEXT_PROBE_ISBN"),
            ebay_asking_schedule_enabled=_boolean("TCG_EBAY_ASKING_SCHEDULE_ENABLED", True),
            asking_wide_stock_enabled=_failsafe_boolean("TCG_ASKING_WIDE_STOCK_ENABLED", False),
            asking_wide_daily_cap=_failsafe_int("TCG_ASKING_WIDE_DAILY_CAP", 2500, minimum=2500, maximum=4500),
            asking_batch_details_enabled=_failsafe_boolean("TCG_ASKING_BATCH_DETAILS_ENABLED", False),
            asking_dead_end_backoff_enabled=_failsafe_boolean("TCG_ASKING_DEAD_END_BACKOFF_ENABLED", False),
            asking_no_cardmarket_feed_enabled=_failsafe_boolean("TCG_ASKING_NO_CARDMARKET_FEED_ENABLED", False),
            asking_sports_cards_enabled=_failsafe_boolean("TCG_ASKING_SPORTS_CARDS_ENABLED", False),
            figure_market_enabled=_failsafe_boolean("TCG_FIGURE_MARKET_ENABLED", False),
            figure_market_display_enabled=_failsafe_boolean("TCG_FIGURE_MARKET_DISPLAY_ENABLED", False),
            figure_market_pictures_enabled=_failsafe_boolean("TCG_FIGURE_MARKET_PICTURES_ENABLED", False),
            football_listing_sweep_enabled=_failsafe_boolean("TCG_FOOTBALL_LISTING_SWEEP_ENABLED", False),
            football_listing_sweep_daily_calls=_bounded_int(
                "TCG_FOOTBALL_LISTING_SWEEP_DAILY_CALLS", 300, minimum=0, maximum=1500),
            library_coverage_enabled=_failsafe_boolean("TCG_LIBRARY_COVERAGE_ENABLED", False),
            sealed_prices_daily_enabled=_failsafe_boolean("TCG_SEALED_PRICES_DAILY_ENABLED", False),
            grading_check_enabled=_boolean("TCG_GRADING_CHECK_ENABLED", False),
            grading_cost_minor=_bounded_int("TCG_GRADING_COST_MINOR", 3800, minimum=0, maximum=100000),
            grading_selling_fee_bps=_bounded_int("TCG_GRADING_SELLING_FEE_BPS", 1300, minimum=0, maximum=5000),
            grading_asking_discount_bps=_bounded_int(
                "TCG_GRADING_ASKING_DISCOUNT_BPS", 1500, minimum=0, maximum=9000
            ),
            grading_min_profit_minor=_bounded_int(
                "TCG_GRADING_MIN_PROFIT_MINOR", 4000, minimum=0, maximum=1000000
            ),
            grading_daily_calls=_bounded_int("TCG_GRADING_DAILY_CALLS", 200, minimum=0, maximum=1000),
            grading_refresh_days=_bounded_int("TCG_GRADING_REFRESH_DAYS", 7, minimum=1, maximum=60),
            grading_stale_days=_bounded_int("TCG_GRADING_STALE_DAYS", 14, minimum=1, maximum=120),
            shopify_shop_domain=_shopify_domain("TCG_SHOPIFY_SHOP_DOMAIN"),
            shopify_client_id=_optional("TCG_SHOPIFY_CLIENT_ID"),
            shopify_client_secret=_optional("TCG_SHOPIFY_CLIENT_SECRET"),
            shopify_api_version=_shopify_api_version("TCG_SHOPIFY_API_VERSION", "2026-07"),
            shopify_webhook_endpoint=_https_endpoint("TCG_SHOPIFY_WEBHOOK_ENDPOINT"),
            shopify_location_gid=_optional("TCG_SHOPIFY_LOCATION_GID"),
            shopify_publication_gid=_optional("TCG_SHOPIFY_PUBLICATION_GID"),
            shopify_google_publication_gid=_optional("TCG_SHOPIFY_GOOGLE_PUBLICATION_GID"),
            shopify_whatnot_publication_id=_optional("TCG_SHOPIFY_WHATNOT_PUBLICATION_ID"),
            shopify_test_publish_enabled=_boolean("TCG_SHOPIFY_TEST_PUBLISH_ENABLED", False),
            shopify_publish_enabled=_boolean("TCG_SHOPIFY_PUBLISH_ENABLED", False),
            automation_command_secret=_optional("TCG_AUTOMATION_COMMAND_SECRET"),
            r2_reference_cache_apply_enabled=_boolean(
                "TCG_R2_REFERENCE_CACHE_APPLY_ENABLED", False
            ),
            shopify_catalogue_bootstrap_enabled=_boolean(
                "TCG_SHOPIFY_CATALOGUE_BOOTSTRAP_ENABLED", False
            ),
            shopify_catalogue_bootstrap_actor_user_id=_optional(
                "TCG_SHOPIFY_CATALOGUE_BOOTSTRAP_ACTOR_USER_ID"
            ),
            shopify_linked_draft_reconciliation_enabled=_boolean(
                "TCG_SHOPIFY_LINKED_DRAFT_RECONCILIATION_ENABLED", False
            ),
            shopify_linked_draft_reconciliation_apply=_boolean(
                "TCG_SHOPIFY_LINKED_DRAFT_RECONCILIATION_APPLY", False
            ),
            shopify_linked_draft_reconciliation_batch_id=_optional(
                "TCG_SHOPIFY_LINKED_DRAFT_RECONCILIATION_BATCH_ID"
            ),
            shopify_linked_draft_language_map_json=_optional(
                "TCG_SHOPIFY_LINKED_DRAFT_LANGUAGE_MAP_JSON"
            ),
            shopify_linked_draft_reconciliation_limit=_bounded_int(
                "TCG_SHOPIFY_LINKED_DRAFT_RECONCILIATION_LIMIT",
                500,
                minimum=1,
                maximum=5000,
            ),
            media_physical_photo_threshold_minor=_bounded_int(
                "TCG_MEDIA_PHYSICAL_PHOTO_THRESHOLD_MINOR",
                5_000,
                minimum=100,
                maximum=10_000_000,
            ),
            tcggraph_api_key=_optional("TCG_TCGGRAPH_API_KEY"),
            tcggraph_max_concurrency=_bounded_int(
                "TCG_TCGGRAPH_MAX_CONCURRENCY",
                8,
                minimum=1,
                maximum=20,
            ),
            cardtrader_api_token=_optional("TCG_CARDTRADER_API_TOKEN"),
            cardtrader_max_concurrency=_bounded_int(
                "TCG_CARDTRADER_MAX_CONCURRENCY",
                8,
                minimum=1,
                maximum=20,
            ),
            cardtrader_bulk_guides_enabled=_boolean(
                "TCG_CARDTRADER_BULK_GUIDES_ENABLED", False),
            cardtrader_bulk_guides_apply_enabled=_boolean(
                "TCG_CARDTRADER_BULK_GUIDES_APPLY_ENABLED", False),
            cardtrader_prices_enabled=_boolean("TCG_CARDTRADER_PRICES_ENABLED", False),
            cardtrader_bulk_guides_expansion_limit=_bounded_int(
                "TCG_CARDTRADER_BULK_GUIDES_EXPANSION_LIMIT", 15,
                minimum=1, maximum=30),
            drop_rate_daily_model_enabled=_boolean(
                "TCG_DROP_RATE_DAILY_MODEL_ENABLED", False),
            drop_rate_daily_model_apply_enabled=_boolean(
                "TCG_DROP_RATE_DAILY_MODEL_APPLY_ENABLED", False),
            drop_rate_daily_model_batch_limit=_bounded_int(
                "TCG_DROP_RATE_DAILY_MODEL_BATCH_LIMIT", 1000,
                minimum=1, maximum=1000),
            psa_public_api_token=_optional("TCG_PSA_PUBLIC_API_TOKEN"),
            stripe_secret_key=_optional("TCG_STRIPE_SECRET_KEY"),
            stripe_webhook_secret=_optional("TCG_STRIPE_WEBHOOK_SECRET"),
            stripe_connect_country=(
                os.getenv("TCG_STRIPE_CONNECT_COUNTRY", "GB").strip().upper() or "GB"
            ),
            stripe_connect_return_url=_https_endpoint("TCG_STRIPE_CONNECT_RETURN_URL"),
            stripe_connect_refresh_url=_https_endpoint("TCG_STRIPE_CONNECT_REFRESH_URL"),
            stripe_connect_live_enabled=_boolean("TCG_STRIPE_CONNECT_LIVE_ENABLED", False),
            stripe_payout_execution_enabled=_boolean(
                "TCG_STRIPE_PAYOUT_EXECUTION_ENABLED", False
            ),
            openai_api_key=_optional("TCG_OPENAI_API_KEY"),
            anthropic_api_key=_optional("TCG_ANTHROPIC_API_KEY"),
            recognition_model=(
                os.getenv("TCG_RECOGNITION_MODEL", "gpt-5.6-sol").strip()
                or "gpt-5.6-sol"
            ),
            recognition_exact_threshold_bps=_bounded_int(
                "TCG_RECOGNITION_EXACT_THRESHOLD_BPS",
                8200,
                minimum=5000,
                maximum=10000,
            ),
            recognition_min_margin_bps=_bounded_int(
                "TCG_RECOGNITION_MIN_MARGIN_BPS",
                1000,
                minimum=0,
                maximum=5000,
            ),
            recognition_high_value_review_minor=_bounded_int(
                "TCG_RECOGNITION_HIGH_VALUE_REVIEW_MINOR",
                50_000,
                minimum=100,
                maximum=100_000_000,
            ),
            recognition_max_image_bytes=_bounded_int(
                "TCG_RECOGNITION_MAX_IMAGE_BYTES",
                8_000_000,
                minimum=100_000,
                maximum=20_000_000,
            ),
            recognition_image_detail=_choice(
                "TCG_RECOGNITION_IMAGE_DETAIL", "high", RECOGNITION_IMAGE_DETAILS,
            ),
            recognition_max_output_tokens=_bounded_int(
                "TCG_RECOGNITION_MAX_OUTPUT_TOKENS",
                3000,
                minimum=800,
                maximum=16_000,
            ),
            recognition_reasoning_effort=_optional_choice(
                "TCG_RECOGNITION_REASONING_EFFORT", RECOGNITION_REASONING_EFFORTS,
            ),
            recognition_fast_model=_optional("TCG_RECOGNITION_FAST_MODEL"),
            recognition_fast_model_timeout_seconds=_bounded_int(
                "TCG_RECOGNITION_FAST_MODEL_TIMEOUT_SECONDS",
                20,
                minimum=5,
                maximum=45,
            ),
            recognition_client_concurrency=_bounded_int(
                "TCG_RECOGNITION_CLIENT_CONCURRENCY",
                2,
                minimum=1,
                maximum=6,
            ),
            recognition_per_user_max_in_flight=_bounded_int(
                "TCG_RECOGNITION_PER_USER_MAX_IN_FLIGHT",
                4,
                minimum=1,
                maximum=12,
            ),
            recognition_db_connections_per_scan=_bounded_int(
                "TCG_RECOGNITION_DB_CONNECTIONS_PER_SCAN",
                2,
                minimum=1,
                maximum=5,
            ),
            recognition_reference_downloads_per_scan=_bounded_int(
                "TCG_RECOGNITION_REFERENCE_DOWNLOADS_PER_SCAN",
                24,
                minimum=0,
                maximum=48,
            ),
            benchmark_photo_owner_ids=_uuid_list("TCG_BENCHMARK_PHOTO_OWNER_IDS"),
            capture_gate_enabled=_failsafe_boolean("TCG_CAPTURE_GATE_ENABLED", False),
            capture_gate_owner_ids=_lenient_uuid_list("TCG_CAPTURE_GATE_OWNER_IDS"),
            capture_gate_bottom_min=_failsafe_int("TCG_CAPTURE_GATE_BOTTOM_MIN", 0, minimum=0, maximum=2000),
            capture_gate_guide_min=_failsafe_int("TCG_CAPTURE_GATE_GUIDE_MIN", 0, minimum=0, maximum=4000),
            capture_gate_relative_pct=_failsafe_int("TCG_CAPTURE_GATE_RELATIVE_PCT", 90, minimum=50, maximum=100),
            capture_gate_window=_failsafe_int("TCG_CAPTURE_GATE_WINDOW", 6, minimum=2, maximum=20),
            capture_gate_zoom_pct=_failsafe_int("TCG_CAPTURE_GATE_ZOOM_PCT", 200, minimum=100, maximum=400),
            capture_gate_lens=_failsafe_choice("TCG_CAPTURE_GATE_LENS", "default", {"default", "virtual", "wide"}),
            capture_gate_fill_max_pct=_failsafe_int("TCG_CAPTURE_GATE_FILL_MAX_PCT", 103, minimum=80, maximum=130),
            capture_gate_fill_min_pct=_failsafe_int("TCG_CAPTURE_GATE_FILL_MIN_PCT", 70, minimum=40, maximum=100),
            capture_gate_ready_ms=_failsafe_int("TCG_CAPTURE_GATE_READY_MS", 300, minimum=0, maximum=3000),
            capture_gate_auto_anyway_ms=_failsafe_int("TCG_CAPTURE_GATE_AUTO_ANYWAY_MS", 4000, minimum=1000, maximum=20000),
            capture_blur_limit_bps=_bounded_int("TCG_CAPTURE_BLUR_LIMIT_BPS", 3200, minimum=1000, maximum=10000),
            capture_number_detail_limit_bps=_bounded_int("TCG_CAPTURE_NUMBER_DETAIL_LIMIT_BPS", 4000,
                                                         minimum=0, maximum=20000),
            capture_output_long_edge=_bounded_int("TCG_CAPTURE_OUTPUT_LONG_EDGE", 2800, minimum=1000, maximum=3000),
            capture_jpeg_quality_pct=_bounded_int("TCG_CAPTURE_JPEG_QUALITY_PCT", 92, minimum=70, maximum=98),
            capture_still_long_edge=_bounded_int("TCG_CAPTURE_STILL_LONG_EDGE", 2560, minimum=1000, maximum=4000),
            capture_use_anyway_after=_bounded_int("TCG_CAPTURE_USE_ANYWAY_AFTER", 2, minimum=1, maximum=6),
            capture_sharp_number_detail_bps=_bounded_int("TCG_CAPTURE_SHARP_NUMBER_DETAIL_BPS", 4000,
                                                         minimum=0, maximum=50000),
            cardsight_image_max_side=_bounded_int("TCG_CARDSIGHT_IMAGE_MAX_SIDE", 1024, minimum=512, maximum=2048),
            recognition_quick_match_enabled=_boolean(
                "TCG_RECOGNITION_QUICK_MATCH_ENABLED", True
            ),
            ocr_shadow_enabled=_boolean("TCG_OCR_SHADOW_ENABLED", True),
            ocr_reader_url=_optional("TCG_OCR_READER_URL"),
            ocr_reader_secret=_optional("TCG_OCR_READER_SECRET"),
            ocr_picture_signal_enabled=_failsafe_boolean("TCG_OCR_PICTURE_SIGNAL_ENABLED", False),
            ocr_picture_one_card_versions=_failsafe_boolean("TCG_OCR_PICTURE_ONE_CARD_VERSIONS", False),
            ocr_free_first_number_picture=_failsafe_boolean("TCG_FREE_FIRST_NUMBER_PICTURE", False),
            ocr_picture_exact_number=_failsafe_boolean("TCG_FREE_FIRST_PICTURE_EXACT_NUMBER", False),
            ocr_picture_neighbour_check=_failsafe_boolean("TCG_FREE_FIRST_PICTURE_NEIGHBOURS", False),
            ocr_free_first_number_name=_failsafe_boolean("TCG_FREE_FIRST_NUMBER_NAME", False),
            ocr_free_first_variant_picture=_failsafe_boolean("TCG_FREE_FIRST_VARIANT_PICTURE", False),
            paid_picture_check_enabled=_failsafe_boolean("TCG_PAID_PICTURE_CHECK_ENABLED", False),
            paid_picture_version_margin_bps=_failsafe_int("TCG_PAID_PICTURE_VERSION_MARGIN_BPS", 300,
                                                         minimum=50, maximum=5000),
            free_reader_watch_enabled=_failsafe_boolean("TCG_FREE_READER_WATCH_ENABLED", False),
            free_reader_name_band_enabled=_failsafe_boolean("TCG_FREE_READER_NAME_BAND_ENABLED", False),
            free_reader_name_band_det=_failsafe_choice("TCG_FREE_READER_NAME_BAND_DET", "960", {"960", "2000"}),
            free_reader_name_band_mode=_failsafe_choice("TCG_FREE_READER_NAME_BAND_MODE", "band", {"band", "whole"}),
            paid_check_shadow_enabled=_failsafe_boolean("TCG_PAID_CHECK_SHADOW_ENABLED", False),
            r7c_shadow_enabled=_failsafe_boolean("TCG_R7C_SHADOW", False),
            r7c_shadow_all_accounts=_failsafe_boolean("TCG_R7C_SHADOW_ALL_ACCOUNTS", False),
            r7c_reader_indexes_enabled=_failsafe_boolean("TCG_R7C_READER_INDEXES", False),
            r7c_trained_strip_enabled=_failsafe_boolean("TCG_R7C_TRAINED_STRIP", False),
            route_error_watch_enabled=_failsafe_boolean("TCG_ROUTE_ERROR_WATCH_ENABLED", True),
            job_failure_watch_enabled=_failsafe_boolean("TCG_JOB_FAILURE_WATCH_ENABLED", True),
            free_first_early_sheet_enabled=_failsafe_boolean("TCG_FREE_FIRST_EARLY_SHEET", False),
            stream_probe_enabled=_failsafe_boolean("TCG_STREAM_PROBE_ENABLED", False),
            korean_collection_enabled=_failsafe_boolean("TCG_KOREAN_COLLECTION_ENABLED", False),
            ocr_picture_margin_bps=_failsafe_int("TCG_OCR_PICTURE_MARGIN_BPS", 800, minimum=100, maximum=5000),
            ocr_picture_floor_bps=_failsafe_int("TCG_OCR_PICTURE_FLOOR_BPS", 5000, minimum=3000, maximum=9900),
            live_pre_read_enabled=_failsafe_boolean("TCG_LIVE_PRE_READ_ENABLED", False),
            live_pre_read_owner_ids=_lenient_uuid_list("TCG_LIVE_PRE_READ_OWNER_IDS"),
            scan_sell_enabled=_failsafe_boolean("TCG_SCAN_SELL_ENABLED", False),
            ui_shell_enabled=_failsafe_boolean("TCG_UI_SHELL_ENABLED", False),
            ui_collect_enabled=_failsafe_boolean("TCG_UI_COLLECT_ENABLED", False),
            ui_sell_enabled=_failsafe_boolean("TCG_UI_SELL_ENABLED", False),
            slab_cert_verifies_enabled=_failsafe_boolean("TCG_SLAB_CERT_VERIFIES_ENABLED", False),
            scan_sell_owner_ids=_lenient_uuid_list("TCG_SCAN_SELL_OWNER_IDS"),
            scan_sell_all_sellers=_failsafe_boolean("TCG_SCAN_SELL_ALL_SELLERS", False),
            recognition_auto_accept_enabled=_boolean(
                "TCG_RECOGNITION_AUTO_ACCEPT_ENABLED", False
            ),
            recognition_auto_accept_max_value_minor=_bounded_int(
                "TCG_RECOGNITION_AUTO_ACCEPT_MAX_VALUE_MINOR", 2_000, minimum=0, maximum=50_000
            ),
            recognition_auto_accept_min_number_confidence_bps=_bounded_int(
                "TCG_RECOGNITION_AUTO_ACCEPT_MIN_NUMBER_CONFIDENCE_BPS", 8000, minimum=8000, maximum=10000
            ),
            recognition_auto_accept_min_name_confidence_bps=_bounded_int(
                "TCG_RECOGNITION_AUTO_ACCEPT_MIN_NAME_CONFIDENCE_BPS", 9500, minimum=8000, maximum=10000
            ),
            recognition_auto_accept_min_language_confidence_bps=_bounded_int(
                "TCG_RECOGNITION_AUTO_ACCEPT_MIN_LANGUAGE_CONFIDENCE_BPS", 9500, minimum=8000, maximum=10000
            ),
            recognition_auto_accept_min_visual_bps=_bounded_int(
                "TCG_RECOGNITION_AUTO_ACCEPT_MIN_VISUAL_BPS", 9000, minimum=5000, maximum=10000
            ),
            recognition_auto_accept_min_visual_gap_bps=_bounded_int(
                "TCG_RECOGNITION_AUTO_ACCEPT_MIN_VISUAL_GAP_BPS", 800, minimum=100, maximum=5000
            ),
            recognition_quick_match_min_similarity_bps=_bounded_int(
                "TCG_RECOGNITION_QUICK_MATCH_MIN_SIMILARITY_BPS",
                9400,
                minimum=9000,
                maximum=10000,
            ),
            recognition_quick_match_min_margin_bps=_bounded_int(
                "TCG_RECOGNITION_QUICK_MATCH_MIN_MARGIN_BPS",
                1000,
                minimum=500,
                maximum=5000,
            ),
            recognition_quick_index_enabled=_boolean(
                "TCG_RECOGNITION_QUICK_INDEX_ENABLED", True
            ),
            recognition_quick_index_max_rows=_bounded_int(
                "TCG_RECOGNITION_QUICK_INDEX_MAX_ROWS",
                100_000,
                minimum=1_000,
                maximum=250_000,
            ),
        )


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings.from_env()
