"""The interval store fixture (specs/interval-store.md) for `intervalStore.test.ts`.

Six synthetic scans (three v1 indexes, then three v2 store generations: owner slices, a duplicated v1
row, paths that come and go, read days that move) from `cloud/tests/test_interval_store.py`'s
generator, built into one generation by `disky_cloud.interval_store` (`build_range` over three key
ranges, `write_served` at 4 rows per group) under `interval-store/<GEN>/` here, plus `expected.json`:
per `(date, path, w, h, depth)` the view computed from that scan's own rows by the per-scan reference
(`interval_verify.Scan.view`), flattened (`interval_read.flatten`). The generator asserts the Python
interval reader returns the same trees.

    cloud/.venv-or-root/bin/python site/functions/_lib/fixtures/iv/gen.py [g2 | g7 | g8 | g9 | g10 | tiered | expected]

`expected`: `expected.json` alone, from the listings (the store's bytes untouched).

`tiered`: the base + per-scan runs generations (`interval_append`): `g3` / `g4` / `g6` over `g1`'s scans (runs unmerged /
merged pairwise as the old inline publish did / merged by the deferred carries, a revision manifest listing the merged
run), `g5` over `g2`'s.
"""
from __future__ import annotations

import importlib.util
import json
import random
import shutil
import sys
from pathlib import Path

import duckdb

HERE = Path(__file__).parent
ROOT = HERE.parents[4]
GEN = "g1"
PATHS = ["", "b1", "b2", "b1/gof", "b2/e"]
SIZES = [(8, 6), (30, 30)]


def _listings(work: Path) -> list[dict]:
    """The six scans' per-scan listings under `work` (`test_interval_store.py`'s generator, seed 11)."""
    from disky_cloud import static_names as sn

    spec = importlib.util.spec_from_file_location("tis", ROOT / "cloud/tests/test_interval_store.py")
    t = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(t)
    shutil.rmtree(work, ignore_errors=True)
    rng = random.Random(11)
    paths = t._universe(rng)
    scans = []
    for j, d in enumerate(t.DATES):
        v = 2 if j >= t.V2_FROM else 1
        key = f"listing/{d}/path-index.parquet"
        (work / key).parent.mkdir(parents=True, exist_ok=True)
        t._write(t._scan_rows(rng, paths, j), work / key, v)
        scans.append({"id": d, "src": key, "ts": sn.scan_epoch(d), "version": v})
    return scans


def _expected(scans: list[dict], work: Path, store=None) -> list[dict]:
    """Every case's view from its scan's own rows (`interval_verify.Scan.view`), flattened; with `store`, asserting the
    interval reader draws the same tree."""
    from disky_cloud import interval_read as ir
    from disky_cloud.interval_verify import Scan, compare

    expected = []
    for s in scans:
        scan = Scan(duckdb.connect(), str(work / s["src"]), s["version"], s["src"])
        for p in PATHS:
            for w, h in SIZES:
                for md in (None, 1):
                    want = scan.view(p, w, h, max_depth=md)
                    if store is not None:
                        got = store.view(s["ts"], p, w, h, max_depth=md)
                        assert compare(got["tree"], want["tree"], with_f=True) == [], (s["id"], p, w, h, md)
                    if want["tree"] is None:
                        continue
                    expected.append({"date": s["id"], "path": p, "w": w, "h": h, "depth": md, "v": s["version"], "tiles": ir.flatten(want["tree"])})
    return expected


def _write_expected(expected: list[dict]) -> None:
    (HERE / "expected.json").write_text(json.dumps(expected, indent=1, sort_keys=True) + "\n")


def expected_gen() -> None:
    """`expected.json` alone, from the listings: the store under `interval-store/` is left as it is (a change to the
    reference's view, e.g. its field names, rewrites the expectations, never the store's bytes)."""
    work = HERE / "work"
    _write_expected(_expected(_listings(work), work))
    shutil.rmtree(work)


def main() -> None:
    from disky_cloud import interval_read as ir
    from disky_cloud import interval_store as ist

    work = HERE / "work"
    scans = _listings(work)
    doc = {"bucket": "b", "scans": scans}
    ranges = {"k": 3, "ranges": [{"i": 0, "lo": [0, ""], "hi": [2, "b1/gof"]}, {"i": 1, "lo": [2, "b1/gof"], "hi": [3, ""]}, {"i": 2, "lo": [3, ""], "hi": None}]}
    con = duckdb.connect()
    for i in range(3):
        ist.build_range(doc, ranges, i, work / "out", con, mount=str(work))
    for i in range(3):
        ist.fold_range(str(work / "out"), i, work / "out", con)
    out = HERE / "interval-store" / GEN
    shutil.rmtree(out, ignore_errors=True)
    for sort, (sub, _, _) in ist.SORTS.items():
        if not (work / "out" / sub).is_dir():  # a sort this fixture's ranges don't build (`slices`: `g2`)
            continue
        schema = ist.SUB_SCHEMA[sub]
        ist.write_served(con, f"read_parquet('{work}/out/{sub}/r*.parquet')", sort, out / "served" / f"{sort}.parquet", schema,
                         page_rows=ist.served_page_rows(sort), rg_rows=4, stamps=[x["ts"] for x in scans])
    (out / "scans.json").write_text(json.dumps({"scans": [{"id": s["id"], "ts": s["ts"]} for s in scans]}, indent=1) + "\n")
    expected = _expected(scans, work, ir.Store(out / "served"))
    _write_expected(expected)
    shutil.rmtree(work)
    print(f"{len(expected)} views; files: {sorted(p.name for p in (out / 'served').iterdir())}", file=sys.stderr)
    slices_gen()


