"""A compacted static-names generation checked against its predecessor (specs/compaction-verify.md, phase 3), and the
marker a predecessor's collection waits on (phase 1's `interval_compact_verify.gate`, over this prefix).

A compaction (`static_compact.fold_gen`) folds a generation's base and its newest manifest's runs into a new one. This
compares the two by statements of its own (none of the fold's SQL, `merge_shards`, `merge_catalogs` or `fold_drill`):

- **Roster and layout**: the successor's `scans.json` is the base's, its scans then each folded run scan's entry; its
  `ranges.json` the predecessor's; its own manifest (the folded one's key) lists its scans and no runs.
- **Versions** (`cintervals/`), per key range: the base's range file and every folded scan's `cdelta`, one row per
  `(depth, path, usr, vf)` with the smallest `vt` (`GROUP BY` + `arg_min`), against the successor's range file: rows,
  sum and xor of `hash(row)`, and the first `EXCEPT ALL` rows each way on a mismatch.
- **Suffix shards** (`sx/`): a tier's row is a key new to the stack (the base's every row; a run's opened within it, `vf`
  at or after its first scan) or restates a key an earlier tier holds open (a run's close: its `vt` set). The fold keeps
  the smallest `vt`, so the folded multiset's digest is the tiers' rows summed: `+h(r)` new, `h(r) − h(r with vt open)`
  restated (xor alike), rows counted when new. Per suffix prefix `p3`, against the successor's shards; then its
  `chist/` per `p3`, its shard plan (`shards.json`) and `sidecar.parquet` against the shards' rows and footers.
- **Name index** (`names/`, with anchored search): one row per successor version at depth ≥ 1, `s = '/' || lower(name)`.
- **Catalog**: the tiers' cells, the newest tier's row per `(q, bucket, vf)` (`arg_max` over the tier), against the
  successor's; the long members the tiers know (alias keys, long headers) against the successor's `members.parquet`, long
  headers and alias keys.
- **Drill roots** (`drill/{long,short}/roots/`): per member, what a reader assembles (each tier's rows under its
  canonical there, the tier's `aliases.parquet` or the member itself) as a digest `(n, Σ ROW_HASH, Σ hash(ROW_HASH, 'x'))`
  mod 2^64, the build's: summed over the tiers as the shards are (a row of a member first seen in the tier, in no earlier
  tier's alias keys, headers or roots, is new whatever its `vf`: its roots are its whole history), against the
  successor's roots under its aliases. Also the successor's recorded `digests-long.parquet` against them, and no root
  under a key no member reads. Rollups, `roots-measure/`, `state/` and `anchors/` are measurements made afresh, not
  folds: only the files `drill/meta.json` lists are checked to be there.

A part neither side has (an older generation's: no `chist/`, own manifest, `members.parquet`, `digests-long.parquet`,
tier aliases, anchored search) is recorded as null and skipped; anchored search on one side only fails.

The result is `static-names/<new>/compaction-verify.json` (`MARKER`). A compaction writes it beside the new generation's
files and publishes nothing when it fails (`append_runner.compact_store`'s `verify` hook, `static_compact.compactor`);
`verify-compaction` writes it for a compaction that already happened. A predecessor leaves the store only once its
successor's marker passes and names it (`interval_compact_verify.gate`: `store_gen_gc`, `generation_gc`)."""
from __future__ import annotations

import json
import shutil
import sys
from collections.abc import Callable, Iterable
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from threading import Lock
from time import monotonic

import pyarrow.parquet as pq
from click import Choice, IntRange, command, option

from . import append_runner as ar
from . import interval_compact_verify as icv
from . import static_names as sn
from . import tree_mem as tm
from .blobstore import Store, stage_files, store_url
from .static_compact import STAGE_MODES, _free, _same_disk
from .static_names import OPEN, err, q

PREFIX = sn.PREFIX
MARKER, REASON, M, DIFF_ROWS = icv.MARKER, icv.REASON, icv.M, icv.DIFF_ROWS
KINDS = ("long", "short")
#: A version (`cintervals/`, `cdelta/`), its key, and its row hash.
CIV = ("depth", "path", "usr", "vf", "vt", "size", "n_files")
CIV_KEY = ("depth", "path", "usr", "vf")
CIV_HASH = f"hash({', '.join(CIV)})"
#: A version's columns, typed alike whichever file they come from (the hashes compare across files).
CIV_SEL = "depth::INTEGER AS depth, path, usr, vf::BIGINT AS vf, vt::BIGINT AS vt, size::BIGINT AS size, n_files::BIGINT AS n_files"
#: A suffix-shard (or name-index) row with epoch-second stamps, and its hash (open: `vt` at `OPEN`).
SX_COLS = ("s, depth::INTEGER AS depth, path, usr, epoch(vf)::BIGINT AS vf, epoch(vt)::BIGINT AS vt, size::BIGINT AS size, "
           "n_files::BIGINT AS n_files")
#: A suffix's three-character prefix (`static_names.suffix_sql`'s `p3`).
P3 = "substring(s, 1, 3)"
SX_HASH = "hash(s, depth, path, usr, vf, vt, size, n_files)"
SX_HASH_OPEN = f"hash(s, depth, path, usr, vf, {OPEN}::BIGINT, size, n_files)"
#: A root's hash (`static_roots.ROW_HASH`, what `digests-long.parquet` sums), open, and the second hash of each.
ROOT_HASH = "hash(path, usr, vf, vt, size, n_files)"
ROOT_HASH_OPEN = f"hash(path, usr, vf, {OPEN}::BIGINT, size, n_files)"
DIGESTS = "drill/digests-long.parquet"


def m64(x: str) -> str:
    """SQL: `x` (an integer sum, maybe negative) mod 2^64, as `HUGEINT`."""
    return f"((({x})::HUGEINT % {M}::HUGEINT + {M}::HUGEINT) % {M}::HUGEINT)"


def plist(files: Iterable[Path | str]) -> str:
    return "[" + ", ".join(q(str(f)) for f in files) + "]"


def ms(con, rel: str, h: str) -> dict:
    """Relation `rel`'s multiset: rows, and the sum and xor of `h` (its row hash) mod 2^64."""
    n, s, x = con.execute(f"SELECT count(*), {m64(f'coalesce(sum({h}::HUGEINT), 0)')}, coalesce(bit_xor({h}), 0) FROM ({rel})").fetchone()
    return {"rows": int(n), "sum": icv.hx(int(s)), "xor": icv.hx(int(x))}


def diff_rows(con, a: str, b: str, order: str) -> dict:
    """The first `DIFF_ROWS` rows of `a` not in `b` (`missing`) and of `b` not in `a` (`extra`), as multisets."""
    out = {}
    for k, (x, y) in (("missing", (a, b)), ("extra", (b, a))):
        cur = con.execute(f"SELECT * FROM (({x}) EXCEPT ALL ({y})) ORDER BY {order} LIMIT {DIFF_ROWS}")
        names = [d[0] for d in cur.description]
        out[k] = [dict(zip(names, r)) for r in cur.fetchall()]
    return out


