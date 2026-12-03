// On-phone photo checks and straightening (scanner-flow.js). Synthetic pixel
// buffers only: no camera, network or data writes. Needs no npm packages, so
// it also runs from pytest (tests/test_scan_photo_quality.py).
const fs = require('node:fs'), path = require('node:path');
const assert = require('node:assert/strict');

// --- a tiny canvas, enough for prepareCardShot ---------------------------
class FakeImageData { constructor(data, width, height) { this.data = data; this.width = width; this.height = height; } }
class FakeCanvas {
  constructor() { this.width = 300; this.height = 150; this.pixels = null; this.encoded = 0; }
  ensure() {
    if (!this.pixels || this.pixels.length !== this.width * this.height * 4) this.pixels = new Uint8ClampedArray(this.width * this.height * 4);
  }
  getContext() {
    const canvas = this;
    return {
      imageSmoothingQuality: 'low',
      drawImage(source, sx, sy, sw, sh, dx, dy, dw, dh) {
        if (dx === undefined) { dx = sx; dy = sy; dw = sw; dh = sh; sx = 0; sy = 0; sw = source.width; sh = source.height; }
        canvas.ensure();
        const src = source.pixels, swidth = source.width, sheight = source.height;
        for (let y = 0; y < dh; y++) for (let x = 0; x < dw; x++) {
          // Box average over the source footprint (like a smoothed downscale).
          const x0 = sx + x * sw / dw, x1 = sx + (x + 1) * sw / dw, y0 = sy + y * sh / dh, y1 = sy + (y + 1) * sh / dh;
          const acc = [0, 0, 0]; let n = 0;
          for (let yy = Math.floor(y0); yy < Math.max(Math.floor(y0) + 1, Math.ceil(y1)); yy++) {
            for (let xx = Math.floor(x0); xx < Math.max(Math.floor(x0) + 1, Math.ceil(x1)); xx++) {
              const i = (Math.min(sheight - 1, Math.max(0, yy)) * swidth + Math.min(swidth - 1, Math.max(0, xx))) * 4;
              acc[0] += src[i]; acc[1] += src[i + 1]; acc[2] += src[i + 2]; n++;
            }
          }
          const o = ((dy + y) * canvas.width + dx + x) * 4;
          canvas.pixels[o] = acc[0] / n; canvas.pixels[o + 1] = acc[1] / n; canvas.pixels[o + 2] = acc[2] / n; canvas.pixels[o + 3] = 255;
        }
      },
      getImageData(x, y, w, h) { canvas.ensure(); return new FakeImageData(canvas.pixels.slice(), w, h); },
      putImageData(image) { canvas.width = image.width; canvas.height = image.height; canvas.pixels = image.data; },
    };
  }
  toDataURL() { this.encoded++; return 'data:image/jpeg;base64,' + this.width + 'x' + this.height; }
}
// Loaded in this realm (not node:vm, whose global lookups are ~30x slower)
// so the timing check below means something.
Object.assign(globalThis, {window: {}, ImageData: FakeImageData,
  document: {createElement: tag => { assert.equal(tag, 'canvas'); return new FakeCanvas(); }}});
(0, eval)(fs.readFileSync(path.resolve(__dirname, '../../backend/app/static/scanner-flow.js'), 'utf8'));
const S = globalThis.window.DropRateScanner;