#: Base + per-scan runs (`interval_append`) over `g1`'s scans: the base holds the first four, each later scan is a
#: run. `g3`: the newest manifest lists the runs unmerged (each its own tier); `g4`: merged into one, as the old inline
#: publish's binary counter merged two level-0 runs; `g6`: the deferred carries' (`append_runner`): each scan's manifest
#: lists its level-0 run, and a merge's revision `2026-08-05.m001.json` the merged run, byte for byte `g4`'s. All must
#: serve exactly `g1`'s answers (`expected.json`).
TIERED = {"g3": "unmerged", "g4": "pairwise", "g6": "deferred"}


def tiered_gens(mount: Path, work: Path, scans: list[dict], n_base: int, ranges: dict, *, rg_rows: int, gens: dict[str, str] = TIERED) -> None:
    """`gens` (name → `unmerged` | `pairwise` | `deferred`) built over the scans under `mount`, intermediates in `work`."""
    from disky_cloud import append_runner as ar
    from disky_cloud import interval_append as ia
    from disky_cloud import interval_store as ist
    from disky_cloud.static_append import push_run, run_key

    doc = {"bucket": "b", "scans": scans[:n_base]}
    base = work / "base-out"
    con = duckdb.connect()
    for i in range(ranges["k"]):
        ist.build_range(doc, ranges, i, base, con, mount=str(mount))
        ist.fold_range(str(base), i, base, con)
        ist.build_slices_range(doc, ranges, i, base, con, mount=str(mount))
        ist.slice_totals_range(str(base), i, base, con)
    names = [f"r{i:04d}" for i in range(ranges["k"])]
    runs, prev = {}, None
    for s in scans[n_base:]:
        d = work / "runs" / s["id"]
        for i, name in enumerate(names):
            state = ia.run_state_sql(str(prev / "state"), name) if prev else ia.base_state_sql(str(base), name)
            ia.append_range(con, state, s, ranges["ranges"][i], name, d, bucket="b", mount=str(mount))
        runs[s["id"]] = d
        prev = d
    for gen, mode in gens.items():
        out = HERE / "interval-store" / gen
        shutil.rmtree(out, ignore_errors=True)
        for sort in ia.run_sorts():
            sub, _, _ = ist.SORTS[sort]
            ist.write_served(con, f"read_parquet('{base}/{sub}/r*.parquet')", sort, out / "served" / f"{sort}.parquet", ist.SUB_SCHEMA[sub],
                             page_rows=ist.served_page_rows(sort), rg_rows=rg_rows, stamps=[x["ts"] for x in scans[:n_base]])
        (out / "scans.json").write_text(json.dumps({"scans": [{"id": x["id"], "ts": x["ts"]} for x in scans[:n_base]]}, indent=1) + "\n")
        if mode == "deferred":
            # The bucket as the append writes it: each scan's run (deltas, cut, `meta.json`), published, then the merge stage.
            root = work / "deferred" / gen
            root.mkdir(parents=True)
            shutil.copy(out / "scans.json", root / "scans.json")
            store = ar.LocalRunStore(root, work / "deferred-lease" / gen, gen=gen)
            for s in scans[n_base:]:
                run = {"key": run_key(s["id"], s["id"]), "first": s["id"], "last": s["id"], "level": 0, "scans": [s["id"]]}
                for t in ia.tables():
                    shutil.copytree(runs[s["id"]] / t, root / run["key"] / t)
                docs = ia.cut_run(con, str(root / run["key"]), root / run["key"] / "served", rg_rows=rg_rows)
                (root / run["key"] / "meta.json").write_text(json.dumps(ia.run_meta(gen, run, {s["id"]: s["ts"]}, docs), indent=1) + "\n")
                ia.publish_run(store, s["id"])
                ar.merge_pending(store, ia.carry(gen, ranges["k"], threads=1, mem="1GB", rg_rows=rg_rows), root, tmp=work / "deferred-tmp",
                                 owner="gen", log=lambda m: None)
            keys = ar.manifest_keys(store.keys("manifests/"))
            for k in keys:
                (out / k).parent.mkdir(parents=True, exist_ok=True)
                shutil.copy(root / k, out / k)
            for key in sorted({r["key"] for k in keys for r in store.read_json(k)["runs"]}):
                for f in sorted((root / key / "served").glob("*.parquet")):
                    (out / key / "served").mkdir(parents=True, exist_ok=True)
                    shutil.copy(f, out / key / "served" / f.name)
            g4 = HERE / "interval-store" / "g4"
            for f in sorted(g4.rglob("deltas/*_*/served/*.parquet")):
                assert (out / f.relative_to(g4)).read_bytes() == f.read_bytes(), f.relative_to(g4)
            print(f"{gen}: manifests {[k.removeprefix('manifests/') for k in keys]}", file=sys.stderr)
            continue
        live, dirs, stamps = [], {}, {}
        for s in scans[n_base:]:
            new = {"key": run_key(s["id"], s["id"]), "first": s["id"], "last": s["id"], "scans": [s["id"]]}
            dirs[new["key"]], stamps[new["key"]] = runs[s["id"]], {s["id"]: s["ts"]}
            if mode == "pairwise":
                live, merges = push_run(live, new)
                for ins, m in merges:
                    md = work / "merged" / gen / m["key"]
                    for name in names:
                        ia.merge_range([str(dirs[r["key"]]) for r in ins], name, md)
                    dirs[m["key"]] = md
                    stamps[m["key"]] = {k: v for r in ins for k, v in stamps[r["key"]].items()}
            else:
                live = [*live, {**new, "level": 0}]
            for r in live:
                if not (out / r["key"] / "served").exists():
                    ia.cut_run(con, str(dirs[r["key"]]), out / r["key"] / "served", rg_rows=rg_rows)
            m = ia.manifest(gen, {"scans": scans[:n_base]}, [{**r, "stamps": stamps[r["key"]]} for r in live])
            (out / "manifests").mkdir(parents=True, exist_ok=True)
            (out / "manifests" / f"{s['id']}.json").write_text(json.dumps(m, indent=1) + "\n")
        # The cut's per-sort reports aren't read by the Worker.
        for f in out.rglob("*.json"):
            if f.parent.name == "served":
                f.unlink()
        print(f"{gen}: runs {[r['key'] for r in live]}", file=sys.stderr)


