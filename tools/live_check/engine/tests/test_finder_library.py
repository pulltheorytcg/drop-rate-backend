"""Finder, library search, twin groups and threshold choice: synthetic pictures only, no model.

Needs numpy and OpenCV (the Live Check environment); skipped where they are not installed:
    live-check-venv\\Scripts\\python.exe -m unittest discover -s tools\\live_check\\engine\\tests -p "test_finder_library.py"
"""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

try:
    import cv2  # noqa: F401
    import numpy as np
    HAVE = True
except ImportError:  # the API's environment has neither
    HAVE = False


def card_frame(w=720, h=1280, quad=((200, 300), (520, 300), (520, 748), (200, 748)), seed=0):
    rng = np.random.default_rng(seed)
    img = (rng.integers(0, 40, (h, w, 3))).astype(np.uint8)          # dark, noisy background
    pts = np.array(quad, np.int32)
    cv2.fillConvexPoly(img, pts, (230, 200, 40))                       # a yellow-bordered card
    inner = (pts - pts.mean(0)) * 0.85 + pts.mean(0)
    cv2.fillConvexPoly(img, inner.astype(np.int32), (60, 120, 200))
    return img


@unittest.skipUnless(HAVE, "numpy / OpenCV not installed")
class FinderTests(unittest.TestCase):
    def setUp(self):
        from engine import finder
        self.f = finder

    def test_order_corners_portrait_from_any_order(self):
        pts = np.array([[520, 748], [200, 300], [200, 748], [520, 300]], np.float32)
        out = self.f.order_corners(pts)
        np.testing.assert_allclose(out, [[200, 300], [520, 300], [520, 748], [200, 748]])

    def test_order_corners_turns_landscape_to_portrait(self):
        pts = np.array([[0, 0], [448, 0], [448, 320], [0, 320]], np.float32)
        out = self.f.order_corners(pts)
        w = np.linalg.norm(out[1] - out[0])
        h = np.linalg.norm(out[3] - out[0])
        self.assertGreater(h, w)

    def test_edge_shapes_finds_a_plain_card(self):
        quads = self.f.edge_shapes(card_frame())
        self.assertTrue(quads)
        best = min(quads, key=lambda q: np.abs(q - [[200, 300], [520, 300], [520, 748], [200, 748]]).max())
        self.assertLess(np.abs(best - [[200, 300], [520, 300], [520, 748], [200, 748]]).max(), 0.02 * np.hypot(720, 1280))   # 21b 6.2: within 2% of the diagonal

    def test_edge_shapes_finds_a_tilted_card(self):
        quad = ((240, 280), (540, 340), (460, 760), (160, 700))
        quads = self.f.edge_shapes(card_frame(quad=quad))
        err = min(np.abs(q - np.array(quad, np.float32)).max() for q in quads)
        self.assertLess(err, 0.02 * np.hypot(720, 1280))

    def test_nothing_card_shaped_in_noise(self):
        rng = np.random.default_rng(1)
        img = rng.integers(0, 255, (1280, 720, 3)).astype(np.uint8)
        img = cv2.GaussianBlur(img, (31, 31), 0)
        self.assertEqual(self.f.edge_shapes(img), [])

    def test_slab_card_is_bottom_card_shaped_part(self):
        slab = np.array([[0, 0], [300, 0], [300, 560], [0, 560]], np.float32)   # 0.54: taller than a card
        inner = self.f.slab_card(slab)
        self.assertIsNotNone(inner)
        h = inner[3, 1] - inner[0, 1]
        self.assertAlmostEqual(300 / h, self.f.CARD_ASPECT, places=3)
        self.assertEqual(inner[2, 1], 560)
        self.assertIsNone(self.f.slab_card(np.array([[0, 0], [63, 0], [63, 88], [0, 88]], np.float32)))

    def test_fixed_windows_card_shaped_and_inside(self):
        for q in self.f.fixed_windows(720, 1280):
            w, h = q[1, 0] - q[0, 0], q[3, 1] - q[0, 1]
            self.assertAlmostEqual(w / h, self.f.CARD_ASPECT, places=3)
            self.assertGreaterEqual(q.min(), 0)
            self.assertLessEqual(q[:, 0].max(), 720)
            self.assertLessEqual(q[:, 1].max(), 1280)

    def test_propose_gives_fraction_corners_and_portrait_crops(self):
        props = self.f.propose(card_frame())
        self.assertTrue(any(p.source == "edge" for p in props))
        for p in props:
            self.assertEqual(p.crop.shape, (self.f.OUT_H, self.f.OUT_W, 3))
            for x, y in p.corners:
                self.assertTrue(-0.01 <= x <= 1.01 and -0.01 <= y <= 1.01)


