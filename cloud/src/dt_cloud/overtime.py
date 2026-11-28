"""The cross-scan **over-time index** — one path's `(b, o)` at every scan, laid
out so the size-over-time chart reads a whole line in one contiguous range
instead of one point read per scan generation (specs/done/obs-axis-indexing.md
Phase 1).

The SCD-2 interval consolidation is **pyrmts' gaps-and-islands kernel**
(`pyrmts.intervals.islands_sql`, the SQL `pyrmts_engine`'s multiscan backend
runs), copied straight from DuckDB to the parquet, out-of-core: no per-scan
`scan_digest` (a pure-Python hash, ~3 min a 19M-row shard, that nothing here
reads) and no Arrow round trip. cw supplies only the glue:
roll each scan's `path` sort to `(depth, path)` totals of its dir rows (owner
slices summed away — over-time is `(path)`-granular; object rows, present since
the path store, are not series) plus a depth-0 fleet-root row, and hand
the per-scan shards to pyrmts keyed as a `Pyramid(binCol='depth', dims=[path],
metrics=count(b,o))` — which yields exactly `(depth, path, b, o, __scan_lo,
__scan_hi)`. Interval bounds index the ordered scan list; storage is ~static
(real cw churn ~0.02 %/scan) so the whole history is ~one path-index's size, and
a path's line is 1–2 rows — the diff-index (Phase 2) reads the same runs.

Rows sorted `(depth, path, __scan_lo)` — a path's intervals contiguous, RG-pruned
by `path`. The ordered scan list rides an `over-time.scans.json` sidecar (the
D1-footer read path rebuilds row-group stats but not KV metadata). A depth-0
fleet-root row (`path=''`) makes the whole-store series a point lookup.
"""
from __future__ import annotations

import json
import sys
from functools import partial
from pathlib import Path

import duckdb
from pyrmts import get_monoid
from pyrmts.intervals import islands_sql
from pyrmts.types import Dim, Metric, Pyramid

from .index import ROW_GROUP_SIZE, duckdb_codec

err = partial(print, file=sys.stderr)

OVER_TIME_VARIANT = "over-time"
OVER_TIME_FILE = "over-time.parquet"
#: Scans per sealed multi-scan group (capped so each build is bounded-memory +
#: parallelizable, and a path's line reads ⌈N/K⌉ groups rather than one giant
#: monolith; the ≤K-scan tip is served by `/api/series`'s per-scan fallback).
#: 16 ≈ 4 days at the 6h scan cadence (8 at the earlier 12h) (specs/done/obs-axis-indexing.md Phase 1).
OVER_TIME_GROUP_SIZE = 16
#: The ordered scan list rides a sidecar JSON the CFW reader fetches — the
#: D1-footer read path rebuilds row-group stats but not KV metadata, so the
#: reader needs this to map `__scan_lo`/`__scan_hi` back to scan ids.
OVER_TIME_SCANS = "over-time.scans.json"
SCAN_LO = "__scan_lo"
SCAN_HI = "__scan_hi"


class _NoStore:
    """The multiscan kernel never touches storage; a stub satisfies `Pyramid`."""

    def head(self, k): return None
    def get(self, k): return None
    def put(self, k, d): pass
    def delete(self, k): pass
    def list(self, p): return []


def over_time_pyramid() -> Pyramid:
    """cw's over-time shape as a pyrmts `Pyramid`: key `(depth, path)`, state
    `(b, o)`. `binCol` is just the first key column here (no event-time axis);
    the `count` monoid gives a single state column named after the metric, so a
    scan shard is exactly `(depth, path, b, o)`."""
    return Pyramid(
        storage=_NoStore(),
        keyTemplate="",
        binCol="depth",
        dims=[Dim("path", "string")],
        metrics=[Metric("b", "count"), Metric("o", "count")],
        tiers=[],
    )


#: The registered table a URL scan is read through (`_source`).
_URL_SRC = "__over_time_src"


