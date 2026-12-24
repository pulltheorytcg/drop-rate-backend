// Made-up answers for the collection, summary, search and add screens.
// Field names follow the backend: owner_portal_api.py (overview, insights, inventory), owner_inventory.py (item),
// catalogue_browser.py (games, products, intake), catalogue_saved.py, device_storage.py, recognition.py.
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const HERE = path.dirname(fileURLToPath(import.meta.url));
const CAST = JSON.parse(fs.readFileSync(path.join(HERE, '..', 'cast.json'), 'utf8'));
const NOT_OWNED_YET = 'umbreon-ex-pre';
const GAME = 'Pokemon', SYSTEM = 'POKEMON_TCG', VARIANT = 'Holo', CATEGORY = 'TCG';
const HELD = ['DRAFT', 'INSPECTION', 'APPROVED', 'RESERVED'];
const OWNER = { display_name: CAST.seller.display_name, owner_type: 'CONSIGNOR' };

// Invented history: when Maya added each card, each set's real release date, and last week's value in pence.
const EXTRA = {
  'umbreon-vmax': { added: '2026-11-14T18:22:00Z', released: '2021-08-27', weekAgo: 96000 },
  'rayquaza-vmax': { added: '2026-11-14T18:25:00Z', released: '2021-08-27', weekAgo: 42000 },
  'charizard-ex-151': { added: '2026-12-19T19:04:00Z', released: '2023-09-22', weekAgo: 13800 },
  'mew-ex-151': { added: '2026-12-05T11:31:00Z', released: '2023-09-22', weekAgo: 2400 },
  'pikachu-151': { added: '2026-12-21T16:47:00Z', released: '2023-09-22', weekAgo: 3000 },
  'umbreon-ex-pre': { added: null, released: '2025-01-17', weekAgo: 80000 },
  'arceus-vstar-gg': { added: '2026-11-28T14:09:00Z', released: '2023-01-20', weekAgo: 6800 },
  'pikachu-vmax-vv': { added: '2026-12-12T20:15:00Z', released: '2020-11-13', weekAgo: 20400 },
};
const CHECKED = new Date(Date.now() - 5 * 3600e3).toISOString();
const WEEK_AGO = new Date(Date.parse(CHECKED) - 7 * 86400e3).toISOString();

const byInventory = id => CAST.cards.find(card => card.inventory_id === id);
const pictureFile = card => path.join(HERE, '..', 'pictures', path.basename(card.picture));

// The exact-version market value (inventory_reference_values.resolve_reference_value). As in the app, a raw copy
// whose condition is not recorded has no value of its own yet and does not count in the total.
function reference(card, condition) {
  const base = {
    version: 'SHARED_CATALOGUE_V1', currency: 'GBP', recommended_retail_minor: null, last_known_minor: null,
    snapshot_id: card.catalogue_id.replace('0000000c', '0000000d'), checked_at: CHECKED, method: 'CATALOGUE_EBAY_V4',
    basis: `${card.language} · ${condition || 'Raw reference'}`, label: 'Drop Rate market value',
  };
  return condition === 'Near Mint'
    ? { ...base, status: 'AVAILABLE', market_value_minor: card.market_minor, reason: 'Shared exact-profile UK sold evidence.' }
    : { ...base, status: 'NEEDS_DETAILS', market_value_minor: null, snapshot_id: null, method: null, checked_at: null,
      reason: 'Condition is not recorded; no suitable general reference guide is available.' };
}

function newItem(card, { condition, added }) {
  return {
    inventory_code: `INV-${card.inventory_id.replaceAll('-', '').toUpperCase()}`,
    id: card.inventory_id, catalogue_id: card.catalogue_id, version: 1,
    sale_intent: 'PERSONAL_COLLECTION', shopify_state: null, has_certificate: false,
    product_type: 'CARD', game: GAME, brand: GAME, name: card.name, set_name: card.set, card_number: card.number,
    variant: VARIANT, rarity: card.rarity, language: card.language, catalogue_language: card.language,
    condition: condition || null, seal_status: null, sealed_product_type: null, grading_company: null, grade: null,
    certificate_number: null, status: 'DRAFT', store_price_minor: null, can_refresh_market: false,
    created_at: added, updated_at: added, image_url: null,
    reference_image_path: `/api/v1/owner/inventory/${card.inventory_id}/reference-image`,
  };
}
// Values are worked out when an item is read, as the backend does, so a changed condition changes the value.
function shown(item) {
  const value = reference(byInventory(item.id), item.condition);
  return { ...item, reference_value: value, market_value_minor: value.market_value_minor, recommended_retail_minor: null,
    pricing_method: value.method && 'LIVE_EBAY_MARKET_V1', pricing_updated_at: value.checked_at };
}