def empty(cols: str) -> str:
    """SQL: no rows, with columns `cols` (`name TYPE, …`)."""
    return "SELECT " + ", ".join(f"NULL::{c.split()[1]} AS {c.split()[0]}" for c in cols.split(", ")) + " WHERE false"


# ── The tiers ──────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class Tier:
    """One tier of the predecessor: its base (`first` None: every row is new to the stack) or a folded run (its dir under
    the generation; `first`: its first scan's stamp, epoch seconds)."""
    name: str
    root: Path
    first: int | None
    #: Where its suffix shards and drill roots are read: a copy on the work disk laid out as `root` (`stage_tiers`), else `root`.
    data: Path | None = None

    @property
    def src(self) -> Path:
        return self.data or self.root

    def files(self, rel: str) -> list[Path]:
        """A dir's parquet files, under `src` (`sx`, the only one read whole)."""
        d = self.src / rel
        return sorted(d.glob("*.parquet")) if d.is_dir() else []

    def file(self, rel: str) -> Path | None:
        return p if (p := self.root / rel).is_file() else None

    def drill_meta(self) -> dict | None:
        return json.loads(p.read_text()) if (p := self.root / "drill" / "meta.json").is_file() else None


def tiers_of(pred: Path, runs: list[dict]) -> list[Tier]:
    return [Tier("base", pred, None), *(Tier(r["key"], pred / r["key"], sn.scan_epoch(r["scans"][0])) for r in runs)]


#: Where `check` stages the predecessor's tiers, under its work dir.
STAGE_DIR = "verify-stage"
#: `stage_tiers`' `auto` headroom: the check writes little beside the copies (per-key sums, DuckDB's spill).
STAGE_HEADROOM = 0.25


def stage_tiers(tiers: list[Tier], pred: Path, dst: Path, *, source: str | None = None, mode: str = "auto",
                log: Callable[[str], None] = err) -> tuple[list[Tier], dict | None]:
    """`tiers` with what `check_sx` and `check_drill` read whole (their suffix shards and drill roots) copied from `source`
    (the predecessor's store URL; None: `pred` itself) to `dst`, laid out as `pred`, each tier's `data` there, and
    `{files, bytes}` staged. The same tiers, read in place, and None (logged why) when `mode` says not to (`static_compact`'s
    `STAGE_MODES`), `pred` is on the work disk already, (`auto`) the disk lacks room, or any file wasn't staged.

    A compaction's predecessor is the bucket's mount (`compact_store`'s `gen_dir`), where the fold stages its own reads
    (`static_compact.stage_roots`). Read there, cw's c005 → c006 check (2026-12-29: 23.0 B + 7.4 B successor roots, 9.3 B
    suffix rows a side) spent 9495 s in `drill` and 2364 s in `sx` on 48 vCPUs, ~7.5 core-µs a row, where local files
    take 445 core-ns (`tier_sums`, mgu: 1.5x the bare decode)."""
    if mode not in STAGE_MODES:
        raise ValueError(f"stage mode {mode!r}: one of {STAGE_MODES}")
    if mode == "off":
        return tiers, None
    dst.parent.mkdir(parents=True, exist_ok=True)
    if mode == "auto" and _same_disk(pred, dst.parent):
        log(f"verify stage: skipped, {pred} is on the work disk already")
        return tiers, None
    files = [p for tr in tiers for p in [*tr.files("sx"), *(f for k in KINDS for f in roots_files(tr.root, k, tr.drill_meta()))]]
    keys = {p.relative_to(pred).as_posix(): p.stat().st_size for p in files if p.is_file()}
    if not keys:
        return tiers, None
    need, free = sum(keys.values()), _free(dst.parent)
    gib = lambda n: f"{n / 2**30:,.1f} GiB"  # noqa: E731
    if mode == "auto" and free < need * (1 + STAGE_HEADROOM):
        log(f"verify stage: skipped, the work disk has {gib(free)} free, under {gib(need)} of shards and roots × {1 + STAGE_HEADROOM:g}; "
            f"read in place from {pred}")
        return tiers, None
    shutil.rmtree(dst, ignore_errors=True)
    try:
        doc = stage_files(source or str(pred), keys, dst, label="verify stage", log=log)
    except Exception as e:
        # a cache: whatever broke the copy, the predecessor is still readable in place
        shutil.rmtree(dst, ignore_errors=True)
        log(f"verify stage: failed ({type(e).__name__}: {e}); read in place from {pred}")
        return tiers, None
    if doc["failed"]:
        shutil.rmtree(dst, ignore_errors=True)
        log(f"verify stage: {len(doc['failed'])} of {len(keys)} files not staged; read in place from {pred}")
        return tiers, None
    log(f"verify stage: {doc['files']} files, {gib(doc['bytes'])} of shards and roots from {source or pred} → {dst} in {doc['s']}s "
        f"({doc['bytes'] / max(doc['s'], 0.1) / 1e9:.2f} GB/s; {gib(free)} free before)")
    return [replace(tr, data=dst / tr.root.relative_to(pred)) for tr in tiers], {"files": doc["files"], "bytes": doc["bytes"]}


# ── Roster and layout ──────────────────────────────────────────────────────


def roster(pred: Path, succ: Path, runs: list[dict]) -> tuple[dict, list[str]]:
    """The successor's `scans.json` against the base's: its scans as phase 1 compares them (`[id, ts]` in order), each
    entry whole, and the document's other keys."""
    base = json.loads((pred / "scans.json").read_text())
    got = json.loads((succ / "scans.json").read_text())
    doc = icv.roster(pred, got, runs)
    want = list(base["scans"])
    for r in runs:
        for sid in r["scans"]:
            p = pred / ar.run_key(sid, sid) / "scans.json"
            want.append(json.loads(p.read_text())["scans"][0] if p.is_file() else None)
    doc["entries_eq"] = want == got["scans"]
    doc["doc_eq"] = {k: v for k, v in base.items() if k != "scans"} == {k: v for k, v in got.items() if k != "scans"}
    failures = []
    if not doc["eq"]:
        f = doc["first"]
        at = lambda x: f"{x[0]} @ {x[1]}" if x else "none"  # noqa: E731
        failures.append(f"roster: scan {f['at']} differs: predecessor {at(f['pred'])}, successor {at(f['succ'])}")
    elif not doc["entries_eq"]:
        failures.append("roster: scans.json's entries aren't the base's and the runs'")
    if not doc["doc_eq"]:
        failures.append("roster: scans.json's other keys aren't the base's")
    return doc, failures


