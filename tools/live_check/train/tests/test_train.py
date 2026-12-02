"""Trained-finder plumbing: decoding, overlap, label answers, training targets, gate scoring.

Made-up pictures and numbers only (no footage, no model file, no library). Needs numpy and OpenCV;
the target round-trip also needs torch (the training environment) and is skipped without it.

    live-check-venv\\Scripts\\python.exe -m unittest discover -s tools\\live_check\\train\\tests -p "test_*.py"
"""
import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]          # tools/live_check
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "train"))

try:
    import cv2  # noqa: F401
    import numpy as np
    HAVE = True
except ImportError:
    HAVE = False
try:
    import torch  # noqa: F401
    HAVE_TORCH = True
except ImportError:
    HAVE_TORCH = False


def made_up_outputs(objs):
    """Network-shaped outputs (heat 3xHxW, quad 8xHxW) with a card at each (class, quad px) given."""
    from engine import finder_net_onnx as f
    gh, gw = f.IN_H // f.STRIDE, f.IN_W // f.STRIDE
    heat = np.zeros((3, gh, gw), np.float32)
    quad = np.zeros((8, gh, gw), np.float32)
    for cls, q, score in objs:
        q = np.asarray(q, np.float32)
        c = q.mean(0)
        i, j = int(c[1] // f.STRIDE), int(c[0] // f.STRIDE)
        heat[f.CLASSES.index(cls), i, j] = score
        centre = np.array([(j + 0.5) * f.STRIDE, (i + 0.5) * f.STRIDE])
        quad[:, i, j] = ((q - centre) / f.QUAD_UNIT).reshape(-1)
    return heat, quad


@unittest.skipUnless(HAVE, "numpy / OpenCV not installed")
class DecodeTests(unittest.TestCase):
    def test_decode_recovers_corners_and_class(self):
        from engine import finder_net_onnx as f
        q = [(60, 100), (200, 104), (196, 300), (56, 296)]
        heat, quad = made_up_outputs([("slab", q, 0.9)])
        dets = f.decode(heat, quad)
        self.assertEqual(len(dets), 1)
        self.assertEqual(dets[0].cls, "slab")
        got = np.array(dets[0].corners) * [f.IN_W, f.IN_H]
        np.testing.assert_allclose(got, q, atol=1e-3)

    def test_weak_peaks_are_dropped_and_best_first(self):
        from engine import finder_net_onnx as f
        a = [(20, 20), (90, 20), (90, 120), (20, 120)]
        b = [(140, 250), (240, 250), (240, 400), (140, 400)]
        heat, quad = made_up_outputs([("card_front", a, 0.5), ("card_back", b, 0.95)])
        heat[0, 20, 2] = 0.1                      # noise below SCORE_MIN
        dets = f.decode(heat, quad)
        self.assertEqual([d.cls for d in dets], ["card_back", "card_front"])

    def test_one_object_per_cell(self):
        from engine import finder_net_onnx as f
        q = [(60, 100), (200, 104), (196, 300), (56, 296)]
        heat, quad = made_up_outputs([("card_front", q, 0.8)])
        i, j = np.argwhere(heat[0] > 0)[0]
        heat[2, i, j] = 0.7                       # the same cell also says slab, more weakly
        dets = f.decode(heat, quad)
        self.assertEqual([d.cls for d in dets], ["card_front"])

    def test_quad_iou(self):
        from engine.finder_net_onnx import quad_iou
        a = [(0, 0), (10, 0), (10, 10), (0, 10)]
        self.assertAlmostEqual(quad_iou(a, a), 1.0, places=5)
        self.assertAlmostEqual(quad_iou(a, [(5, 0), (15, 0), (15, 10), (5, 10)]), 50 / 150, places=4)
        self.assertEqual(quad_iou(a, [(20, 20), (30, 20), (30, 30), (20, 30)]), 0.0)

    def test_crops_skip_card_backs(self):
        from engine.finder_net_onnx import Detection, TrainedFinder
        rgb = np.zeros((1280, 720, 3), np.uint8)
        tf = TrainedFinder.__new__(TrainedFinder)
        dets = [Detection("card_back", 0.9, ((0.1, 0.1), (0.5, 0.1), (0.5, 0.5), (0.1, 0.5))),
                Detection("card_front", 0.6, ((0.2, 0.2), (0.6, 0.2), (0.6, 0.6), (0.2, 0.6)))]
        props = tf.crops(rgb, dets)
        self.assertEqual(len(props), 1)
        self.assertTrue(props[0].source.startswith("trained:card_front:"))
        self.assertEqual(tf.crops(rgb, dets[:1]), [])


@unittest.skipUnless(HAVE, "numpy / OpenCV not installed")
class AnswerTests(unittest.TestCase):
    def test_parse_answer_forms(self):
        from corners import parse_answer
        self.assertEqual(parse_answer("n"), [])
        self.assertEqual(parse_answer("2"), [("proposal", 2, "card_front")])
        self.assertEqual(parse_answer("1:back"), [("proposal", 1, "card_back")])
        kind, pts, cls = parse_answer("1,2 3,2 3,5 1,5@slab")[0]
        self.assertEqual((kind, cls), ("rough", "slab"))
        self.assertEqual(pts[2], (0.3, 0.5))
        self.assertEqual(len(parse_answer("1;1,2 3,2 3,5 1,5")), 2)
        with self.assertRaises(ValueError):
            parse_answer("1,2 3,2 3,5")

    def test_answer_lines_latest_wins_and_skip(self):
        from corners import read_answer_lines
        items = [{"frame": f"x/f{i}.jpg"} for i in range(4)]
        text = "0|n#bg\n1|2#mv\n// note\n2|skip\n1|3\n3|1:back#bg#mv\n"
        out = read_answer_lines(text, items)
        self.assertEqual([a["frame"] for a in out], ["x/f0.jpg", "x/f1.jpg", "x/f3.jpg"])
        self.assertEqual(out[1]["answer"], "3")
        self.assertFalse(out[1]["moving"])
        self.assertTrue(out[2]["moving"] and out[2]["bg"])

    def test_span_set_is_fixed_by_span_id(self):
        from corners import span_set
        self.assertEqual(span_set("made-up:1"), span_set("made-up:1"))
        share = sum(span_set(f"made-up:{i}") == "gate" for i in range(2000)) / 2000
        self.assertTrue(0.25 < share < 0.35)

    def test_snap_moves_rough_corners_onto_a_clear_outline(self):
        from corners import snap
        img = np.full((1280, 720, 3), 20, np.uint8)
        cv2.rectangle(img, (200, 300), (520, 748), (230, 220, 60), -1)
        rough = np.array([[210, 310], [515, 305], [525, 740], [195, 755]], np.float32)
        q, ok = snap(rough, img)
        self.assertTrue(ok)
        np.testing.assert_allclose(q, [[200, 300], [520, 300], [520, 748], [200, 748]], atol=6)
        far = rough + 200
        _, ok = snap(far, img)
        self.assertFalse(ok)


@unittest.skipUnless(HAVE, "numpy / OpenCV not installed")
class GateScoringTests(unittest.TestCase):
    def test_found_back_and_false_card(self):
        from gate_finder import score_frame, summarise
        row = {"objects": [{"cls": "card_back", "corners": [[0.1, 0.1], [0.5, 0.1], [0.5, 0.5], [0.1, 0.5]]}]}
        w, h = 100, 100
        dets = [("card_front", np.array([[11, 11], [50, 11], [50, 50], [11, 50]], np.float32)),
                ("slab", np.array([[60, 60], [90, 60], [90, 90], [60, 90]], np.float32))]
        sc = score_frame(row, dets, float(np.hypot(w, h)), (w, h))
        self.assertTrue(sc["objects"][0]["found"])
        self.assertEqual(sc["objects"][0]["pred_cls"], "card_front")
        self.assertEqual(sc["fp"], 1)
        res = [{"folder": "x", "kind": "raw", "game": "pokemon", "steady": True, "objects": row["objects"],
                "ignored_background_cards": False, "ms": 5.0, "score": sc},
               {"folder": "x", "kind": "none", "game": "pokemon", "steady": True, "objects": [],
                "ignored_background_cards": False, "ms": 7.0, "score": {"objects": [], "fp": 1}}]
        s = summarise(res)
        self.assertEqual((s["found_steady"], s["backs_called_front"], s["empty_plain_with_card"]), (1.0, 1, 1))


@unittest.skipUnless(HAVE and HAVE_TORCH, "torch not installed")
class TargetTests(unittest.TestCase):
    def test_target_decodes_back_to_the_card(self):
        from train_finder import make_target
        from engine import finder_net_onnx as f
        q = np.array([[60, 100], [200, 104], [196, 300], [56, 296]], np.float32)
        heat, quad, mask = make_target([("card_front", q)])
        self.assertEqual(heat[0].max(), 1.0)
        self.assertEqual(mask.max(), 1.0)
        dets = f.decode(heat, quad)
        got = np.array(dets[0].corners) * [f.IN_W, f.IN_H]
        np.testing.assert_allclose(got, q, atol=1e-3)

    def test_network_shapes(self):
        from finder_net import CLASSES, GRID_H, GRID_W, IN_H, IN_W, FinderNet
        net = FinderNet(pretrained=False).eval()
        with torch.no_grad():
            heat, quad = net(torch.zeros(1, 3, IN_H, IN_W))
        self.assertEqual(tuple(heat.shape), (1, len(CLASSES), GRID_H, GRID_W))
        self.assertEqual(tuple(quad.shape), (1, 8, GRID_H, GRID_W))


if __name__ == "__main__":
    unittest.main()