// --- synthetic card --------------------------------------------------------
function rng(seed) { let s = seed; return () => { s ^= s << 13; s ^= s >>> 17; s ^= s << 5; return (s >>> 0) / 4294967296; }; }
// A raw trading card: yellow border, name band, artwork, text box, number.
function cardColour(u, v, glyphs) {
  if (u < 0.045 || u > 0.955 || v < 0.032 || v > 0.968) return [226, 190, 40];
  for (const g of glyphs) if (u >= g[0] && u < g[0] + g[2] && v >= g[1] && v < g[1] + g[3]) return [28, 28, 34];
  if (v < 0.11 || v > 0.9) return [236, 229, 212];
  if (v < 0.52) {
    const ring = Math.hypot(u - 0.5, v - 0.3);
    if (ring < 0.13) return [205, 70, 55];
    return [70 + 110 * u, 95 + 70 * Math.sin(v * 11), 150 - 70 * u];
  }
  return [238, 232, 220];
}
function makeGlyphs(seed) {
  const r = rng(seed), glyphs = [];
  for (let i = 0; i < 14; i++) glyphs.push([0.10 + i * 0.033 + r() * 0.005, 0.05 + r() * 0.01, 0.018 + r() * 0.01, 0.035]); // name
  for (let line = 0; line < 9; line++) for (let i = 0; i < 22; i++) {
    if (r() < 0.2) continue;
    glyphs.push([0.08 + i * 0.038 + r() * 0.006, 0.55 + line * 0.035, 0.012 + r() * 0.014, 0.018]);
  }
  for (let i = 0; i < 8; i++) glyphs.push([0.07 + i * 0.022, 0.925, 0.014, 0.025]); // number
  return glyphs;
}
function card(W, H, {seed = 7, tone = c => c} = {}) {
  const px = new Uint8ClampedArray(W * H * 4), glyphs = makeGlyphs(seed);
  for (let y = 0; y < H; y++) for (let x = 0; x < W; x++) {
    const c = tone(cardColour((x + 0.5) / W, (y + 0.5) / H, glyphs)), i = (y * W + x) * 4;
    px[i] = c[0]; px[i + 1] = c[1]; px[i + 2] = c[2]; px[i + 3] = 255;
  }
  return px;
}
function boxBlur(px, W, H, r, passes = 3) {
  let a = px;
  for (let pass = 0; pass < passes; pass++) for (const vertical of [false, true]) {
    const out = new Uint8ClampedArray(a.length);
    for (let y = 0; y < H; y++) for (let x = 0; x < W; x++) {
      const s = [0, 0, 0];
      for (let d = -r; d <= r; d++) {
        const xx = vertical ? x : Math.min(W - 1, Math.max(0, x + d)), yy = vertical ? Math.min(H - 1, Math.max(0, y + d)) : y;
        const i = (yy * W + xx) * 4; s[0] += a[i]; s[1] += a[i + 1]; s[2] += a[i + 2];
      }
      const o = (y * W + x) * 4, n = 2 * r + 1;
      out[o] = s[0] / n; out[o + 1] = s[1] / n; out[o + 2] = s[2] / n; out[o + 3] = 255;
    }
    a = out;
  }
  return a;
}
function paint(px, W, H, test, colour = [255, 255, 255]) {
  for (let y = 0; y < H; y++) for (let x = 0; x < W; x++) if (test(x / W, y / H, x, y)) {
    const i = (y * W + x) * 4; px[i] = colour[0]; px[i + 1] = colour[1]; px[i + 2] = colour[2];
  }
  return px;
}
const W = 286, H = 400;
let checks = 0;
const verdict = (pixels, w = W, h = H, options) => S.assessCardPhoto(pixels, w, h, options);

