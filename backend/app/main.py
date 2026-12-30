from __future__ import annotations

import asyncio
import logging
import os
from contextlib import asynccontextmanager
from pathlib import Path
from uuid import UUID, uuid4

import asyncpg
from fastapi import Depends, FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse

from .api import router
from .asset_versions import VersionedHTMLResponse as HTMLResponse  # /assets links get content fingerprints
from .ui_shell import mark_postage_labels, stamp_public, stamp_shell
from .settings import _failsafe_boolean
from .asset_versions import VersionedStaticFiles, asset_cache_control
from .http_compression import CompressTextMiddleware
from .static_types import register_static_types
from .http_etag import ReadETagMiddleware
from .db import DATABASE_WRITE_READY_SQL, DatabaseBusy, create_pool
from .request_deadlines import REQUEST_TOO_SLOW, request_deadline_seconds
from .job_database import JobDatabase
from .seller_channel_sync import router as seller_channel_sync_router
from .seller_hub_launch import router as seller_hub_launch_router
from .store_boost import router as store_boost_router
from .ui_shop import router as ui_shop_router, enabled as ui_shop_enabled
from .growth_report import router as growth_report_router
from .store_own_stock import router as store_own_stock_router
from .shopify_pool_prices import router as shopify_pool_prices_router
from .price_badge import router as price_badge_router
from .search_console import router as search_console_router
from .page_improver import router as page_improver_router
from .card_demand import router as wanted_router, founder_router as wanted_founder_router
from .store_blog import founder_router as blog_founder_router
from .stream_probe import router as stream_probe_router
from .seller_hub_shopify_sync import run_shopify_waitlist_sync
from .device_storage import router as device_storage_router
from .owner_inventory import router as owner_inventory_router
from .quick_sell import router as quick_sell_router
from .seller_checks import router as seller_checks_router
from .owner_imports import router as owner_csv_imports_router
from .founder_accounts import router as founder_accounts_router
from .access_control import require_platform_admin_request, router as access_control_router
from .action_required import router as action_required_router
from .automation_control import router as automation_control_router
from .automation_commands import router as automation_commands_router
from .drive_archive_api import router as drive_archive_router
from .automation_recovery import router as automation_recovery_router
from .finance import router as finance_router
from .founder_onboarding import router as founder_onboarding_router
from .free_canonical_media import router as free_canonical_media_router
from .grading_certificates import router as grading_certificates_router
from .grader_cert_check import router as grader_cert_check_router
from .media_api import router as media_api_router
from .expanded_artwork_coverage import router as expanded_artwork_coverage_router
from .ebay_privacy import router as ebay_privacy_router
from .ebay_sales import router as ebay_sales_router
from .ebay_shop_categories import router as ebay_shop_categories_router
from .ebay_fees import router as ebay_fees_router
from .ebay_refunds import router as ebay_refunds_router
from .ebay_oauth import router as ebay_oauth_router
from .whatnot_sales import router as whatnot_sales_router
from .imports import router as imports_router
from .import_enrichment import router as import_enrichment_router
from .import_review import router as import_review_router
from .inventory_intake import router as inventory_intake_router
from .owner_books import router as owner_books_router
from .book_recognition import router as book_recognition_router
from .catalogue_browser import router as catalogue_browser_router
from .catalogue_saved import router as catalogue_saved_router
from .owner_collectibles import router as owner_collectibles_router
from .football_checklist_api import router as football_checklist_router
from .football_prices import router as football_prices_router
from .football_cardsight_api import router as football_cardsight_router
from .book_ebay_context import router as book_ebay_context_router
from .inventory_intelligence import router as inventory_intelligence_router
from .inventory_market_values import router as inventory_market_values_router
from .inventory_state import router as inventory_state_router
from .inventory_sale_intent import router as inventory_sale_intent_router
from .identity_review import router as identity_review_router
from .condition_review import router as condition_review_router
from .competitive_intelligence_api import router as competitive_intelligence_router
from .competitive_intelligence_automation import router as competitive_intelligence_automation_router
from .collectible_identity import router as collectible_identity_router
from .ebay_call_ledger import use_pool as use_ebay_ledger_pool
from .market_adapter_config import configure_market_adapters
from .market_ingestion import router as market_ingestion_router
from .market_discovery import router as market_discovery_router
from .market_mappings import router as market_mappings_router
from .market_provider_probe import router as market_provider_probe_router
from .lovable_market_context import router as lovable_market_context_router
from .market_smoke import router as market_smoke_router
from .pricing import router as pricing_router
from .pricing_health import router as pricing_health_router
from .shopify_whatnot_channel import router as shopify_whatnot_channel_router, use_alert_pool as use_whatnot_alert_pool
from .shopify_weight_backfill import router as shopify_weight_backfill_router
from .cardmarket_product_sharing import router as cardmarket_product_sharing_router
from .yugioh_pictures import router as yugioh_pictures_router
from .r2_first_cardmarket import router as r2_first_cardmarket_router
from .whatnot_shopify_channel import router as whatnot_shopify_channel_router
from .live_market_refresh import run_live_market_refresh
from .payout_preferences import router as payout_preferences_router
from .owner_login import router as owner_login_router
from .owner_portal_api import router as owner_portal_api_router
from .owner_portal_finance import router as owner_portal_finance_router
from .owner_fulfillment import router as owner_fulfillment_router
from .order_posting import admin_router as order_posting_admin_router, router as order_posting_router
from .shipping_labels import (admin_router as shipping_labels_admin_router, labels_enabled as postage_labels_enabled,
                              router as shipping_labels_router)
