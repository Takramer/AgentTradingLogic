"""Golden-vector drift guard: the engine must reproduce fixtures/golden.json
byte-for-byte (as JSON values). If this fails, either the engine drifted or a
deliberate change needs `python3 gen_fixtures.py` + a reviewed fixture diff."""

import json
import os
import unittest

from atlengine.indicators import (
    score_ticker, classify_spy_regime, estimate_vix_regime, spec_defaults,
)

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
STRATEGIES = ["vwap", "bollinger", "macd", "consolidation", "residualmomentum", "pead"]


class TestGoldenVectors(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with open(os.path.join(ROOT, "fixtures", "bars.json")) as f:
            cls.cases = json.load(f)
        with open(os.path.join(ROOT, "fixtures", "golden.json")) as f:
            cls.golden = json.load(f)["cases"]

    def test_vectors(self):
        spy = self.cases["spy_uptrend"]
        for name, bars in self.cases.items():
            exp = self.golden[name]
            self.assertEqual(classify_spy_regime(bars), exp["regime"], name)
            self.assertEqual(estimate_vix_regime(bars), exp["vix_regime"], name)
            for strat in STRATEGIES:
                got = score_ticker("TEST", bars, strat, spec_defaults(strat), spy_bars=spy)
                # JSON round-trip normalizes tuples/None the same way the fixture was stored
                self.assertEqual(json.loads(json.dumps(got)), exp["strategies"][strat],
                                 f"{name}/{strat}")

    def test_spec_loads(self):
        from atlengine.indicators import load_spec
        spec = load_spec()
        self.assertEqual(set(spec["strategies"]), set(STRATEGIES))
        for strat in STRATEGIES:
            self.assertTrue(spec_defaults(strat))


if __name__ == "__main__":
    unittest.main()


class TestZeroVolumeBaseline(unittest.TestCase):
    """A 20-bar window with no volume has no baseline, so no bar can 'spike'
    against it. Before 2026-12-09 the engine floored the average at 1 and the
    Nydex port kept 0, so the two disagreed on halted/no-print names (found by
    Isomorph's Gate 1 run). Both now fail the volume leg here."""

    def _bars(self, vols, flat_last=False):
        import math
        day, t0, out, prev = 86400000, 1735707600000, [], 100.0
        for k, v in enumerate(vols):
            c = 100 + 1.5 * math.sin(k * 1.7) + 0.8 * math.sin(k * 0.9)
            out.append({"time": t0 + k * day, "open": prev, "high": max(prev, c) * 1.004,
                        "low": min(prev, c) * 0.996, "close": c, "volume": v})
            prev = c
        return out

    def test_volume_leg_fails_without_baseline(self):
        from atlengine.indicators import score_vwap, score_bollinger, score_consolidation
        bars = self._bars([1000] * 49 + [0] * 20 + [5])
        for fn, leg in ((score_vwap, "Volume Spike"), (score_bollinger, "Volume Spike"),
                        (score_consolidation, "Breakout + Volume"), (score_consolidation, "Breakdown + Volume")):
            for setup in fn("T", bars, {}) or []:
                for l in setup["legs"]:
                    if l["name"] == leg:
                        self.assertFalse(l["pass"], f"{fn.__name__}/{leg}")

    def test_volume_leg_still_passes_with_baseline(self):
        from atlengine.indicators import score_bollinger
        bars = self._bars([1000] * 69 + [5000])
        legs = [l for s in (score_bollinger("T", bars, {}) or []) for l in s["legs"] if l["name"] == "Volume Spike"]
        self.assertTrue(legs and all(l["pass"] for l in legs))