// --- 1. quality assessor ----------------------------------------------------
{
  const sharp = verdict(card(W, H));
  assert.equal(sharp.ok, true, 'sharp card passes ' + JSON.stringify(sharp.metrics)); checks++;
  assert.equal(sharp.reason, null); assert.equal(sharp.hint, ''); checks++;
  const mild = verdict(boxBlur(card(W, H), W, H, 1));
  assert.equal(mild.ok, true, 'mild softness is let through ' + JSON.stringify(mild.metrics)); checks++;
  const blurred = verdict(boxBlur(card(W, H), W, H, 5));
  assert.equal(blurred.reason, 'BLURRY', 'heavy blur is refused ' + JSON.stringify(blurred.metrics)); checks++;
  assert.equal(blurred.hint, 'Too blurry — hold still or tap the screen to focus.'); checks++;
  assert.ok(blurred.metrics.blur > sharp.metrics.blur + 0.3); checks++;
  // Blur is judged the same in dim light (contrast-normalised).
  const dimBlur = verdict(boxBlur(card(W, H, {tone: c => c.map(v => v * 0.45)}), W, H, 5));
  assert.equal(dimBlur.reason, 'BLURRY', JSON.stringify(dimBlur.metrics)); checks++;
  const dimSharp = verdict(card(W, H, {tone: c => c.map(v => v * 0.45)}));
  assert.equal(dimSharp.ok, true, 'dim but readable passes ' + JSON.stringify(dimSharp.metrics)); checks++;

  // Glare: a solid clipped patch over the name band.
  const nameGlare = paint(card(W, H), W, H, (u, v) => ((u - 0.35) / 0.17) ** 2 + ((v - 0.07) / 0.05) ** 2 < 1);
  const g = verdict(nameGlare);
  assert.equal(g.reason, 'GLARE', 'glare over the name ' + JSON.stringify(g.metrics)); checks++;
  assert.equal(g.hint, 'Glare on the card — tilt it slightly away from the light.'); checks++;
  // ...and over the card number at the bottom.
  const numberGlare = paint(card(W, H), W, H, (u, v) => ((u - 0.22) / 0.18) ** 2 + ((v - 0.925) / 0.045) ** 2 < 1);
  assert.equal(verdict(numberGlare).reason, 'GLARE', JSON.stringify(verdict(numberGlare).metrics)); checks++;
  // Holo/foil sparkle: many clipped specks spread thinly over the artwork.
  const sparkle = card(W, H), r = rng(99);
  for (let n = 0; n < 2600; n++) {
    const x = Math.floor(r() * W), y = Math.floor(r() * H * 0.9);
    for (const [dx, dy] of [[0, 0], [1, 0], [0, 1]]) {
      const i = ((Math.min(H - 1, y + dy)) * W + Math.min(W - 1, x + dx)) * 4; sparkle[i] = sparkle[i + 1] = sparkle[i + 2] = 255;
    }
  }
  const holo = verdict(sparkle);
  assert.equal(holo.ok, true, 'holo sparkle must not count as glare ' + JSON.stringify(holo.metrics)); checks++;
  // A small highlight in the artwork is fine; a large one is not.
  const smallArt = paint(card(W, H), W, H, (u, v) => Math.hypot(u - 0.3, (v - 0.33) * 0.72) < 0.06);
  assert.equal(verdict(smallArt).ok, true, JSON.stringify(verdict(smallArt).metrics)); checks++;
  const bigArt = paint(card(W, H), W, H, (u, v) => Math.hypot(u - 0.5, (v - 0.33) * 0.72) < 0.17);
  assert.equal(verdict(bigArt).reason, 'GLARE', JSON.stringify(verdict(bigArt).metrics)); checks++;
  // Bright but not clipped (white text box, cream name band) is not glare.
  const cream = verdict(card(W, H, {tone: c => c.map(v => Math.min(246, v + 8))}));
  assert.equal(cream.ok, true, JSON.stringify(cream.metrics)); checks++;

  const dark = verdict(card(W, H, {tone: c => c.map(v => v * 0.15)}));
  assert.equal(dark.reason, 'TOO_DARK', JSON.stringify(dark.metrics)); checks++;
  assert.equal(dark.hint, 'Too dark — move to better light.'); checks++;
  const bright = verdict(card(W, H, {tone: c => c.map(v => 225 + v * 0.12)}));
  assert.equal(bright.reason, 'TOO_BRIGHT', JSON.stringify(bright.metrics)); checks++;
  assert.equal(bright.hint, 'Too bright — move out of direct light.'); checks++;
  // A dark-bordered but well-lit card is not "too dark".
  const darkFrame = verdict(card(W, H, {tone: c => c.map(v => v * 0.55)}));
  assert.equal(darkFrame.ok, true, JSON.stringify(darkFrame.metrics)); checks++;
  // Plain/odd inputs never throw and never refuse.
  assert.equal(verdict(new Uint8ClampedArray(16), 2, 2).ok, true); checks++;
  assert.equal(S.assessCardPhoto(null, 0, 0).ok, true); checks++;
  // Every threshold lives in one frozen object.
  assert.ok(Object.isFrozen(S.PHOTO_CHECKS)); checks++;
  assert.deepEqual(Object.keys(S.PHOTO_HINTS).sort(), ['BLURRY', 'GLARE', 'TOO_ANGLED', 'TOO_BRIGHT', 'TOO_DARK']); checks++;
}

