from pathlib import Path
import re


ROOT = Path(__file__).resolve().parents[1]
STATIC = ROOT / "backend" / "app" / "static"
MAIN = ROOT / "backend" / "app" / "main.py"
HTML = ROOT / "backend" / "app" / "static" / "owner.html"
JS = ROOT / "backend" / "app" / "static" / "owner-portal.js"
CSS = ROOT / "backend" / "app" / "static" / "owner-portal.css"
SCAN_LAUNCH_JS = ROOT / "backend" / "app" / "static" / "owner-scan-launch.js"
SCANNER_FLOW_JS = ROOT / "backend" / "app" / "static" / "scanner-flow.js"


def test_owner_portal_is_served_separately_from_founder_hq() -> None:
    main = MAIN.read_text()
    html = HTML.read_text()

    assert '@app.get("/owner", include_in_schema=False)' in main
    assert 'STATIC_DIR / "owner.html"' in main
    assert '<script src="/assets/owner-portal.js?v=drop-rate-figure-20261219" defer></script>' in html
    assert '<script src="/assets/owner-scan-launch.js?v=1" defer></script>' in html
    assert "owner-recognition.js" not in html

    for founder_script in (
        "dashboard-shell.js",
        "founder-finance.js",
        "inventory-imports.js",
        "shopify-settings.js",
        "identity-review.js",
    ):
        assert founder_script not in html


def test_compact_inventory_grid_moves_metadata_into_details() -> None:
    portal = (STATIC / "owner-portal.js").read_text()
    details = (STATIC / "owner-inventory.js").read_text()
    css = (STATIC / "owner-inventory.css").read_text()
    html = HTML.read_text()
    card_block = portal.split("function renderInventoryCards(items) {", 1)[1].split(
        "function renderOverviewLatestInventory(items) {", 1
    )[0]
    assert "owner-card-meta" not in card_block
    assert "body.append(heading, identity, prices);" in card_block
    assert '"owner-card-identity"' in card_block
    assert "owner-card-image-wrap" in card_block
    assert "owner-card-prices" in card_block
    assert "owner-card-open-overlay" in card_block
    assert "owner-inventory-details" not in card_block
    assert "View details for" in card_block
    assert "owner-market-refresh" in card_block
    list_block = portal.split("function renderInventoryRows(items) {", 1)[1].split(
        "function renderInventoryCards(items) {", 1
    )[0]
    assert "row.append(cardCell, statusCell, marketCell, storeCell)" in list_block
    assert "gameCell" not in list_block
    assert "conditionCell" not in list_block
    inventory_markup = html.split('id="owner-inventory-table-wrap"', 1)[1].split("</table>", 1)[0]
    assert "<th>Game / set</th>" not in inventory_markup
    assert "<th>Condition</th>" not in inventory_markup
    assert 'colspan="4"' in inventory_markup
    assert "owner-item-facts-grid" in details
    for value in ("Game", "Set", "Card number", "Language", "Seal", "Condition",
                  "Type", "Grading company", "Grade", "Certificate", "Inventory ID"):
        assert f'"{value}"' in details
    assert ".owner-item-facts" in css
    assert ".owner-item-fact dd" in css
    assert 'href="/assets/owner-inventory.css?v=grading-20261130"' in html
    assert 'src="/assets/owner-inventory.js?v=drop-rate-figure-20261219"' in html


def test_shared_portal_requires_owner_or_verified_founder() -> None:
    js = JS.read_text()

    assert 'apiRequest("/api/v1/access/me")' in js
    assert 'access.business_allowed !== true' in js
    assert 'access.access_role === "PLATFORM_ADMIN" ||' not in js
    assert 'state.access = access' in js
    assert 'access.access_role === "OWNER"' in js
    assert 'access.portal === "OWNER_PORTAL"' in js
    assert "OWNER_PORTAL_ACCESS_DENIED" in js


def test_owner_portal_supports_enabled_google_and_apple_identity_providers() -> None:
    html = HTML.read_text()
    js = JS.read_text()

    assert 'id="owner-google"' in html
    assert 'id="owner-apple"' in html
    assert 'authRequest("/settings")' in js
    assert "external.google" in js
    assert "external.apple" in js
    assert '/auth/v1/authorize' in js
    assert 'authorizeUrl.searchParams.set("redirect_to", `${window.location.origin}/owner`)' in js


def test_owner_portal_has_no_privileged_control_plane_calls() -> None:
    js = JS.read_text()

    forbidden = (
        "/api/v1/shopify",
        "/api/v1/ebay",
        "/api/v1/pricing",
        "/api/v1/market",
        "/api/v1/identity-review",
        "/api/v1/condition-review",
        "/api/v1/purchase-lots",
        "/api/v1/storage-locations",
        "/api/v1/stripe/payouts/queue",
    )
    for path in forbidden:
        assert path not in js