#: `g2`: the per-scan store fixtures `v2-slices` (multi-owner slices) and `v2-lens` as three scans —
#: slices, lens, slices again (every version closes and reopens) — so `intervalStore.test.ts` compares
#: sliced reads (lens, owner pools) of the interval store with the per-scan reader over the same files.
G2 = "g2"
G2_SCANS = [("2026-09-30T0007", "v2-slices"), ("2026-09-30T0008", "v2-lens"), ("2026-09-30T0009", "v2-slices")]


def slices_gen() -> None:
    from disky_cloud import interval_store as ist
    from disky_cloud import static_names as sn

    fx = HERE.parent
    work = HERE / "work2"
    shutil.rmtree(work, ignore_errors=True)
    scans = [{"id": d, "src": f"{name}/path-index.parquet", "ts": sn.scan_epoch(d), "version": 2} for d, name in G2_SCANS]
    doc = {"bucket": "b", "scans": scans}
    ranges = {"k": 1, "ranges": [{"i": 0, "lo": [0, ""], "hi": None}]}
    con = duckdb.connect()
    d = ist.build_range(doc, ranges, 0, work / "out", con, mount=str(fx))
    ist.fold_range(str(work / "out"), 0, work / "out", con)
    ds = ist.build_slices_range(doc, ranges, 0, work / "out", con, mount=str(fx))
    ist.slice_totals_range(str(work / "out"), 0, work / "out", con)
    assert d["eq"] and ds["eq"], (d["eq"], ds["eq"])
    out = HERE / "interval-store" / G2
    shutil.rmtree(out, ignore_errors=True)
    for sort, (sub, _, _) in ist.SORTS.items():
        if sort in ("reads", ist.ATTRIBUTION):
            continue
        ist.write_served(con, f"read_parquet('{work}/out/{sub}/r*.parquet')", sort, out / "served" / f"{sort}.parquet", ist.SUB_SCHEMA[sub],
                         page_rows=ist.served_page_rows(sort), rg_rows=256, stamps=[x["ts"] for x in scans])
    (out / "scans.json").write_text(json.dumps({"scans": [{"id": x["id"], "ts": x["ts"]} for x in scans]}, indent=1) + "\n")
    shutil.rmtree(work)
    print(f"{G2}: {sorted(p.name for p in (out / 'served').iterdir())}", file=sys.stderr)


#: `g7`: the per-scan store fixtures with no `usr` column (`v2`, `v2-search`, `v2` again) built by the single-machine
#: build (`interval_local.build_gen`): a generation without the owner axis (`scans.json` `"slices": false`, no slice
#: sorts), whose sliced reads (lens, owner pools, owner totals) `intervalSlices.test.ts` compares with the per-scan
#: reader over the same files.
G7 = "g7"
G7_SCANS = [("2026-09-30T0007", "v2"), ("2026-09-30T0008", "v2-search"), ("2026-09-30T0009", "v2")]