// --- 2. corners and straightening -------------------------------------------
// Solve the 8 unknowns of a homography mapping the unit square onto `quad`.
function solve(A, b) {
  const n = b.length; A = A.map((row, i) => [...row, b[i]]);
  for (let c = 0; c < n; c++) {
    let p = c; for (let r = c + 1; r < n; r++) if (Math.abs(A[r][c]) > Math.abs(A[p][c])) p = r;
    [A[c], A[p]] = [A[p], A[c]];
    for (let r = 0; r < n; r++) if (r !== c) { const f = A[r][c] / A[c][c]; for (let k = c; k <= n; k++) A[r][k] -= f * A[c][k]; }
  }
  return A.map((row, i) => row[n] / row[i]);
}
// Map from scene point to card (u, v): homography from quad onto unit square.
function inverseMap(quad) {
  const unit = [[0, 0], [1, 0], [1, 1], [0, 1]], A = [], b = [];
  quad.forEach(([x, y], i) => {
    const [u, v] = unit[i];
    A.push([x, y, 1, 0, 0, 0, -u * x, -u * y]); b.push(u);
    A.push([0, 0, 0, x, y, 1, -v * x, -v * y]); b.push(v);
  });
  const [a, bb, c, d, e, f, g, h] = solve(A, b);
  return (x, y) => { const w = g * x + h * y + 1; return [(a * x + bb * y + c) / w, (d * x + e * y + f) / w]; };
}
// A desk with mild texture and a card drawn at `quad` (tl, tr, br, bl).
function scene(SW, SH, quad, {seed = 3} = {}) {
  const px = new Uint8ClampedArray(SW * SH * 4), map = inverseMap(quad), glyphs = makeGlyphs(7), r = rng(seed);
  for (let y = 0; y < SH; y++) for (let x = 0; x < SW; x++) {
    // 3x3 supersampling keeps the card's edges anti-aliased like a camera.
    const acc = [0, 0, 0];
    for (const oy of [1 / 6, 0.5, 5 / 6]) for (const ox of [1 / 6, 0.5, 5 / 6]) {
      const [u, v] = map(x + ox, y + oy);
      const c = u >= 0 && u < 1 && v >= 0 && v < 1 ? cardColour(u, v, glyphs) : [92, 70, 52];
      acc[0] += c[0]; acc[1] += c[1]; acc[2] += c[2];
    }
    const noise = (r() - 0.5) * 6, i = (y * SW + x) * 4;
    px[i] = acc[0] / 9 + noise; px[i + 1] = acc[1] / 9 + noise; px[i + 2] = acc[2] / 9 + noise; px[i + 3] = 255;
  }
  return px;
}
const rotate = (cx, cy, w, h, degrees) => {
  const t = degrees * Math.PI / 180, c = Math.cos(t), s = Math.sin(t);
  return [[-w / 2, -h / 2], [w / 2, -h / 2], [w / 2, h / 2], [-w / 2, h / 2]].map(([x, y]) => [cx + x * c - y * s, cy + x * s + y * c]);
};
const near = (found, truth, tolerance) => found.corners.every((corner, i) =>
  Math.hypot(corner.x - truth[i][0], corner.y - truth[i][1]) <= tolerance);
