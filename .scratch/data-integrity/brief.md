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

**Reverse direction, fixed in round 2.** Bars refetched with
`fetch_history.py --force` after the split list was built. `splits.json.gz`
now carries `_fetched: {ticker: unix time}`; `fetch_splits.py` refetches any
ticker whose bars file is newer than its record, keeps known history when
Yahoo no longer serves a symbol, and leaves a failed fetch unstamped so the
next run retries it. `Panel._load_splits` skips the `_fetched` key. A store
written before this change has no times, so the first run refetches every
ticker once (about 800 Yahoo calls at 0.2 s). Test
`test_bars_newer_than_split_record_are_refetched` failed before.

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

## Lead 3 — other silent errors in the data layer: FIXED in round 2

One shared rule, `atlengine/_snapshot.py`, used by AV, FRED, Kalshi and
Polymarket:

1. **Failed fetch no longer serves an old snapshot.** It raises
   `StaleCacheError` (a `ConnectionError`, so callers that already degrade on
   `ConnectionError` — GateBook's FRED preload, the Kalshi/Polymarket loaders'
   per-slug error dicts, the AV batch — keep working and now record the
   failure). An AV throttle raises `RateLimited` even with a cache, so
   `backfill.run_once` stops instead of counting a stale read as a refresh.
   Tests: four `*_network_failure_does_not_serve_old_snapshot`.
2. **Offline mode checks coverage and never goes online.** `offline=True`
   raises `CacheCoverageError` (a `LookupError`) when nothing is cached or the
   snapshot is shorter than requested. Before, an empty cache sent an
   "offline" call to the network, which also let the AV batch spend past its
   budget. Tests: `test_offline_short_snapshot_raises`,
   `test_offline_without_cache_never_touches_network`.
3. **AV past-ttl snapshots are marked.** `fetch_earnings_batch` returns
   `"stale": {sym: fetched_ts}` for snapshots it served past `ttl_days` after
   the budget ran out, and prints the count. Test
   `test_av_batch_marks_snapshots_served_past_ttl`.
4. **SUE gate says `na`, not `fail`, past its cache.** GateBook keeps each
   ticker's cache time (`sue_asof`); if the cache predates the latest report
   date that could qualify (trade time − driftMin), the gate returns `na`.
   Filter mode drops `na` and `fail` alike, so only annotate-mode columns
   change. Test `test_cache_older_than_gate_window_is_na`.
5. **Polymarket volume legs bypassed automatically.** `load_bars_polymarket`
   calls `bypass_volume_legs(cfg)`: vwap and bollinger get a legMask that
   bypasses the volume leg (an unset mask becomes "every other leg must pass";
   a set mask loses its volume bit; a mask that needed only volume raises).
   The volume-leg index comes from the scorers' output, not `strategies.json`,
   which lists bollinger's legs in a different order; a test locks it against
   the scorers. Tests `test_volume_leg_index_matches_scorer_output`,
   `test_loader_bypasses_volume_legs`.
   **Not fixable without touching `indicators.py`:** consolidation's
   "Breakout + Volume" and pead's EVENT detector use volume inside a core leg;
   both still never fire on Polymarket bars. Noted in the module and config.
6. Polymarket resolved markets at >=12h granularity: documented, not a
   silent error. Unchanged.

Contract change: `tests/test_adapters.py` offline-replay tests now write
`lookback_days` into their snapshots; a snapshot without it is treated as
covering nothing.

## RobinhoodAgent

RobinhoodAgent runs its own vendored engine (`RobinhoodAgent/engine/rhengine`),
and its live path never builds `GateBook` or calls these adapters. Nothing
here changes its behaviour until someone syncs that copy. No open question
for Thomas from round 2.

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
- **Round 2:** SUE-gate annotate columns in any legacy backtest run with
  `external_gates.av_earnings_sue` on (`fail` → `na` where the cache was
  older than the window); prediction-market runs with vwap/bollinger forced
  (now able to emit). Research scripts that relied on a stale fallback now
  raise instead; rerun them with `offline=True` to replay on purpose.

## Verification

Round 1: `.venv/bin/python -m unittest discover tests` 428 OK, 6 skipped.
Round 2: 439 OK, 6 skipped (11 new tests, each failing before its fix);
`-s intraday/tests -t .` 40 OK. pytest is not installed in the venv; unittest
is the repo's runner. No network calls were made: the Polygon splits endpoint
shape (`results[].ticker/execution_date/split_from/split_to`, `next_url`) is
from Polygon's v3 docs and should be checked on the first real run.