// The collection of the demo page opened last. handlers/seller.mjs loads after this file, so its create() may call
// currentStore() and change items (price, sale_intent, status): the list, totals and item page then follow.
let store = null;
export const currentStore = () => store;

const SORTS = {
  updated: (a, b) => b.updated_at.localeCompare(a.updated_at),
  newest: (a, b) => b.created_at.localeCompare(a.created_at),
  oldest: (a, b) => a.created_at.localeCompare(b.created_at),
  name: (a, b) => a.name.localeCompare(b.name),
  name_desc: (a, b) => b.name.localeCompare(a.name),
  value_desc: (a, b) => (b.market_value_minor ?? -1) - (a.market_value_minor ?? -1),
  value_asc: (a, b) => (a.market_value_minor ?? Infinity) - (b.market_value_minor ?? Infinity),
};

function inventoryList(params) {
  const held = [...store.items.values()].map(shown);
  const get = name => params.get(name) || '';
  const words = get('search').toLowerCase(), wantedStatus = get('status'), listing = get('listing_state');
  const waiting = { PREPARING: 'DRAFT', REVIEW: 'INSPECTION', READY: 'APPROVED' };
  const items = held.filter(item => (wantedStatus ? item.status === wantedStatus : HELD.includes(item.status))
    && (!words || [item.inventory_code, item.name, item.set_name, item.card_number, item.game]
      .some(text => text.toLowerCase().includes(words)))
    && (!get('category') || get('category') === CATEGORY)
    && (!get('game') || get('game') === item.game)
    && (!get('language') || get('language') === item.language)
    && get('grading') !== 'GRADED' && get('format') !== 'SEALED'
    && (!listing || (listing === 'PERSONAL' ? item.sale_intent === 'PERSONAL_COLLECTION'
      : listing === 'LISTED' ? item.shopify_state === 'PUBLISHED'
        : item.sale_intent === 'FOR_SALE' && (!waiting[listing] || (item.status === waiting[listing] && !item.shopify_state))))
    && (get('prepare_selling') !== 'true' || ['DRAFT', 'INSPECTION', 'APPROVED'].includes(item.status)));
  const sort = SORTS[get('sort')] ? get('sort') : 'updated';
  items.sort(SORTS[sort]);
  const limit = Number(get('limit') || 50), offset = Number(get('offset') || 0);
  const some = held.length > 0;
  return {
    owner: OWNER, total: items.length, limit, offset, items: items.slice(offset, offset + limit),
    grouped: get('group_copies') === 'true', copy_total: items.length, sort,
    facets: get('include_facets') !== 'true' ? null : {
      categories: some ? [CATEGORY] : [], games: some ? [GAME] : [], languages: some ? ['English'] : [],
      combinations: some ? [{ category: CATEGORY, game: GAME, language: 'English' }] : [],
    },
  };
}

function overview() {
  const all = [...store.items.values()].map(shown), held = all.filter(item => HELD.includes(item.status));
  const count = status => all.filter(item => item.status === status).length;
  const valued = held.filter(item => item.market_value_minor != null);
  const asking = held.filter(item => item.store_price_minor > 0);
  const sum = (items, key) => items.reduce((total, item) => total + item[key], 0);
  const forSale = held.filter(item => item.sale_intent === 'FOR_SALE');
  const listed = item => item.shopify_state === 'PUBLISHED';
  return {
    owner: OWNER,
    summary: {
      total_inventory_count: held.length, total_card_count: held.length, total_sealed_count: 0,
      draft_count: count('DRAFT'), inspection_count: count('INSPECTION'), approved_count: count('APPROVED'),
      reserved_count: count('RESERVED'), sold_count: count('SOLD'), withdrawn_count: count('WITHDRAWN'),
      active_store_price_minor: sum(asking, 'store_price_minor'), active_store_value_minor: sum(asking, 'store_price_minor'),
      collection_states: {
        personal: held.length - forSale.length, for_sale: forSale.length,
        preparing: forSale.filter(item => item.status === 'DRAFT' && !listed(item)).length,
        review: forSale.filter(item => item.status === 'INSPECTION' && !listed(item)).length,
        ready: forSale.filter(item => item.status === 'APPROVED' && !listed(item)).length,
        listed: held.filter(listed).length,
      },
      active_inventory_count: held.length, active_recommended_count: 0, active_unrecommended_count: held.length,
      active_recommended_retail_minor: null, recorded_asking_count: asking.length,
      recorded_asking_value_minor: asking.length ? sum(asking, 'store_price_minor') : null,
      active_market_value_minor: valued.length ? sum(valued, 'market_value_minor') : null,
      active_valued_count: valued.length, active_unvalued_count: held.length - valued.length,
      guide_estimate_count: 0, guide_estimate_value_minor: null, out_of_date_count: 0, out_of_date_last_known_minor: null,
      valuation_basis: 'SHARED_CATALOGUE_V1',
    },
  };
}

