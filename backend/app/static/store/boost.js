/* Plan 31: Drop Rate store boost, loaded by the live theme from app.droprate.co.uk.
   The theme holds only hidden slots; this script fills them, so store features change
   without a theme publish. It sets no cookies and stores nothing on the device.
   If anything fails, the slot stays hidden and the page is unchanged. */
(function () {
  'use strict';
  var API = 'https://app.droprate.co.uk/api/v1/public/store';
  var root = document.getElementById('dr-boost');
  if (!root || !window.fetch) return;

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

    fetch(API + '/card/' + encodeURIComponent(card), { credentials: 'omit' })
      .then(function (r) { return r.ok ? r.json() : null; })
      .then(function (d) { if (d) count.textContent = wantsText(d.wants); })
      .catch(function () {});

    button.addEventListener('click', function () {
      button.disabled = true;
      fetch(API + '/want', {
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

  // Free UK postage threshold, matching the store's Royal Mail Tracked 48 rate (free at £50).
  var FREE_POSTAGE_PENCE = 5000;

  function cardPageLink() {
    var handle = root.getAttribute('data-card-page');
    if (!handle || !/^[a-z0-9][a-z0-9-]{1,198}[a-z0-9]$/.test(handle)) return;
    var anchor = document.querySelector('.dr-pdp-summary');
    if (!anchor || document.querySelector('.dr-cardlink')) return;
    style();
    var p = el('p', 'dr-cardlink');
    var a = el('a', '', "This card's UK price and every copy we have");
    a.href = '/pages/card/' + handle;
    p.appendChild(a);
    anchor.parentNode.insertBefore(p, anchor.nextSibling);
  }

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
    fetch('/cart.js', { credentials: 'same-origin' })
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

  function run() {
    var slots = document.querySelectorAll('[data-dr-slot="want"]');
    for (var i = 0; i < slots.length; i++) wantSlot(slots[i]);
    var template = root.getAttribute('data-template') || '';
    if (template.indexOf('product') === 0) {
      cardPageLink();
      postageBar();
    } else if (template.indexOf('cart') === 0) {
      postageBar();
    }
    document.addEventListener('cart:update', function () {
      if (document.querySelector('.dr-postage')) postageBar();
    });
  }

  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', run);
  else run();
})();