def layout(pred: Path, succ: Path, manifest: str) -> tuple[dict, dict, list[str]]:
    """`ranges.json` the predecessor's (`key_ranges`); the successor's own manifest (the folded one's key: scans appended
    to the successor since add newer ones) listing its scans and no runs (`eq` None: it has none, an older fold's)."""
    ranges_doc = json.loads((pred / "ranges.json").read_text())
    key_ranges = {"k": ranges_doc["k"], "eq": (succ / "ranges.json").is_file() and json.loads((succ / "ranges.json").read_text()) == ranges_doc}
    doc = json.loads((succ / manifest).read_text()) if (succ / manifest).is_file() else None
    ids = [s["id"] for s in json.loads((succ / "scans.json").read_text())["scans"]]
    man = {"key": manifest, "runs": None if doc is None else len(doc["runs"]), "eq": None if doc is None else not doc["runs"] and doc["scans"] == ids}
    failures = [] if key_ranges["eq"] else ["key ranges: the successor's ranges.json isn't the predecessor's"]
    if man["eq"] is False:
        failures.append(f"manifest: the successor's {manifest} " + ("lists runs" if doc["runs"] else "doesn't list its scans"))
    return key_ranges, man, failures


# ── Versions, per key range ────────────────────────────────────────────────


def check_range(con, pred: Path, succ: Path, days: list[str], i: int) -> dict:
    """Key range `i`: the predecessor's fold (the base's range file, every folded scan's `cdelta`) against the
    successor's range file."""
    name = f"r{i:04d}"
    cols = ", ".join(CIV)
    ins = [p for p in (pred / "cintervals" / f"{name}.parquet", *(pred / ar.run_key(d, d) / "cdelta" / f"{name}.parquet" for d in days)) if p.is_file()]
    nothing = empty("depth INTEGER, path VARCHAR, usr VARCHAR, vf BIGINT, vt BIGINT, size BIGINT, n_files BIGINT")
    union = " UNION ALL ".join(f"SELECT {CIV_SEL} FROM read_parquet({q(str(f))})" for f in ins) or nothing
    pack = ", ".join(f"{c} := {c}" for c in CIV)
    t = f"__scv_civ_{name}"
    con.execute(f"CREATE OR REPLACE TEMP TABLE {t} AS SELECT unnest(arg_min(struct_pack({pack}), vt)) FROM ({union}) GROUP BY {', '.join(CIV_KEY)}")
    mine = succ / "cintervals" / f"{name}.parquet"
    mine_sql = f"SELECT {CIV_SEL} FROM read_parquet({q(str(mine))})" if mine.is_file() else nothing
    a, b = ms(con, f"SELECT {cols} FROM {t}", CIV_HASH), ms(con, mine_sql, CIV_HASH)
    rec: dict = {"range": name, "pred": a, "succ": b, "eq": a == b, "failures": []}
    if a != b:
        rec["diff"] = diff_rows(con, f"SELECT {cols} FROM {t}", mine_sql, f"{', '.join(CIV_KEY)}, vt")
        rec["failures"].append(f"{name} cintervals: fold differs: predecessor {a['rows']:,} rows, successor {b['rows']:,}")
    con.execute(f"DROP TABLE {t}")
    return rec


# ── Suffix shards ──────────────────────────────────────────────────────────


def check_sx(con, tiers: list[Tier], succ: Path) -> tuple[dict, list[str]]:
    """The tiers' suffix rows, summed per `p3` (new or restated), against the successor's shards; its `chist/` per `p3`,
    shard plan and sidecar against them."""
    con.execute("CREATE OR REPLACE TEMP TABLE __scv_sxp (p3 VARCHAR, n HUGEINT, hs HUGEINT, hx UBIGINT)")
    for tr in tiers:
        files = tr.files("sx")
        if not files:
            continue
        rows = f"SELECT {SX_COLS} FROM read_parquet({plist(files)})"
        if tr.first is None:
            sel = f"SELECT {P3}, count(*), sum(h::HUGEINT), bit_xor(h) FROM (SELECT s, {SX_HASH} AS h FROM ({rows})) GROUP BY 1"
        else:
            new = f"vf >= {tr.first}"
            sel = f"""SELECT {P3}, count(*) FILTER (WHERE {new}), sum(CASE WHEN {new} THEN h::HUGEINT ELSE h::HUGEINT - ho::HUGEINT END),
                    bit_xor(CASE WHEN {new} THEN h ELSE xor(h, ho) END)
                FROM (SELECT s, vf, {SX_HASH} AS h, {SX_HASH_OPEN} AS ho FROM ({rows})) GROUP BY 1"""
        con.execute(f"INSERT INTO __scv_sxp {sel}")
    files = sorted((succ / "sx").glob("*.parquet"))
    cut = len(str(succ)) + 2
    src = (f"SELECT substring(filename, {cut}) AS f, s, {SX_HASH} AS h FROM (SELECT filename, {SX_COLS} FROM read_parquet({plist(files)}, filename=true))"
           if files else empty("f VARCHAR, s VARCHAR, h UBIGINT"))
    con.execute(f"""CREATE OR REPLACE TEMP TABLE __scv_sxs AS SELECT f, {P3} AS p3, count(*)::HUGEINT AS n, sum(h::HUGEINT) AS hs, bit_xor(h) AS hx,
            min(s) AS s_min, max(s) AS s_max FROM ({src}) GROUP BY f, p3""")
    chist = sorted((succ / "chist").glob("*.parquet"))
    hist = f"SELECT p3, n FROM read_parquet({plist(chist)})" if chist else empty("p3 VARCHAR, n BIGINT")
    con.execute(f"""CREATE OR REPLACE TEMP TABLE __scv_p3 AS
        WITH p AS (SELECT p3, sum(n) AS n, {m64('sum(hs)')} AS hs, bit_xor(hx) AS hx FROM __scv_sxp GROUP BY p3),
             s AS (SELECT p3, sum(n) AS n, {m64('sum(hs)')} AS hs, bit_xor(hx) AS hx FROM __scv_sxs GROUP BY p3),
             c AS (SELECT p3, sum(n)::HUGEINT AS n FROM ({hist}) GROUP BY p3)
        SELECT coalesce(p.p3, s.p3, c.p3) AS p3, coalesce(p.n, 0) AS pn, coalesce(s.n, 0) AS sn, coalesce(p.hs, 0) AS phs, coalesce(s.hs, 0) AS shs,
            coalesce(p.hx, 0) AS phx, coalesce(s.hx, 0) AS shx, coalesce(c.n, 0) AS cn
        FROM p FULL JOIN s ON s.p3 = p.p3 FULL JOIN c ON c.p3 = coalesce(p.p3, s.p3)""")
    tot = con.execute(f"""SELECT count(*), sum(pn), {m64('sum(phs)')}, bit_xor(phx), sum(sn), {m64('sum(shs)')}, bit_xor(shx),
            count(*) FILTER (WHERE pn <> sn OR phs <> shs OR phx <> shx), count(*) FILTER (WHERE cn <> sn) FROM __scv_p3""").fetchone()
    k, differ, hist_differ = int(tot[0]), int(tot[7] or 0), int(tot[8] or 0)
    side = lambda n, s, x: {"rows": int(n or 0), "sum": icv.hx(int(s or 0)), "xor": icv.hx(int(x or 0))}  # noqa: E731
    doc: dict = {"pred": side(*tot[1:4]), "succ": side(*tot[4:7]), "prefixes": k, "differ": differ}
    doc["eq"] = differ == 0
    failures = []
    if differ:
        first = con.execute(f"""SELECT p3, pn, sn FROM __scv_p3 WHERE pn <> sn OR phs <> shs OR phx <> shx ORDER BY p3 LIMIT {DIFF_ROWS}""").fetchall()
        doc["first"] = [{"p3": p, "pred": int(a), "succ": int(b)} for p, a, b in first]
        p, a, b = first[0]
        failures.append(f"sx: {differ:,} of {k:,} prefixes differ (first {p!r}: predecessor {int(a):,} rows, successor {int(b):,})")
    doc["chist"] = {"eq": hist_differ == 0, "differ": hist_differ} if chist else None  # None: a generation without one
    if chist and hist_differ:
        p, c, s = con.execute("SELECT p3, cn, sn FROM __scv_p3 WHERE cn <> sn ORDER BY p3 LIMIT 1").fetchone()
        failures.append(f"chist: {hist_differ:,} prefixes' rows aren't the shards' (first {p!r}: chist {int(c):,}, shards {int(s):,})")
    plan_doc, plan_failures = check_plan(con, succ, files)
    doc["plan"] = plan_doc
    side_doc, side_failures = check_sidecar(con, succ, files)
    doc["sidecar"] = side_doc
    for t in ("__scv_sxp", "__scv_p3"):
        con.execute(f"DROP TABLE {t}")
    return doc, failures + plan_failures + side_failures


