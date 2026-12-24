// Made-up answers for the selling screens: put a card on sale, post a sold card, see the money.
// Shapes follow backend/app: quick_sell.py, owner_fulfillment.py, shipping_labels.py, order_status.py,
// owner_portal_finance.py, stripe_connect.py, payout_preferences.py, owner_portal_api.py.
// Every figure on the money screens is worked out from SALES below, so the screens always agree.
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { currentStore } from './collector.mjs';

const HERE = path.dirname(fileURLToPath(import.meta.url));
const ROOT = path.join(HERE, '..');
const cast = JSON.parse(fs.readFileSync(path.join(ROOT, 'cast.json'), 'utf8'));
const card = key => cast.cards.find(entry => entry.key === key);
const wait = ms => new Promise(resolve => setTimeout(resolve, ms));
const code = id => `INV-${id.replaceAll('-', '').toUpperCase()}`;

const SELL_KEY = 'charizard-ex-151';
const COMMISSION_BPS = 1000;                 // the app's default seller commission (10%)
const TRACKING = 'DEMO 0001 8821 GB';
const LABEL_ID = '00000000-0000-4000-8000-0000000f0001';

// Sold copies are their own physical items (own Inventory ID), never the copies still in the collection.
const SALES = [
  { key: 'pikachu-vmax-vv', n: 1, order: '#9042', price: 21000, fee: null, at: '2026-12-24T08:12:00Z' },
  { key: 'arceus-vstar-gg', n: 2, order: '#9031', price: 6800, fee: 127, at: '2026-12-14T18:40:00Z',
    posted: '2026-12-15T12:05:00Z', delivered: '2026-12-17T10:20:00Z', tracking: 'DEMO 0001 7410 GB', released: true },
  { key: 'mew-ex-151', n: 3, order: '#9018', price: 2400, fee: 61, at: '2026-12-03T19:26:00Z',
    posted: '2026-12-04T12:30:00Z', delivered: '2026-12-07T11:15:00Z', tracking: 'DEMO 0001 6093 GB', released: true, paid: true },
].map(sale => {
  const commission = Math.round(sale.price * COMMISSION_BPS / 10000);
  return { ...sale, card: card(sale.key), commission, proceeds: sale.price - commission - (sale.fee || 0),
    itemId: `00000000-0000-4000-8000-0000000e000${sale.n}`, inventoryId: `00000000-0000-4000-8000-0000000b000${sale.n}` };
});
const sum = (rows, pick) => rows.reduce((total, row) => total + pick(row), 0);

// posting_rules.py: over £75 goes Special Delivery; post within 2 working days (25 and 28 Dec are holidays).
const service = price => price > 7500
  ? ['ROYAL_MAIL_SPECIAL_DELIVERY', 'Royal Mail Special Delivery'] : ['ROYAL_MAIL_TRACKED', 'Royal Mail Tracked'];
const POST_BY = { 1: '2026-12-30', 2: '2026-12-16', 3: '2026-12-07' };

