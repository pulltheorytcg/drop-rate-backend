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

## Picture benchmark job only (Dockerfile.picture-benchmark; not in the API image)

- OpenCV (opencv-python-headless 4.14.0.94), Apache License 2.0.
- ONNX Runtime 1.32.0, MIT License.
- Tesseract OCR (Debian package tesseract-ocr, with tesseract-ocr-eng data), Apache License 2.0; called through
  pytesseract 0.3.13 (Apache License 2.0).
- RapidOCR (rapidocr-onnxruntime 1.4.4), Apache License 2.0, bundling PaddleOCR PP-OCRv4 detection and recognition
  models and the PP-OCR mobile v2.0 direction classifier as ONNX (PaddleOCR, Apache License 2.0); with pyclipper
  (MIT), Shapely (BSD-3-Clause), six (MIT), PyYAML (MIT) and tqdm (MPL-2.0 / MIT).
- DINOv2 ViT-S/14 weights (facebook/dinov2-small, Apache License 2.0), ONNX export by onnx-community,
  revision 8b1f705a3a7f6f062f6bdd21986c1583d3ef105d, sha256
  f22797eabf810a75e41de68d378541ebea372122b25c4ce3ef25ff618250c20a. Downloaded at image build time; not
  stored in this repository.

One-off strip training job (Dockerfile.strip-training; not part of the API image):
- PaddlePaddle 2.6.2 (CPU), Apache License 2.0; paddle2onnx 1.3.1, Apache License 2.0.
- PaddleOCR release/2.8 at commit 2172c14bf65ceacf37a839ebbe61117a6339a865, Apache License 2.0, cloned at image build
  time, with its requirements.
- PP-OCRv4 English recognition weights (en_PP-OCRv4_rec_train.tar, PaddleOCR, Apache License 2.0), sha256
  5f1044f65356ce2a431e27bb127936c16667c697263333cb8630f3f980dabc8c. Downloaded at image build time; not stored
  in this repository. The fine-tuned model is kept in our private object store only.
