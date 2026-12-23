"""The interval store on one machine (`dt-cloud interval-store build` / `add`): every stage of the staged (Batch) path,
in-process and in order, over a local work dir, for deployments small enough that one machine builds a generation and
appends a scan in minutes (a GitHub Actions job, a single VM). The stages are the staged path's own functions
(`interval_store`'s range build, fold, slices, cut; `interval_append`'s per-range append, run cut, publish and carries);
this module only chains them, and moves files between the store and the work dir (`blobstore`).

- **Store** (`-o`): a local dir or an fsspec URL (`r2://bucket[/prefix]`, `s3://…`, `gs://…`), the root the readers'
  `INDEX_R2` keys are relative to: a generation lives under `interval-store/<gen>/`, as the staged path lays it out.
- **Scans** (`-s`, `-L`): a root (dir or URL) and layout templates of the scans' `path` sorts under it (`{id}` the scan id,
  `{gen}` the store generation; a scan's newest wins), as a deployment profile's `layouts`.

`build` writes a base generation (never over one): `scans.json` (written last: the reader's liveness marker),
`ranges.json`, the range files (`pv/`, `rd/`, `pvl/`, `sv/`, `svt/`, `digest/`, `sv-digest/`: every scan's reconstruction
checked, or the build fails), and the served sorts (`served/<sort>.parquet` + `.groups.parquet` + `<sort>.json`, every
sort of `interval_store.SORTS`, dyadic segments; `served/stats.json`). A generation whose scans name no owner has no owner
axis: no `sv/`, `svt/`, `sv-digest/` or slice sorts, `"slices": false` in `scans.json` (measured from the versions,
`interval_store.owners_of`); its `add` appends `pvl` alone and refuses a scan naming owners (a new base is needed).

`add` appends every scan published after the generation's newest (base + runs), oldest first, each as a run
(`deltas/<id>/`: per key range `interval_append.append_range`'s deltas and its `ranges/r####.json`, the run's served sorts,
`meta.json`), publishes its manifest (`manifests/<id>.json`), then the binary counter's due carries
(`append_runner.merge_pending` with `interval_append.carry`; revisions `manifests/<id>.m<NNN>.json`). The open versions
are refolded from the base's range files and the newest manifest's runs' deltas (`open_state_sql`), so nothing beyond the
published generation is kept between invocations (the staged path keeps them in its scratch bucket, `state/<id>/`).

With a URL store, the generation is mirrored into the work dir first (but the base's served sorts and the range files
no append reads); afterwards the new files go up, data first, liveness markers (`meta.json`, then the base's
`scans.json`) next, manifests last, so no reader sees a manifest whose runs are incomplete. A run left unpublished by an
earlier, interrupted `add` is redone whole, and its stale keys on the store replaced.

When the compaction policy fires (`-C`: every 2^L scans under a level L, or `every:<N>d|s` / `geometric:<r>`; `-K`
forces one) `add` also compacts the base and every run into a new generation (`interval_compact`) and moves the
store's pointer (`interval-store/CURRENT.json`) to it; `add` appends to that pointer's generation by default. With `-J`
the compaction is a Batch job of its own instead (`interval_compact_job`: submitted, not waited on; `compact` is its
task), and `add` defers (exit `COMPACTING`, nothing appended) while a live one holds the compaction lease.

The served generation is what the site's interval reader opens (`site/functions/_lib/index.ts` `openInterval`, with
`PATH_STORE`, and `INTERVAL_STORE_GEN` or the pointer): `scans.json`, `served/`, `manifests/`, and each listed run's
`served/` under `INDEX_R2`.
"""
from __future__ import annotations

import json
import shutil
import sys
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from time import monotonic

from click import IntRange, command, option

from . import append_runner as ar
from . import heartbeat as hb
from . import interval_append as ia
from . import interval_compact as ic
from . import interval_compact_job as icj
from . import interval_churn as ich
from . import interval_level as ilv
from . import interval_store as ist
from . import static_names as sn
from . import tree_mem as tm
from .append_runner import LocalRunStore, latest_key, run_key, scans_of
from .blobstore import Store, mirror, upload_new
from . import static_local as sl
from .static_local import DiskPeak, GenStore, _check_gen, find_scans, rss_peak_gb, workdir
from .static_names import OPEN, err, q

PREFIX = ist.PREFIX
#: Key ranges: one machine, so a few (DuckDB parallelizes within each).
RANGES = 8
#: What `add` never reads from the base: its served sorts, the read versions (folded into `pvl/`), the digests.
UNREAD = ("served/", "rd/", "digest/", "sv-digest/", "attribution-digest/", "verify/")


def reads(rel: str) -> bool:
    """Whether `add` (and its compaction) mirror a generation's file `rel`: all but `UNREAD`, and the level sort's record
    (`interval_level.LEVEL_DOC`: a generation `backfill-level` gave the sort carries it into its runs and compaction)."""
    return rel == ilv.LEVEL_DOC or not rel.startswith(UNREAD)


def publish_order(keys: list[str]) -> list[str]:
    """The upload order: data files first, then liveness markers (a run's `meta.json`; the base's `scans.json`, which the
    reader opens the generation by), then the manifests (each lists runs that must be whole), in key order within each."""
    def rank(k: str) -> tuple:
        if k.split("/", 1)[0] == "manifests":
            return (3, k)
        if k == "scans.json":
            return (2, k)
        return (1 if k.rsplit("/", 1)[-1] == "meta.json" else 0, k)
    return sorted(keys, key=rank)


def publish_tier(key: str) -> int | None:
    """`blobstore.upload_new`'s tier of a key in `publish_order`: the data files go up together; a run's `meta.json`, the
    base's `scans.json` and each manifest alone, after everything before it."""
    if key == "scans.json" or key.split("/", 1)[0] == "manifests" or key.rsplit("/", 1)[-1] == "meta.json":
        return None
    return 0


# ── build: a base generation ───────────────────────────────────────────────


