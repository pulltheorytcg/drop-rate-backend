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
    var s = document.createElement('style');
    s.id = 'dr-boost-style';
    s.textContent = '.dr-want{border:1px solid #e2e8f0;border-radius:8px;padding:14px 16px;margin:20px 0;display:flex;flex-wrap:wrap;gap:10px 16px;align-items:center}'
      + '.dr-want__count{color:#4a5568;font-size:14px}'
      + '.dr-want__note{flex-basis:100%;margin:0;color:#4a5568;font-size:13px}'
      + '.dr-want button[disabled]{opacity:.7;cursor:default}';
    document.head.appendChild(s);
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

  function run() {
    var slots = document.querySelectorAll('[data-dr-slot="want"]');
    for (var i = 0; i < slots.length; i++) wantSlot(slots[i]);
  }

  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', run);
  else run();
})();