def _source(con: "duckdb.DuckDBPyConnection", path_index: str) -> str:
    """The FROM expression for one scan's `path` sort: `read_parquet` for a
    local/mounted file; for a URL, `blobfs`'s streamed `pyarrow` dataset
    registered as ``_URL_SRC`` — any scheme `blobfs` resolves (`r2://` with its
    endpoint + profile, `gs://`, `s3://`), no DuckDB secret or extension."""
    from disk_tree import blobfs

    if not blobfs.is_url(path_index):
        return f"read_parquet('{path_index}')"
    con.register(_URL_SRC, blobfs.dataset(path_index))
    return _URL_SRC


def _roll_sql(con: "duckdb.DuckDBPyConnection", src: str) -> str:
    """One scan's `path` sort (``src``: `_source`'s FROM expression) →
    `(depth, path, b, o)` totals + a depth-0
    fleet-root row (sum of the buckets at depth 1). A store generation
    (`kind` on every row; specs/done/path-store.md §4.5) contributes its dir rows'
    `size` / `n_files`; a pre-store index (dir rows only, wire names) its
    `b` / `o` — the same rows in, the same intervals out, across the switch."""
    cols = {r[0] for r in con.execute(f"DESCRIBE SELECT * FROM {src} LIMIT 0").fetchall()}
    if "kind" in cols:
        b, o, where = "size", "n_files", " WHERE kind = 'dir'"
    else:
        b, o, where = "b", "o", ""
    return (
        f"WITH t AS (SELECT depth, path, sum({b})::BIGINT AS b, sum({o})::BIGINT AS o "
        f"FROM {src}{where} GROUP BY depth, path) "
        f"SELECT * FROM t UNION ALL SELECT 0, '', sum(b)::BIGINT, sum(o)::BIGINT FROM t WHERE depth = 1"
    )


def group_sources(
    scans: list[tuple[str, str]],
    work: Path,
    *,
    interval_store: str | None,
    mem: str,
    threads: int,
) -> list[tuple[str, str]]:
    """A group's `(scan, source)` pairs, in order: each scan's live per-scan sort, or for the retired ones, their
    directory totals reconstructed from the interval store (`_reconstruct`: one read for all of them).

    Per-scan D1 pointers deliberately survive retirement. Their files can be gone while the interval store still
    holds their exact rows.
    """
    from disk_tree.blobfs import exists

    live = {scan: path for scan, path in scans if exists(path)}
    retired = [(scan, path) for scan, path in scans if scan not in live]
    if retired and interval_store is None:
        raise FileNotFoundError(f"{retired[0][1]}: per-scan index is unavailable and no interval-store source is configured")
    built = _reconstruct([scan for scan, _ in retired], work, interval_store, mem=mem, threads=threads) if retired else {}
    return [(scan, live.get(scan) or built[scan]) for scan, _ in scans]


def _reconstruct(scans: list[str], work: Path, interval_store: str, *, mem: str, threads: int) -> dict[str, str]:
    """Each of ``scans``' directory totals `(depth, path, b, o)` as its own parquet under ``work``, from the interval
    store's current generation: its directory versions read once (base and runs: a version's rows across them are one,
    the smallest `vt`, as `interval_export.live_sql` reads them), then cut at each scan's time.

    Every row of a version shares its `kind`, `depth` and `vf`, so the directory and time filters go before the window,
    which then sees only the directory versions opened by the group's last scan and still open at its first, not the
    store's every object version once per scan."""
    from . import interval_export as ie
    from .blobstore import Store
    from .static_names import connect, q

    store = Store(interval_store)
    gen = ie.store_gen(store, None)
    prefix = f"interval-store/{gen}"
    stamps: dict[str, int] = {}
    runs: list[dict] = []
    for scan in scans:
        entry, runs = ie.scan_entry(store, prefix, scan)
        stamps[scan] = int(entry["ts"])
    first, last = min(stamps.values()), max(stamps.values())
    keys = [f"{prefix}/served/path.parquet", *(f"{prefix}/{r['key']}/served/path.parquet" for r in runs)]
    files = ie.local_files(store, keys, work / "interval-source")
    union = " UNION ALL ".join(
        f"SELECT depth, path, vf, vt, size, n_files FROM read_parquet({q(f)}) WHERE kind = 'dir' AND depth > 0 AND vf <= {last}"
        for f in files
    )
    out: dict[str, str] = {}
    with connect(threads, mem, work / "interval-spill") as con:
        con.execute(f"""CREATE TEMP TABLE __dirs AS SELECT * FROM (SELECT * FROM ({union})
            QUALIFY row_number() OVER (PARTITION BY depth, path, vf ORDER BY vt) = 1) WHERE vt > {first}""")
        versions = con.execute("SELECT count(*) FROM __dirs").fetchone()[0]
        for scan in scans:
            ts = stamps[scan]
            dst = work / "reconstructed" / scan / "path-index.parquet"
            dst.parent.mkdir(parents=True, exist_ok=True)
            con.execute(f"COPY (SELECT depth::INTEGER AS depth, path, size AS b, n_files AS o FROM __dirs "
                        f"WHERE vf <= {ts} AND {ts} < vt ORDER BY depth, path) TO {q(str(dst))} (FORMAT PARQUET, COMPRESSION ZSTD)")
            out[scan] = str(dst)
    err(f"over-time-groups: {len(scans)} retired scans' directory totals reconstructed from interval-store/{gen} "
        f"({versions:,} directory versions, one read)")
    return out