def test_owner_portal_uses_only_dedicated_owner_safe_read_contracts() -> None:
    html = HTML.read_text()
    js = JS.read_text()

    assert "Inventory" in html
    assert "/api/v1/owner/overview" in js
    assert "/api/v1/owner/inventory" in js
    # The one write exception retries an owner-scoped, version-checked personal
    # collection withdrawal. Inventory reads still use the owner contracts.
    inventory_calls = re.findall(r'apiRequest\(`(/api/v1/inventory/[^`]+)`', js)
    assert inventory_calls == [
        "/api/v1/inventory/${encodeURIComponent(item.inventory_id || item.id)}/sale-intent"
    ]
    assert 'apiRequest("/api/v1/inventory' not in js
    assert "/api/v1/finance/" not in js

    assert 'apiRequest("/api/v1/owner/overview")' in js
    assert 'apiRequest(`/api/v1/owner/inventory?${params.toString()}`,{signal:controller.signal})' in js
    assert "state.inventory.controller?.abort()" in js
    assert '/api/v1/owner/overview", {' not in js
    assert '/api/v1/owner/inventory?", {' not in js


def test_owner_inventory_ui_does_not_expose_internal_fields_or_actions() -> None:
    html = HTML.read_text()
    start = html.index('data-owner-view-panel="inventory"')
    end = html.index('data-owner-view-panel="sales"', start)
    inventory = html[start:end]

    for label in (
        "Acquisition cost",
        "Storage location",
        "Purchase lot",
        "Internal notes",
        "Shopify Product ID",
        'type="button">Approve',
        'type="button">Edit cost',
        'type="button">Reassign owner',
    ):
        assert label not in inventory

    for required in (
        "Items collected",
        "Known market value",
        "Only your saved asking prices are counted",
        "Sold",
        "Market value",
        "Saved Store Prices",
    ):
        assert required in html


def test_new_owner_onboarding_redirect_has_a_guided_welcome_checklist() -> None:
    html = HTML.read_text()
    js = JS.read_text()

    assert 'params.get("welcome") !== "1"' in js
    assert 'id="owner-onboarding-welcome"' in html
    assert "Your collection is ready." in html
    assert "Set up payouts" in html
    assert 'activateOwnerView("search")' in js
    assert 'byId("owner-welcome-search")' in js
    assert 'history.replaceState({}, document.title, "/owner")' in js


def test_owner_portal_v2_isolated_design_system_and_responsive_navigation() -> None:
    html = HTML.read_text()
    css = CSS.read_text()
    js = JS.read_text()

    assert 'href="/assets/owner-portal.css?v=recommendation-v15"' in html
    assert 'class="owner-portal-page hub-restoring premium-hub"' in html
    assert 'data-owner-view="overview"' in html
    assert 'class="owner-sidebar"' in html
    assert 'id="owner-inventory-grid"' in html
    assert 'data-owner-inventory-layout="grid"' in html
    assert 'data-owner-inventory-layout="list"' in html
    assert ".owner-portal-page .owner-sidebar" in css
    assert "@media(max-width:900px)" in css
    assert "bottom:0" in css
    assert "renderInventoryCards(items)" in js
    assert "renderOverviewLatestInventory(items)" in js
    assert 'addEventListener("input"' in js


def test_owner_portal_scan_workspace_uses_shared_recognition_safely() -> None:
    html = HTML.read_text()
    js = SCAN_LAUNCH_JS.read_text()
    shared = SCANNER_FLOW_JS.read_text()
    css = CSS.read_text()

    assert 'data-owner-view="scan"' in html
    assert 'data-owner-view-panel="scan"' in html
    assert 'class="dr-mobile-scan-entry"' in html
    assert 'id="owner-mobile-scan-heading"' in html
    assert 'id="owner-mobile-open-scanner"' in html
    assert 'id="owner-scan-message"' in html
    assert "Scan an item" in html

    # The Scan screen only opens the one shared scanner, as a seller.
    assert "new window.DropRateScanner.Scanner({" in js
    assert 'role: "seller", session: () => state.session,' in js
    assert "/api/v1/recognition/status" in js
    for path in (
        "/api/v1/recognition/status",
        "/api/v1/recognition/resolve",
        "/api/v1/recognition/runs/",
        "/api/v1/owner/recognition-intake",
    ):
        assert path in shared

    assert "/api/v1/inventory/intake" not in js
    assert 'this.options.role === "seller" ? "/api/v1/owner/recognition-intake" : "/api/v1/inventory/intake"' in shared
    for source in (js, shared):
        assert "/api/v1/pricing" not in source
        assert "/api/v1/shopify" not in source
        assert "/api/v1/storage-locations" not in source
    assert 'method: "POST", headers: {"Idempotency-Key": pending.key}, body: pending.body,' in shared
    assert "() => ({key: crypto.randomUUID(), body: JSON.stringify(payload), result: null})" in shared
    assert "grid-template-columns:repeat(7,1fr)" in css


