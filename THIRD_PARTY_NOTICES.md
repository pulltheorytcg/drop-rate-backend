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

## Noto Sans JP (Bold, Black), version 2.004

- What: `backend/app/fonts/NotoSansJP-Bold.ttf` and `NotoSansJP-Black.ttf`, static TrueType instances as
  served by Google Fonts (fonts.gstatic.com, Noto Sans JP v57), unchanged. Not under `static/`, so not served.
- Why: the only typeface in the daily social pictures and videos (`backend/app/social_media_render.py`).
  It covers Latin, symbols such as £ and ·, kana and kanji, so Japanese card names render without
  falling back to another font.
- SHA-256: Bold `59bb5d2915bba3a256950116e7a48a810bd8cde63793d5111b9e5726eec1e799` (5,698,616 bytes);
  Black `23525447937a108c74add284c92609103d478e44eed5e2f1997dee559ac4dea8` (5,693,504 bytes).
- Licence: SIL Open Font License 1.1, full text in `third_party/noto-sans-jp/OFL.txt`
  (Copyright 2014-2021 Adobe, Reserved Font Name 'Source'). Pictures made with the font are not
  covered by the licence (OFL condition 5).

## imageio-ffmpeg 0.8.2 and the ffmpeg binary it ships (API image)

- What: the pip package `imageio-ffmpeg==0.8.2` (`requirements.txt`). Its Linux x86_64 wheel
  (manylinux_2_28, sha256 `4749aa8d7c46c0c194373e97d0dba0b8cee66cd1c4fcea84a91ac37d46f79dc1`, about 68 MB)
  contains one static executable, `imageio_ffmpeg/binaries/ffmpeg-linux-x86_64-v9.0.2`
  (sha256 `0d709a0bed1a43f24cd2c420878c63afea4580671b6949ad19ed124572f3bc3d`, 172,692,552 bytes).
- Why: encodes the daily social video (H.264 + silent AAC) from frames drawn by Pillow. It is run as a
  separate program with a fixed argument list (`social_media_render.run_encoder`); nothing links to it.
- Licences, as read from the package and the binary itself on 25 Dec 2026:
  - the Python wrapper is BSD-2-Clause (Copyright 2019-2025, imageio);
  - the ffmpeg binary reports "ffmpeg version n9.0.2-17-g2a571b6068-20260930" and was configured with
    `--enable-gpl --enable-version3` and libx264, libx265 and other GPL libraries. That build is
    distributed under the **GNU General Public License version 3 or later** (its own `-L` output).
    Source: https://ffmpeg.org/ and the build scripts it names (`/ffbuild`, a static cross build).
  - Running it on our own server is use, not distribution. If Drop Rate ever distributes the image or
    the binary to others, GPLv3 obligations (offer of corresponding source) apply. The owner decides
    whether this build is acceptable; an LGPL build without libx264 would need another H.264 encoder.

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