def unowned_gen() -> None:
    from disky_cloud import interval_local as il
    from disky_cloud import static_names as sn

    fx = HERE.parent
    work = HERE / "work7"
    shutil.rmtree(work, ignore_errors=True)
    scans = {"bucket": "b", "scans": [{"id": d, "src": f"{name}/path-index.parquet", "ts": sn.scan_epoch(d), "version": 2} for d, name in G7_SCANS]}
    s = il.build_gen(scans, str(fx), work / "gen", work / "build", gen=G7, k=1, rg_rows=256, threads=1, mem="1GB")
    assert s["slices"] is False, s
    out = HERE / "interval-store" / G7
    shutil.rmtree(out, ignore_errors=True)
    (out / "served").mkdir(parents=True)
    for f in sorted((work / "gen" / "served").glob("*.parquet")):
        shutil.copy(f, out / "served" / f.name)
    doc = json.loads((work / "gen" / "scans.json").read_text())
    (out / "scans.json").write_text(json.dumps({"scans": [{"id": x["id"], "ts": x["ts"]} for x in doc["scans"]], "slices": doc["slices"]}, indent=1) + "\n")
    shutil.rmtree(work)
    print(f"{G7}: {sorted(p.name for p in (out / 'served').iterdir())}", file=sys.stderr)


def tiered() -> None:
    """`g3`, `g4` over `g1`'s six scans (the same generator, seed and ranges as `main`), and `g5` over `g2`'s three."""
    from disky_cloud import static_names as sn

    spec = importlib.util.spec_from_file_location("tis", ROOT / "cloud/tests/test_interval_store.py")
    t = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(t)
    work = HERE / "work"
    shutil.rmtree(work, ignore_errors=True)
    rng = random.Random(11)
    paths = t._universe(rng)
    scans = []
    for j, d in enumerate(t.DATES):
        v = 2 if j >= t.V2_FROM else 1
        key = f"listing/{d}/path-index.parquet"
        (work / key).parent.mkdir(parents=True, exist_ok=True)
        t._write(t._scan_rows(rng, paths, j), work / key, v)
        scans.append({"id": d, "src": key, "ts": sn.scan_epoch(d), "version": v})
    ranges = {"k": 3, "ranges": [{"i": 0, "lo": [0, ""], "hi": [2, "b1/gof"]}, {"i": 1, "lo": [2, "b1/gof"], "hi": [3, ""]}, {"i": 2, "lo": [3, ""], "hi": None}]}
    tiered_gens(work, work / "tiered", scans, 4, ranges, rg_rows=4)
    g2 = [{"id": d, "src": f"{name}/path-index.parquet", "ts": sn.scan_epoch(d), "version": 2} for d, name in G2_SCANS]
    tiered_gens(HERE.parent, work / "tiered-g5", g2, 2, {"k": 1, "ranges": [{"i": 0, "lo": [0, ""], "hi": None}]}, rg_rows=256, gens={"g5": "unmerged"})
    shutil.rmtree(work)


#: `g8`: a base scan and one run in 4-row groups, over owner slices, where `grow`'s total crosses a read's floor between
#: them (256,000 → 4,450,304 bytes) — for `sliceTotals.test.ts`. In the base's `slices-bytotal` its old slices follow
#: `big`'s 8 MiB rows: `grow`'s unowned and alice's share a group with them (`b_max` 8 MiB), bob's starts the next
#: (`b_max` 256,000). In the run's, the close records of alice's and bob's are a group of their own (`b_max` 256,000).
#: So a read of the run's scan at a floor between the two totals plans the base group holding alice's old slice and not
#: the run group that closes it: the row is told ended only by its own `tot`.
G8 = "g8"
G8_SCANS = ["2026-09-30T0007", "2026-09-30T0008"]
KiB, MiB = 1 << 10, 1 << 20
G8_OWNERS = {"big/a": "alice", "big/b": "bob", "grow/a": "alice", "grow/b": "bob"}
G8_BASE = [("big/a/f0", 8 * MiB), ("big/b/f0", 8 * MiB), ("grow/a/f0", 100 * KiB), ("grow/b/f0", 100 * KiB), ("grow/u0", 50 * KiB)]
G8_ROWS = [G8_BASE, [*G8_BASE, ("grow/a/f1", 4 * MiB)]]