function insights() {
  const held = [...store.items.values()].map(shown).filter(item => HELD.includes(item.status));
  const valued = held.filter(item => item.market_value_minor != null).sort(SORTS.value_desc);
  const compared = valued.map(item => {
    const before = EXTRA[byInventory(item.id).key].weekAgo, change = item.market_value_minor - before;
    return {
      ...item, inventory_id: item.id, quantity: 1, method: 'CATALOGUE_EBAY_V4',
      current_value_minor: item.market_value_minor, baseline_value_minor: before,
      current_market_value_minor: item.market_value_minor, prior_market_value_minor: before,
      current_at: CHECKED, baseline_at: WEEK_AGO, comparison_days: 7,
      change_minor: change, change_pct: Math.round(change * 10000 / before) / 100,
      comparison_kind: 'SOLD_MARKET', comparison_label: 'Market value change',
    };
  });
  const movers = compared.filter(row => row.change_minor)
    .sort((a, b) => Math.abs(b.change_pct) - Math.abs(a.change_pct) || Math.abs(b.change_minor) - Math.abs(a.change_minor));
  return {
    top_valued: valued.slice(0, 6).map(item => ({ ...item, inventory_id: item.id, store_value_minor: item.store_price_minor })),
    weekly_movers: movers.slice(0, 6), weekly_window_days: 7,
    weekly_movers_summary: {
      status: !held.length ? 'EMPTY_COLLECTION' : !valued.length ? 'NO_CURRENT_VALUES' : movers.length ? 'READY' : 'NO_CHANGE',
      scope: 'OWN_COLLECTION', valuation_basis: 'SHARED_CATALOGUE_V1', comparison_basis: 'SHARED_CATALOGUE_HISTORY_V1',
      window_days: 7, window_tolerance_days: 1, as_of: new Date().toISOString(),
      owned_item_count: held.length, current_value_item_count: valued.length, current_value_product_count: valued.length,
      comparable_product_count: compared.length, comparable_item_count: compared.length,
      mover_product_count: movers.length, unchanged_product_count: compared.length - movers.length,
      waiting_for_history_product_count: 0, needs_details_item_count: held.length - valued.length, stale_item_count: 0,
      guide_comparison_count: 0, history_ready: compared.length > 0,
      earliest_baseline_at: compared.length ? WEEK_AGO : null, latest_current_at: compared.length ? CHECKED : null,
    },
  };
}

function itemDetails(item) {
  const checks = [
    ['identity', 'Exact printing confirmed', true, 'Drop Rate review'],
    ['language', 'Language recorded', true, 'Item details'],
    ['condition', 'Condition or grade recorded', item.condition === 'Near Mint', 'Record the grade, or Near Mint for the current raw-card eBay service'],
    ['price', 'Selling price saved', item.store_price_minor >= 100, 'Save a selling price below'],
    ['approval', 'Approved for sale', item.status === 'APPROVED' && item.sale_intent === 'FOR_SALE', 'Request listing review below'],
    ['intake', 'Dispatch location recorded', false, 'Drop Rate intake review'],
    ['shipping', 'Shipping profile configured', false, 'Drop Rate shipping setup'],
  ].map(([code, label, complete, next_step]) => ({ code, label, complete, next_step }));
  return {
    item: {
      ...shown(item), approval_blockers: [], seller_approval_available: false, is_consignment: true,
      shopify_sync_enabled: true, condition_review_status: null, slab_verification: null,
      ebay_preparation: { scope_blocker: null, completed: checks.filter(check => check.complete).length, checks },
    },
    copies: [{ id: item.id, inventory_code: item.inventory_code, status: item.status, version: item.version, sale_intent: item.sale_intent }],
  };
}