from .order_status import admin_router as order_status_admin_router
from .order_labels import admin_router as order_labels_admin_router, router as order_labels_router
from .owner_onboarding import router as owner_onboarding_router
from .imported_benchmark_pricing import router as imported_benchmark_pricing_router
from .ebay_sold_pricing import router as ebay_sold_pricing_router
from .ebay_signed_in_research_api import router as ebay_research_router
from .pricing_preview import router as pricing_preview_router
from .recognition import router as recognition_router
from .recognition_benchmark_api import router as recognition_benchmark_router
from .recognition_shadow_report import router as recognition_shadow_router
from .recognition_picks import router as recognition_picks_router
from .live_pre_read import router as live_pre_read_router
from .recognition_scoreboard import router as recognition_scoreboard_router
from .recognition_cardsight_api import router as recognition_cardsight_router
from .recognition_cardsight_coverage import router as recognition_cardsight_coverage_router
from .recognition_auto_accept import router as recognition_auto_accept_router
from .recognition_vision import close_shared_vision_http_client
from .recognition_images import close_reference_http_client
from .catalogue_artwork import close_artwork_tasks
from .reference_library import router as reference_library_router
from .purchase_lots import router as purchase_lots_router
from .refunds import router as refunds_router
from .settings import get_settings
from .shopify import router as shopify_router
from .shopify_client import ShopifyApiError
from .shopify_catalogue_bootstrap import run_shopify_catalogue_bootstrap
from .shopify_linked_draft_reconciliation import run_linked_draft_reconciliation
from .shopify_pipeline import router as shopify_pipeline_router
from .comic_listing_preparation import router as comic_listing_preparation_router
from .comic_photo_review import router as comic_photo_review_router
from .shopify_pooling import router as shopify_pooling_router
from .shopify_published_pooling import router as shopify_published_pooling_router
from .shopify_readiness import router as shopify_readiness_router
from .shopify_one_off_jobs import router as shopify_one_off_jobs_router
from .reference_fingerprint_index_api import router as reference_fingerprint_index_router
from .storage_locations import router as storage_locations_router
from .object_storage_api import router as object_storage_router
from .object_storage import ObjectStorageConfig, ObjectStorageError

logger = logging.getLogger(__name__)
from .stripe_connect import router as stripe_connect_router
from .tcggraph_media import router as tcggraph_media_router
from .catalogue_profile_backfill import router as catalogue_profile_backfill_router
from .missing_printings import router as missing_printings_router
from .sale_ownership_report import router as sale_ownership_report_router
from .slab_grader_backfill import router as slab_grader_backfill_router
from .don_cards_cardtrader import router as don_cards_cardtrader_router
from .one_piece_japanese_official import router as one_piece_japanese_official_router
from .one_piece_english_promos import router as one_piece_english_promos_router
from .free_reader_health import router as free_reader_health_router
from .reader_indexes import router as reader_indexes_router
from .r7c_health import router as r7c_health_router
from .inventory_finish import router as inventory_finish_router
from .picture_feature_build import router as picture_feature_build_router
from .founder_exports import router as founder_exports_router
from .korean_collection import router as korean_scan_rows_router
from .missing_pictures import router as missing_pictures_router
from .coverage import router as coverage_router
from .printing_choices import router as printing_choices_router
from .library_coverage import router as library_coverage_router
from .printing_pick import router as printing_pick_router
from .scan_bench import router as scan_bench_router
from .free_reader_speed_check import router as free_reader_speed_check_router
from . import route_health
from .whatnot_synced_buy_it_now import router as whatnot_synced_buy_it_now_router
from .book_asking import router as book_asking_router
from .book_coverage import router as book_coverage_router
from .recognition_free_path_benchmark import router as recognition_free_path_benchmark_router
from .catalogue_library_links import router as catalogue_library_links_router
from .unlinked_stock_links import router as unlinked_stock_links_router
from .duplicate_row_repoint import router as duplicate_row_repoint_router
from .listing_names_report import router as listing_names_report_router
from .scanner_events import router as scanner_events_router


STATIC_DIR = Path(__file__).resolve().parent / "static"


def _valid_request_id(value: str | None) -> str:
    if value:
        try:
            return str(UUID(value))
        except ValueError:
            pass
    return str(uuid4())


def _ui_public_enabled() -> bool:
    """The public pages in the light look (TCG_UI_PUBLIC_ENABLED, default off)."""
    return _failsafe_boolean("TCG_UI_PUBLIC_ENABLED", False)


def _dashboard_html() -> str:
    html = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
    scripts = (
        '<script src="/assets/inventory-intake.js" defer></script>',
        '<script src="/assets/inventory-imports.js" defer></script>',
        '<script src="/assets/founder-finance.js?v=channel-fees-20261202" defer></script>',
        '<script src="/assets/founder-orders.js?v=20261209a" defer></script>',
        '<script src="/assets/founder-labels.js?v=1" defer></script>',
        '<script src="/assets/dashboard-shell.js?v=orders-20261129" defer></script>',
        '<script src="/assets/seller-invites.js" defer></script>',
        '<script src="/assets/order-labels.js?v=2" defer></script>',
        '<script src="/assets/identity-review.js" defer></script>',
        '<script src="/assets/scanner-instant.js?v=1" defer></script>',
        '<script src="/assets/slab-barcode-fallback.js?v=1" defer></script>',
        '<template id="dr-slab-barcode-reader"><script src="/assets/vendor/zxing-library-0.23.0.min.js"></script></template>',
        '<script src="/assets/scanner-flow.js?v=price-no-date-20261219" defer></script>',
        '<script src="/assets/recognition-scanner.js?v=scan-speed-20261202" defer></script>',
        '<script src="/assets/reference-library.js?v=2" defer></script>',
        '<script src="/assets/shopify-settings.js?v=comic-photo-20261101" defer></script>',
        '<script src="/assets/media-condition.js?v=scan-review-20261103" defer></script>',
        '<script src="/assets/market-smoke-panel.js?v=20261209a" defer></script>',
        '<script src="/assets/pricing-health-widget.js?v=monitor-20261112" defer></script>',
        '<script src="/assets/ebay-research-panel.js?v=review-only-20261112" defer></script>',
        '<script src="/assets/market-mapping-workbench.js" defer></script>',
        '<script src="/assets/reference-value-display.js?v=football-prices-20261220" defer></script>',
        '<script src="/assets/reference-value-source.js?v=football-prices-20261220" defer></script>',
        '<script src="/assets/market-value-column.js?v=grouped-reference-v5" defer></script>',
        '<script src="/assets/founder-workspace.js" defer></script>',
        '<script src="/assets/founder-accounts.js?v=unified-founders-20261104" defer></script>',
        '<script src="/assets/catalogue-title-art.js?v=3" defer></script>',
        '<script src="/assets/catalogue-browser.js?v=comics-marvel-dc-20261224" defer></script>',
        '<script src="/assets/catalogue-browser-entry.js?v=ux-20261103" defer></script>',
        '<script src="/assets/workspace-shell.js?v=ux-20261103" defer></script>',
        '<script src="/assets/collector-worlds.js?v=premium-navy-20261103" defer></script>',
        '<script src="/assets/account-experience.js?v=ux-20261103" defer></script>',
        '<script src="/assets/hub-experience.js?v=premium-navy-20261103" defer></script>',
        '<script src="/assets/owner-collectibles.js?v=metadata-20261104" defer></script>',
    )
    for script in scripts:
        if script not in html:
            html = html.replace("</body>", f"  {script}\n</body>")
    return html


