// The vendored slab-label reader (@zxing/library 0.23.0) reads what a slab label carries:
// an official QR link and a printed barcode of the certificate number. No dependencies.
const assert = require("node:assert/strict");
const path = require("node:path");
const Z = require(path.resolve(__dirname, "../../backend/app/static/vendor/zxing-library-0.23.0.min.js"));
console.warn = () => {};   // the library logs while trying the QR reader on a 1D picture
const hints = new Map();
hints.set(Z.DecodeHintType.POSSIBLE_FORMATS, [Z.BarcodeFormat.QR_CODE, Z.BarcodeFormat.CODE_128, Z.BarcodeFormat.CODE_39]);
hints.set(Z.DecodeHintType.TRY_HARDER, true);
const decode = (px, w, h) => { const r = new Z.MultiFormatReader(); r.setHints(hints);
  const res = r.decodeWithState(new Z.BinaryBitmap(new Z.HybridBinarizer(new Z.RGBLuminanceSource(px, w, h))));
  return [res.getText(), Z.BarcodeFormat[res.getBarcodeFormat()]]; };
// QR from the library's own writer.
const m = new Z.QRCodeWriter().encode("https://www.psacard.com/cert/12345678", Z.BarcodeFormat.QR_CODE, 300, 300, new Map());
let w = m.getWidth(), h = m.getHeight(), px = new Uint8ClampedArray(w * h);
for (let y = 0; y < h; y++) for (let x = 0; x < w; x++) px[y * w + x] = m.get(x, y) ? 0 : 255;
assert.deepEqual(decode(px, w, h), ["https://www.psacard.com/cert/12345678", "QR_CODE"]);
// Code 39 drawn by hand (a slab label's printed certificate number).
const P = {"0":"nnnwwnwnn","1":"wnnwnnnnw","2":"nnwwnnnnw","3":"wnwwnnnnn","4":"nnnwwnnnw","5":"wnnwwnnnn",
  "6":"nnwwwnnnn","7":"nnnwnnwnw","8":"wnnwnnwnn","9":"nnwwnnwnn","*":"nwnnwnwnn"};
const unit = 3, row = [];
for (let i = 0; i < 20 * unit; i++) row.push(255);
for (const ch of "*12345678*") { [...P[ch]].forEach((e, i) => { const n = (e === "w" ? 3 : 1) * unit; for (let k = 0; k < n; k++) row.push(i % 2 ? 255 : 0); });
  for (let k = 0; k < unit; k++) row.push(255); }
for (let i = 0; i < 20 * unit; i++) row.push(255);
w = row.length; h = 60; px = new Uint8ClampedArray(w * h); for (let y = 0; y < h; y++) px.set(row, y * w);
assert.deepEqual(decode(px, w, h), ["12345678", "CODE_39"]);
console.log("Slab label reader (iPhone fallback): QR link and Code 39 certificate barcode read.");