// A catalogue card (source_kind CATALOGUE, key "c:<catalogue id>") with its approved picture and stored market value.
function catalogueRow(card) {
  const owned = store.items.get(card.inventory_id), quantity = owned && HELD.includes(owned.status) ? 1 : 0;
  return {
    key: `c:${card.catalogue_id}`, catalogue_id: card.catalogue_id, product_type: 'CARD', system_code: SYSTEM, game: GAME,
    name: card.name, set_name: card.set, set_id: card.set, card_number: card.number, variant: VARIANT, rarity: card.rarity,
    language: card.language, image_url: null, display_image_url: card.picture, release_date: EXTRA[card.key].released,
    provider: '', provider_id: '', source_url: null, source_kind: 'CATALOGUE',
    market_value_minor: card.market_minor, market_value_high_minor: null, market_value_source: 'STORED_SNAPSHOT',
    basis_condition: `Near Mint · ${card.language}`, pricing_updated_at: CHECKED, market_quotes: [],
    owned_quantity: quantity,
  };
}

function products(params) {
  const get = name => params.get(name) || '';
  const words = get('q').toLowerCase().split(/\s+/).filter(Boolean), keys = params.has('keys') ? get('keys').split(',') : null;
  const rows = CAST.cards.map(catalogueRow).filter(row => (!keys || keys.includes(row.key))
    && words.every(word => `${row.name} ${row.set_name} ${row.card_number}`.toLowerCase().includes(word))
    && (!get('system_code') || get('system_code') === SYSTEM) && (!get('category') || get('category') === CATEGORY)
    && (!get('language') || get('language') === row.language) && (!get('product_type') || get('product_type') === 'CARD')
    && (!get('set_id') || get('set_id') === row.set_id)
    && (get('owned') === 'owned' ? row.owned_quantity : get('owned') === 'not_owned' ? !row.owned_quantity : true));
  const sort = get('sort') || 'value_desc', name = (a, b) => a.name.localeCompare(b.name);
  rows.sort({
    name, name_desc: (a, b) => name(b, a), number: (a, b) => a.card_number.localeCompare(b.card_number),
    newest: (a, b) => b.release_date.localeCompare(a.release_date) || name(a, b),
    oldest: (a, b) => a.release_date.localeCompare(b.release_date) || name(a, b),
    value_asc: (a, b) => a.market_value_minor - b.market_value_minor,
  }[sort] || ((a, b) => b.market_value_minor - a.market_value_minor));
  const limit = Number(get('limit') || 40), offset = Number(get('offset') || 0);
  return { items: rows.slice(offset, offset + limit), has_more: rows.length > offset + limit, offset, sort,
    slab_review_required: false, slab_search_bounded: false };
}

const GAMES = [[SYSTEM, GAME], ['ONE_PIECE_CARD_GAME', 'One Piece'], ['DRAGON_BALL_SUPER_MASTERS', 'Dragon Ball Super Masters'],
  ['DRAGON_BALL_SUPER_FUSION_WORLD', 'Dragon Ball Super Fusion World'], ['NARUTO', 'Naruto'], ['COMICS', 'Comics'],
  ['MANGA', 'Manga'], ['SPORTS_CARDS', 'Sports'], ['FIGURES', 'Figures']];

function intake(request) {
  const body = request.postDataJSON(), receiptKey = request.headers()['idempotency-key'];
  if (store.receipts.has(receiptKey)) return { status: 201, body: { ...store.receipts.get(receiptKey), replayed: true } };
  const card = CAST.cards.find(entry => `c:${entry.catalogue_id}` === body.key);
  // The cast has one physical copy of each card; a second copy is outside the story.
  if (!card) return { status: 404, body: { detail: 'Product is not available in the released catalogue' } };
  if (store.items.has(card.inventory_id)) return { status: 409, body: { detail: 'Demo: the made-up cast has one copy of each card' } };
  const item = newItem(card, { condition: body.condition, added: new Date().toISOString() });
  store.items.set(item.id, item);
  const answer = { inventory: { ...item }, catalogue: { id: card.catalogue_id, product_type: 'CARD', game: GAME, name: card.name,
    set_name: card.set, card_number: card.number, variant: VARIANT, rarity: card.rarity, language: card.language },
  catalogue_created: false, catalogue_reused: true, replayed: false };
  store.receipts.set(receiptKey, answer);
  return { status: 201, body: answer };
}

