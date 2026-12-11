"""test_data_integrity.py — silent data errors in the bar layer.

1. Massive cache basis. Each cached grouped-daily file holds prices adjusted
   as of the day it was FETCHED. A split executed after that day leaves the
   old file on the old basis, so the stitched series jumps by the split
   ratio. `fetch_bars_batch_massive` must put every bar on today's basis.
2. Massive mid-series holes. A day that fails to fetch (rate limit) used to
   be skipped while older days were still used, so indicators ran across a
   silent gap. History must stay contiguous from the newest bar back.
3. Alpaca truncation. With sort=asc and no pagination a full page drops the
   NEWEST bars; both fetchers must raise rather than return the short page.
4. Panel split basis. `split_factor_after` must not apply a split the bars
   file cannot reflect (one dated after the ticker's last bar), and
   fetch_splits.py must refetch a ticker whose bars file is newer than its
   split record.
5. Snapshot caches (AV, FRED, Kalshi, Polymarket). A failed fetch must not
   quietly serve an old snapshot; offline replay must not serve less history
   than asked for, or touch the network.
6. SUE gate. A cache older than the gate window is "na", not "fail".
7. Polymarket bars have volume 0: volume legs are bypassed automatically.

All offline: temp cache dirs, patched network.
"""

import gzip
import json
import os
import shutil
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

import pandas as pd

import atlengine.market_data as md
from atlengine.alpha.panel import Panel


def _et_today():
    return datetime.now(timezone.utc).astimezone(md._ET).date()


def _ms(d):
    return int(datetime(d.year, d.month, d.day, 20, tzinfo=timezone.utc).timestamp() * 1000)


def _bar(d, close, volume):
    return [close, close, close, close, volume, _ms(d)]


def _write_day(root, d, day, fetched_on=None):
    path = os.path.join(root, d.isoformat() + ".json.gz")
    with gzip.open(path, "wt") as f:
        json.dump(day, f)
    if fetched_on is not None:
        ts = datetime(fetched_on.year, fetched_on.month, fetched_on.day, 12,
                      tzinfo=md._ET).timestamp()
        os.utime(path, (ts, ts))


class _Resp:
    def __init__(self, body, status=200):
        self._body, self.status_code = body, status
        self.ok = status < 400
        self.text = json.dumps(body)

    def json(self):
        return self._body


class MassiveCacheTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="massive_")
        self._orig = md._MASSIVE_CACHE
        md._MASSIVE_CACHE = self.tmp
        self.today = _et_today()
        self.weekdays = [self.today - timedelta(days=k) for k in range(30, 0, -1)
                         if (self.today - timedelta(days=k)).weekday() < 5]

    def tearDown(self):
        md._MASSIVE_CACHE = self._orig
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _run(self, tickers, splits=(), fetch_day=None):
        calls = []

        def fake_get(url, params=None, timeout=None):
            calls.append(url)
            if "reference/splits" in url:
                return _Resp({"results": list(splits), "status": "OK"})
            raise AssertionError("unexpected network call: " + url)

        with mock.patch.object(md, "_massive_key", return_value="k"), \
             mock.patch.object(md, "_massive_fetch_day",
                               side_effect=fetch_day or (lambda d, k, **kw: {})), \
             mock.patch.object(md.requests, "get", side_effect=fake_get):
            out = md.fetch_bars_batch_massive(tickers, lookback_days=31, verbose=False)
        return out["bars"], calls

    def test_split_after_cache_date_is_applied_on_read(self):
        """ABC splits 2:1 AFTER the old files were cached. Before the fix the
        series read 100,100,...,50,50 — a fake -50% day. After: all 50."""
        fetched_old = self.today - timedelta(days=12)
        split_day = self.today - timedelta(days=9)
        old = [d for d in self.weekdays if d < fetched_old][-5:]
        new = [d for d in self.weekdays if d > split_day]
        # XYZ split 4:1 BEFORE the old fetch: already in the cached basis,
        # so it must NOT be applied again.
        early_split = old[0] - timedelta(days=3)
        for d in old:
            _write_day(self.tmp, d, {"ABC": _bar(d, 100.0, 1000),
                                     "XYZ": _bar(d, 25.0, 4000)}, fetched_on=fetched_old)
        for d in new:
            _write_day(self.tmp, d, {"ABC": _bar(d, 50.0, 2000),
                                     "XYZ": _bar(d, 25.0, 4000)})
        splits = [
            {"ticker": "ABC", "execution_date": split_day.isoformat(),
             "split_from": 1, "split_to": 2},
            {"ticker": "XYZ", "execution_date": early_split.isoformat(),
             "split_from": 1, "split_to": 4},
        ]
        bars, calls = self._run(["ABC", "XYZ"], splits=splits)

        self.assertEqual(len(bars["ABC"]), len(old) + len(new))
        self.assertEqual({b["close"] for b in bars["ABC"]}, {50.0})
        self.assertEqual({b["volume"] for b in bars["ABC"]}, {2000})
        self.assertEqual({b["close"] for b in bars["XYZ"]}, {25.0})
        self.assertTrue(any("reference/splits" in u for u in calls))

    def test_fresh_cache_needs_no_split_lookup(self):
        """Files fetched today are on today's basis: no network spent."""
        for d in self.weekdays[-3:]:
            _write_day(self.tmp, d, {"ABC": _bar(d, 10.0, 1)})
        bars, calls = self._run(["ABC"])
        self.assertEqual(len(bars["ABC"]), 3)
        self.assertEqual(calls, [])

    def test_failed_day_cuts_history_instead_of_leaving_a_hole(self):
        """A rate-limited day in the middle must not leave older bars behind
        it — indicators would read across the gap as if it were one day."""
        hole = self.weekdays[len(self.weekdays) // 2]

        def fetch_day(d, k, **kw):
            if d == hole.isoformat():
                raise ConnectionError("Massive rate limit")
            dd = datetime.fromisoformat(d).date()
            return {"ABC": _bar(dd, 10.0, 1)}

        bars, _ = self._run(["ABC"], fetch_day=fetch_day)
        self.assertTrue(bars["ABC"])
        self.assertGreater(min(b["time"] for b in bars["ABC"]), _ms(hole))


class AlpacaTruncationTest(unittest.TestCase):
    """Lead 2: a full page with sort=asc drops the newest bars. Detected."""

    def _patch(self, body):
        return [mock.patch.object(md, "_get_credentials", return_value=("k", "s")),
                mock.patch.object(md, "_alpaca_get", return_value=_Resp(body))]

    def test_single_fetch_raises_on_next_page_token(self):
        body = {"bars": [{"t": "2026-01-02T05:00:00Z", "o": 1, "h": 1, "l": 1,
                          "c": 1, "v": 1}], "next_page_token": "abc"}
        p = self._patch(body)
        with p[0], p[1], self.assertRaises(ConnectionError):
            md.fetch_bars("SPY", interval="1h", lookback_days=400)

    def test_batch_fetch_raises_on_next_page_token(self):
        body = {"bars": {"SPY": [{"t": "2026-01-02T05:00:00Z", "o": 1, "h": 1,
                                  "l": 1, "c": 1, "v": 1}]},
                "next_page_token": "abc"}
        p = self._patch(body)
        with p[0], p[1], self.assertRaises(ConnectionError):
            md._fetch_bars_batch_alpaca(["SPY", "AAPL"], verbose=False)


class PanelSplitBasisTest(unittest.TestCase):
    def test_split_after_last_bar_is_not_applied(self):
        """splits.json.gz is fetched separately from yahoo_long. A split dated
        after a ticker's last stored bar is not in that file's prices, so
        restating share counts for it would mis-state the cap by its ratio."""
        cal = pd.bdate_range("2019-01-01", "2020-12-31")
        px = pd.DataFrame({"A": 10.0}, index=cal)
        s = pd.Series(0.0, index=cal)
        p = Panel(adj=px, close=px.copy(), dollar_vol=px.copy(),
                  member=px.astype(bool), spy=px["A"], rf=s, mkt=s.copy(),
                  coverage=s.copy(), n_members=s.copy(),
                  splits={"A": [(pd.Timestamp("2020-06-01"), 2.0),
                                (pd.Timestamp("2021-06-01"), 4.0)]})
        self.assertEqual(p.split_factor_after("A", pd.Timestamp("2019-12-31")), 2.0)
        self.assertEqual(p.split_factor_after("A", pd.Timestamp("2020-12-31")), 1.0)


# ------------------------------------------------- snapshot cache adapters --

class _Cwd:
    """Run inside a temp dir: the adapters cache under cwd-relative paths."""
    def __enter__(self):
        self.old, self.tmp = os.getcwd(), tempfile.mkdtemp(prefix="snap_")
        os.chdir(self.tmp)
        return self.tmp

    def __exit__(self, *a):
        os.chdir(self.old)
        shutil.rmtree(self.tmp, ignore_errors=True)


def _gz(path, blob):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with gzip.open(path, "wt", encoding="utf-8") as f:
        json.dump(blob, f)


_BAR = {"time": 0, "open": 0.5, "high": 0.5, "low": 0.5, "close": 0.5, "volume": 1.0}


class SnapshotCacheTest(unittest.TestCase):
    def test_kalshi_network_failure_does_not_serve_old_snapshot(self):
        from atlengine import market_data_kalshi as k
        with _Cwd():
            _gz("kalshi_cache/S__M.json.gz",
                {"fetched": "2001-01-01", "lookback_days": 90, "bars": [_BAR]})
            with mock.patch.object(k, "_kalshi_get", side_effect=ConnectionError("down")):
                with self.assertRaises(ConnectionError):
                    k.fetch_prob_bars("S", "M", lookback_days=90)

    def test_polymarket_network_failure_does_not_serve_old_snapshot(self):
        from atlengine import market_data_polymarket as pm
        with _Cwd():
            _gz("polymarket_cache/tok.json.gz",
                {"fetched": "2001-01-01", "lookback_days": 90, "bars": [_BAR]})
            with mock.patch.object(pm, "_get", side_effect=ConnectionError("down")):
                with self.assertRaises(ConnectionError):
                    pm.fetch_prob_bars("tok", lookback_days=90)

    def test_fred_network_failure_does_not_serve_old_snapshot(self):
        import requests
        from atlengine import market_data_fred as fred
        with _Cwd():
            _gz("fred_cache/VIXCLS.json.gz",
                {"fetched": "2001-01-01", "start_iso": "2000-01-01", "obs": [{"time": 0, "value": 1.0}]})
            with mock.patch.object(fred, "_fred_key", return_value="k"), \
                 mock.patch.object(fred.requests, "get",
                                   side_effect=requests.ConnectionError("down")):
                with self.assertRaises(ConnectionError):
                    fred.fetch_series("VIXCLS", lookback_days=30)

    def test_av_network_failure_does_not_serve_old_snapshot(self):
        import requests
        from atlengine import market_data_av as av
        with _Cwd():
            _gz("av_cache/AAA.json.gz", {"fetched_ts": 0, "events": []})
            with mock.patch.object(av, "_av_key", return_value="k"), \
                 mock.patch.object(av.requests, "get",
                                   side_effect=requests.ConnectionError("down")):
                with self.assertRaises(ConnectionError):
                    av.fetch_earnings("AAA")

    def test_offline_short_snapshot_raises(self):
        from atlengine import market_data_kalshi as k, market_data_polymarket as pm
        with _Cwd():
            _gz("kalshi_cache/S__M.json.gz",
                {"fetched": "2001-01-01", "lookback_days": 30, "bars": [_BAR]})
            _gz("polymarket_cache/tok.json.gz",
                {"fetched": "2001-01-01", "lookback_days": 30, "bars": [_BAR]})
            with self.assertRaises(LookupError):
                k.fetch_prob_bars("S", "M", lookback_days=400, offline=True)
            with self.assertRaises(LookupError):
                pm.fetch_prob_bars("tok", lookback_days=400, offline=True)

    def test_offline_without_cache_never_touches_network(self):
        from atlengine import market_data_kalshi as k, market_data_fred as fred
        with _Cwd(), \
             mock.patch.object(k, "_kalshi_get", side_effect=AssertionError("network")), \
             mock.patch.object(fred.requests, "get", side_effect=AssertionError("network")):
            with self.assertRaises(LookupError):
                k.fetch_prob_bars("S", "M", offline=True)
            with self.assertRaises(LookupError):
                fred.fetch_series("VIXCLS", offline=True)

    def test_av_batch_marks_snapshots_served_past_ttl(self):
        from atlengine import market_data_av as av
        with _Cwd():
            _gz("av_cache/AAA.json.gz", {"fetched_ts": 0, "events": []})
            out = av.fetch_earnings_batch(["AAA"], max_requests=0, verbose=False)
            self.assertEqual(out["events"]["AAA"], [])
            self.assertIn("AAA", out["stale"])


# ------------------------------------------------------------- SUE gate --

class SueGateCoverageTest(unittest.TestCase):
    DAY = 86_400_000

    def test_cache_older_than_gate_window_is_na(self):
        """The cache was fetched at F. For a trade 20 days later the 1..10-day
        window holds reports the cache never saw: unknown, not a miss."""
        from atlengine.gates import GateBook
        f_ms = 1_700_000_000_000
        events = [{"time": f_ms - 90 * self.DAY, "surprise_pct": 12.0}]
        gb = GateBook(sue_events={"A": events}, sue_asof={"A": f_ms},
                      sue_cfg={"driftMin": 1, "driftMax": 10})
        self.assertEqual(gb._sue("A", f_ms + 20 * self.DAY)[0], "na")
        # Window fully inside what the cache saw: a real "fail".
        self.assertEqual(gb._sue("A", f_ms + self.DAY // 2)[0], "fail")


# ------------------------------------------------- Polymarket volume legs --

def _walk(seed, n=250):
    import random
    r = random.Random(seed)
    cl = [100.0]
    for _ in range(n):
        cl.append(cl[-1] * (1 + r.gauss(0.0005, 0.02)))
    return [{"time": i * 86_400_000, "open": c, "high": c * 1.01, "low": c * 0.99,
             "close": c, "volume": 1e6} for i, c in enumerate(cl)]


class PolymarketVolumeLegTest(unittest.TestCase):
    def test_volume_leg_index_matches_scorer_output(self):
        """The bypass map must point at the leg the scorer actually emits as
        its volume leg (strategies.json lists legs in a different order)."""
        from atlengine import indicators as ind
        from atlengine.market_data_polymarket import VOLUME_LEG_INDEX
        for strat, idx in VOLUME_LEG_INDEX.items():
            th = ind.spec_defaults(strat)
            names = None
            for seed in range(400):
                res = ind.score_ticker("X", _walk(seed), strat, th)
                if res:
                    names = [l["name"] for l in res[0]["legs"]]
                    break
            self.assertIsNotNone(names, strat)
            self.assertEqual(names[idx], "Volume Spike", strat)

    def test_loader_bypasses_volume_legs(self):
        from atlengine import market_data_polymarket as pm, data_local
        from atlengine.indicators import resolve_thresholds
        cfg = {"watchlist": ["slug"], "strategy": {"thresholds": {"bollinger": {"legMask": 0b0011}}}}
        with mock.patch.object(pm, "resolve_slug_to_token", return_value=("tok", {})), \
             mock.patch.object(pm, "fetch_prob_bars", return_value=[_BAR]), \
             mock.patch.object(data_local, "fetch_yahoo", return_value=[_BAR]):
            pm.load_bars_polymarket(cfg, verbose=False)
        # unset mask -> every leg but volume must pass; volume bypassed
        self.assertEqual(resolve_thresholds(cfg, "vwap")["legMask"], 0b1011)
        # an explicit mask keeps its legs; it never required volume here
        self.assertEqual(resolve_thresholds(cfg, "bollinger")["legMask"], 0b0011)


# ----------------------------------------------------- split list refresh --

class SplitListRefreshTest(unittest.TestCase):
    def test_bars_newer_than_split_record_are_refetched(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location(
            "fetch_splits_mod", os.path.join(os.path.dirname(__file__), "..",
                                             "scripts", "fetch_splits.py"))
        fs = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(fs)
        tmp = tempfile.mkdtemp(prefix="splits_")
        try:
            bars = os.path.join(tmp, "yahoo_long")
            os.makedirs(bars)
            for sym in ("OLD", "NEW"):
                open(os.path.join(bars, sym + ".csv.gz"), "w").close()
            out = os.path.join(tmp, "splits.json.gz")
            with gzip.open(out, "wt") as f:
                json.dump({"OLD": [], "NEW": [], "_fetched": {"OLD": 2e9, "NEW": 1.0}}, f)
            fs.BARS, fs.OUT = bars, out
            got = {"NEW": [{"date": 1, "ratio": 2.0}]}
            with mock.patch.object(fs, "fetch_splits", side_effect=lambda s: got[s]), \
                 mock.patch.object(fs.time, "sleep"), \
                 mock.patch("sys.argv", ["fetch_splits.py"]):
                fs.main()
            with gzip.open(out, "rt") as f:
                store = json.load(f)
            self.assertEqual(store["NEW"], got["NEW"])   # bars newer -> refetched
            self.assertEqual(store["OLD"], [])            # bars older -> kept

            from atlengine.alpha import panel as panel_mod
            with mock.patch.object(panel_mod, "DATA", tmp):
                splits = Panel._load_splits()
            self.assertEqual(set(splits), {"NEW"})
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
