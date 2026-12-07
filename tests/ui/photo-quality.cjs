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
      getImageData(x, y, w, h) {
        canvas.ensure();
        if (!x && !y && w === canvas.width && h === canvas.height) return new FakeImageData(canvas.pixels.slice(), w, h);
        const out = new Uint8ClampedArray(w * h * 4);
        for (let row = 0; row < h; row++) out.set(canvas.pixels.subarray(((y + row) * canvas.width + x) * 4, ((y + row) * canvas.width + x + w) * 4), row * w * 4);
        return new FakeImageData(out, w, h);
      },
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
  // Plan 25 (4 Dec 2026): blur limit calibrated on 109 real kept photos. Every photo
  // the reader rated GOOD scored <= 0.30; 18 of 19 POOR scored above 0.32. A 1 px
  // box blur here scores about 0.54, so it is now asked to retake (it was let through at 0.75).
  const mild = verdict(boxBlur(card(W, H), W, H, 1));
  assert.equal(mild.reason, 'BLURRY', 'mild softness is now asked to retake ' + JSON.stringify(mild.metrics)); checks++;
  assert.ok(mild.metrics.blur > S.CAPTURE.blurLimit && sharp.metrics.blur <= S.CAPTURE.blurLimit); checks++;
  // The limit is a setting: the server can move it without a new page; out-of-range values are ignored.
  const saved = {...S.CAPTURE};
  S.applyCaptureSettings({blur_limit: 0.75, output_long_edge: 5000, jpeg_quality: 'x'});
  assert.equal(S.CAPTURE.blurLimit, 0.75); assert.equal(S.CAPTURE.outputLongEdge, saved.outputLongEdge);
  assert.equal(S.CAPTURE.jpegQuality, saved.jpegQuality); checks++;
  assert.equal(verdict(boxBlur(card(W, H), W, H, 1)).ok, true, 'with the old limit mild softness passes'); checks++;
  Object.assign(S.CAPTURE, saved);
  assert.deepEqual([S.CAPTURE.blurLimit, S.CAPTURE.numberDetailLimit, S.CAPTURE.outputLongEdge, S.CAPTURE.jpegQuality,
                    S.CAPTURE.stillLongEdge, S.CAPTURE.anywayAfter], [0.32, 0.40, 2800, 0.92, 2560, 2]); checks++;
  const blurred = verdict(boxBlur(card(W, H), W, H, 5));
  assert.equal(blurred.reason, 'BLURRY', 'heavy blur is refused ' + JSON.stringify(blurred.metrics)); checks++;
  assert.equal(blurred.hint, 'Too blurry — hold still.'); checks++;
  // "Tap" is only said where the camera can focus on a tapped point.
  assert.equal(S.photoHint('BLURRY', true), 'Too blurry — hold still or tap the card to focus.'); assert.equal(S.photoHint('BLURRY', false), blurred.hint); checks++;
  assert.ok(!Object.values(S.PHOTO_HINTS).some(hint => /tap/i.test(hint)), 'no default hint says tap'); checks++;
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
  assert.deepEqual(Object.keys(S.PHOTO_HINTS).sort(), ['BLURRY', 'GLARE', 'NUMBER_UNREADABLE', 'TOO_ANGLED', 'TOO_BRIGHT', 'TOO_DARK', 'TOO_SMALL']); checks++;
  assert.equal(S.PHOTO_CHECKS.version, 'pq5'); checks++;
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
  assert.ok(oh <= 2800 && Math.abs(ow / oh - 63 / 88) < 0.01, 'upright 63:88 output ' + size); checks++;
  assert.ok(Math.abs(oh - 559) <= 8, 'no enlargement beyond the card itself: ' + size); checks++;
  const record = S.captureQualityRecord(shot, {GLARE: 1}, false);
  assert.deepEqual(Object.keys(record).sort(), ['camera_height', 'camera_width', 'capture_path', 'checks_version', 'crop_height', 'crop_width', 'final', 'number_px', 'photo_height', 'photo_width', 'refusals', 'straightened', 'used_anyway']); checks++;
  // 7 Dec 2026 (logging only): the found card's size in the guide and its tilt (the scene turns it 5 degrees).
  assert.ok(Math.abs(record.final.tilt_degrees - 5) <= 1.5, 'tilt ' + record.final.tilt_degrees); checks++;
  assert.ok(record.final.card_width_share > 0.85 && record.final.card_width_share < 1.15, 'card width share ' + record.final.card_width_share); checks++;
  // Plan 25: the crop at the camera's own size, how it was taken, and the number's height in pixels,
  // measured on the number line itself (pq4): the scene prints it 2.5% of the card tall.
  assert.equal(record.capture_path, 'VIDEO_FRAME');
  assert.ok(Math.abs(record.number_px - oh * 0.025) <= 2, 'number line measured: ' + record.number_px + ' vs ' + oh * 0.025); checks++;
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
  // Live: the first refusal shows one plain instruction and keeps looking...
  assert.equal(scanner.photoGate(failing('BLURRY'), {auto: true}).send, false); checks++;
  assert.equal(scanner.statusText, S.PHOTO_HINTS.BLURRY); assert.equal(anywayButton.hidden, true); checks++;
  // ...from the second the seller may send this photo (plan 25: never trapped)...
  for (let i = 1; i < S.PHOTO_CHECKS.autoRefusals; i++) {
    assert.equal(scanner.photoGate(failing('BLURRY'), {auto: true}).send, false); checks++;
  }
  assert.equal(anywayButton.hidden, false); checks++;
  assert.equal(scanner.statusText, S.PHOTO_HINTS.BLURRY + ' · or press Use this photo anyway.'); checks++;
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
  assert.equal(anywayButton.hidden, false); assert.match(scanner.statusText, /Too dark .*Use this photo anyway/); checks++;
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

