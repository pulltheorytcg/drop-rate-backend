"""Tests for build_index.py. Standard-library unittest (the Live Check environment has no pytest).

    live-check-venv\\Scripts\\python.exe -m unittest discover -s tools\\live_check\\index -v

No network, no secrets, no model file: a fake reader and a fake picture model stand in.
"""
import hashlib
import io
import json
import sys
import tempfile
import unittest
import urllib.error
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
import build_index as bi  # noqa: E402


def webp_bytes(colour, size=(70, 98), border=0):
    import cv2
    img = np.zeros((size[1] + 2 * border, size[0] + 2 * border, 3), np.uint8)
    img[:] = (255, 255, 255)
    img[border:border + size[1], border:border + size[0]] = colour
    img[border + 10:border + 30, border + 10:border + 40] = (255 - colour[0], 30, 200)
    ok, buf = cv2.imencode(".webp", img[:, :, ::-1])
    assert ok
    return buf.tobytes()


class FakeReader:
    def __init__(self, store):
        self.store, self.calls = store, []

    def get(self, key):
        self.calls.append(key)
        if key not in self.store:
            raise IOError("HTTP 404")
        return self.store[key]


class FakeEmbed:
    model_file, model_sha256 = "fake.onnx", "0" * 64

    def __call__(self, batch):
        out = batch.reshape(len(batch), -1)[:, :384].astype(np.float32) + 0.01
        return out / np.linalg.norm(out, axis=1, keepdims=True)


def card(i, data):
    return bi.Card(ref_key="r:" + f"{i:032x}", name=f"Card {i}", set="Set", number=f"{i}/100", language="English",
                   system_code="POKEMON_TCG", provider_id=f"p{i}", object_key=f"drop-rate/private-media/{i:064x}.webp",
                   content_sha256=hashlib.sha256(data).hexdigest())


class PictureTests(unittest.TestCase):
    def test_letterbox_keeps_shape_and_pads_with_the_mean(self):
        rgb = np.full((98, 70, 3), 200, np.uint8)
        sq = bi.letterbox(rgb)
        self.assertEqual(sq.shape, (224, 224, 3))
        self.assertEqual(tuple(sq[112, 0]), bi.PAD_RGB)       # side padding
        self.assertEqual(tuple(sq[112, 112]), (200, 200, 200))
        x = bi.to_input(sq)
        self.assertEqual(x.shape, (3, 224, 224))
        self.assertTrue(np.allclose(x[:, 112, 0], 0, atol=0.02))  # padding normalises to about zero

    def test_plain_border_is_trimmed_but_never_too_much(self):
        rgb = bi.decode(webp_bytes((10, 120, 60), border=5))
        trimmed = bi.trim_plain_border(rgb)
        self.assertLess(trimmed.shape[0], rgb.shape[0])
        self.assertGreaterEqual(trimmed.shape[0], int(rgb.shape[0] * 0.84))
        flat = np.full((100, 70, 3), 128, np.uint8)  # a plain picture loses at most 8% a side
        self.assertGreaterEqual(bi.trim_plain_border(flat).shape[0], 84)

    def test_bad_picture_is_refused(self):
        with self.assertRaises(ValueError):
            bi.decode(b"not a picture")


class BuildTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.out = Path(self.tmp.name)
        self.data = {i: webp_bytes((i * 40 % 255, 80, 160)) for i in range(1, 6)}
        self.cards = [card(i, d) for i, d in self.data.items()]

    def tearDown(self):
        self.tmp.cleanup()

    def store(self):
        return {c.object_key: self.data[i + 1] for i, c in enumerate(self.cards)}

    def test_happy_path_writes_a_versioned_library(self):
        m = bi.build(self.cards, FakeReader(self.store()), FakeEmbed(), self.out, "vtest", log=lambda *_: None)
        root = self.out / "vtest"
        self.assertEqual(m["cards"], 5)
        sigs = np.fromfile(root / "signatures.f16", dtype=np.float16).reshape(5, -1)
        self.assertTrue(np.allclose(np.linalg.norm(sigs.astype(np.float32), axis=1), 1, atol=1e-2))
        cards = json.loads((root / "cards.json").read_text(encoding="utf-8"))
        self.assertEqual([c["ref_key"] for c in cards], sorted(c.ref_key for c in self.cards))
        self.assertEqual(len(list((root / "thumbs").glob("*.jpg"))), 5)
        self.assertEqual(m["counts"], {"POKEMON_TCG/English": 5})

    def test_a_wrong_hash_is_not_used(self):
        bad = dict(self.store())
        bad[self.cards[0].object_key] = self.data[2]
        m = bi.build(self.cards, FakeReader(bad), FakeEmbed(), self.out, "vtest", log=lambda *_: None)
        self.assertEqual(m["cards"], 4)
        failed = json.loads((self.out / "vtest" / "failed.json").read_text(encoding="utf-8"))
        self.assertIn("SHA-256", failed[self.cards[0].ref_key])

    def test_rerun_resumes_and_reads_nothing_twice(self):
        reader = FakeReader(self.store())
        first = bi.build(self.cards, reader, FakeEmbed(), self.out, "vtest", log=lambda *_: None)
        reader.calls.clear()
        second = bi.build(self.cards, reader, FakeEmbed(), self.out, "vtest", log=lambda *_: None)
        self.assertEqual(reader.calls, [])
        self.assertEqual(first["signatures_sha256"], second["signatures_sha256"])  # same inputs, same files

    def test_too_many_failures_stop_the_build(self):
        many = [card(i, b"x") for i in range(100, 160)]
        with self.assertRaises(SystemExit):
            bi.build(many, FakeReader({}), FakeEmbed(), self.out, "vtest", log=lambda *_: None)

    def test_parallel_is_capped_at_eight(self):
        with self.assertRaises(ValueError):
            bi.build(self.cards, FakeReader(self.store()), FakeEmbed(), self.out, "vtest", parallel=9)


class Resp(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class ReaderTests(unittest.TestCase):
    SECRETS = {"SUPABASE_URL": "https://example.supabase.co", "SUPABASE_ANON_KEY": "anon",
               "LIVE_CHECK_EMAIL": "e", "LIVE_CHECK_PASSWORD": "p"}

    def test_signs_in_once_and_reads_with_the_token(self):
        seen = []

        def opener(req, timeout):
            seen.append((req.get_method(), req.full_url, dict(req.header_items())))
            if "/auth/v1/token" in req.full_url:
                return Resp(json.dumps({"access_token": "T", "refresh_token": "R", "expires_in": 3600}).encode())
            return Resp(b"picture")

        r = bi.SupabaseReader(self.SECRETS, opener=opener)
        self.assertEqual(r.get("drop-rate/private-media/abc.webp"), b"picture")
        self.assertEqual(r.get("drop-rate/private-media/def.webp"), b"picture")
        self.assertEqual(sum("/auth/v1/token" in u for _, u, _ in seen), 1)
        _, url, headers = seen[-1]
        self.assertEqual(url, "https://example.supabase.co/storage/v1/object/authenticated/drop-rate-private/"
                              "drop-rate/private-media/def.webp")
        self.assertEqual(headers["Authorization"], "Bearer T")

    def test_only_private_media_may_be_read(self):
        r = bi.SupabaseReader(self.SECRETS, opener=lambda *a, **k: Resp(b""))
        for key in ("drop-rate/inventory/x.webp", "drop-rate/private-media/../secret"):
            with self.assertRaises(ValueError):
                r.get(key)

    def test_not_found_is_not_retried(self):
        calls = []

        def opener(req, timeout):
            calls.append(req.full_url)
            if "/auth/v1/token" in req.full_url:
                return Resp(json.dumps({"access_token": "T", "expires_in": 3600}).encode())
            raise urllib.error.HTTPError(req.full_url, 404, "nf", {}, None)

        r = bi.SupabaseReader(self.SECRETS, opener=opener)
        with self.assertRaises(IOError):
            r.get("drop-rate/private-media/zzz.webp")
        self.assertEqual(sum("/storage/" in u for u in calls), 1)

    def test_missing_secrets_are_reported_without_values(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "s.env"
            p.write_text("SUPABASE_URL=https://x.supabase.co\nLIVE_CHECK_PASSWORD=hunter2\n", encoding="utf-8")
            with self.assertRaises(SystemExit) as ctx:
                bi.read_secrets(p)
            self.assertNotIn("hunter2", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