def _owned_pair(gen: str, dates: list[str], listings: list[list[tuple[str, int]]], owners: dict[str, str], work: Path):
    """A base scan and one run of bucket `bk` in 4-row groups, over owner slices → `interval-store/<gen>`. Returns the
    generation's dir and `groups(file, *cols)`: a served sort's row groups, each its rows' `cols` joined by `|`."""
    from datetime import datetime, timezone

    import pandas as pd

    import disky_cloud.index as ix
    from disky.find.aggregate_duckdb import aggregate_listing_to_parquet
    from disky.listing import prepare_listing
    from disky_cloud import static_names as sn

    shutil.rmtree(work, ignore_errors=True)
    work.mkdir()
    created = datetime(2026, 9, 1, tzinfo=timezone.utc)
    labels = work / "labels.parquet"
    pd.DataFrame({"prefix": list(owners), "usr": list(owners.values())}).to_parquet(labels)
    scans = []
    for d, rows in zip(dates, listings):
        listing, l2 = work / f"{d}.listing.parquet", work / f"{d}.l2.parquet"
        pd.DataFrame({"bucket": ["bk"] * len(rows), "name": [n for n, _ in rows], "size_bytes": [b for _, b in rows], "created": [created] * len(rows),
                      "storage_class_id": [1] * len(rows)}).to_parquet(listing)
        con = duckdb.connect()
        aggregate_listing_to_parquet(prepare_listing(con, (str(listing),)), bucket="bk", scheme="s3", out_parquet=str(l2), con=con, mean_mtime=True,
                                     label=str(labels), label_cols=("usr",))
        ix.write_index([("bk", str(l2))], str(work / "mount" / d), mem="1GB", threads=1, row_group_rows=2048)
        scans.append({"id": d, "src": f"{d}/path-index.parquet", "ts": sn.scan_epoch(d), "version": 2})
    tiered_gens(work / "mount", work / "tiered", scans, 1, {"k": 1, "ranges": [{"i": 0, "lo": [0, ""], "hi": None}]}, rg_rows=4, gens={gen: "unmerged"})
    out = HERE / "interval-store" / gen
    con = duckdb.connect()

    def groups(f: str, *cols: str) -> list[list[str]]:
        key = " || '|' || ".join(cols)
        return [r[0] for r in con.execute(
            f"SELECT list({key} ORDER BY file_row_number) FROM read_parquet('{out / f}', file_row_number = true) "
            "GROUP BY file_row_number // 4 ORDER BY min(file_row_number)").fetchall()]

    return out, groups


def _done(gen: str, out: Path, work: Path) -> None:
    shutil.rmtree(work)
    print(f"{gen}: {sorted(str(p.relative_to(out)) for p in out.rglob('*') if p.is_file())}", file=sys.stderr)


def stale_gen() -> None:
    work = HERE / "work8"
    out, groups = _owned_pair(G8, G8_SCANS, G8_ROWS, G8_OWNERS, work)
    cols = ("path", "coalesce(usr, '')", "tot")
    base, run = groups("served/slices-bytotal.parquet", *cols), groups(f"deltas/{G8_SCANS[1]}/served/slices-bytotal.parquet", *cols)
    # The geometry the test stands on (above): a change to the cut that moves it fails here, not silently in the test.
    assert base[2] == ["bk/big/b|bob|8388608", "bk/big/b/f0|bob|8388608", "bk/grow||256000", "bk/grow|alice|256000"], base
    assert run[3] == ["bk/grow|alice|256000", "bk/grow|bob|256000", "bk/grow/a|alice|102400"], run
    _done(G8, out, work)


#: `g9`: a base scan and one run in 4-row groups, over owner slices, for `endedVersions.test.ts`. The run rewrites one
#: small object into a big one (`grow/a/f0`, 100 KiB → 4 MiB) and removes another (`grow/b/f0`). In the base's sorts the
#: old rows share groups with `big`'s 8 MiB objects; in the run's, their close records are in groups of light rows.
G9 = "g9"
G9_SCANS = ["2026-09-30T0009", "2026-09-30T0010"]
G9_BASE = [("big/a/f0", 8 * MiB), ("big/b/f0", 8 * MiB), ("grow/a/f0", 100 * KiB), ("grow/b/f0", 100 * KiB), ("grow/u0", 50 * KiB)]
G9_ROWS = [G9_BASE, [("big/a/f0", 8 * MiB), ("big/b/f0", 8 * MiB), ("grow/a/f0", 4 * MiB), ("grow/u0", 50 * KiB)]]


def closed_gen() -> None:
    work = HERE / "work9"
    out, groups = _owned_pair(G9, G9_SCANS, G9_ROWS, G8_OWNERS, work)
    for f in ("served/path.parquet", f"deltas/{G9_SCANS[1]}/served/path.parquet"):
        print(f, groups(f, "path", "size", "vt"), file=sys.stderr)
    for f in ("served/slices.parquet", f"deltas/{G9_SCANS[1]}/served/slices.parquet"):
        print(f, groups(f, "path", "coalesce(usr, '')", "size", "vt"), file=sys.stderr)
    _done(G9, out, work)


