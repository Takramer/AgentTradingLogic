# Data integrity — two suspected bar-layer bugs (2026-12-10)

Branch `claude/data-integrity`, worktree `AgentTradingLogic-data`. Not pushed.
Test file for everything below: `tests/test_data_integrity.py` (6 tests).

## Lead 1 — adjusted prices cached forever: CONFIRMED, fixed

**Where.** `atlengine/market_data.py` Massive/Polygon cache. Each day's
whole-market file is fetched with `adjusted=true` and kept forever. Polygon's
adjustment covers splits only (not dividends), applied as of the fetch date.
A split executed after a file was fetched leaves that file on the old basis.
`fetch_bars_batch_massive` stitched files of different fetch dates into one
series with no re-basing.

**Evidence.** Fixture: ABC cached at $100 (fetched 12 days ago), 2:1 split 9
days ago, newer files at $50. Before the fix the engine returned
100, 100, ..., 50, 50 — a fake −50% session, with volume halving. The test
failed with `Items in the first set but not the second: 100.0`.

**Fix (adjust on read, one shared function).**
- `_massive_fetched_on(date)`: a day file's split basis = its mtime, as an ET date.
  The cache format is unchanged, so `massive_universe`, `pit_membership` and
  `backfill._massive_dollar_vol` keep parsing it.
- `_massive_splits(key, after, through)`: Polygon `/v3/reference/splits`,
  market-wide, paginated (`next_url`), cached per day in `massive_cache/_splits.json`.
  Raises on failure — without the list the basis is unknown.
- `fetch_bars_batch_massive` divides OHLC and multiplies volume by every split
  executed after that file's fetch date. Files fetched today skip the lookup.

**Tests.** `test_split_after_cache_date_is_applied_on_read` (fails before;
also checks a split from before the fetch is NOT applied twice),
`test_fresh_cache_needs_no_split_lookup`.

**Known ceilings** (ponytail notes in code):
- A copy that resets mtime makes a file look newer: under-adjusts (old
  behaviour), never over-adjusts. `cp -p` / `rsync -a` / tar keep mtime.
- A split executing on the fetch date itself is assumed already applied.
- Universe screens (`massive_universe`, `pit_membership`) still read raw
  files. Dollar volume is split-invariant; the median-close `$1` floor reads
  fetch-basis prices. Not fixed: for a point-in-time floor the right number
  is the price that traded then (unadjusted), which needs a separate decision.

## Lead 1b — mid-series holes in the same function: CONFIRMED, fixed

When a day failed to fetch (5/min rate limit), the loop skipped it and kept
going, so the series had silent gaps that ATR/returns read as one session.
Now the first failed day ends the history there (contiguous newest-first),
with a printed note. Test `test_failed_day_cuts_history_instead_of_leaving_a_hole`
failed before.

## Lead 1c — panel split basis: CONFIRMED in code, fixed one direction

`Panel.split_factor_after` (research stack) multiplies SEC share counts by
splits from `research_data/splits.json.gz` to match Yahoo's split-adjusted
`close` in `yahoo_long/`. The two files are fetched at different times. A
split dated after a ticker's last stored bar is not in that file's prices but
was applied anyway. Now ignored. Test `test_split_after_last_bar_is_not_applied`
failed before (8.0 vs 2.0).

**Not fixed:** the reverse — bars refetched with `fetch_history.py --force`
after the split list. `fetch_splits.py` only fills missing tickers, so a new
split is never added. A mtime-based refresh was tried and reverted: its
100-ticker checkpoints bump the store mtime and an interrupted run would then
skip stale tickers. Rule until fixed: rerun `fetch_splits.py` from an empty
list after any `--force` refresh. Noted in `panel.py`.

## Lead 2 — sort=asc, no pagination, shared 10k cap: RULED OUT

Both Alpaca fetchers (`fetch_bars`, limit 1000; `_fetch_bars_batch_alpaca`,
10k shared) raise `ConnectionError` when `next_page_token` is set (guard since
commit 575aea4). No other fetch in `atlengine/` has this shape;
`intraday/scripts/fetch_alpaca_bars.py` paginates properly. Tests
`AlpacaTruncationTest` (2) pass before and after — they now lock the guard.

Residual: `backtest.load_bars` (alpaca branch) catches per-ticker errors and
prints the skip list only when `verbose`. A truncated ticker drops out quietly
with `verbose=False`; SPY missing still raises. Daily runs use Massive, so
this path only runs for 1h/4h.

## Lead 3 — other silent errors in the data layer (listed, not fixed)

1. **Stale-cache fallback in every adapter.** AV, FRED, Kalshi, Polymarket
   `fetch_*` return the last snapshot on network failure or throttle, with no
   flag. A backtest or gate can run on weeks-old data and not say so.
2. **`offline=True` ignores coverage.** Kalshi/Polymarket/FRED replay any
   cached snapshot even when it is shorter than `lookback_days`.
3. **AV 25 requests/day.** `fetch_earnings_batch` serves caches past the 7-day
   TTL once the budget is spent. In `gates._sue`, a ticker with an old cache
   reads `fail` (no qualifying report) for dates after the cache was fetched,
   when the honest answer is `na`.
4. **Polymarket bars carry volume 0.** VOL legs score nonsense unless masked;
   `data_local` only comments on it. Should raise or auto-mask when
   `data_source` is polymarket. Prediction-market code was removed 2026-11-12
   per CLAUDE.md but these adapters are still in `atlengine/`.
5. **Polymarket resolved markets at >=12h granularity.** Documented, daily
   engine only; not a silent error.

## Which published results the fixes could change

Nothing was rerun; no performance numbers reported.
- **Massive fix:** every legacy-engine backtest on `data_source=massive` with a
  cache older than a split in its window — `atlengine.backtest`,
  `scripts/measure_pit_cost.py`, `scripts/cost_crossover.py`, and the
  figures they produced in `docs/AUDIT-2026-07-24.md` (§ around lines 1120 and
  1157). The legacy engine's numbers are already marked not re-established.
  Also the live scan (`scan.py`) once RobinhoodAgent's clone pulls this.
- **Contiguity fix:** only runs where a Massive day failed to fetch.
- **Panel guard:** RMX-B / RMX-C / RMX-Q cap weights and the issuance sleeve —
  only if a split fell between the `yahoo_long` and `splits.json.gz` fetches.
  The panel is not on this Mac, so this could not be checked. The panel
  fingerprint does not hash `splits`, so it would not flag the change.

## Verification

`.venv/bin/python -m unittest discover tests`: 428 run, OK, 6 skipped
(was 422 + the 6 new). `-s intraday/tests -t .`: 40 OK. pytest is not
installed in the venv; unittest is the repo's runner. The Polygon splits
endpoint was not called live (no secrets read); its shape
(`results[].ticker/execution_date/split_from/split_to`, `next_url`) is from
Polygon's v3 reference docs and should be checked on the first real run.