const meanDifference = (a, b) => { let total = 0; for (let i = 0; i < a.length; i += 4) total += Math.abs(a[i] - b[i]) + Math.abs(a[i + 1] - b[i + 1]) + Math.abs(a[i + 2] - b[i + 2]); return total / (a.length / 4) / 3; };
{
  const SW = 300, SH = 400;
  for (const degrees of [0, 6, -9]) {
    const truth = rotate(150, 200, 212, 296, degrees);
    const pixels = scene(SW, SH, truth);
    const found = S.findCardCorners(pixels, SW, SH);
    assert.ok(found, 'corners found at ' + degrees + '°'); checks++;
    assert.ok(near(found, truth, 2.0), 'corners accurate at ' + degrees + '° ' + JSON.stringify(found.corners) + ' vs ' + JSON.stringify(truth)); checks++;
    const geometry = S.cardGeometry(found);
    assert.equal(geometry.straighten, true, JSON.stringify(found)); checks++;
    assert.equal(geometry.angled, false); checks++;
    // The straightened card matches the card drawn flat.
    const flat = S.warpCard(pixels, SW, SH, found.corners, 212, 296);
    const reference = card(212, 296);
    const difference = meanDifference(flat, reference);
    assert.ok(difference < 14, 'straightened card matches the flat card at ' + degrees + '°: ' + difference.toFixed(2)); checks++;
    assert.equal(verdict(flat, 212, 296).ok, true, 'straightened card passes the checks'); checks++;
  }
  // Mild perspective (phone slightly tilted) is straightened.
  const keystone = [[95, 62], [205, 62], [262, 340], [38, 340]].map(([x, y]) => [x, y]);
  const mildPerspective = [[70, 55], [230, 58], [244, 345], [56, 342]];
  {
    const found = S.findCardCorners(scene(SW, SH, mildPerspective), SW, SH);
    assert.ok(found && near(found, mildPerspective, 2.0), 'perspective corners ' + JSON.stringify(found)); checks++;
    assert.equal(S.cardGeometry(found).straighten, true); checks++;
  }
  // Strong keystone: too skewed to straighten reliably.
  {
    const found = S.findCardCorners(scene(SW, SH, keystone), SW, SH);
    assert.ok(found, 'keystone corners found'); checks++;
    const geometry = S.cardGeometry(found);
    assert.equal(geometry.angled, true, JSON.stringify(found)); checks++;
    assert.equal(geometry.straighten, false); checks++;
  }
  // No card: plain desk, noise, a hand-like blob. Never guess corners.
  const desk = scene(SW, SH, [[-10, -10], [-9, -10], [-9, -9], [-10, -9]]);
  assert.equal(S.findCardCorners(desk, SW, SH), null); checks++;
  const r = rng(5), noise = new Uint8ClampedArray(SW * SH * 4).map((_, i) => i % 4 === 3 ? 255 : r() * 255);
  assert.equal(S.findCardCorners(noise, SW, SH), null); checks++;
  const blob = paint(scene(SW, SH, [[-10, -10], [-9, -10], [-9, -9], [-10, -9]]), SW, SH,
    (u, v) => ((u - 0.5) / 0.33) ** 2 + ((v - 0.5) / 0.38) ** 2 < 1, [190, 120, 95]);
  assert.equal(S.findCardCorners(blob, SW, SH), null, 'an oval is not a card'); checks++;
  assert.deepEqual({...S.cardGeometry(null)}, {straighten: false, angled: false}); checks++;
}