#: `g10`: ages (specs/vm-mode.md §7.2), for `vmAges.test.ts` and `bench/full-scan/tests/ages.rs` (whose `vmd` answers
#: it pins). Three scans of two buckets whose objects were written at different times: rewritten (a new `mtime`, same
#: size or not), added, gone and back, one with no write time (`mtime` 0: unknown). Read days on directories alone in
#: `ga` (gcs's access log dates directories: each one's own reads, rolled up to its ancestors as their max), on objects
#: in `ob` (each directory the max of what's under it). `ga/many`'s twelve small objects fold into `(other)` at a coarse
#: share. Each scan's store written here as the engine's rows would be (directories summed and maxed bottom-up), the
#: generation by the single-machine build (as `g7`), in 8-row groups.
G10 = "g10"
G10_SCANS = ["2026-10-01T0000", "2026-10-02T0000", "2026-10-03T0000"]
G10_T = 1_790_000_000
G10_DAY = 20_700
HOUR, DAY_S = 3600, 86400


def g10_objects(j: int) -> dict[str, tuple[int, int, int | None]]:
    """Scan `j`'s objects: path → `(size, mtime, read day or None)`."""
    T, D = G10_T, G10_DAY
    objs = {
        "ga/data/x.pq": (8 * MiB, T - 30 * DAY_S, None),
        "ga/data/y.pq": (4 * MiB, T - 20 * DAY_S if j == 0 else T + j * DAY_S - HOUR, None),
        "ga/data/sub/z.pq": (2 * MiB, T - 10 * DAY_S, None),
        "ga/data/sub/w.pq": (1 * MiB, T - 5 * DAY_S, None),
        "ga/logs/a.txt": ((512 if j < 2 else 768) * KiB, T - 3 * DAY_S if j < 2 else T + 2 * DAY_S, None),
        "ga/logs/old/c.bin": (256 * KiB, T - 400 * DAY_S, None),
        "ga/zero.bin": (2 * MiB, 0, None),
        "ob/a/f1": (3 * MiB, T - 7 * DAY_S, D + 1 + j),
        "ob/a/f2": (1 * MiB, T - 8 * DAY_S, None),
        "ob/b/f3": (2 * MiB, T - 9 * DAY_S, D - 5 if j == 0 else D + 4),
        "ob/c.bin": (512 * KiB, T - DAY_S, None),
    }
    if j != 1:
        objs["ga/logs/b.txt"] = (128 * KiB, T - 2 * DAY_S, None)
    if j >= 1:
        objs["ga/data/sub/v.pq"] = (1 * MiB, T + j * DAY_S, None)
    for i in range(12):
        objs[f"ga/many/f{i:02d}"] = ((16 + i) * KiB, T - i * HOUR - (j * 600 if i == 3 else 0), None)
    return objs


def g10_dir_reads(j: int) -> dict[str, int]:
    """Scan `j`'s own read days of `ga`'s directories (its objects have none)."""
    D = G10_DAY
    return {"ga/logs": D + j, "ga/data/sub": D - 3 if j < 2 else D + 9, **({"ga/many": D + 2} if j == 2 else {}), "ga/logs/old": D - 40}


def g10_rows(j: int) -> list[dict]:
    """Scan `j`'s store rows (objects, then every directory above them: sizes and counts summed, `mtime` the newest,
    `mtime_mean` size-weighted over objects with one, `last_read` the max of its own and everything under it)."""
    objs, own = g10_objects(j), g10_dir_reads(j)
    rows = []
    dirs: dict[str, dict] = {}
    for p, (size, mtime, read) in sorted(objs.items()):
        rows.append({"path": p, "size": size, "depth": p.count("/") + 1, "kind": "file", "n_files": 1, "n_children": 0, "n_desc": 0,
                     "mtime": mtime, "mtime_mean": float(mtime) if mtime else None, "created": mtime or None, "last_read": read})
        parts = p.split("/")
        for k in range(1, len(parts)):
            d = dirs.setdefault("/".join(parts[:k]), {"size": 0, "n_files": 0, "kids": set(), "n_desc": 0, "mtime": 0, "wts": 0.0, "wb": 0, "read": None})
            d["size"] += size
            d["n_files"] += 1
            d["kids"].add("/".join(parts[:k + 1]))
            d["mtime"] = max(d["mtime"], mtime)
            if mtime:
                d["wts"] += mtime * size
                d["wb"] += size
            if read is not None:
                d["read"] = read if d["read"] is None else max(d["read"], read)
    for p, d in dirs.items():
        d["n_desc"] = sum(1 for q in [*objs, *dirs] if q.startswith(p + "/"))
        for q, day in own.items():
            if q == p or q.startswith(p + "/"):
                d["read"] = day if d["read"] is None else max(d["read"], day)
        rows.append({"path": p, "size": d["size"], "depth": p.count("/") + 1, "kind": "dir", "n_files": d["n_files"], "n_children": len(d["kids"]),
                     "n_desc": d["n_desc"], "mtime": d["mtime"], "mtime_mean": d["wts"] / d["wb"] if d["wb"] else None,
                     "created": d["mtime"] or None, "last_read": d["read"]})
    return sorted(rows, key=lambda r: (r["depth"], r["path"]))