def check_plan(con, succ: Path, files: list[Path]) -> tuple[dict, list[str]]:
    """Each shard file of `shards.json` there, holding only prefixes in its `[lo, hi)` and the rows the plan gives it."""
    plan = json.loads((succ / "shards.json").read_text())["shards"]
    want = {f"sx/s{s['i']:04d}.parquet": s for s in plan}
    have = {f.relative_to(succ).as_posix() for f in files}
    got = {f: (lo, hi, int(n)) for f, lo, hi, n in con.execute("SELECT f, min(p3), max(p3), sum(n) FROM __scv_sxs GROUP BY f").fetchall()}
    bad = []
    for f, s in sorted(want.items()):
        lo, hi, n = got.get(f, (None, None, 0))
        if f not in have or n != s["rows"] or (lo is not None and (lo < s["lo"] or (s["hi"] is not None and hi >= s["hi"]))):
            bad.append(f)
    extra = sorted(have - set(want))
    failures = []
    if bad:
        failures.append(f"shards: {len(bad):,} of {len(want):,} shard files aren't as shards.json plans them (first {bad[0]})")
    if extra:
        failures.append(f"shards: {len(extra):,} shard files shards.json doesn't plan (first {extra[0]})")
    return {"shards": len(want), "eq": not bad and not extra}, failures


def check_sidecar(con, succ: Path, files: list[Path]) -> tuple[dict, list[str]]:
    """`sidecar.parquet` per row group: its rows, offset and length the shard's footer's, every row group of every shard
    there once; per shard, its `s` range the rows'."""
    side = pq.read_table(succ / "sidecar.parquet").to_pylist()
    want: dict[tuple[str, int], tuple] = {}
    for f in files:
        md = pq.ParquetFile(f).metadata
        rel = f.relative_to(succ).as_posix()
        for g in range(md.num_row_groups):
            rg = md.row_group(g)
            starts = [rg.column(c).dictionary_page_offset or rg.column(c).data_page_offset for c in range(rg.num_columns)]
            ends = [st + rg.column(c).total_compressed_size for c, st in enumerate(starts)]
            want[(rel, g)] = (rg.num_rows, min(starts), max(ends) - min(starts))
    got = {(r["file"], r["rg"]): (r["rows"], r["offset"], r["length"]) for r in side}
    bad = sorted(k for k in set(want) | set(got) if want.get(k) != got.get(k))
    spans = {f: (lo, hi) for f, lo, hi in con.execute("SELECT f, min(s_min), max(s_max) FROM __scv_sxs GROUP BY f").fetchall()}
    by: dict[str, list] = {}
    for r in side:
        e = by.setdefault(r["file"], [r["s_min"], r["s_max"]])
        e[0], e[1] = min(e[0], r["s_min"]), max(e[1], r["s_max"])
    off = sorted(f for f, (lo, hi) in spans.items() if by.get(f) != [lo, hi])
    failures = []
    if bad:
        failures.append(f"sidecar: {len(bad):,} row groups aren't the shards' footers' (first {bad[0][0]} rg {bad[0][1]})")
    if off:
        failures.append(f"sidecar: {len(off):,} shards' s ranges aren't their rows' (first {off[0]})")
    return {"row_groups": len(want), "eq": not bad and not off}, failures


# ── Name index ─────────────────────────────────────────────────────────────


def check_names(con, succ: Path) -> tuple[dict, list[str]]:
    """`names/`'s rows against one row per successor version at depth ≥ 1, `s = '/' || lower(name)`."""
    civ = sorted((succ / "cintervals").glob("*.parquet"))
    names = sorted((succ / "names" / "sx").glob("*.parquet"))
    nothing = empty("s VARCHAR, depth INTEGER, path VARCHAR, usr VARCHAR, vf BIGINT, vt BIGINT, size BIGINT, n_files BIGINT")
    want = (f"""SELECT '/' || {sn.NAME} AS s, {CIV_SEL} FROM read_parquet({plist(civ)}) WHERE depth >= 1""" if civ else nothing)
    got = f"SELECT {SX_COLS} FROM read_parquet({plist(names)})" if names else nothing
    a, b = ms(con, want, SX_HASH), ms(con, got, SX_HASH)
    doc: dict = {"versions": a, "names": b, "eq": a == b}
    if a == b:
        return doc, []
    doc["diff"] = diff_rows(con, want, got, "s, path, usr, vf")
    return doc, [f"names: not the successor's versions: {a['rows']:,} rows expected, {b['rows']:,} found"]


# ── Catalog ────────────────────────────────────────────────────────────────


CELL = "q, bucket, vf, b, o"
CELL_HASH = f"hash({CELL})"


def headers_sql(path: Path, long: bool) -> str:
    """SQL: a catalog's members by their header rows, the long (≥ 3 characters) or the short."""
    return f"SELECT q FROM read_parquet({q(str(path))}) WHERE bucket = '' AND " + ("length(q) >= 3" if long else "length(q) <= 2")


def aliases_sql(path: Path) -> str:
    return f"SELECT q FROM read_parquet({q(str(path))})"


def keys_table(con, name: str, sources: list[str]) -> None:
    """Table `name (q)`: the distinct keys of `sources` (SQL selecting `q`)."""
    con.execute(f"CREATE OR REPLACE TEMP TABLE {name} AS SELECT DISTINCT q FROM ({' UNION ALL '.join(sources) or empty('q VARCHAR')})")