def attach_attribution(scans: dict, root: str, local: Path) -> dict:
    """`scans` (`find_scans`' doc) with each scan's `attribution.parquet` beside its `path` sort named in its entry
    (`interval_store.ATTRIBUTION_SRC`) where `root` has one — a URL root's copied into `local` beside the sort, as
    `find_scans` copies the sorts; a scan without one is uncovered."""
    src = Store(root)
    mount = Path(scans["mount"])
    for s in scans["scans"]:
        key = ist.attribution_src(s)
        if not src.exists(key):
            err(f"{s['id']}: no {key}: the attribution table doesn't cover the scan")
            continue
        if src.url and not (mount / key).is_file():
            src.get(key, mount / key)
        s[ist.ATTRIBUTION_SRC] = key
    return scans


def build_gen(scans: dict, mount: str, gen_dir: Path, work: Path, *, gen: str, k: int = RANGES, rg_rows: int = ist.SERVED_RG,
              threads: int = 4, mem: str = "4GB", jobs: int = 1, attribution: bool = False, level: bool = False) -> dict:
    """A base generation over `scans` (`find_scans`' doc; their files under `mount`) in `gen_dir`, every stage in turn
    (with `"generation": true` in its `scans.json` when some scan's sort carries the objects' `generation`):
    ranges → path and read versions (`build_range`, checked against every scan) → folded (`fold_range`) → their churn
    (`interval_churn.churn_gen`; `"churn": true` in `scans.json`) → owner slices
    (`build_slices_range`, checked) → slices with their path's total (`slice_totals_range`) → with `attribution`, the
    attribution table over the covered scans (`build_attribution_range`, checked; `"attribution": true`) → the served
    sorts (`cut`, dyadic segments over the scans' stamps; with `level`, the level sort too, `"level": true`) and their churn
    (`stats.json`). Returns a summary (rows, and per stage its seconds, peak work-disk GiB and peak RSS GiB so far). `mem`
    is the whole process tree's budget (`tree_mem`): the stages' DuckDB limit is what this process leaves (`stage_mem`),
    the cut's is planned under it (`cut_gen`'s `tree`)."""
    t0, times, peaks = monotonic(), {}, {}
    gen_dir.mkdir(parents=True, exist_ok=True)
    work.mkdir(parents=True, exist_ok=True)
    disk = DiskPeak(work)

    def done(stage: str, t: float) -> float:
        times[stage] = round(monotonic() - t, 1)
        peaks[stage] = {"disk_gb": disk.take(), "rss_gb": rss_peak_gb()}
        err(f"build {gen}: {stage} in {times[stage]}s (work disk peak {peaks[stage]['disk_gb']} GiB, RSS peak {peaks[stage]['rss_gb']} GiB)")
        hb.after(stage)
        return monotonic()

    tree = tm.Budget.measure(sn.mem_bytes(mem))
    con = sn.connect(threads, tm.stage_mem(tree, f"build {gen}"), work / "duckdb")
    doc = {k_: v for k_, v in scans.items() if k_ != "mount"}
    # The objects' native version, when the scans' sorts carry it (`path-index -G`): recorded only then.
    doc = ist.record_generation(doc, ist.generation_of(con, doc, mount))
    t = monotonic()
    ranges = sn.plan_ranges(doc, k, mount)
    (gen_dir / "ranges.json").write_text(json.dumps(ranges, indent=1) + "\n")
    bad, digests = [], []
    for r in ranges["ranges"]:
        d = ist.build_range(doc, ranges, r["i"], gen_dir, con, mount=mount)
        digests.append(d)
        bad += [(r["i"], s["id"]) for s in d["scans"] if not (s["eq"] and s["reads_eq"])]
        ist.fold_range(str(gen_dir), r["i"], gen_dir, con)
    t = done("versions", t)
    # Churn on the folded path versions: a rollup across the ranges (a directory's files sit in others).
    doc = ich.record_churn(doc)
    if level:
        doc = ilv.record_level(doc)
    ich.churn_gen(con, gen_dir, ranges["k"], ich.churn_from(doc["scans"])["ts"], work, jobs=jobs)
    t = done("churn", t)
    # The owner axis, from the versions: a generation whose scans name no owner builds no slices.
    doc["slices"] = ist.owners_of(digests)
    if doc["slices"]:
        for r in ranges["ranges"]:
            d = ist.build_slices_range(doc, ranges, r["i"], gen_dir, con, mount=mount)
            bad += [(r["i"], s["id"]) for s in d["scans"] if not s["eq"]]
            ist.slice_totals_range(str(gen_dir), r["i"], gen_dir, con)
        t = done("slices", t)
    if attribution:
        doc[ist.ATTRIBUTION] = True
        for r in ranges["ranges"]:
            d = ist.build_attribution_range(doc, ranges, r["i"], gen_dir, con, mount=mount)
            bad += [(r["i"], s["id"]) for s in d["scans"] if not s["eq"]]
        t = done(ist.ATTRIBUTION, t)
    if bad:
        raise RuntimeError(f"build {gen}: the versions don't reconstruct every scan: (range, scan) {bad}")
    sorts, stats = ist.cut_gen(con, gen_dir, doc, rg_rows=rg_rows, jobs=jobs, tree=tree)
    done("cut", t)
    (gen_dir / "scans.json").write_text(json.dumps(doc, indent=1) + "\n")
    disk.close()
    return {"gen": gen, "scans": len(doc["scans"]), "ranges": ranges["k"], "slices": doc["slices"], "versions": stats["versions"], "open": stats["open"], "sorts": sorts,
            "s": round(monotonic() - t0, 1), "stages": times, "peaks": peaks}


# ── add: scans appended as runs ────────────────────────────────────────────