def ages_gen() -> None:
    import pyarrow as pa
    import pyarrow.parquet as pq

    from disky_cloud import interval_local as il
    from disky_cloud import static_names as sn

    work = HERE / "work10"
    shutil.rmtree(work, ignore_errors=True)
    scans = []
    for j, d in enumerate(G10_SCANS):
        rows = g10_rows(j)
        key = f"src/{d}/path-index.parquet"
        (work / key).parent.mkdir(parents=True)
        cols = {c: [r[c] for r in rows] for c in rows[0]}
        t = pa.table({
            **{c: cols[c] for c in ("path", "size", "depth", "kind", "n_files", "n_children", "n_desc", "mtime", "mtime_mean", "created")},
            "depth": pa.array(cols["depth"], pa.int32()), "last_read": pa.array(cols["last_read"], pa.int32()),
            **{f"sum_storage_class_id_{c}": [0] * len(rows) for c in (2, 3, 4)},
        })
        pq.write_table(t, work / key)
        scans.append({"id": d, "src": key, "ts": sn.scan_epoch(d), "version": 2})
    s = il.build_gen({"bucket": "b", "scans": scans}, str(work), work / "gen", work / "build", gen=G10, k=1, rg_rows=8, threads=1, mem="1GB")
    assert s["slices"] is False, s
    out = HERE / "interval-store" / G10
    shutil.rmtree(out, ignore_errors=True)
    (out / "served").mkdir(parents=True)
    for f in sorted((work / "gen" / "served").glob("*.parquet")):
        shutil.copy(f, out / "served" / f.name)
    doc = json.loads((work / "gen" / "scans.json").read_text())
    (out / "scans.json").write_text(json.dumps({"scans": [{"id": x["id"], "ts": x["ts"]} for x in doc["scans"]], "slices": doc["slices"]}, indent=1) + "\n")
    shutil.rmtree(work)
    print(f"{G10}: {sorted(p.name for p in (out / 'served').iterdir())}", file=sys.stderr)


#: `g11`: owners × storage classes (specs/vm-mode.md §7.2), for `vmOwners.test.ts` and `bench/full-scan/tests/owners.rs`
#: (whose `vmd` answers it pins). Three scans of two buckets whose objects are in every class (1–4) and owned as
#: labels attribute them: nested (`bk/a` alice, `bk/a/x` carol), per object (`bk/m/p` dave, `bk/m/q` erin, `bk/m/r`
#: none), none at all (`bk/c`, `zz/f`), one empty object (`bk/a/x/g3`); rewritten into another class (`bk/b/h1`), gone
#: and back (`bk/a/f2`), added (`bk/a/f4`, `zz/g`), removed (`zz/d/e2`). Each scan's store written as the engine's rows
#: would be (an object's row; per directory one row per owner of what's under it, sizes, counts and class bytes summed),
#: the generation by the single-machine build (as `g10`), with its slice sorts, in 8-row groups.
G11 = "g11"
G11_SCANS = ["2026-10-04T0000", "2026-10-05T0000", "2026-10-06T0000"]
G11_T = 1_790_300_000


def g11_objects(j: int) -> dict[str, tuple[int, int, str | None]]:
    """Scan `j`'s objects: path → `(size, storage class, owner or None)`."""
    objs = {
        "bk/a/f1": (400 * KiB, 1, "alice"),
        "bk/a/f3": (100 * KiB, 4, "alice"),
        "bk/a/x/g1": (1 * MiB, 3, "carol"),
        "bk/a/x/g2": (50 * KiB, 1, "carol"),
        "bk/a/x/g3": (0, 1, "carol"),
        "bk/b/h1": (2 * MiB, 2, "bob") if j == 0 else (2100 * KiB, 1, "bob"),
        "bk/b/h2": (600 * KiB, 1, "bob"),
        "bk/b/k/k1": (70 * KiB, 4, "bob"),
        "bk/c/u1": (900 * KiB, 1, None),
        "bk/c/u2": (120 * KiB, 2, None),
        "bk/m/p": ((250 if j < 2 else 260) * KiB, 1, "dave"),
        "bk/m/q": (80 * KiB, 3, "erin"),
        "bk/m/r": (30 * KiB, 1, None),
        "bk/top": (33 * KiB, 2, None),
        "zz/d/e1": (5 * MiB, 1, "alice"),
        "zz/d/e3": (300 * KiB, 2, "bob"),
        "zz/f": (10 * KiB, 3, None),
    }
    if j != 1:
        objs["bk/a/f2"] = (300 * KiB, 2, "alice")
    if j >= 1:
        objs["bk/a/f4"] = (500 * KiB, 3, "alice")
        objs["bk/c/u3"] = (40 * KiB, 4, None)
    if j == 0:
        objs["zz/d/e2"] = (700 * KiB, 4, "alice")
    if j == 2:
        objs["zz/g/n1"] = (1234 * KiB, 2, None)
        objs["zz/g/n2"] = (77 * KiB, 4, "bob")
    return objs


