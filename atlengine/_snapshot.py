"""
_snapshot.py — the one rule for the adapters' disk snapshots (AV, FRED,
Kalshi, Polymarket).

Until 2026-12-10 each adapter, on a failed fetch, quietly returned whatever
snapshot it had cached (possibly months old), and offline=True replayed any
snapshot even when it held less history than asked for, or went to the
network when nothing was cached. Both let a backtest or gate run on data it
never asked for, with nothing in the output to say so.

Now:
  - a failed fetch raises StaleCacheError (a ConnectionError, so callers
    that already degrade on ConnectionError keep doing so, and record it);
  - offline=True never touches the network, and raises CacheCoverageError
    when the cache is missing or covers less than the request.
Replaying an old snapshot is still possible — on purpose, with offline=True.
"""


class StaleCacheError(ConnectionError):
    """The fetch failed; a cached snapshot exists but was NOT served."""


class CacheCoverageError(LookupError):
    """offline=True, but no cached snapshot covers the request."""


def offline_blob(blob, covers, label):
    """The cached snapshot for an offline request, or raise."""
    if not blob:
        raise CacheCoverageError(f"{label}: offline and nothing cached")
    if not covers:
        raise CacheCoverageError(
            f"{label}: offline, but the snapshot (fetched {blob.get('fetched', '?')}) "
            "covers less history than requested")
    return blob


def fetch_failed(label, err, blob):
    """Raise for a failed fetch, naming the snapshot that was not served."""
    if blob:
        raise StaleCacheError(
            f"{label}: fetch failed ({err}); the cached snapshot "
            f"(fetched {blob.get('fetched', blob.get('fetched_ts', '?'))}) was not "
            "served. Pass offline=True to replay it on purpose.") from err
    raise ConnectionError(f"{label}: fetch failed: {err}") from err