def test_owner_scan_requires_confirmation_before_intake() -> None:
    js = SCANNER_FLOW_JS.read_text()

    # The seller's answer about the match is recorded before the item is added,
    # and a failed answer stops the add unless it was optional.
    feedback_call = ('await this.saveRequest("/api/v1/recognition/runs/" + (item.feedbackRunId || item.run.id) + "/feedback", '
                     '{method: "POST", body: item.feedback});')
    intake_call = 'this.options.role === "seller" ? "/api/v1/owner/recognition-intake" : "/api/v1/inventory/intake"'
    assert js.count(feedback_call) == 1
    assert js.count(intake_call) == 1
    assert js.index("if (!item.feedbackSaved) {") < js.index(feedback_call) < js.index(intake_call)
    assert "catch (error) { if (!item.feedbackOptional) throw error; }" in js
    assert "{...physical, recognition_run_id: item.run.id, selected_catalogue_id: item.selected.catalogue_id}" in js
    assert '"CONFIRMED_TOP"' in js
    assert '"CORRECTED_TO_CANDIDATE"' in js


def test_mobile_scan_has_one_camera_entry_and_no_legacy_upload_screen() -> None:
    html = HTML.read_text()
    shared = (ROOT / "backend/app/static/scanner-flow.js").read_text()
    shared_css = (ROOT / "backend/app/static/scanner-flow.css").read_text()
    founder = (ROOT / "backend/app/static/recognition-scanner.js").read_text()
    seller = SCAN_LAUNCH_JS.read_text()

    # The seller hub has the one entry card at every width (its desktop upload
    # panel was removed); the founder upload page remains on desktop.
    assert 'id="owner-scan-file"' not in html
    assert 'id="owner-mobile-open-scanner"' in html
    assert 'byId("owner-mobile-open-scanner")?.addEventListener("click", ownerRecognitionLaunchCamera);' in seller
    assert '#owner-view-scan .dr-mobile-scan-entry { display: grid; }' in shared_css
    assert 'id="recognition-mobile-open-scanner"' in founder
    assert 'recognition-file' in founder
    assert '@media (max-width: 900px)' in shared_css
    assert '#owner-view-scan > :not(.dr-mobile-scan-entry)' in shared_css
    assert '#recognition-scanner-panel > :not(.dr-mobile-scan-entry)' in shared_css
    assert '.dr-scanner .dr-scan-gallery { display: none !important; }' in shared_css

    # Closing the shared modal cannot reveal another mobile uploader. The
    # callback must be guarded by the currently visible tab.
    assert 'this.options.onClose?.();' in shared
    assert 'activateOwnerView("overview", true)' in seller
    assert '!byId("owner-view-scan")?.classList.contains("hidden")' in seller
    assert 'activateSellerView("dashboard", true)' in founder
    assert 'mobileScannerOnly() || this.atCapacity()' in shared
    assert 'if (mobileScannerOnly()) { this.status(' in shared


def test_scanner_autocapture_rejects_texture_only_card_presence() -> None:
    shared = (ROOT / "backend/app/static/scanner-flow.js").read_text()
    html = HTML.read_text()

    assert "const analyzeCardPresence = (pixels, width, height, mode = \"RAW\") =>" in shared
    assert "centered && rectangular && fourEdges" in shared
    assert "this.autoArmed = false;" in shared
    assert "this.absenceFrames >= 3" in shared
    assert "this.presenceFrames < 3 || this.stableFrames < 3" in shared
    assert "Item detected · hold steady inside the guide" in shared
    assert '"Clear the guide briefly, then place your item inside"' in shared
    assert "|| deviation >= 0.18" not in shared

    # There is no second card-presence check beside the shared one: the Scan
    # screen only opens the shared scanner, and says so when it is missing.
    launch = SCAN_LAUNCH_JS.read_text()
    assert "analyzeCardPresence" not in launch
    assert "|| deviation >= 0.18" not in launch
    assert 'throw new Error("The scanner is temporarily unavailable. Reload the page and try again.");' in launch
    assert 'src="/assets/scanner-flow.js?v=drop-rate-figure-20261219"' in html
    assert 'src="/assets/owner-scan-launch.js?v=1"' in html