def g11_rows(j: int) -> list[dict]:
    """Scan `j`'s store rows: each object's, and per directory one per owner (`usr`; None: no owner) of the objects
    under it, their sizes, counts and class bytes summed, `mtime` the newest; the directory's children and descendants
    on each."""
    objs = g11_objects(j)
    paths = sorted(objs)
    mtime = {p: G11_T - i * HOUR for i, p in enumerate(paths)}
    cls = lambda size, c: {f"sum_storage_class_id_{k}": size if c == k else 0 for k in (2, 3, 4)}
    rows = []
    dirs: dict[str, set] = {}
    slices: dict[tuple[str, str | None], dict] = {}
    for p in paths:
        size, c, usr = objs[p]
        rows.append({"path": p, "usr": usr, "size": size, "depth": p.count("/") + 1, "kind": "file", "n_files": 1, "n_children": 0, "n_desc": 0,
                     "mtime": mtime[p], "mtime_mean": float(mtime[p]), "created": mtime[p], **cls(size, c)})
        parts = p.split("/")
        for k in range(1, len(parts)):
            d = "/".join(parts[:k])
            dirs.setdefault(d, set()).add("/".join(parts[:k + 1]))
            s = slices.setdefault((d, usr), {"size": 0, "n_files": 0, "mtime": 0, "wts": 0.0, **cls(0, 0)})
            s["size"] += size
            s["n_files"] += 1
            s["mtime"] = max(s["mtime"], mtime[p])
            s["wts"] += mtime[p] * size
            for key, v in cls(size, c).items():
                s[key] += v
    every = [*objs, *dirs]
    for (d, usr), s in slices.items():
        n_desc = sum(1 for q in every if q.startswith(d + "/"))
        rows.append({"path": d, "usr": usr, "size": s["size"], "depth": d.count("/") + 1, "kind": "dir", "n_files": s["n_files"],
                     "n_children": len(dirs[d]), "n_desc": n_desc, "mtime": s["mtime"], "mtime_mean": s["wts"] / s["size"] if s["size"] else None,
                     "created": s["mtime"], **{f"sum_storage_class_id_{k}": s[f"sum_storage_class_id_{k}"] for k in (2, 3, 4)}})
    return sorted(rows, key=lambda r: (r["depth"], r["path"], r["usr"] or ""))


def owned_classes_gen() -> None:
    import pyarrow as pa
    import pyarrow.parquet as pq

    from disky_cloud import interval_local as il
    from disky_cloud import static_names as sn

    work = HERE / "work11"
    shutil.rmtree(work, ignore_errors=True)
    scans = []
    for j, d in enumerate(G11_SCANS):
        rows = g11_rows(j)
        key = f"src/{d}/path-index.parquet"
        (work / key).parent.mkdir(parents=True)
        cols = {c: [r.get(c) for r in rows] for c in rows[0]}
        t = pa.table({
            **{c: cols[c] for c in ("path", "usr", "size", "kind", "n_files", "n_children", "n_desc", "mtime", "mtime_mean", "created")},
            "depth": pa.array(cols["depth"], pa.int32()), "last_read": pa.array([None] * len(rows), pa.int32()),
            **{f"sum_storage_class_id_{k}": cols[f"sum_storage_class_id_{k}"] for k in (2, 3, 4)},
        })
        pq.write_table(t, work / key)
        scans.append({"id": d, "src": key, "ts": sn.scan_epoch(d), "version": 2})
    s = il.build_gen({"bucket": "b", "scans": scans}, str(work), work / "gen", work / "build", gen=G11, k=1, rg_rows=8, threads=1, mem="1GB")
    assert s["slices"] is True, s
    out = HERE / "interval-store" / G11
    shutil.rmtree(out, ignore_errors=True)
    (out / "served").mkdir(parents=True)
    for f in sorted((work / "gen" / "served").glob("*.parquet")):
        shutil.copy(f, out / "served" / f.name)
    doc = json.loads((work / "gen" / "scans.json").read_text())
    (out / "scans.json").write_text(json.dumps({"scans": [{"id": x["id"], "ts": x["ts"]} for x in doc["scans"]], "slices": doc["slices"]}, indent=1) + "\n")
    shutil.rmtree(work)
    print(f"{G11}: {sorted(p.name for p in (out / 'served').iterdir())}", file=sys.stderr)


if __name__ == "__main__":
    {"g2": slices_gen, "g7": unowned_gen, "g8": stale_gen, "g9": closed_gen, "g10": ages_gen, "g11": owned_classes_gen, "tiered": tiered, "expected": expected_gen}.get(sys.argv[1] if sys.argv[1:] else "", main)()