def _intervals_sql(scan_files: list[tuple[str, str]]) -> str:
    """The SCD-2 intervals `(depth, path, b, o, __scan_lo, __scan_hi)` over the
    ordered per-scan shards: `islands_sql` over their `UNION ALL`, each tagged
    with its index in the list (what `__scan_lo`/`__scan_hi` count)."""
    pyr = over_time_pyramid()
    key_cols = [pyr.binCol, *(d.name for d in pyr.dims)]
    state_cols = [c for m in pyr.metrics for c in get_monoid(m.monoid).state_columns(m.name)]
    union = "\nUNION ALL\n".join(
        f"SELECT CAST({j} AS BIGINT) AS __scan, * FROM read_parquet('{path}')"
        for j, (_, path) in enumerate(scan_files)
    )
    return islands_sql(union, key_cols, state_cols, scan_col="__scan")


def write_over_time_index(
    scans: list[tuple[str, str | Path]],
    out_dir: str | Path,
    *,
    mem: str = "8GB",
    threads: int = 8,
    tmp_dir: str | Path | None = None,
    con: "duckdb.DuckDBPyConnection | None" = None,
) -> dict:
    """Write `over-time.parquet` under ``out_dir`` from ``scans`` — an ordered
    ``(scan_id, path_index_parquet)`` list, **oldest first**. Rolls each scan to
    a narrow shard, then consolidates via pyrmts' out-of-core DuckDB kernel.

    Each path index is a local/mounted file or a URL (`gs://`, `r2://`,
    `s3://`), read in place through `blobfs` (`_source`). ``con``: a
    connection to reuse; else one is opened with ``mem``/``threads``. Returns
    ``{rows, paths, scans, intervals_per_path, file, scans_file}``."""
    if not scans:
        raise ValueError("write_over_time_index: no scans")
    ids = [s for s, _ in scans]
    if len(set(ids)) != len(ids):
        raise ValueError(f"write_over_time_index: duplicate scan id in {ids}")
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    out_path = out / OVER_TIME_FILE
    shards = out / ".shards"
    shards.mkdir(exist_ok=True)
    own = con is None
    if own:
        con = duckdb.connect()
        con.execute(f"SET memory_limit='{mem}'; SET threads={threads}")
        con.execute(f"SET temp_directory='{tmp_dir or out / '.duckdb-tmp'}'")
    try:
        scan_files: list[tuple[str, str]] = []
        for i, (sid, pi) in enumerate(scans):
            shard = shards / f"{i:04d}.parquet"
            src = _source(con, str(pi))
            try:
                con.execute(f"COPY ({_roll_sql(con, src)}) TO '{shard}' (FORMAT parquet)")
            finally:
                if src == _URL_SRC:
                    con.unregister(_URL_SRC)
            scan_files.append((sid, str(shard)))
        con.execute(
            f"COPY (SELECT * FROM ({_intervals_sql(scan_files)}) ORDER BY depth, path, {SCAN_LO}) "
            f"TO '{out_path}' (FORMAT parquet, {duckdb_codec()}, ROW_GROUP_SIZE {ROW_GROUP_SIZE})"
        )
        rows = con.execute(f"SELECT count(*) FROM read_parquet('{out_path}')").fetchone()[0]
        paths = con.execute(f"SELECT count(DISTINCT (depth, path)) FROM read_parquet('{out_path}')").fetchone()[0]
    finally:
        for sh in shards.glob("*.parquet"):
            sh.unlink()
        try:
            shards.rmdir()
        except OSError:
            pass
        if own:
            con.close()
    (out / OVER_TIME_SCANS).write_text(json.dumps(ids) + "\n")
    err(f"over-time: {rows:,} intervals over {len(ids)} scans / {paths:,} paths → {out_path}")
    return {
        "rows": int(rows),
        "paths": int(paths),
        "scans": ids,
        "intervals_per_path": (rows / paths) if paths else 0.0,
        "file": str(out_path),
        "scans_file": str(out / OVER_TIME_SCANS),
    }