def check_catalog(con, tiers: list[Tier], succ: Path) -> tuple[dict, list[str]]:
    """The tiers' cells, the newest tier's row per `(q, bucket, vf)`, against the successor's; the long members the
    tiers know (table `__scv_members`, kept for the drill) against the successor's."""
    parts = [f"SELECT {CELL}, {i} AS t FROM read_parquet({q(str(f))})" for i, tr in enumerate(tiers) if (f := tr.file("catalog/cells.parquet"))]
    nothing = empty("q VARCHAR, bucket VARCHAR, vf BIGINT, b BIGINT, o BIGINT")
    pack = ", ".join(f"{c} := {c}" for c in CELL.split(", "))
    fold = (f"SELECT unnest(arg_max(struct_pack({pack}), t)) FROM ({' UNION ALL '.join(parts)}) GROUP BY q, bucket, vf" if parts else nothing)
    con.execute(f"CREATE OR REPLACE TEMP TABLE __scv_cells AS {fold}")
    cells = succ / "catalog" / "cells.parquet"
    mine = f"SELECT {CELL} FROM read_parquet({q(str(cells))})" if cells.is_file() else nothing
    a, b = ms(con, f"SELECT {CELL} FROM __scv_cells", CELL_HASH), ms(con, mine, CELL_HASH)
    doc: dict = {"cells": {"pred": a, "succ": b, "eq": a == b}}
    failures = []
    if a != b:
        doc["cells"]["diff"] = diff_rows(con, f"SELECT {CELL} FROM __scv_cells", mine, "q, bucket, vf")
        failures.append(f"catalog cells: fold differs: predecessor {a['rows']:,} rows, successor {b['rows']:,}")
    con.execute("DROP TABLE __scv_cells")
    keys_table(con, "__scv_members", [*(aliases_sql(f) for tr in tiers if (f := tr.file("drill/aliases.parquet"))),
                                      *(headers_sql(f, True) for tr in tiers if (f := tr.file("catalog/cells.parquet")))])
    doc["members"] = {"pred": con.execute("SELECT count(*) FROM __scv_members").fetchone()[0]}
    sources = {"catalog/members.parquet": succ / "catalog" / "members.parquet", "long headers": cells, "drill/aliases.parquet": succ / "drill" / "aliases.parquet"}
    for name, path in sources.items():
        if not path.is_file():
            doc["members"][name] = None
            continue
        keys_table(con, "__scv_got", [headers_sql(path, True) if name == "long headers" else aliases_sql(path)])
        n, gone, eg_gone, more, eg_more = con.execute("""SELECT (SELECT count(*) FROM __scv_got),
                (SELECT count(*) FROM (SELECT q FROM __scv_members EXCEPT SELECT q FROM __scv_got)),
                (SELECT min(q) FROM (SELECT q FROM __scv_members EXCEPT SELECT q FROM __scv_got)),
                (SELECT count(*) FROM (SELECT q FROM __scv_got EXCEPT SELECT q FROM __scv_members)),
                (SELECT min(q) FROM (SELECT q FROM __scv_got EXCEPT SELECT q FROM __scv_members))""").fetchone()
        doc["members"][name] = int(n)
        if gone or more:
            eg = f"{eg_gone!r} missing" if gone else f"{eg_more!r} extra"
            failures.append(f"members: the successor's {name} isn't the predecessor's long members: {gone:,} missing, {more:,} extra (e.g. {eg})")
        con.execute("DROP TABLE __scv_got")
    return doc, failures


# ── Drill roots ────────────────────────────────────────────────────────────


def roots_files(gen: Path, kind: str, meta: dict | None) -> list[Path]:
    """A generation's `kind` roots files: those its `drill/meta.json` lists (what readers open), else every one there."""
    if meta is not None and f"{kind}_roots" in meta:
        return [gen / "drill" / kind / "roots" / f"r{i:04d}.parquet" for i in range(meta[f"{kind}_roots"]["files"])]
    d = gen / "drill" / kind / "roots"
    return sorted(d.glob("*.parquet")) if d.is_dir() else []


def tier_sums(con, files: list[Path], first: int | None, into: str) -> None:
    """Table `into (q, n_new, a1, a2, n_old, b1, b2, c1, c2)`: per key, the roots new to the stack by their `vf` (count,
    hash sums) and the earlier ones (count, hash sums, and those of the same rows open); `first` None: every row new."""
    cols = "q VARCHAR, n_new HUGEINT, a1 HUGEINT, a2 HUGEINT, n_old HUGEINT, b1 HUGEINT, b2 HUGEINT, c1 HUGEINT, c2 HUGEINT"
    if not files:
        con.execute(f"CREATE OR REPLACE TEMP TABLE {into} ({cols})")
        return
    new = "true" if first is None else f"vf >= {first}"
    agg = ", ".join([
        f"count(*) FILTER (WHERE {new}) AS n_new", f"sum(h1::HUGEINT) FILTER (WHERE {new}) AS a1", f"sum(h2::HUGEINT) FILTER (WHERE {new}) AS a2",
        f"count(*) FILTER (WHERE NOT {new}) AS n_old", f"sum(h1::HUGEINT) FILTER (WHERE NOT {new}) AS b1",
        f"sum(h2::HUGEINT) FILTER (WHERE NOT {new}) AS b2", f"sum(o1::HUGEINT) FILTER (WHERE NOT {new}) AS c1",
        f"sum(o2::HUGEINT) FILTER (WHERE NOT {new}) AS c2"])
    opened = "0::UBIGINT AS o1, 0::UBIGINT AS o2" if first is None else f"{ROOT_HASH_OPEN} AS o1, hash({ROOT_HASH_OPEN}, 'x') AS o2"
    con.execute(f"""CREATE OR REPLACE TEMP TABLE {into} AS SELECT q, {agg} FROM (
            SELECT q, vf, {ROOT_HASH} AS h1, hash({ROOT_HASH}, 'x') AS h2, {opened} FROM read_parquet({plist(files)})) GROUP BY q""")


def check_drill(con, tiers: list[Tier], succ: Path, present: Callable[[str], bool]) -> tuple[dict, list[str]]:
    """Per kind, every member's roots as a reader assembles them, the predecessor's (its tiers summed) against the
    successor's; the successor's recorded digests against its roots; its listed drill files there. Reads the
    predecessor's long members from `__scv_members` (`check_catalog`)."""
    meta = json.loads((succ / "drill" / "meta.json").read_text()) if (succ / "drill" / "meta.json").is_file() else None
    if meta is None:
        return {"meta": None}, ["drill: the successor has no drill/meta.json"]
    doc: dict = {}
    failures: list[str] = []
    listed = [f"drill/{kind}/{sub}/r{i:04d}.parquet" for kind in KINDS for sub in ("roots", "rollups") for i in range(meta.get(f"{kind}_{sub}", {}).get("files", 0))]
    listed += [f"drill/{kind}-{sub}-index{x}.parquet" for kind in KINDS for sub in ("roots", "rollups") if f"{kind}_{sub}" in meta for x in ("", ".top")]
    missing = [r for r in listed if not present(r)]
    doc["files"] = {"listed": len(listed), "missing": len(missing)}
    if missing:
        failures.append(f"drill: {len(missing):,} files drill/meta.json lists are missing (first {missing[0]})")
    con.execute("CREATE OR REPLACE TEMP TABLE __scv_al (t INTEGER, q VARCHAR, canonical VARCHAR)")
    for i, tr in enumerate(tiers):
        if f := tr.file("drill/aliases.parquet"):
            con.execute(f"INSERT INTO __scv_al SELECT {i}, q, canonical FROM read_parquet({q(str(f))})")
    sal = succ / "drill" / "aliases.parquet"
    con.execute("CREATE OR REPLACE TEMP TABLE __scv_sal AS " + (f"SELECT q, canonical FROM read_parquet({q(str(sal))})" if sal.is_file()
                                                                 else empty("q VARCHAR, canonical VARCHAR")))
    for kind in KINDS:
        got, fails = check_kind(con, tiers, succ, kind, meta)
        doc[kind] = got
        failures += fails
    for t in ("__scv_al", "__scv_sal"):
        con.execute(f"DROP TABLE {t}")
    return doc, failures