// --- 3. prepareCardShot end to end (fake canvas) ----------------------------
{
  // A 600x800 "camera frame"; the guide crop is its centre 420x588.
  const SW = 600, SH = 800, rect = {sx: 90, sy: 106, sw: 420, sh: 588};
  const frame = (quad, extra) => { const source = new FakeCanvas(); source.width = SW; source.height = SH; source.pixels = scene(SW, SH, quad); if (extra) extra(source.pixels); return source; };
  const tilted = rotate(300, 400, 400, 559, 5);
  const shot = S.prepareCardShot(frame(tilted), rect, {mode: 'RAW'});
  assert.equal(shot.quality.ok, true, JSON.stringify(shot.quality)); checks++;
  assert.equal(shot.straightened, true); checks++;
  assert.equal(shot.quality.metrics.corners_found, true); checks++;
  const photo = shot.photo();
  const [, size] = photo.match(/base64,(\d+x\d+)$/);
  const [ow, oh] = size.split('x').map(Number);
  assert.ok(oh <= 1500 && Math.abs(ow / oh - 63 / 88) < 0.01, 'upright 63:88 output ' + size); checks++;
  assert.ok(Math.abs(oh - 559) <= 8, 'no enlargement beyond the card itself: ' + size); checks++;
  const record = S.captureQualityRecord(shot, {GLARE: 1}, false);
  assert.deepEqual(Object.keys(record).sort(), ['camera_height', 'camera_width', 'checks_version', 'final', 'refusals', 'straightened', 'used_anyway']); checks++;
  assert.ok(record.camera_width >= 1 && record.camera_height >= 1, 'camera frame size recorded'); checks++;
  assert.equal(record.checks_version, S.PHOTO_CHECKS.version); checks++;
  assert.equal(JSON.stringify(record.refusals), '{"GLARE":1}'); checks++;
  assert.equal(record.straightened, true); checks++;
  assert.equal(record.final.reason, null); checks++;
  assert.ok(JSON.stringify(record).length < 600, 'small record'); checks++;
  assert.ok(Object.values(record.final).every(value => value === null || typeof value === 'number' || typeof value === 'boolean')); checks++;

  // No corners (card bigger than the frame, edges outside): today's crop, unchanged.
  const huge = S.prepareCardShot(frame([[-40, -40], [640, -40], [640, 840], [-40, 840]]), rect, {mode: 'RAW'});
  assert.equal(huge.straightened, false); checks++;
  assert.equal(huge.photo(), 'data:image/jpeg;base64,420x588', 'fallback is today\'s guide crop'); checks++;

  // Glare across the name band of the tilted card is refused, with the photo kept for "Use anyway".
  const glary = S.prepareCardShot(frame(tilted, pixels => paint(pixels, SW, SH, (u, v) => ((u - 0.42) / 0.16) ** 2 + ((v - 0.17) / 0.04) ** 2 < 1)), rect, {mode: 'RAW'});
  assert.equal(glary.quality.reason, 'GLARE', JSON.stringify(glary.quality.metrics)); checks++;
  assert.match(glary.photo(), /^data:image\/jpeg;base64,/); checks++;
  const anyway = S.captureQualityRecord(glary, {GLARE: 2}, true);
  assert.equal(anyway.used_anyway, true); assert.equal(anyway.final.reason, 'GLARE'); checks++;

  // Slabs, sealed and books are not checked or straightened.
  for (const mode of ['GRADED', 'SEALED', 'COMIC']) {
    const other = S.prepareCardShot(frame(tilted), rect, {mode});
    assert.equal(other.checked, false); assert.equal(other.straightened, false); assert.equal(other.quality.ok, true); checks++;
    assert.equal(other.photo(), 'data:image/jpeg;base64,420x588'); checks++;
  }

  // Speed: checks on the 400 px copy stay well inside a phone's frame budget.
  const analysis = new FakeCanvas(); analysis.width = 300; analysis.height = 400; analysis.pixels = scene(300, 400, rotate(150, 200, 212, 296, 5));
  S.findCardCorners(analysis.pixels, 300, 400); S.assessCardPhoto(analysis.pixels, 300, 400); // warm up
  const started = process.hrtime.bigint();
  for (let i = 0; i < 10; i++) { S.findCardCorners(analysis.pixels, 300, 400); S.assessCardPhoto(analysis.pixels, 300, 400); }
  const ms = Number(process.hrtime.bigint() - started) / 1e6 / 10;
  // ~7 ms on an idle laptop. The ceiling only catches a pathological slowdown;
  // a wall-clock limit tight enough to mean "phone speed" would be flaky on CI.
  console.log('corners + checks: ' + ms.toFixed(1) + ' ms per 300x400 frame');
  assert.ok(ms < 250, 'corners + checks took ' + ms.toFixed(1) + ' ms on this machine'); checks++;
}