def write_over_time_groups(
    scans: list[tuple[str, str | Path]],
    out_dir: str | Path,
    *,
    group_size: int = OVER_TIME_GROUP_SIZE,
    mem: str = "8GB",
    threads: int = 8,
    tmp_dir: str | Path | None = None,
    con: "duckdb.DuckDBPyConnection | None" = None,
) -> dict:
    """Partition ``scans`` (ordered, oldest first) into fixed groups of
    ``group_size`` and build one self-contained over-time MS per group under
    ``out_dir/<group's last scan id>/`` — each an independent, bounded-memory
    build (interval bounds are indices into *that group's* scan list). Each group
    is synced to D1 as its own `(last-scan-date, over-time)` pointer; the reader
    reads the groups covering a query window and stitches their series, with the
    unsealed ≤``group_size``-scan tip served by the per-scan fallback.

    Returns ``{group_size, groups: [{group, first, last, n, file, scans_file,
    rows, paths}, ...]}`` (a group whose scans are all sealed here)."""
    if group_size < 1:
        raise ValueError(f"write_over_time_groups: group_size must be >= 1, got {group_size}")
    out = Path(out_dir)
    own = con is None
    if own:
        con = duckdb.connect()
        con.execute(f"SET memory_limit='{mem}'; SET threads={threads}")
        con.execute(f"SET temp_directory='{tmp_dir or out / '.duckdb-tmp'}'")
    groups: list[dict] = []
    try:
        for i in range(0, len(scans), group_size):
            grp = scans[i : i + group_size]
            gid = grp[-1][0]  # the group's last scan id names its dir + D1 pointer
            summ = write_over_time_index(grp, out / gid, con=con)
            groups.append({
                "group": gid,
                "first": grp[0][0],
                "last": grp[-1][0],
                "n": len(grp),
                "file": summ["file"],
                "scans_file": summ["scans_file"],
                "rows": summ["rows"],
                "paths": summ["paths"],
            })
            err(f"over-time group {gid}: {len(grp)} scans, {summ['rows']:,} intervals")
    finally:
        if own:
            con.close()
    return {"group_size": group_size, "groups": groups}


# ── Sealed groups → the D1 routing manifest ────────────────────────────────
# The reader (`site/functions/_lib/overTime.ts`) lists `pyramid_multiscans`
# rows for dataset `over-time` and, per row, opens `(key, 'over-time')` from
# `index_schema` — so a group's manifest `key` is the same scan id its footer
# was synced under (`index-sync -v over-time … <gid>`): the group's LAST scan.
# pyrmts owns the table's DDL + row shape (`pyrmts_engine.multiscan_index`);
# the consumer writes rows over its own D1 HTTP path (`index_footer`).
MULTISCAN_DATASET = OVER_TIME_VARIANT
MULTISCAN_TIER = "over-time"
MULTISCAN_ENCODER = "interval"


