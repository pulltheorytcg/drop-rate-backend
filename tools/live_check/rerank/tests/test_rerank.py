"""Tests for the rerank stage, the CTC helpers and the safetensors reader (numpy only; no models).

    live-check-venv\\Scripts\\python.exe -I -m unittest discover -s tools\\live_check\\rerank\\tests
"""
import json
import struct
import sys
import tempfile
import unittest
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from engine.library import Library  # noqa: E402
from rerank import ctc, safetensors_np  # noqa: E402
from rerank.readers import LanguageGuess, NumberRead  # noqa: E402
from rerank.rerank import OFF, Params, build_number_index, rerank  # noqa: E402

CARDS = [
    {"ref_key": "en-zorua", "system_code": "POKEMON_TCG", "number": "108/100", "language": "English", "name": "N's Zorua"},
    {"ref_key": "ja-zorua", "system_code": "POKEMON_TCG", "number": "108/100", "language": "Japanese", "name": "Nのゾロア"},
    {"ref_key": "en-other", "system_code": "POKEMON_TCG", "number": "12/64", "language": "English", "name": "Vaporeon"},
    {"ref_key": "ja-far", "system_code": "POKEMON_TCG", "number": "033/078", "language": "Japanese", "name": "far away"},
]


class RerankTest(unittest.TestCase):
    def test_off_keeps_order(self):
        idx, sc = rerank([0, 1, 2], [0.9, 0.89, 0.5], CARDS, LanguageGuess("ja", 0.99), NumberRead("108/100", 30), OFF)
        self.assertEqual(idx.tolist(), [0, 1, 2])

    def test_sure_japanese_moves_japanese_print_up(self):
        p = Params(lang_conf=0.9, lang_penalty=0.1)
        idx, sc = rerank([0, 1, 2], [0.9, 0.89, 0.5], CARDS, LanguageGuess("ja", 0.95), None, p)
        self.assertEqual(idx[0], 1)
        self.assertAlmostEqual(float(sc[1]), 0.8, places=5)

    def test_unsure_language_changes_nothing(self):
        p = Params(lang_conf=0.9, lang_penalty=0.1)
        idx, _ = rerank([0, 1, 2], [0.9, 0.89, 0.5], CARDS, LanguageGuess("ja", 0.6), None, p)
        self.assertEqual(idx.tolist(), [0, 1, 2])

    def test_language_not_in_library_penalises_everything(self):
        p = Params(lang_conf=0.9, lang_penalty=0.1)
        _, sc = rerank([0, 1], [0.9, 0.89], CARDS, LanguageGuess("ko", 0.99), None, p)
        self.assertTrue(all(s < 0.81 for s in sc))

    def test_number_read_with_zero_padding_matches(self):
        p = Params(num_votes=10, num_bonus=0.1)
        idx, _ = rerank([3, 2], [0.8, 0.75], CARDS, None, NumberRead("012/064", 20), p)
        self.assertEqual(idx[0], 2)

    def test_too_few_votes_ignored(self):
        p = Params(num_votes=10, num_bonus=0.1)
        idx, _ = rerank([3, 2], [0.8, 0.75], CARDS, None, NumberRead("12/64", 3), p)
        self.assertEqual(idx[0], 3)

    def test_fit_bonus(self):
        p = Params(fit_min=-1.0, fit_bonus=0.1)
        idx, _ = rerank([3, 2], [0.8, 0.75], CARDS, None, NumberRead(None, 0, {"12/64": -0.2, "033/078": -9}), p)
        self.assertEqual(idx[0], 2)

    def test_inject_uses_picture_score_not_a_free_win(self):
        lib_sig = np.eye(4, dtype=np.float32)
        sig = np.array([0.1, 0.0, 0.2, 0.97], np.float32)
        p = Params(inject_votes=10)
        idx, sc = rerank([2], [0.2], CARDS, None, NumberRead("033/078", 30), p, build_number_index(CARDS), sig, lib_sig, keep=2)
        self.assertEqual(idx.tolist(), [3, 2])
        self.assertAlmostEqual(float(sc[0]), 0.97, places=5)

    def test_other_games_are_never_moved(self):
        op = [{"ref_key": "op-en", "system_code": "ONE_PIECE_CARD_GAME", "number": "OP04-104", "language": "English"},
              {"ref_key": "op-ja", "system_code": "ONE_PIECE_CARD_GAME", "number": "OP04-104", "language": "Japanese"}]
        p = Params(lang_conf=0.5, lang_penalty=0.5, num_votes=1, num_bonus=0.5)
        idx, sc = rerank([0, 1], [0.9, 0.8], op, LanguageGuess("ja", 0.99), NumberRead("OP04-104", 50), p)
        self.assertEqual(idx.tolist(), [0, 1])
        self.assertAlmostEqual(float(sc[0]), 0.9, places=5)

    def test_keep_length(self):
        idx, sc = rerank([0, 1, 2, 3], [0.9, 0.8, 0.7, 0.6], CARDS, None, None, OFF, keep=2)
        self.assertEqual(len(idx), 2)