def open_state_sql(root: str, runs: list[str], name: str, sliced: bool = True, generation: bool = False, attributed: bool = False,
                   churn: bool = False, pieces: list[str] | None = None) -> dict[str, str]:
    """Key range `name`'s open versions after the newest of `runs` (run dirs, the manifest's order), refolded: the base's
    (`interval_append.base_state_sql` over the range files under `root`) and every run's delta rows (opened versions and
    close records, `pvf` carried), one row per version (`IDENT`) with the smallest `vt`, those still open. What the staged
    path reads from `state/<prev>/`, as `STATE_SCHEMA` relations (`interval_append.tables(sliced, attributed)`; the
    attribution table's from the base and runs holding it). `pieces`: only a key sub-range's (`interval_append.read_pieces`)."""
    base = ia.base_state_sql(root, name, sliced, generation, attributed, churn, pieces)
    out = {}
    for t in ia.tables(sliced, attributed):
        cols = ist.qcols(ia.state_schema(t, generation, churn).names)
        files = [f"{r}/{t}/{name}.parquet" for r in runs]
        if t in ist.ATTRIBUTION_SUBS:
            files = [f for f in files if Path(f).exists()]
        parts = [f"SELECT {cols} FROM ({base[t]})", *(f"SELECT {cols} FROM {ia.read_pieces(f, pieces)}" for f in files)]
        if len(parts) == 1:
            out[t] = parts[0]
            continue
        ident = ", ".join(ia.IDENT[t])
        out[t] = f"""SELECT {cols} FROM (SELECT * FROM ({" UNION ALL ".join(parts)})
            QUALIFY row_number() OVER (PARTITION BY {ident} ORDER BY vt) = 1) WHERE vt = {OPEN}"""
    return out


def open_state_files(root: str, runs: list[str], name: str, sliced: bool = True, attributed: bool = False) -> list[str]:
    """The files `open_state_sql` reads (the base's range files, the runs' deltas): what a key range's sub-ranges are
    planned over."""
    deltas = [f"{r}/{t}/{name}.parquet" for t in ia.tables(sliced, attributed) for r in runs]
    return [*ia.base_state_files(root, name, sliced, attributed), *(f for f in deltas if Path(f).exists())]


def append_scan(con, gen_dir: Path, scan: dict, mount: str, work: Path, *, gen: str, rg_rows: int = ist.SERVED_RG,
                attributed: bool = False, tree: tm.Budget | None = None, budget: int | None = None) -> dict:
    """Scan `scan` appended to the generation in `gen_dir` (the base, its runs and manifests) as the run `deltas/<id>/`, and
    published (`manifests/<id>.json`): per key range `append_range` over the refolded open versions (`open_state_sql`),
    the run's served sorts (`cut_run`) and `meta.json`, then `publish_run`. `attributed`: the run carries the attribution
    table (`scan` covered when its entry names an `attribution.parquet`), as the staged chain's `prepare` pins it. `tree`:
    the process tree's budget the cut is planned under (`cut_run`). `budget`: each range's sub-ranges' estimated bytes
    (`interval_append.append_range`; None: each range whole)."""
    t0 = monotonic()
    disk = DiskPeak(work)
    d = scan["id"]
    store = LocalRunStore(gen_dir, work / "lease", gen)
    base = store.read_json("scans.json")
    sliced = ist.sliced(base)
    gen_col = ist.has_generation(base)
    churn = ich.has_churn(base)
    level = ilv.leveled(base, gen_dir)
    prev = latest_key(store.keys("manifests/"), before=d)
    runs = store.read_json(prev)["runs"] if prev else []
    have = scans_of(base, runs)
    if d <= have[-1]:
        raise SystemExit(f"{d}: not after the generation's newest scan {have[-1]}")
    if scan["ts"] <= max(x["ts"] for x in base["scans"]):
        raise SystemExit(f"{d}: its stamp {scan['ts']} is not past the generation's")
    rk = run_key(d, d)
    run = gen_dir / rk
    if run.exists():
        shutil.rmtree(run)  # an unpublished run (no manifest lists it): redo it whole
    run.mkdir(parents=True)
    pinned = {"bucket": base["bucket"], "scans": [scan], **({ist.ATTRIBUTION: True} if attributed else {}), **({ilv.LEVEL_FLAG: True} if level else {})}
    (run / "scans.json").write_text(json.dumps(pinned, indent=1) + "\n")
    ranges = store.read_json("ranges.json")
    roots = [str(gen_dir / r["key"]) for r in runs]
    count = ich.counts_at(ia.scan_entry(store.read_json, base, have[-1]), scan)
    with tm.phase("append ranges"):
        for r in ranges["ranges"]:
            name = f"r{r['i']:04d}"
            doc = ia.append_range(con, lambda pieces, name=name: open_state_sql(str(gen_dir), roots, name, sliced, gen_col, attributed, churn, pieces),
                                  scan, r, name, run, bucket=base["bucket"], mount=mount, sliced=sliced, generation=gen_col,
                                  check=[str(gen_dir), *roots], attributed=attributed, churn=churn, count=count,
                                  files=open_state_files(str(gen_dir), roots, name, sliced, attributed), budget=budget)
            doc["prev"] = have[-1]
            doc["check"]["runs"] = [x["key"] for x in runs]
            (run / "ranges").mkdir(exist_ok=True)
            (run / "ranges" / f"{name}.json").write_text(json.dumps(doc) + "\n")
    if churn:
        st = run / "state"
        with tm.phase("append churn"):
            ich.apply_run(con, run, st, ranges, int(scan["ts"]), run, open_rows=lambda name: f"SELECT * FROM read_parquet({q(str(st / 'pvl' / f'{name}.parquet'))})")
    shutil.rmtree(run / "state")
    t1 = monotonic()
    docs = ia.cut_run(con, str(run), run / "served", rg_rows=rg_rows, sliced=sliced, generation=gen_col, churn=churn, tree=tree, level=level)
    cut_s = round(monotonic() - t1, 1)
    with tm.phase("append check"):
        cut = ia.check_cut(con, str(run), run / "served", sliced=sliced, generation=gen_col, churn=churn, level=level)
    new = {"key": rk, "first": d, "last": d, "level": 0, "scans": [d]}
    meta = {**ia.run_meta(gen, new, {d: scan["ts"]}, docs, ia.run_attribution(pinned)), "cut_s": cut_s, "check": cut,
            "check_s": round(monotonic() - t1 - cut_s, 1)}
    (run / "meta.json").write_text(json.dumps(meta, indent=1) + "\n")
    manifest = ia.publish_run(store, d)
    # The scan's parity marker (`scan retire`'s gate), uploaded with the run's files.
    marker = ia.append_marker(gen, d, manifest, [json.loads((run / "ranges" / f"r{r['i']:04d}.json").read_text()) for r in ranges["ranges"]], cut)
    if marker is not None:
        (gen_dir / "verify").mkdir(exist_ok=True)
        (gen_dir / "verify" / f"{d}.json").write_text(json.dumps(marker) + "\n")
        err(f"add {d}: parity {'passed' if marker['pass'] else 'FAILED'} " + json.dumps({k: marker[k] for k in ("tables", "cut", "generation") if k in marker}))
    peak = {"disk_gb": disk.close(), "rss_gb": rss_peak_gb()}
    err(f"add {d}: published {len(manifest['runs'])} runs in {monotonic() - t0:.1f}s (work disk peak {peak['disk_gb']} GiB, RSS peak {peak['rss_gb']} GiB)")
    return {"scan": d, "rows": meta["rows"], "bytes": meta["bytes"], "runs": [r["key"] for r in manifest["runs"]], "s": round(monotonic() - t0, 1),
            "peak": peak}