export function create() {
  const state = {
    label: 'GET_LABEL', opened: false, postedAt: null,
    address: { first_name: 'Maya', last_name: 'Demo', address1: '7 Example Lane', address2: '', city: 'Bristol',
      postcode: 'BS1 4ZZ', country_code: 'GB', version: 1 },
  };
  const sell = card(SELL_KEY);

  const labelView = () => state.label === 'PRINT'
    ? { state: 'PRINT', can_get: false, can_print: true, label_id: LABEL_ID, service: 'ROYAL_MAIL_SPECIAL_DELIVERY',
      service_label: 'Royal Mail Special Delivery', carrier: 'Royal Mail', tracking_number: TRACKING }
    : { state: 'GET_LABEL', can_get: true, can_print: false };

  const orderRow = sale => {
    const latest = sale.n === 1;
    const posted = latest ? state.postedAt : sale.posted;
    const tracking = latest ? (posted ? TRACKING : null) : sale.tracking;
    const [serviceCode, serviceLabel] = service(sale.price);
    const events = sale.delivered
      ? [['DELIVERED', 'Delivered', sale.delivered], ['CONFIRMED', 'Posted', sale.posted]]
      : posted ? [['LABEL_PURCHASED', 'Label bought', posted]] : [];
    return {
      order_item_id: sale.itemId, order_number: sale.order, placed_at: sale.at, order_status: 'PAID',
      inventory_code: code(sale.inventoryId), card_name: sale.card.name, game: sale.card.game,
      set_name: sale.card.set, card_number: sale.card.number, net_sale_minor: sale.price,
      state: 'AWAITING_DISPATCH_SETUP',
      blockers: ['PHYSICAL_SHIPPER_UNVERIFIED', 'CARRIER_AND_SHOPIFY_FULFILMENT_NOT_CONNECTED'],
      can_buy_label: false, can_confirm_dispatched: false,
      who_posts: 'SELF', post_by: POST_BY[sale.n], post_overdue: false,
      postage_service: serviceCode, postage_service_label: serviceLabel,
      posting: { posted_at: posted || null, carrier: posted ? 'Royal Mail' : null, tracking_number: tracking,
        tracking_url: null, delivered_at: sale.delivered || null },
      can_mark_posted: !posted, can_add_tracking: false,
      channel: 'SHOPIFY', label: null,
      delivery: sale.delivered
        ? { stage: 'DELIVERED', label: 'Delivered', detail: 'confirmed by the carrier', problem: false }
        : posted ? { stage: 'POSTED', label: 'Posted', detail: null, problem: false }
          : { stage: 'NOT_POSTED', label: 'Waiting to be posted', detail: null, problem: false },
      carrier_status: events[0]?.[0] || null, carrier_status_label: events[0]?.[1] || null, estimated_delivery_at: null,
      money: sale.released
        ? { stage: 'AVAILABLE', label: 'Available – paid out automatically', available_on: null }
        : { stage: 'WAITING_DELIVERY', label: 'Held until 7 days after delivery', available_on: null },
      timeline: events.map(([status, label, happened_at]) => ({ status, label, happened_at })),
      // Older cards were posted without an app label, so the server sends no label state for them.
      ...(latest ? { shopify_label: labelView() } : {}),
    };
  };

  const moneyFields = sale => ({
    shipping_revenue_minor: 0, shipping_cost_minor: 0, fulfilment_material_cost_minor: 0,
    commission_minor: sale.commission, owner_proceeds_minor: sale.proceeds,
    pending_minor: sale.released ? 0 : sale.proceeds, available_minor: sale.released ? sale.proceeds : 0,
    fees_reconciled: sale.fee !== null, shipping_cost_reconciled: Boolean(sale.delivered),
    financials_complete: sale.fee !== null && Boolean(sale.delivered),
  });
  const available = sum(SALES.filter(s => s.released && !s.paid), s => s.proceeds);
  const paidOut = sum(SALES.filter(s => s.paid), s => s.proceeds);

  // ---- The collection belongs to handlers/collector.mjs; putting a card on sale changes its item there. ----
  const collection = currentStore().items;
  const item = () => collection.get(sell.inventory_id);
  const saleItem = () => (({ id, inventory_code, status, sale_intent, version, store_price_minor }) =>
    ({ id, inventory_code, status, sale_intent, version, store_price_minor }))(item());

  const channels = () => ({
    channels: [
      { code: 'SHOPIFY', label: 'Drop Rate Shopify', sync_enabled: true, available: true, connected: true,
        connection_status: 'PLATFORM_MANAGED', states: item().shopify_state ? [{ state: 'PUBLISHED', count: 1 }] : [] },
      { code: 'EBAY', label: 'Drop Rate eBay', sync_enabled: true, sync_unavailable_reason: null, available: true,
        connected: true, connection_status: 'READY', marketplace_id: 'EBAY_GB',
        last_verified_at: '2026-12-24T06:00:00Z', last_error_code: null, states: [] },
      { code: 'WHATNOT', label: 'Whatnot', connected: false, sync_enabled: false, connection_status: 'NOT_CONNECTED', available: false,
        connection_mode: 'PLATFORM_MANAGED', via_shopify_sales_channel: false, states: [] },
    ],
  });

  const handlers = [
    // ---- Put a card on sale ----
    async (request, url) => {
      const match = url.pathname.match(/^\/api\/v1\/owner\/inventory\/([0-9a-f-]{36})\/(sell|sell-picture|selling-price|stop-selling)$/);
      if (!match) return undefined;
      const [, id, action] = match;
      if (action === 'sell-picture') return { picture: 'READY' };
      if (id !== sell.inventory_id) return { status: 409, body: { detail: 'Demo: only the Charizard is sold in this walkthrough.' } };
      const sent = request.postDataJSON();
      if (sent.version !== item().version) return { status: 409, body: { detail: 'Demo: this card changed. Reload and try again.' } };
      const change = fields => Object.assign(item(), fields, { version: item().version + 1, updated_at: new Date().toISOString() });
      if (action === 'stop-selling') {
        change({ status: 'DRAFT', sale_intent: 'PERSONAL_COLLECTION', shopify_state: null });
        return { state: 'IN_COLLECTION', result: {} };
      }
      if (action === 'sell') await wait(900);
      change({ status: 'APPROVED', sale_intent: 'FOR_SALE', shopify_state: 'PUBLISHED', store_price_minor: sent.store_price_minor });
      return action === 'sell'
        ? { state: 'LIVE', item: saleItem(), reasons: [], retrying: false, shopify_status: 'PUBLISHED', ebay_status: 'LIVE' }
        : { item: saleItem(), message: 'Selling price saved. Approved For Sale stock will sync automatically.' };
    },
    async (request, url) => {
      if (url.pathname !== '/api/v1/owner/channels') return undefined;
      const offset = Number(url.searchParams.get('offset') || 0), limit = Number(url.searchParams.get('limit') || 60);
      const wanted = url.searchParams.get('channel') || 'ALL', words = (url.searchParams.get('search') || '').toLowerCase();
      const items = [...collection.values()].map(item => {
        const live = item.shopify_state === 'PUBLISHED';
        return { ...item, inventory_id: item.id, inventory_status: item.status,
          shopify_price_minor: live ? item.store_price_minor : null, shopify_last_synced_at: live ? new Date().toISOString() : null,
          shopify_test_mode: live ? false : null, ebay_state: live ? 'LIVE' : null, ebay_price_minor: live ? item.store_price_minor : null,
          ebay_last_verified_at: null, ebay_last_error_code: null, ebay_listing_id: null,
          store_value_minor: item.store_price_minor, channel_sync_blockers: { EBAY: null } };
      }).filter(item => (wanted === 'ALL' || item.shopify_state)
        && [item.name, item.set_name, item.card_number].join(' ').toLowerCase().includes(words));
      return { ...channels(), total: items.length, limit, offset, items: items.slice(offset, offset + limit), source_of_truth: 'DROP_RATE' };
    },

    // The item page's note on which approved picture each channel would use (media_api.py, media_resolver.py).
    async (request, url) => {
      const id = url.pathname.match(/^\/api\/v1\/media\/resolve\/([0-9a-f-]{36})$/)?.[1];
      if (!id || !collection.has(id)) return undefined;
      const choice = { complete: true, blockers: [], resolutionSource: 'STOREFRONT_ALLOWED', rightsTier: 'STOREFRONT_ALLOWED',
        selectedMedia: [{ id: LABEL_ID.replace('f0001', 'f0003'), side: 'FRONT' }], shopifyFileIds: [], imageUrls: [] };
      return { inventory_id: id, inventory_code: collection.get(id).inventory_code, mutated: false,
        channels: { DROP_RATE: choice, SHOPIFY: choice, EBAY: { ...choice, stockImage: true }, WHATNOT: choice } };
    },
    // The item page loads three channel logos from Wikimedia. Nothing is fetched here: each is the channel's name in
    // plain text, which is what the app itself shows when a logo does not load.
    async (request, url) => {
      if (url.hostname !== 'upload.wikimedia.org') return undefined;
      const name = ['Shopify', 'eBay', 'Whatnot'].find(word => url.pathname.toLowerCase().includes(`/${word.toLowerCase()}_logo`));
      return name && { contentType: 'image/svg+xml', raw: Buffer.from('<svg xmlns="http://www.w3.org/2000/svg" width="120" height="40" viewBox="0 0 120 40">'
        + `<text x="60" y="27" text-anchor="middle" font-family="Inter,Arial,sans-serif" font-size="22" font-weight="700" fill="#4d5d78">${name}</text></svg>`) };
    },

    // ---- Orders and postage ----
    async (request, url) => {
      if (url.pathname !== '/api/v1/fulfilment/posting-address') return undefined;
      if (request.method() === 'PUT') state.address = { country_code: 'GB', ...request.postDataJSON(), version: state.address.version + 1 };
      return { address: state.address };
    },
    async (request, url) => {
      if (url.pathname !== '/api/v1/fulfilment/to-ship') return undefined;
      // The app's 15-minute check of Shopify marks the card posted after its label is bought. The demo does
      // that at the first refresh after the label has been opened.
      if (state.opened && !state.postedAt) state.postedAt = new Date().toISOString();
      const offset = Number(url.searchParams.get('offset') || 0), limit = Number(url.searchParams.get('limit') || 25);
      return { total: SALES.length, limit, offset, items: SALES.slice(offset, offset + limit).map(orderRow),
        capabilities: { shopify_order_allocation: true, carrier_label_purchase: false, dispatch_confirmation: false,
          shopify_tracking_sync: false, buyer_address_access: false } };
    },
    async (request, url) => {
      const match = url.pathname.match(/^\/api\/v1\/fulfilment\/to-ship\/([0-9a-f-]{36})\/(.+)$/);
      const sale = match && SALES.find(row => row.itemId === match[1]);
      if (!sale) return undefined;
      const action = match[2];
      if (action === 'label') {
        if (request.method() === 'POST') { await wait(2200); state.label = 'PRINT'; }
        return { label: labelView() };
      }
      if (action === 'label/document') {
        state.opened = true;
        return { raw: fs.readFileSync(path.join(ROOT, 'fixtures', 'seller-label.png')), contentType: 'image/png' };
      }
      if (action === 'posted') { state.postedAt = new Date().toISOString(); return { state: 'POSTED', fulfilment: {} }; }
      if (action === 'shopify') {
        return { order_item_id: sale.itemId, order_status: 'PAID', shopify_connected: true, state: 'AWAITING_DISPATCH_SETUP',
          blockers: ['SHOPIFY_LABEL_QUOTE_AND_PURCHASE_JOURNAL_PENDING'], destination_country: 'GB',
          can_buy_label: false, can_confirm_dispatched: false, source: 'DIRECT_SHOPIFY_ADMIN_API' };
      }
      if (action === 'shipping-cost') {
        return { order_item_id: sale.itemId, currency: 'GBP', source: 'OWNER_NET_POSTAGE_POLICY', net_shipping_charge_minor: 0,
          shipping_charge_status: 'NO_SELLER_CHARGE', automatic: true, purchase_allowed: false };
      }
      if (action === 'packing-slip') {
        return { source: 'SHOPIFY_ADMIN_ORDER', document_type: 'OWNER_PACKING_SLIP', order_number: sale.order, item_count: 1,
          items: [{ title: `${sale.card.name} ${sale.card.number}`, sku: code(sale.inventoryId), inventory_id: code(sale.inventoryId), quantity: 1 }],
          ship_to: null, customer_personal_data_included: false, is_shopify_native_print_template: false,
          can_purchase_label: false, can_confirm_dispatched: false, notice: 'Made-up packing slip for the demo.' };
      }
      return undefined;
    },

    // ---- Money ----
    async (request, url) => {
      if (url.pathname !== '/api/v1/owner/finance/summary') return undefined;
      return {
        currency: 'GBP', commission_bps: COMMISSION_BPS, sales_revenue_minor: sum(SALES, s => s.price), shipping_revenue_minor: 0,
        platform_fees_minor: 0, payment_fees_minor: sum(SALES, s => s.fee || 0), shipping_cost_minor: 0,
        fulfilment_material_cost_minor: 0, commission_minor: sum(SALES, s => s.commission), refunds_minor: 0,
        shipping_refunds_minor: 0, adjustments_minor: 0, lifetime_owner_proceeds_minor: sum(SALES, s => s.proceeds),
        sold_items: SALES.length, unreconciled_sales: 1, financials_complete: false,
        pending_minor: sum(SALES.filter(s => !s.released), s => s.proceeds), ledger_available_minor: available,
        reserved_payout_minor: 0, available_to_withdraw_minor: available, paid_out_minor: paidOut,
        // Sellers are paid automatically 7 days after delivery; the server sends no date for them.
        next_payout: { scheduled_for: null, amount_minor: available, currency: 'GBP', status: 'AUTOMATIC',
          amount_basis: 'AUTOMATIC_AFTER_DELIVERY', payout_code: null },
      };
    },
    async (request, url) => {
      if (url.pathname !== '/api/v1/owner/finance/sales') return undefined;
      return { total: SALES.length, limit: 50, offset: 0, items: SALES.map(sale => ({
        sale_id: sale.itemId, inventory_code: code(sale.inventoryId), game: sale.card.game, name: sale.card.name,
        set_name: sale.card.set, card_number: sale.card.number, variant: null, source: 'SHOPIFY', sales_channel: 'SHOPIFY',
        order_number: sale.order, order_status: 'PAID', sale_price_minor: sale.price, discount_minor: 0, net_sale_minor: sale.price,
        commission_bps_snapshot: COMMISSION_BPS, sold_at: sale.at, platform_fee_minor: 0, payment_fee_minor: sale.fee || 0,
        refund_minor: 0, shipping_refund_minor: 0, adjustment_minor: 0, ...moneyFields(sale) })) };
    },
    async (request, url) => {
      if (url.pathname !== '/api/v1/owner/finance/settlements') return undefined;
      return { total: SALES.length, limit: 50, offset: 0, items: SALES.map(sale => ({
        order_number: sale.order, source: 'SHOPIFY', sales_channel: 'SHOPIFY', order_status: 'PAID', currency: 'GBP', placed_at: sale.at,
        item_count: 1, sales_revenue_minor: sale.price, platform_fees_minor: 0, payment_fees_minor: sale.fee || 0,
        refunds_minor: 0, shipping_refunds_minor: 0, adjustments_minor: 0, ...moneyFields(sale) })) };
    },
    async (request, url) => {
      if (url.pathname !== '/api/v1/owner/finance/payouts') return undefined;
      return { items: SALES.filter(sale => sale.paid).map(sale => ({
        payout_code: 'PAY-AUTO-20261214-DEMO0001', amount_minor: sale.proceeds, currency: 'GBP', status: 'PAID', request_origin: 'SCHEDULED',
        scheduled_for: '2026-12-14T11:30:00Z', requested_at: '2026-12-14T11:30:00Z', resolved_at: '2026-12-14T11:31:00Z',
        stage_stage: 'SENT', stage_label: 'Sent to your Stripe account' })) };
    },
    async (request, url) => {
      if (url.pathname !== '/api/v1/payout-preferences') return undefined;
      if (request.method() !== 'GET') return { status: 409, body: { detail: 'Seller payouts are automatic: paid 7 days after the buyer receives the card.' } };
      return { preference: { cadence: 'MANUAL', weekday: null, monthly_day: null, fortnightly_anchor_date: null,
        timezone: 'Europe/London', version: 0, configured: false, next_scheduled_at: null } };
    },
    async (request, url) => {
      if (!url.pathname.startsWith('/api/v1/stripe/connect/')) return undefined;
      return { configured: true, webhook_configured: true, connect_live_enabled: true, payout_execution_enabled: true,
        connected: true, ready_for_payouts: true, blockers: [],
        account: { id: '00000000-0000-4000-8000-0000000f0002', owner_id: cast.seller.owner_id, stripe_account_id: 'acct_demo',
          livemode: true, account_type: 'Express', country: 'GB', status: 'READY', details_submitted: true, charges_enabled: true,
          payouts_enabled: true, transfers_capability_status: 'ACTIVE', requirements_currently_due: [], requirements_eventually_due: [],
          requirements_past_due: [], disabled_reason: null, last_error_code: null, last_synced_at: '2026-12-24T06:00:00Z', version: 1 } };
    },
    async (request, url) => {
      if (url.pathname !== '/api/v1/owner/profile') return undefined;
      return { profile: { owner_id: cast.seller.owner_id, display_name: cast.seller.display_name, username: 'mayas-card-vault',
        owner_type: 'CONSIGNOR', commission_bps: COMMISSION_BPS, created_at: '2026-11-02T10:00:00Z',
        membership_created_at: '2026-11-02T10:00:00Z' }, email: cast.seller.email };
    },
  ];
  return handlers;
}