def check_kind(con, tiers: list[Tier], succ: Path, kind: str, meta: dict) -> tuple[dict, list[str]]:
    """One kind's members: expected (the tiers' sums under each tier's canonical) against actual (the successor's)."""
    long = kind == "long"
    # Each tier's sums per key, its rows' new-or-restated split settled per key: a key in no earlier tier (its alias keys,
    # headers or roots) is a member first seen here, all of whose rows are new.
    con.execute("CREATE OR REPLACE TEMP TABLE __scv_a (t INTEGER, q VARCHAR, n HUGEINT, s1 HUGEINT, s2 HUGEINT)")
    con.execute("CREATE OR REPLACE TEMP TABLE __scv_known (q VARCHAR)")
    for i, tr in enumerate(tiers):
        tier_sums(con, roots_files(tr.src, kind, tr.drill_meta()), tr.first, "__scv_ti")
        con.execute(f"""INSERT INTO __scv_a SELECT {i}, x.q,
                coalesce(n_new, 0) + CASE WHEN k.q IS NULL THEN coalesce(n_old, 0) ELSE 0 END,
                coalesce(a1, 0) + coalesce(b1, 0) - CASE WHEN k.q IS NULL THEN 0 ELSE coalesce(c1, 0) END,
                coalesce(a2, 0) + coalesce(b2, 0) - CASE WHEN k.q IS NULL THEN 0 ELSE coalesce(c2, 0) END
            FROM __scv_ti AS x LEFT JOIN (SELECT DISTINCT q FROM __scv_known) AS k ON k.q = x.q""")
        keys = ["SELECT q FROM __scv_ti"]
        if long and (f := tr.file("drill/aliases.parquet")):
            keys.append(aliases_sql(f))
        if f := tr.file("catalog/cells.parquet"):
            keys.append(headers_sql(f, long))
        con.execute(f"INSERT INTO __scv_known {' UNION ALL '.join(keys)}")
        con.execute("DROP TABLE __scv_ti")
    tier_sums(con, roots_files(succ, kind, meta), None, "__scv_ti")
    con.execute("CREATE OR REPLACE TEMP TABLE __scv_sa AS SELECT q, n_new AS n, a1 AS s1, a2 AS s2 FROM __scv_ti")
    con.execute("DROP TABLE __scv_ti")
    # The members compared: the predecessor's and the successor's (long); every key either side holds (short).
    if long:
        keys_table(con, "__scv_u", ["SELECT q FROM __scv_members", "SELECT q FROM __scv_sal"])
        canon_i, canon_s = "coalesce(al.canonical, u.q)", "coalesce(sal.canonical, u.q)"
        join_i = "LEFT JOIN __scv_al AS al ON al.t = tt.t AND al.q = u.q"
        join_s = "LEFT JOIN __scv_sal AS sal ON sal.q = u.q"
    else:
        keys_table(con, "__scv_u", ["SELECT q FROM __scv_a", "SELECT q FROM __scv_sa"])
        canon_i = canon_s = "u.q"
        join_i = join_s = ""
    con.execute(f"""CREATE OR REPLACE TEMP TABLE __scv_cmp AS
        WITH e AS (SELECT u.q, sum(coalesce(a.n, 0)) AS n, {m64('sum(coalesce(a.s1, 0))')} AS h1, {m64('sum(coalesce(a.s2, 0))')} AS h2
                   FROM __scv_u AS u CROSS JOIN (SELECT range::INTEGER AS t FROM range({len(tiers)})) AS tt {join_i}
                   LEFT JOIN __scv_a AS a ON a.t = tt.t AND a.q = {canon_i} GROUP BY u.q),
             g AS (SELECT u.q, coalesce(s.n, 0) AS n, {m64('coalesce(s.s1, 0)')} AS h1, {m64('coalesce(s.s2, 0)')} AS h2
                   FROM __scv_u AS u {join_s} LEFT JOIN __scv_sa AS s ON s.q = {canon_s})
        SELECT e.q, e.n AS en, e.h1 AS eh1, e.h2 AS eh2, g.n AS gn, g.h1 AS gh1, g.h2 AS gh2 FROM e JOIN g USING (q)""")
    differs = "en <> gn OR eh1 <> gh1 OR eh2 <> gh2"
    members, differ = (int(v or 0) for v in con.execute(f"SELECT count(*), count(*) FILTER (WHERE {differs}) FROM __scv_cmp").fetchone())
    doc: dict = {"members": members, "differ": differ, "roots": int(con.execute("SELECT coalesce(sum(n), 0) FROM __scv_sa").fetchone()[0])}
    failures = []
    if differ:
        first = con.execute(f"SELECT q, en, eh1, eh2, gn, gh1, gh2 FROM __scv_cmp WHERE {differs} ORDER BY q LIMIT {DIFF_ROWS}").fetchall()
        doc["first"] = [{"q": r[0], "pred": [int(r[1]), icv.hx(int(r[2])), icv.hx(int(r[3]))], "succ": [int(r[4]), icv.hx(int(r[5])), icv.hx(int(r[6]))]}
                        for r in first]
        r = first[0]
        failures.append(f"drill {kind}: {differ:,} of {members:,} members' roots differ (first {r[0]!r}: predecessor {int(r[1]):,} roots, successor {int(r[4]):,})")
    orphans = con.execute(f"SELECT count(*), min(q) FROM __scv_sa WHERE q NOT IN (SELECT {canon_s} FROM __scv_u AS u {join_s})").fetchone()
    doc["orphans"] = int(orphans[0])
    if orphans[0]:
        failures.append(f"drill {kind}: roots under {int(orphans[0]):,} keys no member reads (first {orphans[1]!r})")
    if long:
        dig = succ / DIGESTS
        if dig.is_file():
            # a member with no roots may be recorded as zeros or left out
            n = con.execute(f"""SELECT count(*) FROM __scv_cmp AS c FULL JOIN read_parquet({q(str(dig))}) AS d ON d.q = c.q
                WHERE coalesce(c.gn, 0) <> coalesce(d.n, 0) OR coalesce(c.gh1, 0) <> coalesce(d.h1::HUGEINT, 0)
                    OR coalesce(c.gh2, 0) <> coalesce(d.h2::HUGEINT, 0)""").fetchone()[0]
            doc["digests"] = {"eq": n == 0, "differ": int(n)}
            if n:
                failures.append(f"drill long: {DIGESTS} isn't the roots' digests for {int(n):,} members")
        else:
            doc["digests"] = None
            # an older base may have none (built before them); a fold over a base that has them writes them
            if tiers[0].file(DIGESTS) is not None:
                failures.append(f"drill long: the successor has no {DIGESTS}, its predecessor's base has one")
    for t in ("__scv_a", "__scv_known", "__scv_sa", "__scv_u", "__scv_cmp"):
        con.execute(f"DROP TABLE {t}")
    return doc, failures