// --- 4. never blocking: refusals, "Use anyway" and the record sent --------
{
  const P = S.Scanner.prototype;
  const anywayButton = {hidden: true};
  const scanner = {
    photoCheck: {refusals: {}, attempts: 0, pending: null}, epoch: 1, items: [], statusText: '', sent: [],
    dialog: {querySelector: () => anywayButton}, find: () => anywayButton,
    status(text) { this.statusText = text; }, active: () => true, atCapacity: () => false,
    recognise(photo, retryItem, options) { this.sent.push({photo, options}); },
    resetPhotoCheck: P.resetPhotoCheck, photoGate: P.photoGate, useAnyway: P.useAnyway,
  };
  const failing = reason => ({quality: {ok: false, reason, hint: S.PHOTO_HINTS[reason], metrics: {reason}}, checked: true, straightened: false, photo: () => 'data:image/jpeg;base64,bad'});
  const passing = {quality: {ok: true, reason: null, hint: '', metrics: {reason: null, blur: 0.2}}, checked: true, straightened: true, photo: () => 'data:image/jpeg;base64,good'};
  // Live: refused frames show the hint and keep looking...
  for (let i = 0; i < S.PHOTO_CHECKS.autoRefusals; i++) {
    assert.equal(scanner.photoGate(failing('BLURRY'), {auto: true}).send, false); checks++;
  }
  assert.equal(scanner.statusText, S.PHOTO_HINTS.BLURRY); assert.equal(anywayButton.hidden, true); checks++;
  // ...and the next one is sent anyway, with the counts.
  let gate = scanner.photoGate(failing('BLURRY'), {auto: true});
  assert.equal(gate.send, true); assert.equal(gate.record.used_anyway, true); checks++;
  assert.equal(gate.record.refusals.BLURRY, S.PHOTO_CHECKS.autoRefusals + 1); checks++;
  assert.equal(scanner.photoCheck.attempts, 0, 'a fresh count for the next card'); checks++;
  // A good photo after a refusal is sent with the refusal recorded.
  scanner.photoGate(failing('GLARE'), {auto: true});
  gate = scanner.photoGate(passing, {auto: true});
  assert.equal(gate.send, true); assert.equal(gate.record.used_anyway, false); checks++;
  assert.equal(JSON.stringify(gate.record.refusals), '{"GLARE":1}'); assert.equal(gate.record.straightened, true); checks++;
  // Shutter: hint plus "Use anyway"; tapping it sends the refused photo.
  assert.equal(scanner.photoGate(failing('TOO_DARK')).send, false); checks++;
  assert.equal(anywayButton.hidden, false); assert.match(scanner.statusText, /Too dark .*Use anyway/); checks++;
  scanner.useAnyway();
  assert.equal(scanner.sent.length, 1); assert.equal(scanner.sent[0].photo, 'data:image/jpeg;base64,bad'); checks++;
  assert.equal(scanner.sent[0].options.captureQuality.used_anyway, true); assert.equal(anywayButton.hidden, true); checks++;
  assert.equal(scanner.awaitingRemoval, true, 'the sent card must be removed before the next auto-scan'); checks++;
  // Shutter pressed again and again: the third attempt goes through.
  assert.equal(scanner.photoGate(failing('GLARE')).send, false);
  assert.equal(scanner.photoGate(failing('GLARE')).send, false);
  gate = scanner.photoGate(failing('GLARE'));
  assert.equal(gate.send, true); assert.equal(gate.record.refusals.GLARE, 3); assert.equal(gate.record.used_anyway, true); checks++;
  // Unchecked shots (slabs, sealed, books) send no record at all.
  assert.equal(scanner.photoGate({...passing, checked: false}).record, null); checks++;
}

console.log('photo quality checks passed: ' + checks);