def merge_due(gen_dir: Path, work: Path, *, gen: str, k: int, compact_level: int | None, rg_rows: int, threads: int, mem: str) -> dict:
    """The newest manifest's due carries (`append_runner.merge_pending` with `interval_append.carry`, over the generation
    dir), each published as a revision of it."""
    store = LocalRunStore(gen_dir, work / "lease", gen)
    base = store.read_json("scans.json")
    carry = ia.carry(gen, k, threads=threads, mem=mem, rg_rows=rg_rows, sliced=ist.sliced(base), generation=ist.has_generation(base),
                     churn=ich.has_churn(base), level=ilv.leveled(base, gen_dir))
    return ar.merge_pending(store, carry, gen_dir, tmp=work / "merge", max_level=compact_level, heartbeat_s=None)


# ── CLI ────────────────────────────────────────────────────────────────────


@command("build")
@option("-A", "--attribution", is_flag=True, help="Build the attribution table (specs/attr-interval-table.md) from each scan's `attribution.parquet` beside its `path` sort (a scan without one is uncovered)")
@option("-g", "--gen", required=True, help="The generation to write: `<store>/interval-store/GEN/` (never over an existing one)")
@option("-j", "--jobs", default=1, type=IntRange(min=1), help="Served sorts cut this many at a time, on cursors of one DuckDB database (-p threads and -M memory shared): each ends in a serial parquet writer. The output's bytes don't depend on it")
@option("-k", "--ranges", "k", default=RANGES, type=IntRange(min=1), help="Key ranges (each one DuckDB pass over every scan)")
@option("-l", "--level", is_flag=True, help="Cut the level sort too (`interval_level`, what `/api/diff/level` reads; `\"level\": true` in `scans.json`): the generation's appends and compactions carry it")
@option("-L", "--layout", "layouts", multiple=True, required=True, help="Key template of the scans' `path` sorts under -s (`{id}` the scan id, `{gen}` the store generation); repeat")
@option("-M", "--mem", default="4GB", help="Memory budget of the whole process tree (`tree_mem`): the stages' DuckDB gets what this process leaves, the cut's what its workers and Arrow buffers leave too; the peak is logged (exit 1 past it with $DT_TREE_MEM_ASSERT)")
@option("-o", "--out", "store_root", required=True, help="The store: a dir or URL (`r2://bucket[/prefix]`, `s3://…`, `gs://…`), the readers' INDEX_R2 root")
@option("-p", "--threads", default=4, type=IntRange(min=1), help="DuckDB threads")
@option("-r", "--rg-rows", default=ist.SERVED_RG, type=IntRange(min=1), help="Rows per served row group")
@option("-s", "--scans", "scans_root", required=True, help="Where the scans are: a dir or URL, the root of -L's keys")
@option("-t", "--through", help="Last scan id (inclusive; default: the newest)")
@option("-w", "--work", help="Local work dir (default: a temporary one, removed after)")
def build_cmd(attribution, gen, jobs, k, level, layouts, mem, store_root, threads, rg_rows, scans_root, through, work) -> None:
    """Build a base generation of the interval store on this machine, every stage in-process: the staged (Batch) path's
    stages over a local work dir, then the generation copied into the store (data first, `scans.json` last). Prints a
    JSON summary."""
    _check_gen(gen)
    store = Store(store_root)
    prefix = f"{PREFIX}/{gen}"
    if store.listing(prefix):
        raise SystemExit(f"{store.root}/{prefix}/ exists: a generation is never rewritten")
    with tm.watch(mem, f"build {gen}"), workdir(work) as w:
        scans = find_scans(scans_root, list(layouts), w / "scans", through=through)
        if not scans["scans"]:
            raise SystemExit(f"no scans under {scans_root} matching {list(layouts)}")
        if attribution:
            attach_attribution(scans, scans_root, w / "scans")
        gen_dir = w / "store" / prefix
        if gen_dir.exists():
            shutil.rmtree(gen_dir)
        summary = build_gen(scans, scans["mount"], gen_dir, w / "build", gen=gen, k=k, rg_rows=rg_rows, threads=threads, mem=mem, jobs=jobs,
                            attribution=attribution, level=level)
        summary["files"] = len(upload_new(store, gen_dir, prefix, {}, publish_order, tier=publish_tier))
    if ic.current(store) is None:
        ic.set_current(store, gen)  # the store's first generation: what unpinned readers and `add` follow
        summary["current"] = True
    print(json.dumps(summary, indent=1))