def _log_unhandled(request: Request, request_id: str, exc: BaseException, *, sqlstate: str | None = None) -> None:
    """Leave a trace for every 500 without logging messages, SQL or secrets.

    Exception text can contain query parameters or provider payloads, so only
    the type, SQLSTATE and terminal code location are recorded (the same
    approach as the catalogue worker's safe error location).
    """
    trace = exc.__traceback__
    while trace is not None and trace.tb_next is not None:
        trace = trace.tb_next
    location = (
        f"{Path(trace.tb_frame.f_code.co_filename).name}:"
        f"{trace.tb_frame.f_code.co_name}:{trace.tb_lineno}"
        if trace else "unknown"
    )
    logger.error(
        "UNHANDLED_REQUEST_ERROR request_id=%s method=%s path=%s type=%s sqlstate=%s location=%s",
        request_id, request.method, request.url.path, type(exc).__name__, sqlstate or "-", location,
    )


def _database_error_response(exc: asyncpg.PostgresError, request_id: str) -> JSONResponse:
    """Translate known database guard failures without exposing SQL/provider details."""

    if exc.sqlstate == "55000":
        return JSONResponse(
            status_code=409,
            content={
                "detail": "Operation conflicts with an immutable or historical record state",
                "request_id": request_id,
            },
        )
    if exc.sqlstate == "23505":
        return JSONResponse(
            status_code=409,
            content={
                "detail": "Operation conflicts with an existing record",
                "request_id": request_id,
            },
        )
    if exc.sqlstate == "23503":
        return JSONResponse(
            status_code=409,
            content={
                "detail": "Operation conflicts with a referenced record",
                "request_id": request_id,
            },
        )
    if exc.sqlstate in {"23514", "23502"}:
        return JSONResponse(
            status_code=422,
            content={
                "detail": "Operation violates a data integrity rule",
                "request_id": request_id,
            },
        )
    return JSONResponse(
        status_code=500,
        content={"detail": "Internal server error", "request_id": request_id},
    )