# ── The check over two generations ────────────────────────────────────────


def anchored(pred: Path, succ: Path, present: Callable[[str], bool]) -> tuple[str, list[str]]:
    """Whether each side has anchored search: the predecessor's base `anchors/meta.json`, the successor's and its `names/`."""
    p = (pred / "anchors" / "meta.json").is_file()
    s = present("anchors/meta.json")
    names = any((succ / "names" / "sx").glob("*.parquet")) if (succ / "names" / "sx").is_dir() else False
    if p and not (s and names):
        return "predecessor only", [f"anchored search: the predecessor's base has it, the successor lacks {'anchors/meta.json' if not s else 'names/'}"]
    if s and not p:
        return "successor only", ["anchored search: the successor has it, its predecessor's base doesn't (a compaction never adds it)"]
    return ("both" if p else "neither"), []


def check(pred: Path, succ: Path, work: Path, *, old: str, new: str, manifest: str, threads: int = 4, mem: str = "4GB", jobs: int = 1,
          present: Callable[[str], bool] | None = None, extra: dict | None = None, stage: str = "auto", source: str | None = None,
          log: Callable[[str], None] = err) -> dict:
    """Generation `new` (a dir `succ`) checked against `old` (`pred`: its base and the runs of its manifest `manifest`,
    generation-relative): roster and layout, every key range's versions (`jobs` at a time), the suffix shards, the name
    index, the catalog and the drill. The shards' and drill's reads of `pred` from a copy on the work disk (`stage_tiers`
    under `work`, `stage` its mode, `source` the predecessor's store URL; deleted after). `present(rel)`: whether the
    successor has a file (default: under `succ`). Returns the marker; writes nothing else."""
    from .image_sha import stamp

    t0 = monotonic()
    present = present or (lambda rel: (succ / rel).is_file())
    runs = json.loads((pred / manifest).read_text())["runs"]
    tiers = tiers_of(pred, runs)
    days = [s for r in runs for s in r["scans"]]
    con, _ = icv.connect(work, threads, mem)
    failures: list[str] = []
    times: dict[str, float] = {}

    def part(name: str, t: float) -> float:
        times[name] = round(monotonic() - t, 1)
        log(f"verify {old} → {new}: {name} in {times[name]}s")
        return monotonic()

    t = monotonic()
    roster_doc, f = roster(pred, succ, runs)
    failures += f
    key_ranges, man, f = layout(pred, succ, manifest)
    failures += f
    k = key_ranges["k"]
    lock, done = Lock(), [0]

    def one(cur, i: int) -> dict:
        got = check_range(cur, pred, succ, days, i)
        with lock:
            done[0] += 1
            if got["failures"] or done[0] == k:
                log(f"verify {old} → {new}: range {i + 1}/{k} " + ("ok" if not got["failures"] else f"FAILED ({got['failures'][0]})") + f" ({done[0]}/{k} done)")
        return got

    ranges = sn.each(con, one, list(range(k)), jobs)
    failures += [x for r in ranges for x in r["failures"]]
    t = part("versions", t)
    tiers, staged = stage_tiers(tiers, pred, work / STAGE_DIR, source=source, mode=stage, log=log)
    if staged is not None:
        t = part("stage", t)
    try:
        sx, f = check_sx(con, tiers, succ)
        failures += f
        t = part("sx", t)
        anchors, f = anchored(pred, succ, present)
        failures += f
        names = None
        if anchors in ("both", "successor only"):
            names, f = check_names(con, succ)
            failures += f
            t = part("names", t)
        catalog, f = check_catalog(con, tiers, succ)
        failures += f
        t = part("catalog", t)
        drill, f = check_drill(con, tiers, succ, present)
        failures += f
        part("drill", t)
    finally:
        con.close()
        if staged is not None:
            shutil.rmtree(work / STAGE_DIR, ignore_errors=True)
    doc = {"from": old, "gen": new, "manifest": manifest, "runs": [r["key"] for r in runs], "roster": roster_doc, "key_ranges": key_ranges,
           "own_manifest": man, "ranges": [{key: v for key, v in r.items() if key != "failures"} for r in ranges], "sx": sx,
           "anchored": anchors, "names": names, "catalog": catalog, "drill": drill, "staged": staged, "times": times, "failures": failures, "pass": not failures,
           **(extra or {}), "image": str(stamp()), "time": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), "s": round(monotonic() - t0, 1)}
    log(f"verify {old} → {new}: " + note(doc))
    return doc


def note(doc: dict) -> str:
    """A check's one line: what it covered, or its first failure."""
    if doc["pass"]:
        d = doc["drill"]
        return (f"pass: {len(doc['ranges'])} ranges, {doc['sx']['succ']['rows']:,} suffix rows, {doc['catalog']['cells']['succ']['rows']:,} cells, "
                f"{d['long']['members']:,} long + {d['short']['members']:,} short members' roots, {doc['roster']['succ']} scans in {doc['s']}s")
    more = len(doc["failures"]) - 1
    return f"FAILED: {doc['failures'][0]}" + (f" (+{more} more)" if more else "")


def compaction_hook(gen_dir: Path, out: Path, work: Path, *, gen: str, new: str, manifest: str, threads: int = 4, mem: str = "4GB",
                    jobs: int = 1, source: str | None = None, log: Callable[[str], None] = err) -> dict:
    """`append_runner.Compactor.verify` for the static store: `check` (the predecessor `gen_dir` staged from `source`, its
    store URL, as the fold's reads are), its marker written into the new generation (`out`, published with it),
    `{pass, note, failure}` back (`failure`: why nothing is published)."""
    doc = check(gen_dir, out, work, old=gen, new=new, manifest=manifest, threads=threads, mem=mem, jobs=jobs, source=source, log=log)
    icv.write(doc, out / MARKER)
    return {"pass": doc["pass"], "note": note(doc), "failure": None if doc["pass"] else f"{REASON}: {note(doc).removeprefix('FAILED: ')}"}


# ── verify-compaction: a compaction that already happened ─────────────────


#: What the check reads of each tier of the predecessor (the base's, and each folded run's under its key).
TIER_READS = ("sx/", "catalog/cells.parquet", "drill/meta.json", "drill/aliases.parquet", "drill/long/roots/", "drill/short/roots/")