@command("add")
@option("-A", "--attribution", is_flag=True, help="Append each scan's `attribution.parquet` to the store's attribution table, opening it in a generation without one (specs/attr-interval-table.md); a generation that carries it continues it without -A")
@option("-B", "--sub-budget", help=ia.SUB_BUDGET_HELP)
@option("-C", "--compact", "--compact-level", "compact", type=ar.PolicyType(), default=str(ar.COMPACT_LEVEL), envvar=["INTERVAL_STORE_COMPACT", "INTERVAL_STORE_COMPACT_LEVEL"],
        show_envvar=True, help=ar.POLICY_HELP)
@option("-F", "--read-from", help="Read the generation from this copy of the store (a dir or URL, e.g. the R2 copy of a GCS store) instead of -o (refused when it lacks a file -o has); writes still go to -o")
@option("-g", "--gen", help="The base generation (`<store>/interval-store/GEN/`); default the store's current (`interval-store/CURRENT.json`, else its only generation, adopted). One compacted into a newer one is followed to it")
@option("-G", "--grace-s", default=ar.GRACE_S, type=IntRange(min=ar.MIN_GRACE_S), help=f"Keep a superseded manifest's runs, and a compacted generation, this many seconds (default {ar.GRACE_S}, at least {ar.MIN_GRACE_S})")
@option("-J", "--compact-job", help="A due compaction becomes a Batch job of its own (`interval_compact_job`), this JSON profile's: submitted after the appends and carries, never waited on (one per generation and newest manifest; `$DT_COMPACT_OUT` gets what was submitted). Its compaction lease, beside the store, holds later appends off until it publishes: meanwhile `add` exits 6 (COMPACTING) having appended nothing. Default: compacted here")
@option("-K", "--compact-now", is_flag=True, help="Compact into a new generation now (when the generation has runs), whatever the policy says")
@option("-j", "--jobs", default=1, type=IntRange(min=1), help="A due compaction's key ranges, then served sorts, folded this many at a time, on cursors of one DuckDB database (-p threads and -M memory shared): each ends in a serial parquet writer. The output's bytes don't depend on it")
@option("-L", "--layout", "layouts", multiple=True, required=True, help="Key template of the scans' `path` sorts under -s; repeat")
@option("-M", "--mem", default="4GB", help="Memory budget of the whole process tree (`tree_mem`), every phase: the append's DuckDB gets what this process and its Arrow buffers leave, each cut (a run's, a carry's, a compaction's) and fold what its workers and Arrow buffers leave too; the peak is logged (exit 1 past it with $DT_TREE_MEM_ASSERT)")
@option("-n", "--prune-dry-run", is_flag=True, help="Report the folded runs and compacted generations the prune would delete from the store; delete nothing")
@option("-N", "--no-merge", is_flag=True, help="Skip the due carries and compaction (a later `add` makes them)")
@option("-o", "--out", "store_root", required=True, help="The store: a dir or URL, the readers' INDEX_R2 root")
@option("-p", "--threads", default=4, type=IntRange(min=1), help="DuckDB threads")
@option("-r", "--rg-rows", default=ist.SERVED_RG, type=IntRange(min=1), help="Rows per served row group (the runs', and a compacted generation's)")
@option("-s", "--scans", "scans_root", required=True, help="Where the scans are: a dir or URL, the root of -L's keys")
@option("-t", "--through", help="Last scan id to append (inclusive; default: the newest)")
@option("-w", "--work", help="Local work dir (default: a temporary one, removed after); a URL store's generation is mirrored into it")
def add_cmd(attribution, sub_budget, compact, read_from, gen, grace_s, compact_job, compact_now, jobs, layouts, mem, prune_dry_run, no_merge, store_root,
            threads, rg_rows, scans_root, through, work) -> None:
    """Append every scan after the generation's newest (base + runs), oldest first, each as a run published by its
    manifest; then the binary counter's due carries. The generation's published files are never rewritten; new ones go
    to the store data first, `meta.json`s next, manifests last. Then the runs a carry folded are deleted from the store
    (`append_runner.prune_folded`, `-G` grace; a folded run keeps `interval_append.FOLDED_RETAIN`). When the compaction
    policy (`-C`) fires or `-K` forces it, the base and every run fold into a new generation (`interval_compact`), published, then pointed to
    (`successor.json`, `interval-store/CURRENT.json`); a compacted generation leaves the store `-G` s later. With `-J`,
    that compaction is submitted as a job of its own instead (`interval_compact_job.submit`; the summary's `compact`
    names it; exit 7, `NOT_SUBMITTED`, when the job couldn't be submitted, the scans appended all the same), and while a
    live compaction holds the generation's lease `add` exits 6 (`COMPACTING`) before appending (its holder to
    `$DT_BUSY_OUT`). Prints a JSON summary."""
    store = Store(store_root)
    if gen is not None:
        _check_gen(gen)
    gen = ic.resolve_gen(store, gen)
    prefix = f"{PREFIX}/{gen}"
    job = icj.load(compact_job) if compact_job else None
    if job is not None and (held := ar.compaction_holds(icj.lease(store_root), gen, datetime.now(timezone.utc), appends=True)):
        # a scan appended under the fold would supersede it (`compact_store`): deferred to the next `add`, onto its successor
        e = ar.Compacting(gen, held["holder"], held.get("since") or held["at"], held=held)
        err(f"add {gen}: {e}")
        ar.write_busy(e, {"region": job.region, "project": job.project})
        sys.exit(ar.COMPACTING)
    with tm.watch(mem, f"add {gen}"), workdir(work) as w:
        gen_dir = w / "store" / prefix
        with tm.phase("read"):
            got, before = sl.read_gen(store, read_from, prefix, gen_dir, reads, label=f"add {gen}: read")
        if f"{prefix}/scans.json" not in before:
            raise SystemExit(f"{store.root}/{prefix}/scans.json: no such generation")
        base = json.loads((gen_dir / "scans.json").read_text())
        lstore = LocalRunStore(gen_dir, w / "lease", gen)
        newest = latest_key(lstore.keys("manifests/"))
        have = scans_of(base, lstore.read_json(newest)["runs"] if newest else [])
        scans = find_scans(scans_root, list(layouts), w / "scans", start=have[-1], through=through)
        pending = [s for s in scans["scans"] if s["id"] > have[-1]]
        attributed = attribution or ia.lineage_attributed(base, lstore.read_json(newest) if newest else None)
        if attributed:
            attach_attribution({**scans, "scans": pending}, scans_root, w / "scans")
        # A pending scan's run dir on the store is an earlier, unpublished attempt: redone whole, its keys replaced.
        redo = tuple(f"{prefix}/{run_key(s['id'], s['id'])}/" for s in pending)
        stale = sorted(key for key in before if key.startswith(redo)) if redo else []
        before = {key: n for key, n in before.items() if not (redo and key.startswith(redo))}
        tree = tm.Budget.measure(sn.mem_bytes(mem))
        inputs = [str(f) for t in ia.tables(ist.sliced(base), False) for f in sorted((gen_dir / t).glob("r*.parquet"))]
        duck = ia.append_mem(tree, inputs, f"add {gen}")
        con = sn.connect(threads, duck, w / "duckdb")
        budget = ia.sub_budget(sub_budget, duck)
        if not ist.sliced(base):
            # No owner axis in the generation: a pending scan naming owners is refused before anything is appended.
            for s in pending:
                if ist.names_owners(con, sn._src(base["bucket"], s["src"], scans["mount"])):
                    raise SystemExit(ist.owners_refused(s["id"]))
        if not ist.has_generation(base):
            # Sorts that carry the objects' `generation` (`path-index -G`) into a generation without it: appended without.
            if late := [s["id"] for s in pending if s.get("version") == 2 and ist.source_has_generation(con, sn._src(base["bucket"], s["src"], scans["mount"]))]:
                err(f"{', '.join(late)}: the sorts carry `{ist.GENERATION}`, generation {gen} doesn't; appended without it "
                    "(`interval-store backfill-generation` folds it into a new generation that does)")
        with tm.phase("append"):
            added = [append_scan(con, gen_dir, s, scans["mount"], w, gen=gen, rg_rows=rg_rows, attributed=attributed, tree=tree, budget=budget)
                     for s in pending]
        # The append's database idle from here (the carries and the compaction open their own, each budget measured
        # with what this process then holds): its pages back first.
        con.close()
        k = lstore.read_json("ranges.json")["k"]
        with tm.phase("merge"):
            merged = None if no_merge or not pending else merge_due(gen_dir, w, gen=gen, k=k, compact_level=compact.carry_level, rg_rows=rg_rows,
                                                                    threads=threads, mem=mem)
        ours = {f"{prefix}/{p.relative_to(gen_dir).as_posix()}" for p in gen_dir.rglob("*") if p.is_file()}
        store.delete([key for key in stale if key not in ours])
        with tm.phase("upload"):
            uploaded = upload_new(store, gen_dir, prefix, before, publish_order, tier=publish_tier)
        prune = ar.prune_folded(GenStore(store, prefix), now=sl.now(), grace_s=grace_s, retain=ia.FOLDED_RETAIN, dry_run=prune_dry_run, log=err)
        if not prune_dry_run:
            ar.rm_local(gen_dir, prune["keys"])  # the mirror too: a later `add` over this work dir must not upload them again
        # Compaction runs whatever was pending: an interrupted one is redone by the next `add`.
        compacted = None
        why = None if no_merge else ar.forced(gen_dir) if compact_now else ar.due_in(gen_dir, compact)
        if why is not None and job is not None:
            manifest, _ = ar.newest_runs(gen_dir)
            compacted = icj.submit(job, store_root, gen, manifest or "base", why, policy=compact, force=compact_now, grace_s=grace_s, rg_rows=rg_rows)
            icj.write_out(compacted)
        elif why is not None:
            with tm.phase("compact"):
                compacted = ar.compact_store(store, ic.compactor(rg_rows), gen, gen_dir, w, policy=compact, why=why, threads=threads, mem=mem, jobs=jobs,
                                             reads=got)
        preds = ic.prune_predecessors(store, gen, now=sl.now(), grace_s=grace_s, dry_run=prune_dry_run)
    print(json.dumps({"gen": gen, "after": have[-1], "added": added, "merge": merged, "files": len(uploaded),
                      "prune": {k_: v for k_, v in prune.items() if k_ != "keys"}, "compact": compacted, "predecessors": preds}, indent=1))
    if job is not None and compacted is not None and compacted.get("error"):
        # appended and published: only the compaction's job is missing
        sys.exit(icj.NOT_SUBMITTED)