const RECOGNITION = {
  configured: true, engine_version: 'v1.11.0', supported_games: GAMES.slice(0, 5).map(([, game]) => game), manual_entry_games: [],
  coverage_is_not_accuracy: true, exact_threshold: 0.82, minimum_runner_up_margin: 0.1, high_value_review_minor: 50000,
  max_image_bytes: 8000000,
  scan_settings: { max_concurrent_scans: 2, per_user_max_in_flight: 4, quick_match: true, live_pre_read: false,
    capture_gate: null, free_first_early: false,
    capture: { blur_limit: 0.32, number_detail_limit: 0.4, output_long_edge: 2800, jpeg_quality: 0.92, still_long_edge: 2560,
      use_anyway_after: 2, sharp_number_detail: 0.4 } },
  stores_source_image: false, auto_applies_inventory_identity: false, ai_can_self_verify: false,
};

export function create() {
  store = { items: new Map(), receipts: new Map(), saved: new Set() };
  for (const card of CAST.cards) {
    if (card.key !== NOT_OWNED_YET) store.items.set(card.inventory_id, newItem(card, { condition: card.condition, added: EXTRA[card.key].added }));
  }
  const mine = store;
  const body = value => ({ status: 200, body: value });
  const consent = { notice_version: 1, consent: { id: '00000000-0000-4000-8000-0000000e0001', notice_version: 1, choice: 'REFUSED',
    source: 'SIGN_UP', device_class: 'PHONE', decided_at: '2026-11-14T18:05:00Z' } };
  return [async (request, url) => {
    store = mine;
    const method = request.method(), route = `${method} ${url.pathname}`;
    const browse = '/api/v1/catalogue-browser', inventory = '/api/v1/owner/inventory';
    if (route === 'GET /api/v1/owner/overview') return body(overview());
    if (route === 'GET /api/v1/owner/insights') return body(insights());
    if (route === `GET ${inventory}`) return body(inventoryList(url.searchParams));
    // The account answered this at sign-up, so the page does not ask again.
    if (route === 'GET /api/v1/owner/device-storage-consent') return body(consent);
    // "Wanted now" on the summary: the answer the backend gives when its list is empty (card_demand.py); the panel stays hidden.
    if (route === 'GET /api/v1/wanted') return body({ refreshed_at: null, total: 0, cards: [] });
    if (route === 'GET /api/v1/recognition/status') return body(RECOGNITION);
    if (route === 'POST /api/v1/scanner/events') return { status: 202, body: { kept: request.postDataJSON()?.events?.length || 0 } };
    if (route === `GET ${browse}/games`) return body({ items: GAMES.map(([system_code, game]) => ({ system_code, game,
      languages: system_code === 'FIGURES' ? [] : ['English'], products: system_code === SYSTEM ? CAST.cards.length : 0,
      sets: system_code === SYSTEM ? new Set(CAST.cards.map(card => card.set)).size : 0 })) });
    if (route === `GET ${browse}/products`) return body(products(url.searchParams));
    if (route === `POST ${browse}/intake`) return intake(request);
    if (url.pathname === `${browse}/saved` || url.pathname.startsWith(`${browse}/saved/c:`) || url.pathname.startsWith(`${browse}/saved/c%3A`)) {
      if (method === 'PUT') mine.saved.add(request.postDataJSON().key);
      if (method === 'DELETE') mine.saved.delete(decodeURIComponent(url.pathname.split('/').at(-1)));
      return body({ keys: [...mine.saved], limit: 100 });
    }
    const one = method === 'GET' && url.pathname.match(/^\/api\/v1\/owner\/inventory\/([0-9a-f-]{36})(\/reference-image)?$/);
    if (one?.[2]) {
      const card = byInventory(one[1]);
      return card && { raw: fs.readFileSync(pictureFile(card)), contentType: 'image/webp' };
    }
    if (one && mine.items.has(one[1])) return body(itemDetails(mine.items.get(one[1])));
    return undefined;
  }];
}