// --- 5. small print: the fine-detail score on a real-size number strip ------
// A 5x7 dot font, enough to print a card number at its real size.
const FONT = {O: '01110100011000110001100011000101110', P: '11110100011000111110100001000010000', '0': '01110100011001110101110011000101110',
  '1': '00100011000010000100001000010001110', '7': '11111000010001000100010000100001000', '-': '00000000000000011111000000000000000',
  S: '01111100001000001110000010000111110', R: '11110100011000111110101001001010001', L: '10000100001000010000100001000011111',
  u: '00000000001000110001100011001101101', f: '00110010010100011100010000100001000', y: '00000000001000110001011110000101110'};
// A flat card photo `width` px wide: border, name, artwork, and the number
// printed 1.5 mm tall (the card is 63 mm wide) in the bottom strip.
function printedCard(width, {text = 'OP01-017 SR', name = 'Luffy Luffy', border = true} = {}) {
  const height = Math.round(width * 88 / 63), mm = width / 63, px = new Uint8ClampedArray(width * height * 4);
  const ink = (x, y) => {
    for (const [word, left, top, tall] of [[text, 30 * mm, 80.3 * mm, 1.5 * mm], [text, 6 * mm, 80.3 * mm, 1.5 * mm], [name, 6 * mm, 5 * mm, 3 * mm]]) {
      const cell = tall / 7, column = Math.floor((x - left) / cell), row = Math.floor((y - top) / cell);
      if (row < 0 || row > 6 || column < 0) continue;
      const glyph = FONT[word[Math.floor(column / 6)]];
      if (glyph && column % 6 < 5 && glyph[row * 5 + column % 6] === '1') return true;
    }
    return false;
  };
  for (let y = 0; y < height; y++) for (let x = 0; x < width; x++) {
    const acc = [0, 0, 0];
    for (const oy of [0.25, 0.75]) for (const ox of [0.25, 0.75]) {
      const u = (x + ox) / width, v = (y + oy) / height;
      const c = ink(x + ox, y + oy) ? [30, 30, 36] : border && (u < 0.04 || u > 0.96 || v < 0.03 || v > 0.97) ? [226, 190, 40]
        : v > 0.2 && v < 0.6 ? [70 + 110 * u, 95 + 70 * Math.sin(v * 11), 150 - 70 * u] : [236, 229, 212];
      acc[0] += c[0]; acc[1] += c[1]; acc[2] += c[2];
    }
    const i = (y * width + x) * 4; px[i] = acc[0] / 4; px[i + 1] = acc[1] / 4; px[i + 2] = acc[2] / 4; px[i + 3] = 255;
  }
  return {data: px, width, height};
}
const blurredCopy = (image, radius) => ({...image, data: boxBlur(image.data, image.width, image.height, radius)});
const numberDetail = image => S.cardDetail(S.fineDetailScore(image, S.detailRects({x: 0, y: 0, w: image.width, h: image.height}).number), image.width);
{
  const limit = S.PHOTO_CHECKS.numberDetailLimit;
  const sharp = printedCard(720), soft = blurredCopy(sharp, 1), smeared = blurredCopy(sharp, 3);
  const scores = [sharp, soft, smeared].map(numberDetail);
  console.log('number detail at 720 px: sharp ' + scores[0].toFixed(3) + ', slightly soft ' + scores[1].toFixed(3) + ', out of focus ' + scores[2].toFixed(3) + ' (limit ' + limit + ')');
  assert.ok(scores[0] > limit * 1.5, 'a sharp number strip is well clear of the limit'); checks++;
  assert.ok(scores[1] > limit, 'slight softness still reads'); checks++;
  assert.ok(scores[2] < limit, 'an out-of-focus number strip is under the limit'); checks++;
  assert.ok(scores[0] > scores[1] && scores[1] > scores[2], 'more blur, less detail'); checks++;
  // The 400 px check could not see this blur at the old 0.75 limit (3 Dec: 0 of 61 refused);
  // at the 4 Dec calibrated limit (0.32) it now asks for a retake.
  const reduce = 400 / sharp.height, small = new FakeCanvas(), big = new FakeCanvas();
  big.width = smeared.width; big.height = smeared.height; big.pixels = smeared.data;
  small.width = Math.round(smeared.width * reduce); small.height = 400;
  small.getContext().drawImage(big, 0, 0, big.width, big.height, 0, 0, small.width, small.height);
  assert.equal(S.assessCardPhoto(small.pixels, small.width, small.height).reason, 'BLURRY', 'the calibrated blur check now catches it'); checks++;
  // The same blur on the card reads the same at another photo size (4K crop).
  const large = numberDetail(blurredCopy(printedCard(1071), 5)); // the 720 px blur, scaled
  assert.ok(large < limit, 'out of focus at 1071 px: ' + large.toFixed(3)); checks++;
  assert.ok(numberDetail(printedCard(1071)) > limit * 1.5); checks++;
  // Dim, low-contrast print is judged by its edges, not its brightness.
  const dim = {...sharp, data: sharp.data.map((value, index) => index % 4 === 3 ? 255 : 30 + value * 0.45)};
  assert.ok(numberDetail(dim) > limit * 1.5, 'dim but sharp: ' + numberDetail(dim).toFixed(3)); checks++;
  // Nothing to judge (plain strip, odd input): null, never a refusal.
  const plain = {data: new Uint8ClampedArray(720 * 200 * 4).fill(200), width: 720, height: 200};
  assert.equal(S.fineDetailScore(plain, {x: 0, y: 0, w: 720, h: 200}), null); checks++;
  assert.equal(S.fineDetailScore(null, {x: 0, y: 0, w: 1, h: 1}), null); assert.equal(S.fineDetailScore(sharp, null), null); checks++;
  assert.equal(S.cardDetail(null, 720), null); checks++;

  // End to end: the photo that would be sent is refused with the new reason and hint.
  const SW = 900, SH = 1200, rect = {sx: 90, sy: 97, sw: 720, sh: 1006};
  const frameOf = image => {
    const source = new FakeCanvas(); source.width = SW; source.height = SH;
    // No corners to find (as on all 61 real photos of 3 Dec): the card runs past the frame.
    source.pixels = new Uint8ClampedArray(SW * SH * 4).fill(255);
    const fill = printedCard(SW, {border: false}), data = image ? boxBlur(fill.data, fill.width, fill.height, image) : fill.data;
    for (let y = 100; y < fill.height; y++) source.pixels.set(data.subarray(y * SW * 4, (y + 1) * SW * 4), (y - 100) * SW * 4);
    return source;
  };
  const started = process.hrtime.bigint();
  // These synthetic cards have large plain areas, which the whole-card blur score reads as soft;
  // test the small-print rule on its own with the old blur limit, then restore the calibrated one.
  const savedCapture = {...S.CAPTURE};
  S.applyCaptureSettings({blur_limit: 0.75});
  const good = S.prepareCardShot(frameOf(0), rect, {mode: 'RAW', live: true});
  assert.equal(good.quality.ok, true, JSON.stringify(good.quality)); checks++;
  assert.ok(good.quality.metrics.number_detail > limit * 1.5, JSON.stringify(good.quality.metrics)); checks++;
  assert.equal(good.quality.metrics.corners_found, false); assert.equal(good.straightened, false);
  assert.deepEqual(good.size, {width: 720, height: 1006}); checks++;
  // cardSeen: the live presence check saw a card in the guide (auto-capture always has).
  const bad = S.prepareCardShot(frameOf(3), rect, {mode: 'RAW', live: true, cardSeen: true});
  assert.equal(bad.quality.reason, 'NUMBER_UNREADABLE', JSON.stringify(bad.quality.metrics)); checks++;
  // No card seen and no corners (a book, comic or box in Auto mode): the small print is measured, never refused.
  const notCard = S.prepareCardShot(frameOf(3), rect, {mode: 'RAW', live: true});
  assert.equal(notCard.quality.metrics.corners_found, false);
  assert.ok(notCard.quality.metrics.number_detail < limit); assert.equal(notCard.quality.ok, true, JSON.stringify(notCard.quality)); checks++;
  assert.equal(bad.quality.hint, 'Hold the phone a little further away and keep it still'); checks++;
  assert.match(bad.photo(), /base64,720x1006$/, 'the refused photo is kept for Use anyway'); checks++;
  const record = S.captureQualityRecord(bad, {NUMBER_UNREADABLE: 2}, true);
  assert.equal(record.final.reason, 'NUMBER_UNREADABLE'); assert.equal(record.refusals.NUMBER_UNREADABLE, 2); checks++;
  assert.ok(record.final.number_detail < limit && record.photo_width === 720 && record.photo_height === 1006); checks++;
  // Slabs, sealed and books: no small-print check, no size check.
  for (const mode of ['GRADED', 'SEALED', 'COMIC']) {
    const other = S.prepareCardShot(frameOf(3), {sx: 300, sy: 400, sw: 300, sh: 420}, {mode, live: true});
    assert.equal(other.checked, false); assert.equal(other.quality.ok, true); checks++;
  }
  // A desktop upload without found corners has no known number strip: not judged.
  const upload = S.prepareCardShot(frameOf(3), {sx: 0, sy: 0, sw: SW, sh: SH}, {mode: 'RAW', upload: true});
  assert.notEqual(upload.quality.reason, 'NUMBER_UNREADABLE'); assert.notEqual(upload.quality.reason, 'TOO_SMALL'); checks++;
  Object.assign(S.CAPTURE, savedCapture);
  // With the calibrated limit the smeared card is refused as blurry, and a sharp number strip
  // overrules the whole-card score on a sharp card with plain areas (never a false stop there).
  assert.equal(S.prepareCardShot(frameOf(3), rect, {mode: 'RAW', live: true, cardSeen: true}).quality.reason, 'BLURRY'); checks++;
  const plainButSharp = S.prepareCardShot(frameOf(0), rect, {mode: 'RAW', live: true, cardSeen: true});
  assert.equal(plainButSharp.quality.ok, true, JSON.stringify(plainButSharp.quality.metrics));
  assert.equal(S.captureQualityRecord(plainButSharp, {}, false).final.blur_overruled, plainButSharp.quality.metrics.blur > S.CAPTURE.blurLimit ? true : undefined); checks++;

  // Smallest allowed photo: a live crop under 700 px on its short edge.
  const tiny = S.prepareCardShot(frameOf(0), {sx: 250, sy: 320, sw: 404, sh: 565}, {mode: 'RAW', live: true});
  assert.equal(tiny.quality.reason, 'TOO_SMALL', JSON.stringify(tiny.quality.metrics)); checks++;
  assert.equal(tiny.quality.hint, 'Camera is giving a small picture. Hold steady'); checks++;
  assert.equal(S.prepareCardShot(frameOf(0), {sx: 250, sy: 320, sw: 404, sh: 565}, {mode: 'RAW'}).quality.reason === 'TOO_SMALL', false, 'only camera frames'); checks++;

  // Speed of the two strips at the size that is sent (4K crop, 1071 px wide).
  const wide = printedCard(1071), rects = S.detailRects({x: 0, y: 0, w: wide.width, h: wide.height});
  S.fineDetailScore(wide, rects.number);
  const clock = process.hrtime.bigint();
  for (let i = 0; i < 5; i++) { S.fineDetailScore(wide, rects.number); S.fineDetailScore(wide, rects.name); }
  const ms = Number(process.hrtime.bigint() - clock) / 1e6 / 5;
  console.log('small-print score: ' + ms.toFixed(1) + ' ms per 1071 px photo (both strips)');
  assert.ok(ms < 200, 'small-print score took ' + ms.toFixed(1) + ' ms'); checks++;
  void started;
}