@command("compact")
@option("-C", "--compact", "--compact-level", "compact", type=ar.PolicyType(), default=str(ar.COMPACT_LEVEL), envvar=["INTERVAL_STORE_COMPACT", "INTERVAL_STORE_COMPACT_LEVEL"],
        show_envvar=True, help=ar.POLICY_HELP)
@option("-g", "--gen", help="The generation (`<store>/interval-store/GEN/`), followed to its newest successor; default the store's current")
@option("-G", "--grace-s", default=ar.GRACE_S, type=IntRange(min=ar.MIN_GRACE_S), help=f"Keep a compacted generation this many seconds (default {ar.GRACE_S}, at least {ar.MIN_GRACE_S})")
@option("-j", "--jobs", default=1, type=IntRange(min=1), help="Key ranges, then served sorts, folded this many at a time, on cursors of one DuckDB database (-p threads and -M memory shared): each ends in a serial parquet writer. The output's bytes don't depend on it")
@option("-K", "--compact-now", is_flag=True, help="Compact now (when the generation has runs), whatever the policy says")
@option("-M", "--mem", default="4GB", help="Memory budget of the whole process tree (`tree_mem`): the fold's DuckDB gets what this process, the cut's workers and the Arrow buffers leave")
@option("-o", "--out", "store_root", required=True, help="The store: a dir or URL, the readers' INDEX_R2 root")
@option("-p", "--threads", default=4, type=IntRange(min=1), help="DuckDB threads")
@option("-r", "--rg-rows", default=ist.SERVED_RG, type=IntRange(min=1), help="Rows per served row group (the compacted generation's)")
@option("-w", "--work", help="Local work dir (default: a temporary one, removed after); the generation is mirrored into it")
def compact_cmd(compact, gen, grace_s, jobs, compact_now, mem, store_root, threads, rg_rows, work) -> None:
    """The store's compaction alone, what `add -J` submits as a job of its own (`interval_compact_job`): the staged
    path's `append_runner.run_compaction` over this store. Holds the compaction lease beside the store
    (`<store>/interval-store/compacting.lease.json`, adopting the record `add -J` wrote for this job, `$DT_JOB_NAME`)
    from before the generation is read until the job ends; mirrors what the fold reads into -w; when the policy fires
    (or `-K`), folds the base and the newest manifest's runs into the next generation and publishes it as `add` does
    (`compact_store`: data, `compaction.json`, `successor.json`, `CURRENT.json`; refused, `superseded`, when a scan
    landed meanwhile), then the predecessors past the grace leave the store. Its run is recorded on `/scans` (kind
    `compact`) when the job has the D1 env. Exit 4 (`BUSY`) while another compaction holds the lease. Prints a JSON summary."""
    from .maint_runs import from_env

    store = Store(store_root)
    if gen is not None:
        _check_gen(gen)
    try:
        with tm.watch(mem, f"compact {gen or 'current'}"), workdir(work) as w:
            doc = ar.run_compaction(store, ic.compactor(rg_rows), ic.resolve_gen(store, gen), w / "mount", w, lease=icj.lease(store_root), policy=compact,
                                    force=compact_now, grace_s=grace_s, threads=threads, mem=mem, jobs=jobs, read_from="store",
                                    rec=from_env("compact"))
    except ar.Busy as e:
        err(f"compact: {e}")
        ar.write_busy(e)
        sys.exit(ar.BUSY)
    print(json.dumps(doc, indent=1))