class SplitLanguagesTest(unittest.TestCase):
    def test_twins_never_mix_languages_when_split(self):
        sig = np.array([[1, 0], [1, 0], [0, 1], [0, 1]], np.float32)
        lib = Library(sig, CARDS)
        self.assertEqual(lib.twin_groups([0, 1], 0.95), [0, 0])
        lib.split_languages = True
        self.assertEqual(lib.twin_groups([0, 1], 0.95), [0, 1])


class CtcTest(unittest.TestCase):
    def test_greedy_and_loglik(self):
        charset = "0123456789/"
        T, C = 8, len(charset) + 1
        z = np.full((T, C), -10.0)
        path = [2, 0, 2, 11, 0, 4, 4, 0]     # "1", blank, "1", "/", blank, "3", "3", blank -> "11/3"
        for t, c in enumerate(path):
            z[t, c] = 10.0
        self.assertEqual(ctc.greedy(z, charset), "11/3")
        lp = ctc.log_softmax(z[None])
        good = ctc.loglik(lp, [2, 2, 11, 4])[0]
        bad = ctc.loglik(lp, [2, 11, 4])[0]
        self.assertGreater(good, -1.0)
        self.assertLess(bad, good - 5)

    def test_loglik_sums_to_one_over_all_strings(self):
        # one step, two symbols + blank: P("") + P("a") + P("b") = 1
        lp = ctc.log_softmax(np.array([[[0.3, 1.0, -0.5]]]))
        total = sum(np.exp(ctc.loglik(lp, t)[0]) for t in ([], [1], [2]))
        self.assertAlmostEqual(total, 1.0, places=6)


class SafetensorsTest(unittest.TestCase):
    def _write(self, header: dict, body: bytes) -> Path:
        h = json.dumps(header).encode()
        f = tempfile.NamedTemporaryFile(delete=False, suffix=".safetensors")
        f.write(struct.pack("<Q", len(h)) + h + body)
        f.close()
        return Path(f.name)

    def test_round_trip(self):
        a = np.arange(6, dtype=np.float32).reshape(2, 3)
        p = self._write({"a": {"dtype": "F32", "shape": [2, 3], "data_offsets": [0, 24]}}, a.tobytes())
        self.assertTrue(np.array_equal(safetensors_np.load(p)["a"], a))

    def test_rejects_out_of_range(self):
        p = self._write({"a": {"dtype": "F32", "shape": [2, 3], "data_offsets": [0, 400]}}, b"\0" * 24)
        with self.assertRaises(ValueError):
            safetensors_np.load(p)

    def test_rejects_overlap_and_unknown_dtype(self):
        p = self._write({"a": {"dtype": "F32", "shape": [1], "data_offsets": [0, 4]},
                         "b": {"dtype": "F32", "shape": [1], "data_offsets": [2, 6]}}, b"\0" * 8)
        with self.assertRaises(ValueError):
            safetensors_np.load(p)
        p = self._write({"a": {"dtype": "OBJ", "shape": [1], "data_offsets": [0, 4]}}, b"\0" * 4)
        with self.assertRaises(ValueError):
            safetensors_np.load(p)


if __name__ == "__main__":
    unittest.main()