// --- 6. best frame, the camera, zoom/focus and the small-picture path -------
(async () => {
  const P = S.Scanner.prototype;
  const shotOf = (detail, reason = null) => ({quality: {ok: !reason, reason, hint: reason ? S.PHOTO_HINTS[reason] : '', metrics: {reason, number_detail: detail}},
    checked: true, straightened: false, size: {width: 720, height: 1006}, photo: () => 'photo:' + detail});
  // The sharpest passing frame wins; a failing frame never beats a passing one.
  assert.equal(S.pickBestShot([shotOf(0.3), shotOf(0.5), shotOf(0.4)]).photo(), 'photo:0.5'); checks++;
  assert.equal(S.pickBestShot([shotOf(0.9, 'GLARE'), shotOf(0.31), null]).photo(), 'photo:0.31'); checks++;
  assert.equal(S.pickBestShot([shotOf(0.1, 'NUMBER_UNREADABLE'), shotOf(0.2, 'NUMBER_UNREADABLE')]).photo(), 'photo:0.2'); checks++;
  assert.equal(S.pickBestShot([]), null); checks++;

  const anywayButton = {hidden: true};
  const make = (frames, extra = {}) => ({
    photoCheck: {refusals: {}, attempts: 0, pending: null}, epoch: 1, items: [], statusText: '', sent: [], taken: 0, mode: 'RAW', view: 'camera',
    stream: {}, cameraRevision: 4, edit: null, awaitingRemoval: false, video: {videoWidth: 1080}, reopened: [],
    dialog: {querySelector: () => anywayButton}, find: () => anywayButton,
    status(text) { this.statusText = text; }, active: () => true, atCapacity: () => false,
    recognise(photo, retryItem, options) { this.sent.push({photo, options}); },
    takeShot() { const shot = frames[Math.min(this.taken, frames.length - 1)]; this.taken += 1; return shot; },
    startCamera(options) { this.reopened.push(options); this.photoCheck = {refusals: {}, attempts: 0, pending: null}; },
    resetPhotoCheck: P.resetPhotoCheck, photoGate: P.photoGate, useAnyway: P.useAnyway, capture: P.capture,
    sendShot: P.sendShot, captureBurst: P.captureBurst, closeDetails() {}, ...extra});
  const burstMs = (S.PHOTO_CHECKS.burstFrames - 1) * S.PHOTO_CHECKS.burstGapMs;
  assert.ok(S.PHOTO_CHECKS.burstFrames === 5 && burstMs === 800, 'up to 5 frames over about 0.8 s'); checks++;
  const settle = () => new Promise(resolve => setTimeout(resolve, burstMs + 150));

  // Live: five frames are scored and the sharpest passing one is sent, once.
  let scanner = make([shotOf(0.31), shotOf(0.12, 'NUMBER_UNREADABLE'), shotOf(0.62), shotOf(0.4), shotOf(0.5)]);
  scanner.capture({auto: true});
  assert.equal(scanner.sent.length, 0, 'nothing is sent on the first still frame'); checks++;
  scanner.capture({auto: true}); // the timer ticks again mid-burst: ignored
  await settle();
  assert.equal(scanner.taken, 5); assert.equal(scanner.sent.length, 1); assert.equal(scanner.sent[0].photo, 'photo:0.62'); checks++;
  assert.equal(scanner.sent[0].options.captureQuality.burst_frames, 5); assert.equal(scanner.sent[0].options.captureQuality.used_anyway, false); checks++;
  assert.equal(scanner.awaitingRemoval, true); assert.equal(scanner.burst, null); checks++;

  // None passes: the hint of the best frame, one refusal counted, and it keeps trying.
  scanner = make([shotOf(0.1, 'NUMBER_UNREADABLE'), shotOf(0.2, 'NUMBER_UNREADABLE')]);
  scanner.capture({auto: true}); await settle();
  assert.equal(scanner.sent.length, 0); assert.equal(scanner.statusText, 'Hold the phone a little further away and keep it still'); checks++;
  assert.equal(scanner.photoCheck.refusals.NUMBER_UNREADABLE, 1); assert.equal(anywayButton.hidden, true); checks++;
  // ...and after the existing refusal limit it is sent anyway, recorded as such.
  scanner.photoCheck.attempts = S.PHOTO_CHECKS.autoRefusals; scanner.photoCheck.refusals.NUMBER_UNREADABLE = S.PHOTO_CHECKS.autoRefusals;
  scanner.capture({auto: true}); await settle();
  assert.equal(scanner.sent.length, 1); assert.equal(scanner.sent[0].options.captureQuality.used_anyway, true); checks++;
  assert.equal(scanner.sent[0].options.captureQuality.refusals.NUMBER_UNREADABLE, S.PHOTO_CHECKS.autoRefusals + 1); checks++;
  // The shutter is one frame, hint plus Use anyway, as before.
  scanner = make([shotOf(0.1, 'NUMBER_UNREADABLE')]);
  scanner.capture();
  assert.equal(scanner.taken, 1); assert.equal(anywayButton.hidden, false); assert.match(scanner.statusText, /further away.*Use this photo anyway/); checks++;
  scanner.useAnyway();
  assert.equal(scanner.sent.length, 1); assert.equal(scanner.sent[0].options.captureQuality.used_anyway, true); assert.equal(anywayButton.hidden, true); checks++;

  // The card is taken away, the camera restarts or the mode changes mid-burst: nothing is sent.
  for (const interrupt of [s => { s.burst = null; }, s => { s.cameraRevision += 1; }, s => { s.mode = 'GRADED'; }, s => { s.stream = null; }]) {
    scanner = make([shotOf(0.6)]);
    scanner.capture({auto: true}); interrupt(scanner); await settle();
    assert.equal(scanner.sent.length, 0); assert.equal(scanner.taken, 1); checks++;
  }
  // Sealed products and books still send the first still frame at once.
  scanner = make([{...shotOf(0.1), checked: false}], {mode: 'SEALED'});
  scanner.capture({auto: true});
  assert.equal(scanner.sent.length, 1); assert.equal(scanner.taken, 1); assert.equal(scanner.sent[0].options.captureQuality, null); checks++;

  // Small picture on a phone, live: not sent; the stream is re-opened once at its best size...
  const phone = {cameraInfo: {device_class: 'ANDROID'}};
  scanner = make([shotOf(0.5, 'TOO_SMALL')], phone);
  scanner.capture({auto: true}); await settle();
  assert.equal(scanner.sent.length, 0); assert.deepEqual(scanner.reopened, [{bestSize: true}]); checks++;
  assert.equal(scanner.statusText, 'Camera is giving a small picture. Hold steady'); assert.equal(anywayButton.hidden, true); checks++;
  // ...still small: Use anyway is offered, and it is re-opened once only.
  for (let i = 0; i < S.PHOTO_CHECKS.autoRefusals; i++) assert.equal(scanner.photoGate(shotOf(0.5, 'TOO_SMALL'), {auto: true}).send, false);
  assert.equal(scanner.reopened.length, 1, 're-opened once only'); assert.equal(anywayButton.hidden, false); checks++;
  assert.match(scanner.statusText, /small picture.*Use this photo anyway/); checks++;
  scanner.useAnyway();
  assert.equal(scanner.sent.length, 1); assert.equal(scanner.sent[0].options.captureQuality.final.reason, 'TOO_SMALL'); checks++;
  assert.equal(scanner.sent[0].options.captureQuality.used_anyway, true); assert.equal(anywayButton.hidden, true); checks++;
  // ...and live never waits for ever: past the auto limit it is sent by itself, recorded as such.
  scanner = make([], phone); scanner.sizeReopened = true;
  let small;
  for (let i = 0; i <= S.PHOTO_CHECKS.autoRefusals; i++) small = scanner.photoGate(shotOf(0.5, 'TOO_SMALL'), {auto: true});
  assert.equal(small.send, true); assert.equal(small.record.used_anyway, true); assert.equal(small.record.refusals.TOO_SMALL, S.PHOTO_CHECKS.autoRefusals + 1); checks++;
  // The shutter on a phone: never dropped and never re-opens the camera; hint plus a working Use anyway, like BLURRY.
  scanner = make([shotOf(0.5, 'TOO_SMALL')], phone);
  scanner.capture();
  assert.equal(scanner.sent.length, 0); assert.deepEqual(scanner.reopened, []); assert.equal(anywayButton.hidden, false); checks++;
  assert.match(scanner.statusText, /small picture.*Retake, or tap Use this photo anyway/); checks++;
  scanner.useAnyway();
  assert.equal(scanner.sent.length, 1); assert.equal(scanner.sent[0].options.captureQuality.used_anyway, true); checks++;
  // ...and the existing manual limit still sends on its own, exactly as for BLURRY.
  scanner = make([shotOf(0.5, 'TOO_SMALL')], phone);
  for (let i = 0; i < S.PHOTO_CHECKS.manualRefusals; i++) { scanner.capture(); assert.equal(scanner.sent.length, 0); }
  scanner.capture();
  assert.equal(scanner.sent.length, 1); assert.equal(scanner.taken, S.PHOTO_CHECKS.manualRefusals + 1); checks++;
  const blurryPresses = make([shotOf(0, 'BLURRY')], phone);
  for (let i = 0; i <= S.PHOTO_CHECKS.manualRefusals; i++) blurryPresses.capture();
  assert.equal(blurryPresses.sent.length, 1, 'TOO_SMALL and BLURRY share the shutter limit'); checks++;
  // Desktop webcam: the hint is shown and the photo is still sent, live and on the shutter.
  for (const auto of [true, false]) {
    scanner = make([shotOf(0.5, 'TOO_SMALL')], {cameraInfo: {device_class: 'DESKTOP'}});
    scanner.capture({auto}); await settle();
    assert.equal(scanner.sent.length, 1, 'desktop sends (auto=' + auto + ')'); assert.deepEqual(scanner.reopened, []); checks++;
    assert.equal(scanner.sent[0].options.captureQuality.final.reason, 'TOO_SMALL'); assert.equal(scanner.statusText, 'Camera is giving a small picture. Hold steady'); checks++;
  }
  // "Tap" is said only where this camera can focus on a tap.
  scanner = make([]); scanner.tapFocus = true;
  scanner.photoGate(shotOf(0, 'BLURRY'), {auto: true}); assert.match(scanner.statusText, /tap the card to focus/); checks++;
  scanner.tapFocus = false; scanner.photoGate(shotOf(0, 'BLURRY'), {auto: true}); assert.doesNotMatch(scanner.statusText, /tap/i); checks++;

  // --- the camera itself ---
  assert.equal(S.deviceClass('Mozilla/5.0 (iPhone; CPU iPhone OS 18_1 like Mac OS X) Safari/604.1', 5), 'IPHONE'); checks++;
  assert.equal(S.deviceClass('Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) Safari/605.1.15', 5), 'IPHONE', 'iPad asking for the desktop site'); checks++;
  assert.equal(S.deviceClass('Mozilla/5.0 (Linux; Android 15; Pixel 9) Chrome/131 Mobile', 5), 'ANDROID'); checks++;
  assert.equal(S.deviceClass('Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) Safari/605.1.15', 0), 'DESKTOP'); checks++;
  const trackOf = ({settings = {}, capabilities = {}, reject = () => false} = {}) => ({
    applied: [], settings: {...settings},
    getSettings() { return {...this.settings}; }, getCapabilities: () => capabilities,
    async applyConstraints(constraints) {
      if (reject(constraints)) throw new Error('OverconstrainedError');
      this.applied.push(constraints);
      Object.assign(this.settings, ...(constraints.advanced || []), constraints.width ? {width: 1920, height: 1080, frameRate: 30} : {});
    }});
  const cameraOf = (track, {device = 'ANDROID', cropWidth = 1063, mode = 'RAW'} = {}) => {
    Object.defineProperty(globalThis, 'navigator', {configurable: true, value: {userAgent: device === 'ANDROID' ? 'Android' : device === 'IPHONE' ? 'iPhone' : 'X11', maxTouchPoints: 0,
      mediaDevices: {getSupportedConstraints: () => ({pointsOfInterest: device === 'ANDROID'})}}});
    return {torchTrack: track, cameraRevision: 2, mode, dialog: {dataset: {}}, video: {videoWidth: 2160}, crop: () => ({sw: cropWidth}),
      configureCamera: P.configureCamera, applyDistance: P.applyDistance};
  };
  // Android Chrome style: zoom, continuous focus, focus point.
  let track = trackOf({settings: {width: 2160, height: 3840, frameRate: 30, zoom: 1, focusMode: 'manual', focusDistance: 0.12},
    capabilities: {zoom: {min: 1, max: 8}, focusMode: ['manual', 'single-shot', 'continuous'], focusDistance: {min: 0.1, max: 10}}});
  let camera = cameraOf(track);
  await camera.configureCamera(2);
  assert.deepEqual(track.applied, [{advanced: [{focusMode: 'continuous'}]}, {advanced: [{zoom: 2}]}]); checks++;
  assert.deepEqual({...camera.cameraInfo}, {camera_width: 2160, camera_height: 3840, frame_rate: 30, focus_mode: 'continuous', focus_distance: 0.12,
    focus_distance_min: 0.1, focus_distance_max: 10, zoom: 2, zoom_max: 8, zoom_min: 1, device_class: 'ANDROID', focus_applied: true, tap_focus: true,
    zoom_applied: true, distance_path: 'ZOOM'}); checks++;
  assert.equal(camera.dialog.dataset.guide, undefined, 'zoom keeps the full guide'); assert.equal(camera.tapFocus, true); checks++;
  // Slabs, sealed and books keep the camera's own zoom; back to raw cards zooms again.
  camera.mode = 'GRADED'; await camera.applyDistance(2);
  assert.deepEqual(track.applied.at(-1), {advanced: [{zoom: 1}]}); assert.equal(camera.cameraInfo.zoom_applied, false); checks++;
  camera.mode = 'RAW'; await camera.applyDistance(2);
  assert.deepEqual(track.applied.at(-1), {advanced: [{zoom: 2}]}); checks++;
  // Zoom is capped by what the camera offers.
  track = trackOf({settings: {zoom: 1}, capabilities: {zoom: {min: 1, max: 1.6}}}); camera = cameraOf(track);
  await camera.configureCamera(2);
  assert.deepEqual(track.applied, [{advanced: [{zoom: 1.6}]}]); assert.equal(camera.cameraInfo.focus_code, 'NOT_OFFERED'); checks++;
  // The camera refuses zoom and focus: recorded with our own code, the smaller guide is used, nothing throws.
  track = trackOf({settings: {width: 2160, height: 3840, zoom: 1}, capabilities: {zoom: {min: 1, max: 5}, focusMode: ['continuous']}, reject: () => true});
  camera = cameraOf(track);
  await camera.configureCamera(2);
  assert.equal(camera.cameraInfo.zoom_applied, false); assert.equal(camera.cameraInfo.zoom_code, 'REJECTED'); checks++;
  assert.equal(camera.cameraInfo.focus_applied, false); assert.equal(camera.cameraInfo.focus_code, 'REJECTED'); checks++;
  assert.equal(camera.cameraInfo.distance_path, 'SMALL_GUIDE'); assert.equal(camera.dialog.dataset.guide, 'far'); checks++;
  // iPhone Safari with neither control and a 4K stream: smaller guide, no tap hint.
  track = trackOf({settings: {width: 2160, height: 3840, frameRate: 30}}); camera = cameraOf(track, {device: 'IPHONE'});
  await camera.configureCamera(2);
  assert.equal(camera.cameraInfo.distance_path, 'SMALL_GUIDE'); assert.equal(camera.dialog.dataset.guide, 'far'); checks++;
  assert.equal(camera.cameraInfo.zoom_code, 'NOT_OFFERED'); assert.equal(camera.tapFocus, false); assert.equal(camera.cameraInfo.device_class, 'IPHONE'); checks++;
  // ...but a 1080p stream would leave too few pixels in a smaller guide: the guide stays.
  camera = cameraOf(trackOf({settings: {width: 1080, height: 1920}}), {device: 'IPHONE', cropWidth: 531});
  await camera.configureCamera(2);
  assert.equal(camera.cameraInfo.distance_path, 'UNCHANGED'); assert.equal(camera.dialog.dataset.guide, undefined); checks++;
  // Slab mode and desktop webcams never get the smaller guide.
  camera = cameraOf(trackOf({settings: {width: 2160, height: 3840}}), {device: 'IPHONE', mode: 'GRADED'});
  await camera.configureCamera(2); assert.equal(camera.dialog.dataset.guide, undefined); checks++;
  camera = cameraOf(trackOf({settings: {width: 3840, height: 2160}}), {device: 'DESKTOP'});
  await camera.configureCamera(2); assert.equal(camera.dialog.dataset.guide, undefined); assert.equal(camera.cameraInfo.device_class, 'DESKTOP'); checks++;
  // 4K slower than 15 frames a second falls back to 1080p, and says so.
  track = trackOf({settings: {width: 3840, height: 2160, frameRate: 10}}); camera = cameraOf(track);
  await camera.configureCamera(2);
  assert.deepEqual(track.applied[0], {width: {ideal: 1920}, height: {ideal: 1080}}); checks++;
  assert.equal(camera.cameraInfo.resolution_code, 'FELL_BACK_1080P'); assert.equal(camera.cameraInfo.camera_width, 1920); assert.equal(camera.cameraInfo.frame_rate, 30); checks++;
  camera = cameraOf(trackOf({settings: {width: 3840, height: 2160, frameRate: 10}, reject: () => true}));
  await camera.configureCamera(2); assert.equal(camera.cameraInfo.resolution_code, 'FALLBACK_REJECTED'); checks++;
  // A camera with no settings or capabilities at all (old browsers) is used as it is.
  camera = cameraOf({}); await camera.configureCamera(2);
  assert.equal(camera.cameraInfo.zoom_code, 'NOT_OFFERED'); assert.equal(camera.cameraInfo.focus_code, 'NOT_OFFERED'); checks++;
  // A camera restarted while it was being set up is left alone.
  track = trackOf({capabilities: {zoom: {min: 1, max: 4}, focusMode: ['continuous']}}); camera = cameraOf(track);
  const pending = camera.configureCamera(2); camera.cameraRevision = 3; await pending;
  assert.equal(track.applied.length, 1, 'no zoom after the restart'); checks++;

  // Tap to focus: the tapped point in frame coordinates, then back to continuous.
  track = trackOf({capabilities: {focusMode: ['single-shot', 'continuous']}});
  const tapper = {torchTrack: track, cameraRevision: 2, tapFocus: true, focusModes: ['single-shot', 'continuous'], focusPoints: true, view: 'camera',
    video: {videoWidth: 1080, videoHeight: 1920, getBoundingClientRect: () => ({left: 0, top: 0, width: 390, height: 844})}, focusAt: P.focusAt};
  await tapper.focusAt({clientX: 195, clientY: 211});
  clearTimeout(tapper.focusTimer);
  assert.equal(track.applied[0].advanced[0].focusMode, 'single-shot'); checks++;
  const point = track.applied[0].advanced[0].pointsOfInterest[0];
  assert.ok(Math.abs(point.x - 0.5) < 0.001 && Math.abs(point.y - 0.25) < 0.001, JSON.stringify(point)); checks++;
  tapper.tapFocus = false; await tapper.focusAt({clientX: 1, clientY: 1}); assert.equal(track.applied.length, 1, 'no tap focus where it is not offered'); checks++;

  // The record: numbers and our own codes only, every one bounded.
  const full = {...shotOf(0.41), camera: {width: 2160, height: 3840}, burstFrames: 5, cardShownMs: 1834.4, device: {...cameraOf(trackOf()).cameraInfo,
    camera_width: 2160, frame_rate: 29.97003, focus_mode: 'continuous', focus_distance: 0.2345678, focus_distance_min: 0.1, focus_distance_max: 10,
    zoom: 2, zoom_max: 8, device_class: 'ANDROID', distance_path: 'ZOOM', zoom_applied: true, focus_applied: true, tap_focus: true,
    resolution_code: 'FELL_BACK_1080P', userAgent: 'Mozilla/5.0 secret', label: 'Back Triple Camera'}};
  const sent = S.captureQualityRecord(full, {}, false);
  assert.deepEqual(sent, {checks_version: 'pq5', final: {reason: null, number_detail: 0.41}, refusals: {}, straightened: false, used_anyway: false,
    camera_width: 2160, camera_height: 3840, photo_width: 720, photo_height: 1006, burst_frames: 5, card_shown_ms: 1834, frame_rate: 30, focus_distance: 0.235,
    focus_distance_min: 0.1, focus_distance_max: 10, zoom: 2, zoom_max: 8, focus_mode: 'continuous', device_class: 'ANDROID', distance_path: 'ZOOM',
    resolution_code: 'FELL_BACK_1080P', zoom_applied: true, focus_applied: true, tap_focus: true}); checks++;
  assert.doesNotMatch(JSON.stringify(sent), /Mozilla|Triple/, 'never the user agent or a camera label'); checks++;
  const odd = S.captureQualityRecord({...shotOf(0.4), device: {frame_rate: -1, zoom: Infinity, focus_mode: 'auto', device_class: 'Pixel 9', zoom_applied: 'yes', zoom_code: 'NotSupportedError: x'}}, {}, false);
  assert.deepEqual(Object.keys(odd).sort(), ['checks_version', 'final', 'photo_height', 'photo_width', 'refusals', 'straightened', 'used_anyway'], 'odd camera values are left out; no number height unless measured'); checks++;

  // 7 Dec 2026 (Fable step C): the capture gate's sharpness, cue and record.
  {
    const flat = new Uint8ClampedArray(20 * 20 * 4).fill(128);
    assert.equal(S.laplacianVariance(flat, 20, 20), 0); checks++;
    const stripes = new Uint8ClampedArray(20 * 20 * 4);
    for (let i = 0; i < 400; i += 1) { const v = (i % 2) ? 255 : 0; stripes.set([v, v, v, 255], i * 4); }
    const soft = new Uint8ClampedArray(20 * 20 * 4);
    for (let i = 0; i < 400; i += 1) { const v = (i % 2) ? 140 : 116; soft.set([v, v, v, 255], i * 4); }
    assert.ok(S.laplacianVariance(stripes, 20, 20) > 50 * S.laplacianVariance(soft, 20, 20), 'sharp edges score far higher'); checks++;
    assert.equal(S.laplacianVariance(flat, 2, 2), null); checks++;
    const gate = S.gateSettings({bottom_min: 110, guide_min: 220, fill_max: 1.03, fill_min: 0.7, ready_ms: 300, auto_anyway_ms: 4000,
      relative: 0.9, window: 6, zoom: 2});
    assert.equal(S.gateCue({fill: 1.1, sharp_bottom: 10, sharp_guide: 10}, gate), 'MOVE_BACK'); checks++;
    // Relative (Fable): within 90% of the sharpest recent frame, whatever the absolute scale.
    const relative = S.gateSettings({bottom_min: 0, guide_min: 0, fill_max: 1.03, fill_min: 0.7, ready_ms: 300, auto_anyway_ms: 4000,
      relative: 0.9, window: 6, zoom: 1});
    assert.equal(S.gateCue({fill: 0.9, sharp_bottom: 40, sharp_guide: 50}, relative, 42), 'READY', 'a low absolute value can be the sharpest'); checks++;
    assert.equal(S.gateCue({fill: 0.9, sharp_bottom: 30, sharp_guide: 50}, relative, 42), 'HOLD_STEADY'); checks++;
    assert.equal(S.gateCue({fill: 0.9, sharp_bottom: 30, sharp_guide: 50}, relative, null), 'READY', 'nothing to compare yet'); checks++;
    assert.equal(S.gateCue({fill: 0.6, sharp_bottom: 500, sharp_guide: 500}, gate), 'MOVE_CLOSER'); checks++;
    assert.equal(S.gateCue({fill: 0.9, sharp_bottom: 90, sharp_guide: 500}, gate), 'HOLD_STEADY'); checks++;
    assert.equal(S.gateCue({fill: 0.9, sharp_bottom: 200, sharp_guide: 150}, gate), 'HOLD_STEADY'); checks++;
    assert.equal(S.gateCue({fill: 0.9, sharp_bottom: 200, sharp_guide: 300}, gate), 'READY'); checks++;
    assert.equal(S.gateCue({fill: null, sharp_bottom: null, sharp_guide: null}, gate), 'READY', 'no reading never blocks'); checks++;
    assert.equal(S.gateSettings(null), null); checks++;
    assert.equal(S.gateSettings({bottom_min: 110}), null, 'a partial setting is ignored'); checks++;
    const gated = S.captureQualityRecord({...shotOf(0.5), gate: {cue: 'READY', sharp_bottom: 151.27, sharp_guide: 402.31, fill: 0.9345,
      ready: true, taken: 'READY', waited_ms: 1800, extra: 'x'}}, {}, false);
    assert.deepEqual(gated.gate, {cue: 'READY', sharp_bottom: 151.3, sharp_guide: 402.3, fill: 0.935, ready: true, taken: 'READY', waited_ms: 1800}); checks++;
    // 7 Dec 2026: the back camera as a class (never the label), the zoom range, the trial's lens choice.
    assert.equal(S.lensClass('Back Triple Camera'), 'TRIPLE'); assert.equal(S.lensClass('Back Dual Wide Camera'), 'DUAL_WIDE');
    assert.equal(S.lensClass('Back Camera'), 'WIDE'); assert.equal(S.lensClass('Back Ultra Wide Camera'), 'ULTRA_WIDE');
    assert.equal(S.lensClass('Back Telephoto Camera'), 'TELEPHOTO'); assert.equal(S.lensClass('camera2 0, facing back'), 'OTHER');
    assert.equal(S.lensClass(''), undefined); checks++;
    const lensed = S.captureQualityRecord({...shotOf(0.5), device: {camera_lens: 'TRIPLE', lens_code: 'SELECTED', zoom_min: 1, label: 'Back Triple Camera', deviceId: 'abc'}}, {}, false);
    assert.equal(lensed.camera_lens, 'TRIPLE'); assert.equal(lensed.lens_code, 'SELECTED'); assert.equal(lensed.zoom_min, 1);
    assert.doesNotMatch(JSON.stringify(lensed), /Back Triple|abc/, 'never the label or the device id'); checks++;
    const withLens = S.gateSettings({bottom_min: 0, guide_min: 0, fill_max: 1.03, fill_min: 0.7, ready_ms: 300, auto_anyway_ms: 4000,
      relative: 0.9, window: 6, zoom: 3.5, lens: 'virtual'});
    assert.equal(withLens.zoom, 3.5); assert.equal(withLens.lens, 'virtual');
    assert.equal(S.gateSettings({...withLens, lens: 'fisheye'}).lens, 'default'); checks++;
    const odd = S.captureQualityRecord({...shotOf(0.5), gate: {cue: 'Smile', sharp_bottom: -1, fill: 9, taken: 'x'}}, {}, false);
    assert.equal(odd.gate, undefined, 'nothing out of bounds is sent'); checks++;
  }
  console.log('photo quality checks passed: ' + checks);
})().catch(error => { console.error(error); process.exit(1); });