@command("mirror")
@option("-g", "--gen", help="The generation (`<store>/interval-store/GEN/`), followed to its newest successor; default the store's current")
@option("-o", "--out", "store_root", required=True, help="The store: a dir or URL, the readers' INDEX_R2 root")
@option("-w", "--work", help="Local work dir (default: a temporary one, removed after); the generation lands under `<work>/store/interval-store/GEN/`, a file already there at its size kept")
def mirror_cmd(gen, store_root, work) -> None:
    """Mirror what `add` (and its compaction) read of a generation (`reads`) into -w, `add`'s first step on its own: the
    store's read speed (a race of the copy path) or a warmed work dir. Its progress and, off a URL store, its slowest
    ranged slice go to stderr. Prints `{gen, source, files, bytes, fetched, s}`."""
    store = Store(store_root)
    if gen is not None:
        _check_gen(gen)
    gen = ic.resolve_gen(store, gen)
    prefix = f"{PREFIX}/{gen}"
    with workdir(work) as w:
        got, _ = sl.read_gen(store, None, prefix, w / "store" / prefix, reads, label=f"mirror {gen}: read")
    print(json.dumps({"gen": gen, **got}, indent=1))


@command("current")
@option("-o", "--out", "store_root", required=True, help="The store: a dir or URL, the readers' INDEX_R2 root")
@option("-s", "--set", "to", help="Point the store at this generation instead (it must exist)")
def current_cmd(store_root, to) -> None:
    """Print the store's current generation: `interval-store/CURRENT.json`'s, else its only generation; nothing when it
    has none; exit 1 when it has several and no pointer. With `-s`, set the pointer (what unpinned readers serve and `add`
    appends to)."""
    store = Store(store_root)
    if to is not None:
        _check_gen(to)
        if not store.exists(f"{PREFIX}/{to}/scans.json"):
            raise SystemExit(f"{store.root}/{PREFIX}/{to}/scans.json: no such generation")
        ic.set_current(store, to)
    gen, how = ic.resolve(store)
    if gen is not None:
        print(gen)
    elif how == "ambiguous":
        raise SystemExit(f"{store.root}/{PREFIX}: several generations and no {ic.CURRENT}: name one with `-s`")
    else:
        err(f"{store.root}/{PREFIX}: no generation")