def multiscan_dataset(store: str | None = None) -> str:
    """The manifest `dataset` of ``store``'s groups: ``over-time`` for the
    primary, ``<store>:over-time`` for a secondary store (specs/done/multi-store.md;
    the site's `overTimeDataset`). pyrmts owns `pyramid_multiscans`, whose
    ``(dataset, key)`` PK already keeps stores apart — no store column."""
    from .index_footer import PRIMARY_STORE, check_store

    s = check_store(store or PRIMARY_STORE)
    return MULTISCAN_DATASET if s == PRIMARY_STORE else f"{s}:{MULTISCAN_DATASET}"


def scan_ms(scan: str) -> int:
    """A scan id (`YYYY-MM-DD` or `YYYY-MM-DDTHHMM`, UTC) as epoch milliseconds —
    the manifest's period axis, which orders groups for the reader."""
    from datetime import datetime, timezone

    fmt = "%Y-%m-%dT%H%M" if "T" in scan else "%Y-%m-%d"
    return int(datetime.strptime(scan, fmt).replace(tzinfo=timezone.utc).timestamp() * 1000)


def sealed_groups(dates: list[str], group_size: int = OVER_TIME_GROUP_SIZE) -> list[list[str]]:
    """The full ``group_size`` runs of consecutive scans, oldest first; the
    ``< group_size`` tail is never a group (the per-scan fallback serves it).
    Fixed partitioning from the oldest scan, so a group's membership never
    changes once sealed — re-running only appends new groups."""
    if group_size < 1:
        raise ValueError(f"sealed_groups: group_size must be >= 1, got {group_size}")
    ds = sorted(set(dates))
    return [ds[i : i + group_size] for i in range(0, len(ds) - group_size + 1, group_size)]


def multiscan_row(scans: list[str], *, written_at_ms: int, store: str | None = None) -> dict:
    """The `pyramid_multiscans` row for one sealed group (mirrors
    `pyrmts_engine.multiscan_index.multiscan_d1_row`): `key` = the group's last
    scan id, `shard_dur` = the group size, period = first..last scan."""
    if not scans:
        raise ValueError("multiscan_row: no scans")
    return {
        "dataset": multiscan_dataset(store),
        "tier": MULTISCAN_TIER,
        "shard_dur": f"{len(scans)}scans",
        "period_start": scan_ms(scans[0]),
        "period_end": scan_ms(scans[-1]),
        "key": scans[-1],
        "scans": json.dumps(scans),
        "encoder": MULTISCAN_ENCODER,
        "digests": None,
        "written_at": written_at_ms,
    }


def manifest_sql(row: dict) -> str:
    """`INSERT OR REPLACE` for one manifest row — idempotent on the
    `(dataset, key)` primary key."""
    from .index_footer import _q

    cols = ["dataset", "tier", "shard_dur", "period_start", "period_end", "key", "scans", "encoder", "digests", "written_at"]
    vals = [str(row[c]) if isinstance(row[c], int) else _q(row[c]) for c in cols]
    return f"INSERT OR REPLACE INTO pyramid_multiscans ({', '.join(cols)}) VALUES ({', '.join(vals)});"


def synced_groups(db_id: str | None = None, store: str | None = None) -> set[str]:
    """The group keys already in the manifest (a complete group: footer synced,
    row written last)."""
    from .index_footer import _creds, _d1_query

    tok, acct = _creds()
    rows = _d1_query(f"SELECT key FROM pyramid_multiscans WHERE dataset = '{multiscan_dataset(store)}';", acct, tok, db_id)
    return {r["key"] for r in rows}


def sync_manifest(row: dict, db_id: str | None = None) -> None:
    """Write one group's manifest row (the table is pyrmts' DDL, created if
    absent). Called AFTER the group's footer is in `index_schema`: the row is
    what makes the reader open the group, so it is the last thing to land."""
    from pyrmts_engine.multiscan_index import multiscan_d1_ddl

    from .index_footer import _creds, _d1_query

    tok, acct = _creds()
    _d1_query(multiscan_d1_ddl(), acct, tok, db_id)
    _d1_query(manifest_sql(row), acct, tok, db_id)