@unittest.skipUnless(HAVE, "numpy not installed")
class LibraryTests(unittest.TestCase):
    def make(self):
        from engine.library import Library
        rng = np.random.default_rng(3)
        base = rng.normal(size=(6, 16)).astype(np.float32)
        base[1] = base[0] + 0.02 * rng.normal(size=16)          # card 1 is a near twin of card 0 (a reprint)
        base /= np.linalg.norm(base, axis=1, keepdims=True)
        cards = [{"ref_key": f"r:{i}", "name": f"Card {i}", "number": f"{i}/100"} for i in range(6)]
        return Library(base, cards, "test"), base

    def test_search_is_exact_cosine_top_k(self):
        lib, sig = self.make()
        idx, scores = lib.search(sig[3], k=3)
        self.assertEqual(int(idx[0, 0]), 3)
        self.assertAlmostEqual(float(scores[0, 0]), 1.0, places=5)
        self.assertTrue(np.all(np.diff(scores[0]) <= 1e-6))

    def test_twins_share_a_group_and_others_do_not(self):
        lib, sig = self.make()
        idx, scores = lib.search(sig[0], k=6)
        groups = lib.twin_groups(idx[0], 0.98)
        pos = {int(i): j for j, i in enumerate(idx[0])}
        self.assertEqual(groups[pos[0]], groups[pos[1]])
        self.assertEqual(len(set(groups)), 5)

    def test_candidates_carry_the_group_into_decide(self):
        from engine.decide import Decider, Thresholds
        lib, sig = self.make()
        idx, scores = lib.search(sig[0], k=6)
        cands = lib.candidates(idx[0], scores[0], 0.98)
        self.assertEqual(cands[0].group_id, cands[1].group_id)
        t = Thresholds(accept=0.9, gap=0.05, reject=0.5, sure=0.95)
        from engine.decide import Look
        d = Decider(t).decide(Look("card_front", cands))
        self.assertEqual(d.decision, "ARTWORK")                    # above T_sure: one look is enough
        self.assertEqual(set(d.ref_keys), {"r:0", "r:1"})          # both printings, never a guess

    def test_group_kept_whole_past_the_top(self):
        lib, sig = self.make()
        idx, scores = lib.search(sig[0], k=6)
        cands = lib.candidates(idx[0], scores[0], 0.98, top=1)
        self.assertEqual({c.ref_key for c in cands}, {"r:0", "r:1"})

    def test_load_checks_the_size(self):
        import json
        import tempfile
        from engine.library import Library
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            (d / "manifest.json").write_text(json.dumps({"version": "t", "signature_length": 4}))
            (d / "cards.json").write_text(json.dumps([{"ref_key": "a"}, {"ref_key": "b"}]))
            np.ones(8, np.float16).tofile(d / "signatures.f16")
            self.assertEqual(Library.load(d).signatures.shape, (2, 4))
            np.ones(7, np.float16).tofile(d / "signatures.f16")
            with self.assertRaises(ValueError):
                Library.load(d)


@unittest.skipUnless(HAVE, "numpy not installed")
class ChooseTests(unittest.TestCase):
    def test_choose_respects_the_error_limit(self):
        from engine.run_bench import choose
        rows = [
            {"right": 40, "gate": 60, "errors": 2, "accept": 0.5, "gap": 0.0, "size": 1, "correct_reject": 0},
            {"right": 30, "gate": 60, "errors": 0, "accept": 0.6, "gap": 0.02, "size": 1, "correct_reject": 0},
            {"right": 30, "gate": 60, "errors": 0, "accept": 0.7, "gap": 0.02, "size": 1, "correct_reject": 0},
        ]
        best = choose(rows)
        self.assertEqual(best["errors"], 0)
        self.assertEqual(best["accept"], 0.7)                   # tie on right answers: the stricter one
        self.assertIsNone(choose(rows[:1]))

    def test_look_times(self):
        from engine.run_bench import look_times
        t = look_times(0, 10_000)
        self.assertEqual(t[:3], [0, 250, 500])
        self.assertIn(3000, t)
        self.assertEqual(t[t.index(3000) + 1], 4000)


if __name__ == "__main__":
    unittest.main()