def test_mobile_scanner_v2_requires_item_removal_before_rearming() -> None:
    js = SCANNER_FLOW_JS.read_text()

    assert "this.awaitingRemoval = true; this.stableFrames = 0;" in js
    assert "if (this.absenceFrames >= 3) {" in js
    rearm = js[js.index("if (this.absenceFrames >= 3) {"):js.index('"Remove the scanned item to continue"')]
    assert "this.autoArmed = true;" in rearm
    assert "this.awaitingRemoval = false; this.repeatHeld = false;" in rearm
    assert 'this.status(this.awaitingRemoval ? "Remove the scanned item to continue" : this.guideMessage());' in js
    assert '"Photo captured · remove this item before scanning another copy"' in js


def test_mobile_scanner_v2_pauses_auto_scan_during_match_correction() -> None:
    js = SCANNER_FLOW_JS.read_text()

    # While a match is being corrected (this.edit) no frame is read and a
    # running burst sends nothing.
    tick = js[js.index("    tick() {"):js.index("const analysis = this.frame();")]
    assert 'if (this.edit || this.view !== "camera" || !this.stream || !this.video.videoWidth) return;' in tick
    assert ('|| this.edit || this.mode !== "RAW" || this.view !== "camera" || this.awaitingRemoval || this.atCapacity()) return;'
            in js)


def test_seller_hub_branding_is_neutral_and_not_founder_hq() -> None:
    html = HTML.read_text()
    css = CSS.read_text()

    assert "<title>Drop Rate</title>" in html
    assert 'alt="Drop Rate"' in html
    assert "Private workspace" not in html
    assert "Sign in to Drop Rate" in html
    assert '/assets/brand-assets/storefront-logo-458.webp' in html
    assert 'drop-rate-logo.png?v=seller-hub-1' not in css
    assert 'drop-rate-founder-hq.png' not in css
    assert 'content:"SELLER HUB"' in css

    assert 'drop-rate-seller-hub-approved.png' not in html
    assert '/assets/brand-assets/drop-rate-seller-hub.png' not in html


def test_seller_channels_empty_state_cannot_throw_null_replacechildren() -> None:
    js = JS.read_text()

    start = js.index("function renderOwnerChannelsRows")
    end = js.index("function renderOwnerChannelsPagination", start)
    block = js[start:end]
    helper_start = js.index("function renderEmptyRow")
    helper_end = js.index("\nasync function", helper_start)
    helper = js[helper_start:helper_end]

    assert 'renderEmptyRow("owner-channels-body", 6' in block
    assert "renderEmptyRow(body, 6" not in block
    assert 'typeof bodyId === "string" ? byId(bodyId) : bodyId' in helper
    assert "if (!body) return;" in helper


def test_seller_topbar_brand_is_single_polished_lockup() -> None:
    html = HTML.read_text()
    css = CSS.read_text()

    assert 'class="dr-logo-image owner-topbar-logo"' in html
    assert 'src="/assets/brand-assets/storefront-logo-458.webp"' in html
    assert 'alt="Drop Rate"' in html
    assert 'class="owner-topbar-divider"' not in html
    assert 'class="owner-topbar-product"' not in html
    assert "<small>DROP RATE</small>" not in html
    assert "<em>Inventory · Sales · Payouts</em>" not in html
    assert ".owner-portal-page .owner-topbar-logo" in css
    assert "width:220px!important" in css
    assert "width:136px!important" in css
    assert "left:50%" in css
    assert "transform:translateX(-50%)" in css
    assert ".owner-topbar-divider" not in css
    assert ".owner-topbar-product" not in css


def test_owner_portal_uses_integrated_seller_hub_brand_lockup() -> None:
    html = HTML.read_text()
    css = CSS.read_text()
    assert 'src="/assets/brand-assets/storefront-logo-458.webp"' in html
    assert 'alt="Drop Rate"' in html
    assert 'class="dr-logo-image owner-topbar-logo"' in html
    assert "object-fit:contain" in css
    assert "background:none!important" in css
    assert "width:220px!important" in css
    assert 'drop-rate-seller-hub-approved.png' not in html


def test_recommendation_tile_does_not_mislabel_manual_asking_totals():
    html = HTML.read_text()
    assert "Store / recommended value" not in html
    assert 'id="owner-recommendation-note"' not in html
    assert 'id="owner-asking-price-note"' in html


def test_valuation_ui_shows_market_values_without_retail_metrics():
    html = HTML.read_text()
    assert "Recommended retail" not in html
    assert 'id="owner-scan-store-value"' not in html
    for name in ("owner-inventory.js", "owner-portal.js", "scanner-flow.js"):
        source = (STATIC / name).read_text()
        assert "Recommended retail:" not in source
        assert "recommended retail:" not in source
        assert "Suggested retail:" not in source
