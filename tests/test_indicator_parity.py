"""Cross-runtime parity with nydex src/indicators.js.

fixtures/indicator_parity.json is shared byte for byte with nydex
(src/indicatorParity.fixture.json, checked by src/indicatorParity.test.js).
Each case is a minimal input on which the two engines once disagreed:
zero-volume baselines, flat tape under a plain vs compensated sum, stock/SPY
returns paired by position instead of date, short series, and an RSI of
exactly 0 printed as "—". Both runtimes must produce `expected`.
"""
import json
import os
import unittest

from atlengine import indicators as ind

FX = os.path.join(os.path.dirname(__file__), "..", "fixtures", "indicator_parity.json")
FNS = {"ema": ind.calc_ema, "rsi": ind.calc_rsi, "bb": ind.calc_bb,
       "atr": ind.calc_atr, "adx": ind.calc_adx}


class IndicatorParity(unittest.TestCase):
    def test_cases(self):
        with open(FX, encoding="utf-8") as f:
            cases = json.load(f)["cases"]
        for c in cases:
            with self.subTest(c["name"]):
                if c["fn"] == "score":
                    out = ind.score_ticker("T", c["bars"], c["strategy"],
                                           ind.spec_defaults(c["strategy"]), c["spy"])
                    got = None if out is None else [
                        {"direction": s["direction"], "score": s["score"],
                         "legs": [[l["name"], l["pass"], l["val"]] for l in s["legs"]]}
                        for s in out]
                else:
                    got = FNS[c["fn"]](*c["args"])
                self.assertEqual(got, c["expected"])   # bit-exact floats


if __name__ == "__main__":
    unittest.main()