def prune_store(store: Store, gen: str, *, now: float, grace_s: float = ar.GRACE_S, dry_run: bool = True,
                log: Callable[[str], None] = err) -> dict:
    """`gen`'s two prunes on their own, by `store`'s own write times (what `add` runs after each publish): the runs its
    carries folded (`prune_folded`) and the generations compacted into it (`prune_predecessors`). The plan is checked
    first, and nothing is deleted when a check fails (`problems`):

    - `CURRENT.json` names `gen` (when there is one);
    - each generation due to go is one `gen`'s successor chain (`successor.json`s) leads from to `gen`, through the
      generation compacted from it;
    - no folded run is listed by a manifest the grace keeps, and each lies inside a run the newest manifest lists.

    Then (unless `dry_run`) exactly what was checked goes: the planned folded runs' files, and of the generations, only
    the planned due ones (`only`: one that became due since, a compaction or a grace ending between plan and delete, is
    kept for the next prune), their markers carried first as `add` does. Returns the plan: `{store, gen, current,
    grace_s, dry_run, folded, predecessors, problems, objects, bytes, deleted}` (`objects` / `bytes`: everything due;
    `deleted`: objects deleted; after a delete, `predecessors` is what that pass found and did)."""
    prefix = f"{PREFIX}/{gen}"
    gs = GenStore(store, prefix)
    cur = ic.current(store)
    folded = ar.prune_folded(gs, now=now, grace_s=grace_s, retain=ia.FOLDED_RETAIN, dry_run=True, log=log)
    kept = [*folded["grace"], *([folded["manifest"]] if folded["manifest"] else [])]
    runs_of = {m: [r["key"] for r in gs.read_json(m)["runs"]] for m in kept}
    newest = [ar.run_span(r) for r in runs_of.get(folded["manifest"], [])]
    problems = []
    if cur is not None and cur != gen:
        problems.append(f"{ic.CURRENT} names {cur}, not {gen}")
    for run in folded["runs"]:
        if holders := [m for m in kept if run["key"] in runs_of[m]]:
            problems.append(f"folded run {run['key']} is listed by kept manifest {', '.join(holders)}")
        span = ar.run_span(run["key"])
        if span is None or not any(s is not None and s[0] <= span[0] and span[1] <= s[1] for s in newest):
            problems.append(f"folded run {run['key']} lies inside no run of the newest manifest {folded['manifest']}")
    preds = ic.prune_predecessors(store, gen, now=now, grace_s=grace_s, dry_run=True, log=log)
    for p in preds:
        if not p["due"]:
            continue
        path = ic.chain(store, p["gen"])
        if path[1:2] != [p["into"]] or path[-1] != gen:
            problems.append(f"{p['gen']}: its successor chain {' → '.join(path)} doesn't run through {p['into']} (compacted from it) to {gen}")
    due = [p for p in preds if p["due"]]
    doc = {"store": store.root, "gen": gen, "current": cur, "grace_s": grace_s, "dry_run": dry_run,
           "folded": {k: v for k, v in folded.items() if k != "keys"}, "predecessors": preds, "problems": problems,
           "objects": folded["objects"] + sum(p["objects"] for p in due), "bytes": folded["bytes"] + sum(p["bytes"] for p in due),
           "deleted": 0}
    if problems or dry_run:
        return doc
    if folded["keys"]:
        gs.delete(folded["keys"])
    done = ic.prune_predecessors(store, gen, now=now, grace_s=grace_s, only={p["gen"] for p in due}, log=log)
    doc["deleted"] = len(folded["keys"]) + sum(p["deleted"] for p in done)
    doc["predecessors"] = done
    return doc


@command("prune")
@option("-g", "--gen", help="The generation (`<store>/interval-store/GEN/`), followed to its newest successor; default the store's current")
@option("-G", "--grace-s", default=ar.GRACE_S, type=IntRange(min=ar.MIN_GRACE_S), help=f"Keep a superseded manifest's runs, and a compacted generation, this many seconds (default {ar.GRACE_S}, at least {ar.MIN_GRACE_S})")
@option("-j", "--json", "as_json", is_flag=True, help="Print the whole plan as JSON (each run, generation, check and total)")
@option("-n", "--dry-run", is_flag=True, help="List what would be deleted, checked; delete nothing")
@option("-o", "--out", "store_root", required=True, help="The store: a dir or URL, the readers' INDEX_R2 root")
def prune_cmd(gen, grace_s, as_json, dry_run, store_root) -> None:
    """The store's prunes alone, by its own write times, as `add` runs them after a publish: the runs the current
    generation's carries folded, and the generations compacted into it, each past the grace (`prune_store`). The plan is
    checked against what readers can reach first (the pointer, every due generation's successor chain, every manifest
    the grace keeps); a failed check deletes nothing, exit 1. `-n` lists it and deletes nothing: a cleanup reviewed,
    then run on purpose, not as a side effect of a scan. Each run and generation goes to stderr as it's planned.

    A real prune holds the store's compaction lease (`<store>/interval-store/compacting.lease.json`) from plan to delete,
    so no compaction (`compact`, `add -J`'s job) changes the chain under it and `add -J` defers its appends meanwhile;
    while another holds it, exit 6 (`COMPACTING`), nothing deleted. A one-machine `add` (no `-J`) takes no lease on the
    store, so the prune can't see one: it is safe beside it (an append never relists a folded run or touches a
    predecessor, and only the planned keys go), but is best run outside the deployment's scan window."""
    store = Store(store_root)
    if gen is not None:
        _check_gen(gen)
    gen = ic.resolve_gen(store, gen)
    if dry_run:
        doc = prune_store(store, gen, now=sl.now(), grace_s=grace_s)
    else:
        try:
            with ar.compaction_lease(icj.lease(store_root), gen, log=err):
                doc = prune_store(store, gen, now=sl.now(), grace_s=grace_s, dry_run=False)
        except ar.Busy as e:
            err(f"prune: {e}")
            sys.exit(ar.COMPACTING)
    if as_json:
        print(json.dumps(doc, indent=1))
    else:
        verb = "would delete" if dry_run or doc["problems"] else "deleted"
        gens = [p for p in doc["predecessors"] if p["due"]]
        print(f"{doc['store']}/{PREFIX}: {doc['gen']} (current: {doc['current']}); {verb} {len(gens)} generations, "
              f"{len(doc['folded']['runs'])} folded runs: {doc['objects']:,} objects, {doc['bytes']:,} B")
        for p in doc["predecessors"]:
            print(f"  generation {p['gen']} → {p['into']} ({p['age_s']:,} s ago): {p['objects']:,} objects, {p['bytes']:,} B, "
                  + ("due" if p["due"] else f"kept ({p['held']})" if "held" in p else "kept"))
        for r in doc["folded"]["runs"]:
            print(f"  folded {r['key']}: {r['objects']:,} objects, {r['bytes']:,} B")
        print(f"  manifests kept: {', '.join([*doc['folded']['grace'], *([doc['folded']['manifest']] if doc['folded']['manifest'] else [])]) or 'none'}")
        print("  checks: " + ("; ".join(doc["problems"]) if doc["problems"] else "pass"))
    if doc["problems"]:
        sys.exit(1)