def create_app() -> FastAPI:
    settings = get_settings()
    try:
        mirror_config = ObjectStorageConfig.from_env()
    except ObjectStorageError:
        mirror_config = None
    # Origin only: signed links live under the endpoint's path (Supabase uses
    # /storage/v1/s3/...), and a CSP source with a path matches that exact path.
    r2_img_origin = (" " + mirror_config.origin) if (
        mirror_config and any(os.getenv(flag, 'false').lower() in ('true', '1') for flag in (
            'TCG_R2_MEDIA_DELIVERY_ENABLED', 'TCG_R2_REFERENCE_CACHE_DELIVERY_ENABLED'))
    ) else ""
    configure_market_adapters(settings)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        app.state.db_pool = await create_pool(settings)
        use_whatnot_alert_pool(app.state.db_pool)
        # Request-time eBay callers charge the shared daily ledger through it.
        use_ebay_ledger_pool(app.state.db_pool)
        # DR-OPS-1: every background task below receives this separate pool and
        # advisory-lock session. app.state.db_pool serves API requests only, so
        # refresh jobs can never again hold the connections routes need.
        app.state.job_db = job_db = await JobDatabase.open(settings)
        bootstrap_task: asyncio.Task | None = None
        linked_draft_task: asyncio.Task | None = None
        market_task: asyncio.Task | None = None
        maintenance_tasks=[]
        # Owner-free catalogue data should be warmed before customers browse.
        # The existing maintenance identity supplies RLS context; index
        # downloading/building stays asynchronous and never blocks readiness.
        from . import catalogue_r2_live, catalogue_r2_market
        from . import r2_first_import, r2_first_service
        from .database_capacity import operator_bulk_hold_requested
        # A Pro capacity activation must not restart separate R2-first or eBay
        # provider importers while read-only pricing/media review is pending.
        # The daily loop stays alive for archive/backlog checks, but its
        # catalogue/price/media write passes use the held capacity preflight.
        bulk_held = operator_bulk_hold_requested()
        if bulk_held:
            logger.warning("CATALOGUE_OPERATOR_BULK_HOLD active; R2-first and eBay market jobs suppressed")
        if settings.catalogue_maintenance_actor_user_id and r2_first_service.enabled():
            maintenance_tasks.append(asyncio.create_task(r2_first_service.prewarm(
                job_db, UUID(settings.catalogue_maintenance_actor_user_id))))
        if not bulk_held and os.getenv('TCG_R2_FIRST_IMPORT_SOURCES', '').strip():
            if settings.catalogue_maintenance_actor_user_id:
                maintenance_tasks.append(asyncio.create_task(r2_first_import.run_loop(
                    job_db, settings.catalogue_maintenance_actor_user_id)))
            else:
                logger.error('R2-first catalogue import requires an authorised actor')
        if settings.catalogue_maintenance_actor_user_id and catalogue_r2_live.enabled('DELIVERY'):
            maintenance_tasks.append(asyncio.create_task(
                catalogue_r2_live.prewarm(
                    job_db, settings.catalogue_maintenance_actor_user_id,
                )
            ))
        if settings.catalogue_maintenance_actor_user_id and catalogue_r2_market.enabled('DELIVERY'):
            maintenance_tasks.append(asyncio.create_task(
                catalogue_r2_market.prewarm(
                    job_db, settings.catalogue_maintenance_actor_user_id,
                )
            ))
        if settings.shopify_waitlist_sync_enabled:
            maintenance_tasks.append(asyncio.create_task(
                run_shopify_waitlist_sync(job_db, settings)
            ))
        from .r2_reference_images import worker_enabled, run_reference_mirror_loop
        if worker_enabled() and settings.catalogue_maintenance_actor_user_id:
            maintenance_tasks.append(asyncio.create_task(run_reference_mirror_loop(
                job_db, settings.catalogue_maintenance_actor_user_id)))
        # Plan 16 WP-C2: hourly read of Shopify delivery for posted cards.
        if settings.catalogue_maintenance_actor_user_id and os.getenv('TCG_DELIVERY_REFRESH_ENABLED', 'true').strip().lower() != 'false':
            from .order_posting import run_delivery_refresh_loop
            maintenance_tasks.append(asyncio.create_task(run_delivery_refresh_loop(
                job_db, settings.catalogue_maintenance_actor_user_id)))
        # Plan 16 WP-C3: hourly release of seller funds 7 days after delivery.
        if settings.catalogue_maintenance_actor_user_id and os.getenv('TCG_FUNDS_RELEASE_ENABLED', 'true').strip().lower() != 'false':
            from .funds_release import run_funds_release_loop
            maintenance_tasks.append(asyncio.create_task(run_funds_release_loop(
                job_db, settings.catalogue_maintenance_actor_user_id)))
        # Whatnot channel: re-read missed orders every five minutes. Started only
        # when the stock switch is on (TCG_WHATNOT_SELLER_SYNC_ENABLED, default
        # off), so with it off nothing here touches Whatnot or its tables.
        from .whatnot_sales import run_whatnot_reconciliation_loop, sync_enabled as whatnot_sync_enabled
        if whatnot_sync_enabled(settings):
            maintenance_tasks.append(asyncio.create_task(run_whatnot_reconciliation_loop(job_db)))
        # CardSight stopgap: its short-lived suggestions are purged on a
        # schedule (memory only; never kept past 24 h). Cheap; always on.
        from .recognition_cardsight import run_suggestion_purge_loop
        maintenance_tasks.append(asyncio.create_task(run_suggestion_purge_loop()))
        # 7 Dec 2026: free-reader watch (reader-error alert, live-speed check after deploys). Off by default.
        if settings.free_reader_watch_enabled and settings.catalogue_maintenance_actor_user_id and settings.ocr_reader_url:
            from .free_reader_speed_check import run_watch_loop
            maintenance_tasks.append(asyncio.create_task(run_watch_loop(job_db, settings)))
        # 8 Dec 2026: route error watch: a founder alert when a route keeps failing (TCG_ROUTE_ERROR_WATCH_ENABLED).
        if settings.route_error_watch_enabled and settings.catalogue_maintenance_actor_user_id:
            maintenance_tasks.append(asyncio.create_task(route_health.run_watch_loop(
                job_db, UUID(str(settings.catalogue_maintenance_actor_user_id)))))
        # 11 Dec 2026: scheduled job watch: a founder alert when a job has failed 2 days running
        # (job_health.py, TCG_JOB_FAILURE_WATCH_ENABLED). Its first check, a minute after start, is the backfill.
        if settings.job_failure_watch_enabled and settings.catalogue_maintenance_actor_user_id:
            from . import job_health
            maintenance_tasks.append(asyncio.create_task(job_health.run_watch_loop(
                job_db, UUID(str(settings.catalogue_maintenance_actor_user_id)))))
        # Kept scan photos: hourly retention cleanup (TCG_SCAN_PHOTO_CLEANUP_ENABLED, default on).
        from .recognition_scan_photos import cleanup_enabled as scan_photo_cleanup_enabled
        if settings.catalogue_maintenance_actor_user_id and scan_photo_cleanup_enabled():
            from .recognition_scan_photos import run_scan_photo_cleanup_loop
            maintenance_tasks.append(asyncio.create_task(run_scan_photo_cleanup_loop(
                job_db, settings.catalogue_maintenance_actor_user_id)))
        # Plan 30 part 2: nightly card and set pages (TCG_CARD_PAGES_ENABLED, default off; the loop
        # checks the switch each night and writes nothing until the Shopify page types exist).
        if settings.catalogue_maintenance_actor_user_id:
            from . import card_pages
            maintenance_tasks.append(asyncio.create_task(card_pages.run_loop(
                job_db, settings, settings.catalogue_maintenance_actor_user_id)))
            # Plan 31 P3: nightly drop_rate.own_stock marks for the own-stock basket discount
            # (TCG_OWN_STOCK_MARKER_ENABLED, default off).
            from . import store_own_stock
            maintenance_tasks.append(asyncio.create_task(store_own_stock.run_loop(
                job_db, settings, settings.catalogue_maintenance_actor_user_id)))
            # Google channel watch: every six hours, take live listings the standing rule withholds
            # (SAMPLE or wrong-printing picture) off Google & YouTube only
            # (TCG_GOOGLE_WITHHOLD_WATCH_ENABLED, default on; never offers anything).
            from . import shopify_google_watch
            maintenance_tasks.append(asyncio.create_task(shopify_google_watch.run_loop(
                job_db, settings, settings.catalogue_maintenance_actor_user_id)))
            # Plan 31: daily Search Console read (quiet until TCG_GSC_SERVICE_ACCOUNT_JSON is set).
            from . import search_console
            maintenance_tasks.append(asyncio.create_task(search_console.run_loop(
                job_db, settings.catalogue_maintenance_actor_user_id)))
            # Weekly tests of search titles and descriptions on card and set pages against holdout pages
            # (page_improver.py). Quiet unless TCG_PAGE_IMPROVER_ENABLED=true and migration 20261230200000 is applied.
            from . import page_improver
            maintenance_tasks.append(asyncio.create_task(page_improver.run_loop(
                job_db, settings, settings.catalogue_maintenance_actor_user_id)))
            # Plan 31 engine 2: the wanted list (demand per card), nightly (TCG_WANTED_LIST_ENABLED, default on).
            from . import card_demand
            maintenance_tasks.append(asyncio.create_task(card_demand.run_loop(
                job_db, settings, settings.catalogue_maintenance_actor_user_id)))
            # Plan 31: the store blog, its own short daily loop (TCG_STORE_BLOG_ENABLED, default off).
            from . import store_blog
            maintenance_tasks.append(asyncio.create_task(store_blog.run_loop(
                job_db, settings, settings.catalogue_maintenance_actor_user_id)))
            # Football card library (football_checklist.py): daily polite crawl + season publish.
            # Quiet unless TCG_FOOTBALL_CHECKLIST_LOAD_ENABLED=true and its migration is applied;
            # each pass also honours CATALOGUE_OPERATOR_BULK_HOLD.
            from . import football_checklist
            maintenance_tasks.append(asyncio.create_task(football_checklist.run_loop(
                job_db, settings.catalogue_maintenance_actor_user_id)))
            # Football pictures and prices from CardSight (football_cardsight_live.py): expired
            # cache rows and memory entries purged every 30 minutes (CardSight terms 3(c)).
            from .football_cardsight_api import run_cache_purge_loop
            maintenance_tasks.append(asyncio.create_task(run_cache_purge_loop(
                job_db, settings.catalogue_maintenance_actor_user_id)))
            # Football listings for the own-price model (football_listing_sweep.py). Quiet unless
            # TCG_FOOTBALL_LISTING_SWEEP_ENABLED=true and its migration is applied.
            from . import football_listing_sweep
            maintenance_tasks.append(asyncio.create_task(football_listing_sweep.run_loop(
                job_db, settings, settings.catalogue_maintenance_actor_user_id)))
            # Football prices from those listings (football_prices.py). Quiet unless
            # TCG_FOOTBALL_PRICES_ENABLED=true and migration 20261220100000 is applied.
            from . import football_prices
            maintenance_tasks.append(asyncio.create_task(football_prices.run_loop(
                job_db, settings.catalogue_maintenance_actor_user_id)))
            # Naruto prices from an eBay UK sweep by set (naruto_set_sweep.py, 24 Dec 2026). Quiet
            # unless TCG_NARUTO_SET_SWEEP_ENABLED=true; calls only from TCG_EBAY_SHARE_NARUTO.
            from . import naruto_set_sweep
            maintenance_tasks.append(asyncio.create_task(naruto_set_sweep.run_loop(
                job_db, settings, settings.catalogue_maintenance_actor_user_id)))
        app.state.shopify_sync_wakeup = None
        from .catalogue_maintenance import run_loop
        for enabled,shopify in ((settings.catalogue_daily_refresh_enabled,False),(settings.shopify_auto_sync_enabled,True)):
            if enabled and settings.catalogue_maintenance_actor_user_id:
                wakeup = asyncio.Event() if shopify else None
                if shopify:app.state.shopify_sync_wakeup = wakeup
                maintenance_tasks.append(asyncio.create_task(run_loop(job_db,settings,shopify=shopify,wakeup=wakeup)))
            elif enabled:
                logger.error('Catalogue maintenance requires an authorised actor')
        if settings.ebay_market_refresh_enabled and not bulk_held:
            if not settings.trawl_api_key or not settings.ebay_market_refresh_actor_user_id:
                logger.error("Live eBay market refresh enabled without required provider/actor configuration")
            else:
                market_task = asyncio.create_task(run_live_market_refresh(job_db, settings))
        shopify_config_complete = all(
            (
                settings.shopify_shop_domain,
                settings.shopify_client_id,
                settings.shopify_client_secret,
                settings.shopify_location_gid,
                settings.shopify_publication_gid,
                settings.shopify_catalogue_bootstrap_actor_user_id,
            )
        )
        logger.warning(
            "Shopify catalogue bootstrap startup: enabled=%s config_complete=%s",
            settings.shopify_catalogue_bootstrap_enabled,
            shopify_config_complete,
        )
        if settings.shopify_catalogue_bootstrap_enabled:
            bootstrap_task = asyncio.create_task(
                run_shopify_catalogue_bootstrap(job_db, settings)
            )

            def _bootstrap_done(task: asyncio.Task) -> None:
                if task.cancelled():
                    logger.warning("Shopify catalogue bootstrap task was cancelled")
                    return
                try:
                    result = task.result()
                except Exception:
                    logger.exception("Shopify catalogue bootstrap task failed")
                else:
                    logger.warning(
                        "Shopify catalogue bootstrap task finished: %s",
                        result,
                    )

            bootstrap_task.add_done_callback(_bootstrap_done)
            app.state.shopify_catalogue_bootstrap_task = bootstrap_task

        if settings.shopify_linked_draft_reconciliation_enabled:
            linked_draft_task = asyncio.create_task(
                run_linked_draft_reconciliation(job_db, settings)
            )

            def _linked_draft_done(task: asyncio.Task) -> None:
                if task.cancelled():
                    logger.warning("Shopify linked-draft reconciliation was cancelled")
                    return
                try:
                    result = task.result()
                except Exception:
                    logger.exception("Shopify linked-draft reconciliation failed")
                else:
                    logger.warning(
                        "Shopify linked-draft reconciliation finished: %s",
                        result,
                    )

            linked_draft_task.add_done_callback(_linked_draft_done)
            app.state.shopify_linked_draft_reconciliation_task = linked_draft_task
        try:
            yield
        finally:
            for task in (bootstrap_task, linked_draft_task, market_task,*maintenance_tasks):
                if task is not None and not task.done():
                    task.cancel()
                    try:
                        await task
                    except asyncio.CancelledError:
                        pass
                elif task is not None:
                    try:
                        task.result()
                    except Exception:
                        pass
            await close_shared_vision_http_client()
            await close_artwork_tasks()
            await close_reference_http_client()
            await r2_first_service.close()
            await job_db.close()
            use_ebay_ledger_pool(None)
            await app.state.db_pool.close()

    app = FastAPI(
        title="Drop Rate API",
        version="1.5.0",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        lifespan=lifespan,
    )
    app.state.settings = settings

    @app.middleware("http")
    async def request_context(request: Request, call_next):
        request_id = _valid_request_id(request.headers.get("X-Request-ID"))
        request.state.request_id = request_id
        if (
            request.method.upper() == "POST"
            and request.url.path.startswith("/api/v1/market/ingestion/")
            and not settings.market_ingestion_enabled
        ):
            response = JSONResponse(
                status_code=409,
                content={
                    "detail": "Production market ingestion is disabled until provider access is explicitly approved",
                    "request_id": request_id,
                },
            )
        else:
            try:
                # Plan 17 WP-B: long endpoints get an overall deadline so a slow
                # provider or database produces a clear answer, not a hang.
                deadline = request_deadline_seconds(request.method, request.url.path)
                if deadline is None:
                    response = await call_next(request)
                else:
                    async with asyncio.timeout(deadline):
                        response = await call_next(request)
            except DatabaseBusy as exc:
                response = JSONResponse(
                    status_code=503,
                    content={"detail": str(exc), "request_id": request_id},
                    headers={"Retry-After": "5"},
                )
            except TimeoutError:
                logger.warning("REQUEST_DEADLINE_EXCEEDED request_id=%s method=%s path=%s",
                               request_id, request.method, request.url.path)
                response = JSONResponse(
                    status_code=504,
                    content={"detail": REQUEST_TOO_SLOW, "request_id": request_id},
                    headers={"Retry-After": "5"},
                )
            except asyncpg.PostgresError as exc:
                response = _database_error_response(exc, request_id)
                if response.status_code >= 500:
                    _log_unhandled(request, request_id, exc, sqlstate=exc.sqlstate)
            except ShopifyApiError as exc:
                response = JSONResponse(
                    status_code=502,
                    content={
                        "detail": "Shopify operation failed",
                        "retryable": exc.retryable,
                        "request_id": request_id,
                    },
                )
            except Exception as exc:
                _log_unhandled(request, request_id, exc)
                response = JSONResponse(
                    status_code=500,
                    content={"detail": "Internal server error", "request_id": request_id},
                )
        # 8 Dec 2026: every answer is counted per route for the route error watch (route_health.py).
        route_health.record(request.method, request.scope.get("route"), response.status_code)
        response.headers["X-Request-ID"] = request_id
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        # Only exact, authenticated shared-reference imagery is cacheable.
        # All API JSON, sessions, personal scans and financial data remain no-store.
        reference_image = (request.method.upper() == 'GET'
            and request.url.path == '/api/v1/catalogue-browser/reference-image'
            and response.status_code == 200)
        # Public code and style files under /assets may be reused by the
        # browser: versioned (?v=) for a day, otherwise revalidated each time
        # (ETag/Last-Modified make that a cheap 304). Never applied to pages,
        # API responses or anything personal.
        static_asset = (request.method.upper() in {'GET', 'HEAD'}
            and request.url.path.startswith('/assets/')
            and response.status_code in {200, 304})
        # The embeddable price badge (price_badge.py) is shown on other sites: its own public
        # cache time stands, so every page view of a blog does not reach this API.
        public_badge = (request.method.upper() in {'GET', 'HEAD'}
            and request.url.path.startswith('/api/v1/public/badge/')
            and response.status_code == 200)
        if public_badge:
            pass
        elif static_asset:
            # ?v= equal to the file's current fingerprint: a year, immutable.
            # A hand-written ?v= tag: a day. No ?v=: revalidate (asset_versions.py).
            response.headers["Cache-Control"] = asset_cache_control(
                request.url.path, request.query_params.get('v'))
        elif not (reference_image and response.headers.get('Cache-Control', '').startswith('private, max-age=')):
            response.headers["Cache-Control"] = "no-store"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Permissions-Policy"] = "camera=(self), microphone=(), geolocation=()"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; "
            "script-src 'self'; style-src 'self'; "
            f"img-src 'self' data: blob: https://assets.tcgdex.net https://cards.scryfall.io https://cards.lorcast.io https://www.pokemon-card.com https://cards.tcggraph.io https://covers.openlibrary.org https://archive.org/download/ https://*.us.archive.org/view_archive.php https://i.ebayimg.com https://onepiece-cardgame.com https://www.onepiece-cardgame.com https://*.onepiece-cardgame.com https://www.dbs-cardgame.com https://narutocardgame.gg https://cardtrader.com https://www.cardtrader.com https://upload.wikimedia.org https://images.prismic.io https://cdn.shopify.com https://*.shopifycdn.com https://*.shopifycdn.net{r2_img_origin}; "
            f"connect-src 'self' {settings.supabase_url}; "
            "font-src 'self'; frame-ancestors 'none'; base-uri 'self'; form-action 'self'"
        )
        return response

    # Added after request_context, so they wrap it and see its final headers.
    # Safe reads get an ETag and "private, no-cache" (http_etag.py lists them;
    # money endpoints are never listed and stay no-store). Outermost: text
    # responses are gzipped for clients that accept it (http_compression.py).
    app.add_middleware(ReadETagMiddleware)
    app.add_middleware(CompressTextMiddleware, minimum_size=1024)

    @app.get("/app", include_in_schema=False)
    @app.get("/", include_in_schema=False)
    async def dashboard(request: Request) -> HTMLResponse:
        if request.url.hostname == "app.droprate.co.uk" and request.url.path == "/":
            return HTMLResponse(stamp_public((STATIC_DIR / "seller-hub-launch.html").read_text(encoding="utf-8"),
                                             enabled=_ui_public_enabled(), kind="landing"))
        return HTMLResponse(stamp_public(_dashboard_html(), enabled=_ui_public_enabled(), kind="auth"))

    @app.api_route("/riot.txt", methods=["GET", "HEAD"], include_in_schema=False)
    async def riot_domain_verification() -> FileResponse:
        """Public Riot domain verification; exact bytes live in riot.txt."""
        return FileResponse(STATIC_DIR / "riot.txt", media_type="text/plain")

    @app.get("/seller-hub", include_in_schema=False)
    async def seller_hub_launch() -> HTMLResponse:
        return HTMLResponse(stamp_public((STATIC_DIR / "seller-hub-launch.html").read_text(encoding="utf-8"),
                                             enabled=_ui_public_enabled(), kind="landing"))

    @app.get("/founders", include_in_schema=False)
    async def founder_operations() -> HTMLResponse:
        # Presentation is public, like /app. All data/actions retain their
        # authenticated founder dependencies; a URL is never a permission.
        html = _dashboard_html().replace(
            "</head>", '<link rel="stylesheet" href="/assets/founder-dashboard.css?v=unified-20261104"></head>'
        ).replace(
            "</body>", '<script src="/assets/founder-operations.js?v=unified-20261104" defer></script></body>'
        )
        return HTMLResponse(html)

    @app.get("/join", include_in_schema=False)
    async def founder_join() -> HTMLResponse:
        return HTMLResponse((STATIC_DIR / "join.html").read_text(encoding="utf-8"))

    @app.get("/owner", include_in_schema=False)
    async def owner_portal() -> HTMLResponse:
        return HTMLResponse(mark_postage_labels(stamp_shell(
            (STATIC_DIR / "owner.html").read_text(encoding="utf-8"),
            enabled=getattr(settings, "ui_shell_enabled", False),
            shop=ui_shop_enabled(),
            collect=getattr(settings, "ui_collect_enabled", False),
            sell=getattr(settings, "ui_sell_enabled", False)), enabled=postage_labels_enabled()))

    @app.get("/owner/join", include_in_schema=False)
    async def owner_join() -> HTMLResponse:
        return HTMLResponse(stamp_public((STATIC_DIR / "owner-join.html").read_text(encoding="utf-8"),
                                         enabled=_ui_public_enabled(), kind="auth"))

    @app.get("/storage-notice", include_in_schema=False)
    async def storage_notice() -> HTMLResponse:
        return HTMLResponse((STATIC_DIR / "storage-notice.html").read_text(encoding="utf-8"))

    @app.get("/sw.js", include_in_schema=False)
    async def service_worker() -> FileResponse:
        # Served from the root so it can answer for /assets/. It keeps static,
        # fingerprinted files only and never an API answer (service-worker.js).
        # request_context marks it no-store, so a new worker is picked up at once.
        return FileResponse(STATIC_DIR / "service-worker.js", media_type="text/javascript")

    @app.get("/api/v1/public-config", include_in_schema=False)
    async def public_config() -> dict:
        return {
            "supabase_url": settings.supabase_url,
            "publishable_key": settings.supabase_publishable_key,
        }

    @app.get("/health/live")
    async def live() -> dict:
        return {"status": "ok", "service": "drop-rate-api", "environment": settings.environment}

    @app.get("/health/ready")
    async def ready(request: Request):
        try:
            async with request.app.state.db_pool.acquire() as connection:
                writable = await connection.fetchval(DATABASE_WRITE_READY_SQL)
            if writable is False:
                return JSONResponse(
                    status_code=503,
                    content={"status": "not_ready", "database": "read_only"},
                )
            if writable is not True:
                raise RuntimeError("Unexpected readiness response")
        except Exception:
            return JSONResponse(status_code=503, content={"status": "not_ready", "database": "unavailable"})
        # 19 Dec 2026: optionally hold a new deployment back until the file catalogues answer
        # (TCG_READY_WAITS_FOR_CATALOGUE_SECONDS, default 0 = off; fails open after the wait).
        from . import r2_first_service
        if r2_first_service.warm_pending():
            return JSONResponse(status_code=503, content={"status": "not_ready", "catalogue": "warming"})
        return {"status": "ready", "database": "connected"}

    register_static_types()  # /assets types never depend on the host's MIME database
    app.mount("/assets", VersionedStaticFiles(directory=STATIC_DIR), name="assets")
    app.include_router(router)
    app.include_router(seller_hub_launch_router)
    app.include_router(store_boost_router)
    app.include_router(ui_shop_router)
    app.include_router(growth_report_router)
    app.include_router(store_own_stock_router)
    app.include_router(shopify_pool_prices_router)
    app.include_router(price_badge_router)
    app.include_router(search_console_router)
    app.include_router(page_improver_router)
    app.include_router(wanted_router)
    app.include_router(wanted_founder_router)
    app.include_router(blog_founder_router)
    app.include_router(stream_probe_router)
    app.include_router(access_control_router)
    app.include_router(founder_accounts_router)
    app.include_router(seller_channel_sync_router)
    # Before owner_inventory_router: /inventory/changes must not be read as /inventory/{inventory_id}.
    app.include_router(device_storage_router)
    app.include_router(owner_inventory_router)
    app.include_router(quick_sell_router)
    app.include_router(comic_listing_preparation_router)
    app.include_router(owner_books_router)
    app.include_router(book_recognition_router)
    app.include_router(owner_csv_imports_router)
    app.include_router(action_required_router, dependencies=[Depends(require_platform_admin_request)])
    app.include_router(automation_control_router)
    app.include_router(automation_commands_router)
    app.include_router(drive_archive_router)
    app.include_router(automation_recovery_router)
    app.include_router(finance_router)
    app.include_router(founder_onboarding_router)
    app.include_router(grading_certificates_router)
    app.include_router(grader_cert_check_router)
    app.include_router(media_api_router)
    app.include_router(expanded_artwork_coverage_router, dependencies=[Depends(require_platform_admin_request)])
    app.include_router(free_canonical_media_router, dependencies=[Depends(require_platform_admin_request)])
    app.include_router(collectible_identity_router, dependencies=[Depends(require_platform_admin_request)])
    app.include_router(ebay_privacy_router)
    app.include_router(ebay_sales_router)
    app.include_router(ebay_shop_categories_router)
    app.include_router(ebay_fees_router)
    app.include_router(ebay_refunds_router)
    app.include_router(ebay_oauth_router)
    app.include_router(whatnot_sales_router)
    app.include_router(refunds_router)
    app.include_router(pricing_router, dependencies=[Depends(require_platform_admin_request)])
    app.include_router(pricing_health_router)
    app.include_router(shopify_whatnot_channel_router)
    app.include_router(shopify_weight_backfill_router)
    app.include_router(cardmarket_product_sharing_router)
    app.include_router(yugioh_pictures_router)
    app.include_router(r2_first_cardmarket_router)
    app.include_router(whatnot_shopify_channel_router)
    app.include_router(payout_preferences_router)
    app.include_router(owner_login_router)
    app.include_router(owner_portal_api_router)
    app.include_router(owner_portal_finance_router)
    app.include_router(owner_fulfillment_router)
    app.include_router(order_posting_router)
    app.include_router(order_posting_admin_router, dependencies=[Depends(require_platform_admin_request)])
    app.include_router(shipping_labels_router)
    app.include_router(shipping_labels_admin_router, dependencies=[Depends(require_platform_admin_request)])
    app.include_router(order_status_admin_router, dependencies=[Depends(require_platform_admin_request)])
    app.include_router(order_labels_router)
    app.include_router(order_labels_admin_router, dependencies=[Depends(require_platform_admin_request)])
    app.include_router(owner_onboarding_router)
    app.include_router(imported_benchmark_pricing_router, dependencies=[Depends(require_platform_admin_request)])
    app.include_router(ebay_sold_pricing_router, dependencies=[Depends(require_platform_admin_request)])
    app.include_router(ebay_research_router, dependencies=[Depends(require_platform_admin_request)])
    app.include_router(pricing_preview_router, dependencies=[Depends(require_platform_admin_request)])
    app.include_router(market_ingestion_router, dependencies=[Depends(require_platform_admin_request)])
    app.include_router(market_mappings_router, dependencies=[Depends(require_platform_admin_request)])
    app.include_router(market_discovery_router, dependencies=[Depends(require_platform_admin_request)])
    app.include_router(market_provider_probe_router, dependencies=[Depends(require_platform_admin_request)])
    app.include_router(lovable_market_context_router, dependencies=[Depends(require_platform_admin_request)])
    app.include_router(market_smoke_router, dependencies=[Depends(require_platform_admin_request)])
    app.include_router(imports_router, dependencies=[Depends(require_platform_admin_request)])
    app.include_router(import_enrichment_router, dependencies=[Depends(require_platform_admin_request)])
    app.include_router(import_review_router, dependencies=[Depends(require_platform_admin_request)])
    app.include_router(inventory_intake_router, dependencies=[Depends(require_platform_admin_request)])
    app.include_router(inventory_intelligence_router, dependencies=[Depends(require_platform_admin_request)])
    app.include_router(inventory_market_values_router, dependencies=[Depends(require_platform_admin_request)])
    app.include_router(inventory_state_router, dependencies=[Depends(require_platform_admin_request)])
    app.include_router(inventory_sale_intent_router)
    app.include_router(identity_review_router, dependencies=[Depends(require_platform_admin_request)])
    app.include_router(recognition_router)
    app.include_router(recognition_benchmark_router)
    app.include_router(recognition_shadow_router)
    app.include_router(recognition_picks_router)
    app.include_router(live_pre_read_router)
    app.include_router(recognition_scoreboard_router)
    app.include_router(recognition_cardsight_router)
    app.include_router(recognition_auto_accept_router)
    app.include_router(reference_library_router)
    app.include_router(catalogue_browser_router)
    app.include_router(catalogue_saved_router)
    app.include_router(owner_collectibles_router)
    app.include_router(football_checklist_router)
    app.include_router(football_prices_router)
    app.include_router(football_cardsight_router)
    app.include_router(book_ebay_context_router)
    app.include_router(condition_review_router, dependencies=[Depends(require_platform_admin_request)])
    app.include_router(competitive_intelligence_router, dependencies=[Depends(require_platform_admin_request)])
    app.include_router(competitive_intelligence_automation_router)
    app.include_router(shopify_router)
    app.include_router(shopify_pipeline_router, dependencies=[Depends(require_platform_admin_request)])
    app.include_router(comic_photo_review_router)
    app.include_router(shopify_pooling_router, dependencies=[Depends(require_platform_admin_request)])
    app.include_router(shopify_published_pooling_router, dependencies=[Depends(require_platform_admin_request)])
    app.include_router(shopify_readiness_router, dependencies=[Depends(require_platform_admin_request)])
    app.include_router(shopify_one_off_jobs_router, dependencies=[Depends(require_platform_admin_request)])
    app.include_router(reference_fingerprint_index_router, dependencies=[Depends(require_platform_admin_request)])
    app.include_router(purchase_lots_router, dependencies=[Depends(require_platform_admin_request)])
    app.include_router(storage_locations_router, dependencies=[Depends(require_platform_admin_request)])
    app.include_router(seller_checks_router, dependencies=[Depends(require_platform_admin_request)])
    app.include_router(object_storage_router, dependencies=[Depends(require_platform_admin_request)])
    app.include_router(stripe_connect_router)
    app.include_router(tcggraph_media_router, dependencies=[Depends(require_platform_admin_request)])
    app.include_router(catalogue_library_links_router)
    app.include_router(unlinked_stock_links_router)
    app.include_router(duplicate_row_repoint_router)
    app.include_router(listing_names_report_router)
    app.include_router(scanner_events_router)
    app.include_router(recognition_cardsight_coverage_router)
    app.include_router(recognition_free_path_benchmark_router)
    app.include_router(catalogue_profile_backfill_router)
    app.include_router(missing_printings_router)
    app.include_router(sale_ownership_report_router)
    app.include_router(slab_grader_backfill_router)
    app.include_router(don_cards_cardtrader_router)
    app.include_router(one_piece_japanese_official_router)
    app.include_router(one_piece_english_promos_router)
    app.include_router(free_reader_health_router)
    app.include_router(reader_indexes_router)
    app.include_router(r7c_health_router)
    app.include_router(inventory_finish_router)
    app.include_router(picture_feature_build_router)
    app.include_router(founder_exports_router)
    app.include_router(korean_scan_rows_router)

    # Owner, 7 Dec 2026: the database refuses a Korean item for sale at every door (migration
    # 20261207140000); the seller gets the plain reason, never a server error.
    import asyncpg as _asyncpg  # noqa: PLC0415
    from fastapi.responses import JSONResponse as _JSONResponse  # noqa: PLC0415
    from .korean_collection import KOREAN_KEEP_NOT_SELL, korean_sale_refused  # noqa: PLC0415

    @app.exception_handler(_asyncpg.exceptions.CheckViolationError)
    async def _korean_never_for_sale(_request, exc):
        if korean_sale_refused(exc):
            return _JSONResponse({"detail": KOREAN_KEEP_NOT_SELL}, status_code=409)
        raise exc
    app.include_router(missing_pictures_router)
    app.include_router(coverage_router)
    app.include_router(printing_choices_router)
    app.include_router(library_coverage_router)
    app.include_router(printing_pick_router)
    app.include_router(scan_bench_router)
    app.include_router(free_reader_speed_check_router)
    # 12 Dec 2026: the grader's own picture of a verified slab, through our address (slab_official_picture.py, off).
    from .slab_official_picture import router as slab_official_picture_router
    app.include_router(slab_official_picture_router)
    app.include_router(route_health.router)
    # 11 Dec 2026: founder read of switches that differ from their code default (settings_drift.py).
    from .settings_drift import router as settings_drift_router
    app.include_router(settings_drift_router)
    # Plan 27 (11 Dec 2026): "Sell for £X" on the scanner tile: ready check, trail, founder report.
    from .scan_sell import router as scan_sell_router
    app.include_router(scan_sell_router)
    # 12 Dec 2026: language check at listing (language_check.py, TCG_LANGUAGE_CHECK_ENABLED, off): founder report.
    from .language_check import router as language_check_router
    app.include_router(language_check_router)
    app.include_router(whatnot_synced_buy_it_now_router)
    app.include_router(book_asking_router)
    # 19 Dec 2026: what a comic or manga row really shows (cover and price), read only.
    app.include_router(book_coverage_router)
    return app
