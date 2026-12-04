# Third-party notices

Software from other projects that this repository ships, unchanged, with its licence.

## @zxing/library 0.23.0

- What: the pure-JavaScript port of the ZXing barcode reader, UMD build (`umd/index.min.js`), served
  as `backend/app/static/vendor/zxing-library-0.23.0.min.js`.
- Why: reads a graded slab label's QR code or printed certificate barcode on phones whose browser has
  no `BarcodeDetector` (iPhone Safari). Loaded only then, and only in the graded scanner
  (`backend/app/static/slab-barcode-fallback.js`). No WebAssembly and no `eval`: the content
  security policy is unchanged.
- Source: npm package `@zxing/library@0.23.0` (https://github.com/zxing-js/library), file copied byte for byte.
- SHA-256: `3ede94153fb0c5b67a12d7adff6decd827c2b22714fdc6faecf27a8f20937ea6` (362,150 bytes).
- Licence: Apache License 2.0, full text in `third_party/zxing-library/LICENSE`.
