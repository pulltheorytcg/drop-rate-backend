/* Slab label codes where the browser has no BarcodeDetector (iPhone Safari), 4 Dec 2026.
   Both scanners read a slab label's official QR link or its printed barcode of
   the certificate number with the browser's own BarcodeDetector. Safari has
   none, so on those phones this reads the same codes with the self-hosted,
   pure-JavaScript zxing port (@zxing/library 0.23.0, Apache-2.0, see
   THIRD_PARTY_NOTICES.md). It is downloaded only the first time a graded scan
   needs it on such a phone; the content security policy is unchanged (no
   WebAssembly, no eval). The page holds the library's URL in
   <template id="dr-slab-barcode-reader">, so it carries the file's fingerprint
   like every other script but is never fetched until asked for. */
(function () {
  "use strict";
  const FORMATS = {qr: "qr_code", code128: "code_128", code39: "code_39"};
  const MAX_EDGE = 1280;
  let loading = null;

  function libraryUrl() {
    const template = document.getElementById("dr-slab-barcode-reader");
    const script = template && template.content && template.content.querySelector("script[src]");
    return script ? script.getAttribute("src") : null;
  }

  function loadLibrary() {
    if (globalThis.ZXing) return Promise.resolve(globalThis.ZXing);
    if (loading) return loading;
    const src = libraryUrl();
    if (!src) return Promise.resolve(null);
    loading = new Promise((resolve) => {
      const script = document.createElement("script");
      script.src = src;
      script.async = true;
      script.onload = () => resolve(globalThis.ZXing || null);
      script.onerror = () => { loading = null; resolve(null); };
      document.head.appendChild(script);
    });
    return loading;
  }

  function formatName(ZXing, format) {
    if (format === ZXing.BarcodeFormat.QR_CODE) return FORMATS.qr;
    if (format === ZXing.BarcodeFormat.CODE_128) return FORMATS.code128;
    if (format === ZXing.BarcodeFormat.CODE_39) return FORMATS.code39;
    return null;
  }

  // A detector with BarcodeDetector's shape: detect(source) -> [{rawValue, format}].
  function zxingDetector(ZXing) {
    const hints = new Map();
    hints.set(ZXing.DecodeHintType.POSSIBLE_FORMATS,
      [ZXing.BarcodeFormat.QR_CODE, ZXing.BarcodeFormat.CODE_128, ZXing.BarcodeFormat.CODE_39]);
    hints.set(ZXing.DecodeHintType.TRY_HARDER, true);
    const reader = new ZXing.MultiFormatReader();
    reader.setHints(hints);
    const canvas = document.createElement("canvas");
    return {
      async detect(source) {
        const width = source.videoWidth || source.naturalWidth || source.width || 0;
        const height = source.videoHeight || source.naturalHeight || source.height || 0;
        if (!width || !height) return [];
        const scale = Math.min(1, MAX_EDGE / Math.max(width, height));
        canvas.width = Math.round(width * scale);
        canvas.height = Math.round(height * scale);
        const context = canvas.getContext("2d", {willReadFrequently: true});
        if (!context) return [];
        context.drawImage(source, 0, 0, canvas.width, canvas.height);
        try {
          const bitmap = new ZXing.BinaryBitmap(new ZXing.HybridBinarizer(
            new ZXing.HTMLCanvasElementLuminanceSource(canvas)));
          const result = reader.decodeWithState(bitmap);
          const format = formatName(ZXing, result.getBarcodeFormat());
          return format ? [{rawValue: result.getText(), format}] : [];
        } catch (_error) {
          return [];   // nothing readable in this frame
        } finally {
          reader.reset();
        }
      },
    };
  }

  // The fallback detector, or null where BarcodeDetector exists (use that) or the library cannot load.
  async function fallbackDetector() {
    if ("BarcodeDetector" in globalThis) return null;
    const ZXing = await loadLibrary();
    return ZXing ? zxingDetector(ZXing) : null;
  }

  globalThis.DropRateSlabBarcode = {fallbackDetector, libraryUrl};
})();
