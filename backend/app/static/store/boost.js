/* Plan 31: Drop Rate store boost, loaded (defer) by the live theme from app.droprate.co.uk.
   Shows: "Want this card" and the value-badge button on card pages; the free-postage bar.
   Limits (owner-accepted, 13 Dec 2026):
   - interface extras only ("Want this card", sign-ups, postage bar, basket rows); anything
     Google must read (links, prices, stock, structured data) stays server-rendered in Liquid;
   - never changes prices shown, checkout or what is added to the cart;
   - fails silent and fast: every request has a hard timeout, the store works fully without it;
   - one switch: TCG_STORE_BOOST_ENABLED=false on Railway turns all of it off;
   - sets no cookies, stores nothing on the device, sends no personal data. */
(function () {
  'use strict';
  var API = 'https://app.droprate.co.uk/api/v1/public/store';
  var root = document.getElementById('dr-boost');
  if (!root || !window.fetch) return;

  var TIMEOUT_MS = 3000;

  // fetch with a hard timeout: a slow or missing API never holds anything up.
  function get(url, options) {
    options = options || {};
    var controller = window.AbortController ? new AbortController() : null;
    if (controller) {
      options.signal = controller.signal;
      setTimeout(function () { controller.abort(); }, TIMEOUT_MS);
    }
    return fetch(url, options);
  }

  function el(tag, cls, text) {
    var n = document.createElement(tag);
    if (cls) n.className = cls;
    if (text) n.textContent = text;
    return n;
  }

  function wantsText(n) {
    if (!n || n < 1) return '';
    return n === 1 ? '1 person wants this card' : n + ' people want this card';
  }

  function style() {
    if (document.getElementById('dr-boost-style')) return;
    var link = document.createElement('link');
    link.id = 'dr-boost-style';
    link.rel = 'stylesheet';
    link.href = 'https://app.droprate.co.uk/assets/store/boost.css';
    document.head.appendChild(link);
  }

  function wantSlot(slot) {
    var card = slot.getAttribute('data-card');
    if (!card) return;
    var inStock = parseInt(slot.getAttribute('data-in-stock') || '0', 10) > 0;
    style();
    var box = el('div', 'dr-want');
    var button = el('button', 'button', inStock ? 'Want another copy' : 'Want this card');
    button.type = 'button';
    var count = el('span', 'dr-want__count');
    var note = el('p', 'dr-want__note', inStock
      ? 'Tell us you want more copies. Sellers see which cards buyers want.'
      : 'Tell us you want it. Sellers see which cards buyers want, so it comes into stock sooner.');
    box.appendChild(button);
    box.appendChild(count);
    box.appendChild(note);
    slot.appendChild(box);
    slot.hidden = false;

    get(API + '/card/' + encodeURIComponent(card), { credentials: 'omit' })
      .then(function (r) { return r.ok ? r.json() : null; })
      .then(function (d) { if (d) count.textContent = wantsText(d.wants); })
      .catch(function () {});

    button.addEventListener('click', function () {
      button.disabled = true;
      get(API + '/want', {
        method: 'POST',
        credentials: 'omit',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ card: card })
      })
        .then(function (r) { return r.ok ? r.json() : Promise.reject(r.status); })
        .then(function (d) {
          button.textContent = 'Thanks, noted';
          count.textContent = wantsText(d.wants);
        })
        .catch(function () {
          button.disabled = false;
          note.textContent = 'That did not go through. Please try again in a moment.';
        });
    });
  }

  // Value badge: a small button under the card's want box that opens the badge page on
  // app.droprate.co.uk (the backend badge module), where blogs and forums copy the embed code. A button,
  // not an injected link: links Google reads stay server-rendered.
  function badgeButton(slot) {
    var card = slot.getAttribute('data-card');
    if (!card || slot.querySelector('.dr-badge-link')) return;
    style();
    var b = el('button', 'dr-badge-link', "Put this card's UK value on your site or forum");
    b.type = 'button';
    b.addEventListener('click', function () {
      window.open('https://app.droprate.co.uk/api/v1/public/badge/' + encodeURIComponent(card), '_blank', 'noopener');
    });
    slot.appendChild(b);
    slot.hidden = false;
  }

  // Free UK postage threshold, matching the store's Royal Mail Tracked 48 rate (free at £50).
  var FREE_POSTAGE_PENCE = 5000;

  function postageBar() {
    var anchor = document.querySelector('.dr-pdp-summary') || document.querySelector('main form[action="/cart"]');
    if (!anchor) return;
    style();
    var bar = document.querySelector('.dr-postage');
    if (!bar) {
      bar = el('p', 'dr-postage');
      bar.setAttribute('role', 'status');
      anchor.parentNode.insertBefore(bar, anchor);
    }
    get('/cart.js', { credentials: 'same-origin' })
      .then(function (r) { return r.ok ? r.json() : null; })
      .then(function (cart) {
        if (!cart) return;
        var left = FREE_POSTAGE_PENCE - (cart.total_price || 0);
        if (left <= 0) bar.textContent = 'Your basket has free UK postage.';
        else if (cart.item_count > 0) bar.textContent = 'Add \u00a3' + (left / 100).toFixed(2) + ' more for free UK postage.';
        else bar.textContent = 'Free UK postage on orders of \u00a350 or more.';
      })
      .catch(function () {});
  }

  function start() {
    // The off switch: nothing is shown unless the API says the boost is on.
    get(API + '/config', { credentials: 'omit' })
      .then(function (r) { return r.ok ? r.json() : null; })
      .then(function (config) { if (config && config.enabled === true) run(config.features || {}); })
      .catch(function () {});
  }

  function run(features) {
    var slots = document.querySelectorAll('[data-dr-slot="want"]');
    if (features.want !== false) for (var i = 0; i < slots.length; i++) wantSlot(slots[i]);
    if (features.badge === true) for (var j = 0; j < slots.length; j++) badgeButton(slots[j]);
    var template = root.getAttribute('data-template') || '';
    if (features.postage !== false && (template.indexOf('product') === 0 || template.indexOf('cart') === 0)) {
      postageBar();
    }
    document.addEventListener('cart:update', function () {
      if (document.querySelector('.dr-postage')) postageBar();
    });
  }

  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', start);
  else start();
})();