def pred_reads(rel: str, manifest: str, runs: list[dict]) -> bool:
    """Whether the check reads predecessor file `rel` (generation-relative)."""
    if rel in ("scans.json", "ranges.json", manifest, ar.SUCCESSOR, "anchors/meta.json") or rel.startswith(("cintervals/", *TIER_READS)):
        return True
    if any(rel.startswith(f"{r['key']}/") and rel[len(r["key"]) + 1:].startswith(TIER_READS) for r in runs):
        return True
    return any(rel.startswith((f"{ar.run_key(d, d)}/cdelta/", f"{ar.run_key(d, d)}/scans.json")) for r in runs for d in r["scans"])


#: What the check reads of the successor (and its own manifest).
SUCC_READS = ("scans.json", "ranges.json", "cintervals/", "chist/", "sx/", "sidecar.parquet", "shards.json", "catalog/cells.parquet",
              "catalog/members.parquet", "drill/meta.json", "drill/aliases.parquet", DIGESTS, "drill/long/roots/", "drill/short/roots/", "names/sx/",
              "anchors/meta.json")


def local_gen(src: Store, prefix: str, listing: dict[str, int], dst: Path, keep: Callable[[str], bool], label: str) -> Path:
    """The generation at `prefix` of `src` as a local dir: in place when `src` is a dir (or a mount), else what `keep`
    takes of it fetched into `dst`."""
    if not src.url:
        return Path(src.root) / prefix if prefix else Path(src.root)
    icv._fetch(src, prefix, listing, [r for r in listing if keep(r)], dst, label)
    return dst


def verify_store(store: Store, new: str, work: Path, *, from_root: str | None = None, threads: int = 4, mem: str = "4GB", jobs: int = 1,
                 stage: str = "auto", log: Callable[[str], None] = err) -> dict:
    """`verify-compaction`: generation `new` of `store` against its predecessor (`compaction.json` `from`; with `from_root`,
    read from that root, laid out as the generation itself, after checking it is that generation: its manifest the record's,
    its runs and base scans the record's, its `successor.json`, if any, naming `new`). Each side read in place when its
    store is a dir or a mount, else what the check reads of it fetched into `work`; a predecessor read in place off the work
    disk has its shards and roots staged (`stage`: `check`'s). Writes the marker into `new`; never moves a pointer. Returns
    the marker."""
    new_prefix = f"{PREFIX}/{new}"
    if not store.exists(f"{new_prefix}/{ar.COMPACTION}"):
        raise SystemExit(f"{store.root}/{new_prefix}: no {ar.COMPACTION}: not a compacted generation")
    comp = store.read_json(f"{new_prefix}/{ar.COMPACTION}")
    old, manifest = comp["from"], comp["manifest"]
    src, old_prefix = (Store(store_url(from_root)), "") if from_root else (store, f"{PREFIX}/{old}")
    where = from_root or f"{store.root}/{old_prefix}"
    pred_list = icv.rel_listing(src, old_prefix)
    if "scans.json" not in pred_list:
        raise SystemExit(f"{where}: no scans.json: the predecessor {old} isn't there to verify {new} against")
    if manifest not in pred_list:
        raise SystemExit(f"{where}: no {manifest}, the manifest {new}'s {ar.COMPACTION} folded")
    for d in ("pred", "succ"):
        shutil.rmtree(work / d, ignore_errors=True)
    head = local_gen(src, old_prefix, pred_list, work / "pred", lambda r: r in ("scans.json", manifest, ar.SUCCESSOR), f"verify {old}: read")
    runs = json.loads((head / manifest).read_text())["runs"]
    base = len(json.loads((head / "scans.json").read_text())["scans"])
    nxt = json.loads((head / ar.SUCCESSOR).read_text())["gen"] if (head / ar.SUCCESSOR).is_file() else new
    if [r["key"] for r in runs] != comp["runs"] or base != comp["base_scans"] or nxt != new:
        raise SystemExit(f"{where}: not {old} as {new}'s {ar.COMPACTION} records it (its runs, base scans or successor differ)")
    pred = local_gen(src, old_prefix, pred_list, work / "pred", lambda r: pred_reads(r, manifest, runs), f"verify {old}: read")
    succ_list = icv.rel_listing(store, new_prefix)
    succ = local_gen(store, new_prefix, succ_list, work / "succ", lambda r: r == manifest or r.startswith(SUCC_READS), f"verify {new}: read")
    doc = check(pred, succ, work, old=old, new=new, manifest=manifest, threads=threads, mem=mem, jobs=jobs, present=lambda rel: rel in succ_list,
                extra={"from_root": from_root} if from_root else None, stage=stage, log=log)
    store.write_text(f"{new_prefix}/{MARKER}", json.dumps(doc, indent=1, default=str) + "\n")
    log(f"verify {old} → {new}: {note(doc)}; {store.root}/{new_prefix}/{MARKER}")
    return doc


@command("verify-compaction")
@option("-F", "--from-root", help="Read the predecessor from this root (a dir or URL laid out as the generation itself: `<root>/scans.json`, …) instead of `<store>/static-names/<from>/`: a predecessor copied to a hold")
@option("-g", "--gen", "new", required=True, help="The compacted generation (`<store>/static-names/GEN/`): its `compaction.json` names the predecessor")
@option("-j", "--jobs", default=1, type=IntRange(min=1), help="Key ranges checked at a time, on cursors of one DuckDB database (-p threads and -M memory shared)")
@option("-M", "--mem", default="4GB", help="Memory budget of the process tree (`tree_mem`): DuckDB gets what this process leaves")
@option("-o", "--out", "store_root", required=True, help="The store: a dir (or a bucket mount: read in place) or URL (where `static-names/` lives)")
@option("-p", "--threads", default=4, type=IntRange(min=1), help="DuckDB threads")
@option("-s", "--stage", default="auto", type=Choice(STAGE_MODES), help="Copy the predecessor's suffix shards and drill roots onto the work disk before reading them (auto: when it is read in place off another disk, a mount, and the disk has room)")
@option("-w", "--work", help="Local work dir (default: a temporary one, removed after): what the check reads of a URL store, and DuckDB's spill")
def verify_compaction_cmd(from_root, new, jobs, mem, stage, store_root, threads, work) -> None:
    """Check compacted static-names generation GEN against its predecessor (specs/compaction-verify.md, phase 3): the
    roster, every key range's versions, the suffix shards, the name index, the catalog and every member's drill roots;
    then `static-names/GEN/compaction-verify.json`, which a predecessor's collection waits on. Never moves a pointer.
    Prints the marker; exit 1 when it fails."""
    from .static_local import _check_gen, workdir

    _check_gen(new)
    with tm.watch(mem, f"verify-compaction {new}"), workdir(work) as w:
        doc = verify_store(Store(store_url(store_root)), new, w, from_root=from_root, threads=threads, mem=mem, jobs=jobs, stage=stage)
    print(json.dumps(doc, indent=1, default=str))
    if doc.get("pass") is False:
        sys.exit(1)
