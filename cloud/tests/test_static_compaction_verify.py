"""`disky_cloud.static_compact_verify`: a compacted static-names generation checked against its predecessor before it is
published (specs/compaction-verify.md, phase 3). A clean compaction passes with every component equal on both sides
(each key range's versions, the suffix shards per prefix, the name index, the catalog's cells and members, every
member's drill roots and its recorded digest); each corruption of the new generation (a version dropped, a suffix row
or a root changed, a cell duplicated, a run left out of the fold, a scan left out of `scans.json`, the anchored search
lost) fails with its reason, and nothing of it is published; a generation without anchored search on either side is
checked without it; a predecessor whose shards and roots are staged on the work disk is read from the copies alike.
`verify-compaction` writes the same marker for a compaction that already happened (a predecessor held at another root,
`-F`), and a predecessor leaves the store (`store-gc -t static-names`, `generation-gc`) only once
its successor's marker passes and names it, its successor staying while it waits."""
from __future__ import annotations

import json
import shutil
import time
from dataclasses import replace
from pathlib import Path

import duckdb
import pyarrow as pa
import pyarrow.parquet as pq
import pytest
from click.testing import CliRunner

from conftest import tree_mem
from disky_cloud import append_runner as ar
from disky_cloud import generation_gc as ggc
from disky_cloud import interval_compact_verify as icv
from disky_cloud import static_append as sa
from disky_cloud import static_compact as sk
from disky_cloud import static_compact_verify as scv
from disky_cloud import static_local as sl
from disky_cloud import static_names as sn
from disky_cloud import store_gen_gc as sg
from disky_cloud.blobstore import Store

from test_static_local import _build, _layout, _small_groups
from test_static_names import fixture, scan_ids  # noqa: F401

#: One fixture flavor (`test_static_compact` checks every compaction of every flavor: each runs this check).
pytestmark = pytest.mark.parametrize("fixture", ["gcs"], indirect=True)


def _add(root: Path, scans: dict, store: Path, work: Path, through: str, *extra: str) -> dict:
    res = CliRunner().invoke(sl.add_cmd, ["-g", "g", "-L", _layout(scans), "-s", str(root), "-o", str(store), "-w", str(work), "-p", "2",
                                          "-M", tree_mem(), "-t", through, *extra], catch_exceptions=False)
    assert res.exit_code == 0, res.output
    return json.loads(res.stdout)


def _world(fixture, tmp: Path, *build_extra: str) -> dict:  # noqa: F811
    """A store before its compaction: `g`, the base over two scans, and three appended: runs `ids[2]_ids[3]` (L1, a
    carry's) and `ids[4]`."""
    root, scans, _ = fixture
    ids = scan_ids(scans)
    store = tmp / "store"
    with _small_groups():
        _build(root, scans, store, tmp / "wb", through=ids[1], extra=build_extra)
        _add(root, scans, store, tmp / "wa", ids[4])
    return {"store": store, "ids": ids, "runs": [ar.run_key(ids[2], ids[3]), ar.run_key(ids[4], ids[4])]}


@pytest.fixture(scope="module")
def pristine(fixture, tmp_path_factory) -> dict:  # noqa: F811
    return _world(fixture, tmp_path_factory.mktemp("scv"))


@pytest.fixture(scope="module")
def anchorless(fixture, tmp_path_factory) -> dict:  # noqa: F811
    """`pristine` built without anchored search (`build -A`): an older generation's shape."""
    return _world(fixture, tmp_path_factory.mktemp("scv-a"), "-A")


def _copy(world: dict, tmp_path: Path) -> Path:
    store = tmp_path / "store"
    shutil.copytree(world["store"], store)
    return store


def _compact(store: Path, tmp_path: Path, c: ar.Compactor | None = None) -> dict:
    with _small_groups():
        return ar.run_compaction(Store(str(store)), c or sk.compactor(), "g", store, tmp_path / "w", policy=ar.NEVER, force=True, threads=2,
                                 mem=tree_mem(), log=lambda m: None)


def _sizes(d: Path) -> dict[str, int]:
    return {p.relative_to(d).as_posix(): p.stat().st_size for p in sorted(d.rglob("*")) if p.is_file()}


def _rows(files) -> int:
    return sum(pq.read_metadata(f).num_rows for f in files)


def _timeless(m: dict) -> dict:
    return {**m, "time": None, "s": None, "times": None}


def test_a_compaction_is_verified_before_it_is_published(pristine, tmp_path):
    """A clean compaction: its marker in the new generation names the predecessor, its manifest and runs, and passes;
    each part's predecessor side equals the successor's, whose counts are the new files' own."""
    store = _copy(pristine, tmp_path)
    _compact(store, tmp_path)
    new = store / sn.PREFIX / "g.c001"
    m = json.loads((new / scv.MARKER).read_text())
    ids = pristine["ids"]
    assert (m["from"], m["gen"], m["manifest"], m["runs"], m["pass"], m["failures"], m["anchored"]) == (
        "g", "g.c001", ar.newest_runs(pristine["store"] / sn.PREFIX / "g")[0], pristine["runs"], True, [], "both")
    assert (m["roster"], m["key_ranges"], m["own_manifest"]) == (
        {"pred": 5, "succ": 5, "eq": True, "entries_eq": True, "doc_eq": True}, {"k": 2, "eq": True},
        {"key": f"manifests/{ids[4]}.json", "runs": 0, "eq": True})
    assert [(r["range"], r["eq"], r["pred"] == r["succ"], r["succ"]["rows"]) for r in m["ranges"]] == [
        (f"r{i:04d}", True, True, _rows([new / "cintervals" / f"r{i:04d}.parquet"])) for i in range(2)]
    sx_files = sorted((new / "sx").glob("*.parquet"))
    plan = json.loads((new / "shards.json").read_text())["shards"]
    sx = m["sx"]
    assert (sx["eq"], sx["differ"], sx["pred"] == sx["succ"], sx["succ"]["rows"], sx["chist"], sx["plan"], sx["sidecar"]) == (
        True, 0, True, _rows(sx_files), {"eq": True, "differ": 0}, {"shards": len(plan), "eq": True},
        {"row_groups": sum(pq.read_metadata(f).num_row_groups for f in sx_files), "eq": True})
    assert (m["names"]["eq"], m["names"]["versions"] == m["names"]["names"], m["names"]["names"]["rows"]) == (
        True, True, _rows((new / "names" / "sx").glob("*.parquet")))
    members = pq.read_table(new / "drill" / "aliases.parquet").num_rows
    cells = m["catalog"]["cells"]
    assert (cells["eq"], cells["pred"] == cells["succ"], cells["succ"]["rows"], m["catalog"]["members"]) == (
        True, True, _rows([new / "catalog" / "cells.parquet"]),
        {"pred": members, "catalog/members.parquet": members, "long headers": members, "drill/aliases.parquet": members})
    drill = m["drill"]
    meta = json.loads((new / "drill" / "meta.json").read_text())
    listed = sum(meta[f"{k}_{s}"]["files"] + 2 for k in scv.KINDS for s in ("roots", "rollups"))
    roots = {k: _rows((new / "drill" / k / "roots").glob("*.parquet")) for k in scv.KINDS}
    assert (drill["files"], drill["long"], {k: v for k, v in drill["short"].items() if k != "members"}) == (
        {"listed": listed, "missing": 0},
        {"members": members, "differ": 0, "roots": roots["long"], "orphans": 0, "digests": {"eq": True, "differ": 0}},
        {"differ": 0, "roots": roots["short"], "orphans": 0})
    assert (roots["long"] > 0, roots["short"] > 0, drill["short"]["members"] > 0) == (True, True, True)


def test_a_generation_without_anchored_search_is_checked_without_it(anchorless, tmp_path):
    """Neither side has anchored search (a base built `-A`): the check passes, with no name index to compare."""
    store = _copy(anchorless, tmp_path)
    _compact(store, tmp_path)
    m = json.loads((store / sn.PREFIX / "g.c001" / scv.MARKER).read_text())
    assert (m["pass"], m["failures"], m["anchored"], m["names"]) == (True, [], "neither", None)


# ── A corrupted compaction publishes nothing ───────────────────────────────


def _failing(world: dict, tmp_path: Path, fold) -> dict:
    """A compaction whose fold is `fold(c.fold)`: it raises (the check failed) and nothing of `g.c001` reaches the
    store, the pointer and `g` as they were. Returns the marker left in the work dir."""
    store = _copy(world, tmp_path)
    c = sk.compactor()
    with pytest.raises(SystemExit) as e:
        _compact(store, tmp_path, replace(c, fold=fold(c.fold)))
    root = store / sn.PREFIX
    assert (sorted(p.name for p in root.iterdir()), _sizes(root / "g")) == (sorted(p.name for p in (world["store"] / sn.PREFIX).iterdir()),
                                                                             _sizes(world["store"] / sn.PREFIX / "g"))
    out = tmp_path / "w" / "store" / sn.PREFIX / "g.c001"
    m = json.loads((out / scv.MARKER).read_text())
    more = len(m["failures"]) - 1
    assert (m["pass"], str(e.value)) == (False, f"compact g → g.c001: {scv.REASON}: {m['failures'][0]}" + (f" (+{more} more)" if more else "")
                                         + f"; nothing published, {ar.CURRENT} unchanged (the check: {out})")
    return m


def _after(edit):
    """A fold wrapper: the real fold, then `edit(out)` on the new generation."""
    def wrap(fold):
        def go(gen_dir, out, work, **kw):
            got = fold(gen_dir, out, work, **kw)
            edit(out)
            return got
        return go
    return wrap


def _rewrite(path: Path, fn) -> tuple[list[dict], list[dict]]:
    """`path`'s rows rewritten by `fn(rows) -> rows`, its schema kept. Returns (before, after)."""
    t = pq.read_table(path)
    before = t.to_pylist()
    after = fn([dict(r) for r in before])
    pq.write_table(pa.Table.from_pylist(after, schema=t.schema), path)
    return before, after


def _p3_rows(new: Path) -> dict[str, int]:
    """The successor's suffix rows per three-character prefix."""
    return dict(duckdb.connect().execute(f"SELECT substring(s, 1, 3), count(*) FROM read_parquet('{new}/sx/*.parquet') GROUP BY 1").fetchall())


def test_a_dropped_version_fails(pristine, tmp_path):
    """A version dropped from the new `cintervals/r0000`: that range's fold differs, the dropped row named; the name
    index, rebuilt from the fold, no longer matches the versions either."""
    done: dict = {}

    def edit(out: Path) -> None:
        before, after = _rewrite(out / "cintervals" / "r0000.parquet", lambda rows: rows[1:])
        done.update(row=before[0], was=len(before), names=_rows((out / "names" / "sx").glob("*.parquet")))

    m = _failing(pristine, tmp_path, _after(edit))
    assert done["row"]["depth"] >= 1
    assert m["failures"] == [f"r0000 cintervals: fold differs: predecessor {done['was']:,} rows, successor {done['was'] - 1:,}",
                             f"names: not the successor's versions: {done['names'] - 1:,} rows expected, {done['names']:,} found"]
    assert m["ranges"][0]["diff"] == {"missing": [done["row"]], "extra": []}
    assert [r["eq"] for r in m["ranges"]] == [False, True]


def test_a_changed_suffix_row_fails(pristine, tmp_path):
    """A suffix row's `size` changed in the new `sx/s0000` (the shard and its sidecar rewritten as the writer writes
    them, so only the content is wrong): its prefix differs, named with both sides' rows."""
    done: dict = {}

    def edit(out: Path) -> None:
        path = out / "sx" / "s0000.parquet"
        rows = pq.read_table(path).to_pylist()
        rows[0] = {**rows[0], "size": rows[0]["size"] + 1}
        sa._write_shard(pa.Table.from_pylist(rows, schema=sn.SX_SCHEMA).to_batches(), out, 0, sn.SX_RG)
        side = pa.concat_tables([pq.read_table(p) for p in sorted((out / "sidecar").glob("*.parquet"))])
        pq.write_table(side, out / "sidecar.parquet", compression=sa.CODEC, row_group_size=1 << 20)
        done.update(p3=rows[0]["s"][:3], p3s=_p3_rows(out))

    m = _failing(pristine, tmp_path, _after(edit))
    n = done["p3s"][done["p3"]]
    assert m["failures"] == [f"sx: 1 of {len(done['p3s']):,} prefixes differ (first {done['p3']!r}: predecessor {n:,} rows, successor {n:,})"]
    assert (m["sx"]["first"], m["sx"]["plan"]["eq"], m["sx"]["sidecar"]["eq"]) == ([{"p3": done["p3"], "pred": n, "succ": n}], True, True)


def test_a_changed_root_fails(pristine, tmp_path):
    """A long root's `size` changed in the new `drill/long/roots/r0000`: every member of its class reads other roots
    than the predecessor's, and the recorded digests no longer sum the roots."""
    done: dict = {}

    def edit(out: Path) -> None:
        def bump(rows):
            done["q"] = rows[0]["q"]
            return [{**rows[0], "size": rows[0]["size"] + 1}, *rows[1:]]
        _rewrite(out / "drill" / "long" / "roots" / "r0000.parquet", bump)
        al = pq.read_table(out / "drill" / "aliases.parquet").to_pylist()
        done["class"] = sorted(r["q"] for r in al if r["canonical"] == done["q"])
        done["members"] = len(al)
        done["n"] = sum(1 for r in pq.read_table(out / "drill" / "long" / "roots").to_pylist() if r["q"] == done["q"])

    m = _failing(pristine, tmp_path, _after(edit))
    k, first, n = len(done["class"]), done["class"][0], done["n"]
    assert m["failures"] == [f"drill long: {k:,} of {done['members']:,} members' roots differ (first {first!r}: predecessor {n:,} roots, successor {n:,})",
                             f"drill long: {scv.DIGESTS} isn't the roots' digests for {k:,} members"]
    assert ([r["q"] for r in m["drill"]["long"]["first"]], m["drill"]["short"]["differ"]) == (done["class"][:scv.DIFF_ROWS], 0)


def test_a_duplicated_cell_fails(pristine, tmp_path):
    """A catalog cell duplicated in the new `catalog/cells.parquet`: the cells' fold differs, the extra row named."""
    done: dict = {}

    def edit(out: Path) -> None:
        def dup(rows):
            j = next(j for j, r in enumerate(rows) if r["bucket"] != "")
            done.update(row=rows[j], was=len(rows))
            return [*rows[:j], rows[j], *rows[j:]]
        _rewrite(out / "catalog" / "cells.parquet", dup)

    m = _failing(pristine, tmp_path, _after(edit))
    assert m["failures"] == [f"catalog cells: fold differs: predecessor {done['was']:,} rows, successor {done['was'] + 1:,}"]
    assert m["catalog"]["cells"]["diff"] == {"missing": [], "extra": [done["row"]]}


def _without_last_run(fold):
    def go(gen_dir, out, work, **kw):
        return fold(gen_dir, out, work, **{**kw, "runs": kw["runs"][:-1]})
    return go


def _kind(failure: str) -> str:
    """A failure's part: its text before the first `:` (a range's without its number)."""
    head = failure.split(":", 1)[0]
    return "rNNNN cintervals" if head.endswith(" cintervals") else head


def test_a_run_left_out_of_the_fold_fails(pristine, tmp_path):
    """The newest run (`ids[4]`) left out: its scan is missing from the roster, and every part the run changed differs:
    the versions of each range, the suffix shards, the catalog's cells, the long members first seen in it (missing from
    each of the successor's lists of them) and both kinds' roots."""
    m = _failing(pristine, tmp_path, _without_last_run)
    ids = pristine["ids"]
    stamp = sn.scan_epoch(ids[4])
    gen = pristine["store"] / sn.PREFIX / "g"
    keys = lambda run: set(pq.read_table(gen / run / "drill" / "aliases.parquet").column("q").to_pylist())  # noqa: E731
    new = sorted(keys(pristine["runs"][1]) - keys(pristine["runs"][0]))
    assert m["roster"] == {"pred": 5, "succ": 4, "eq": False, "first": {"at": 4, "pred": [ids[4], stamp], "succ": None},
                           "entries_eq": False, "doc_eq": True}
    assert m["failures"][0] == f"roster: scan 4 differs: predecessor {ids[4]} @ {stamp}, successor none"
    assert sorted({_kind(f) for f in m["failures"]}) == ["catalog cells", "drill long", "drill short", "members", "rNNNN cintervals", "roster", "sx"]
    assert (len(new) > 0, [f for f in m["failures"] if _kind(f) == "members"]) == (True, [
        f"members: the successor's {name} isn't the predecessor's long members: {len(new):,} missing, 0 extra (e.g. {new[0]!r} missing)"
        for name in ("catalog/members.parquet", "long headers", "drill/aliases.parquet")])


def test_a_scan_left_out_of_scans_json_fails(pristine, tmp_path):
    """`scans.json` without the newest scan: the roster differs, and the successor's manifest no longer lists its
    scans; every fold still agrees."""
    def drop_scan(out: Path) -> None:
        doc = json.loads((out / "scans.json").read_text())
        (out / "scans.json").write_text(json.dumps({**doc, "scans": doc["scans"][:-1]}, indent=1) + "\n")

    m = _failing(pristine, tmp_path, _after(drop_scan))
    ids = pristine["ids"]
    assert m["failures"] == [f"roster: scan 4 differs: predecessor {ids[4]} @ {sn.scan_epoch(ids[4])}, successor none",
                             f"manifest: the successor's manifests/{ids[4]}.json doesn't list its scans"]


def test_anchored_search_lost_fails(pristine, tmp_path):
    """The predecessor's base has anchored search and the new generation lost its name index: it fails, naming it."""
    m = _failing(pristine, tmp_path, _after(lambda out: shutil.rmtree(out / "names")))
    assert (m["failures"], m["anchored"], m["names"]) == (["anchored search: the predecessor's base has it, the successor lacks names/"],
                                                          "predecessor only", None)


def test_digests_lost_fails(pristine, tmp_path):
    """The new generation lost `drill/digests-long.parquet` while its predecessor's base has one: it fails, naming it."""
    assert (pristine["store"] / sn.PREFIX / "g" / scv.DIGESTS).is_file()
    m = _failing(pristine, tmp_path, _after(lambda out: (out / scv.DIGESTS).unlink()))
    assert (m["failures"], m["drill"]["long"]["digests"]) == ([f"drill long: the successor has no {scv.DIGESTS}, its predecessor's base has one"], None)


# ── verify-compaction: a compaction that already happened ─────────────────


def _verify(store: Path, tmp_path: Path, *extra: str):
    return CliRunner().invoke(scv.verify_compaction_cmd, ["-o", str(store), "-g", "g.c001", "-w", str(tmp_path / "wv"), "-p", "2", "-M", tree_mem(), *extra],
                              catch_exceptions=False)


def test_verify_compaction_reads_a_held_predecessor(pristine, tmp_path):
    """The predecessor deleted from the store but held at another root (`-F`, laid out as the generation itself):
    `verify-compaction` writes the marker the compaction wrote (`from_root` added), and moves no pointer. Without `-F`
    it has nothing to read; a root holding another generation is refused."""
    store = _copy(pristine, tmp_path)
    _compact(store, tmp_path)
    root = store / sn.PREFIX
    inline = json.loads((root / "g.c001" / scv.MARKER).read_text())
    hold = tmp_path / "hold" / "g"
    shutil.copytree(root / "g", hold)
    for p in [p for p in (root / "g").rglob("*") if p.is_file() and p.name != ar.SUCCESSOR]:
        p.unlink()
    (root / "g.c001" / scv.MARKER).unlink()
    before = _sizes(root)
    with pytest.raises(SystemExit) as e:
        scv.verify_store(Store(str(store)), "g.c001", tmp_path / "w0", log=lambda m: None)
    assert str(e.value) == f"{store}/{sn.PREFIX}/g: no scans.json: the predecessor g isn't there to verify g.c001 against"
    with pytest.raises(SystemExit) as e:
        scv.verify_store(Store(str(store)), "g.c001", tmp_path / "w1", from_root=str(root / "g.c001"), log=lambda m: None)
    assert str(e.value) == f"{root / 'g.c001'}: not g as g.c001's {ar.COMPACTION} records it (its runs, base scans or successor differ)"
    res = _verify(store, tmp_path, "-F", str(hold))
    assert res.exit_code == 0, res.output
    written = json.loads((root / "g.c001" / scv.MARKER).read_text())
    assert (_timeless(json.loads(res.stdout)), _timeless(written)) == ({**_timeless(inline), "from_root": str(hold)},) * 2
    assert _sizes(root) == {**before, f"g.c001/{scv.MARKER}": (root / "g.c001" / scv.MARKER).stat().st_size}


def test_verify_compaction_after_scans_appended_to_the_successor(chain, tmp_path):
    """`g.c001` checked again after a scan was appended to it (a manifest newer than its own beside it) and it was
    compacted in turn: the marker its compaction wrote, its own manifest the one compared."""
    store = _copy(chain, tmp_path)
    ids = chain["ids"]
    new = store / sn.PREFIX / "g.c001"
    inline = json.loads((new / scv.MARKER).read_text())
    (new / scv.MARKER).unlink()
    doc = scv.verify_store(Store(str(store)), "g.c001", tmp_path / "w", log=lambda m: None)
    assert sorted(p.name for p in (new / "manifests").iterdir()) == [f"{ids[3]}.json", f"{ids[4]}.json"]
    assert (doc["own_manifest"], _timeless(doc), _timeless(json.loads((new / scv.MARKER).read_text()))) == (
        {"key": f"manifests/{ids[3]}.json", "runs": 0, "eq": True}, _timeless(inline), _timeless(inline))


def test_a_staged_predecessor_is_read_from_its_copy(pristine, tmp_path):
    """The predecessor's suffix shards and drill roots copied onto the work disk first (`stage on`; a compaction's `auto`
    does it for a predecessor read off the bucket's mount, from its store URL): the check reads only the copies (the
    originals are deleted once they're staged) and writes the marker the compaction wrote, with what it staged and the
    stage's seconds, then deletes the copies. The compaction's own check, its predecessor on the work disk, staged nothing."""
    store = _copy(pristine, tmp_path)
    _compact(store, tmp_path)
    root = store / sn.PREFIX
    pred, succ = root / "g", root / "g.c001"
    inline = json.loads((succ / scv.MARKER).read_text())
    hold = tmp_path / "hold"
    shutil.copytree(pred, hold)
    tiers = scv.tiers_of(pred, json.loads((pred / inline["manifest"]).read_text())["runs"])
    big = [p for tr in tiers for p in [*tr.files("sx"), *(f for k in scv.KINDS for f in scv.roots_files(tr.root, k, tr.drill_meta()))]]
    staged = {"files": len(big), "bytes": sum(p.stat().st_size for p in big)}
    assert (len(big) > len(tiers), [len(tr.files("sx")) > 0 for tr in tiers]) == (True, [True] * len(tiers))

    def log(m: str) -> None:
        if m.startswith("verify stage: ") and " of shards and roots from " in m:
            for p in big:
                p.unlink()

    work = tmp_path / "wc"
    doc = scv.check(pred, succ, work, old="g", new="g.c001", manifest=inline["manifest"], threads=2, mem=tree_mem(), stage="on",
                    source=str(hold), log=log)
    assert (inline["staged"], list(inline["times"]), list(doc["times"])) == (
        None, ["versions", "sx", "names", "catalog", "drill"], ["versions", "stage", "sx", "names", "catalog", "drill"])
    assert (_timeless(doc), [p.exists() for p in big], (work / scv.STAGE_DIR).exists()) == (
        {**_timeless(inline), "staged": staged}, [False] * len(big), False)


# ── The gate: a predecessor goes only once its successor is verified ──────


@pytest.fixture(scope="module")
def chain(fixture, tmp_path_factory) -> dict:  # noqa: F811
    """`g` → `g.c001` → `g.c002` (`add` compacting when level 1 is due, then forced), `g.c002` current; both markers pass."""
    root, scans, _ = fixture
    ids = scan_ids(scans)
    tmp = tmp_path_factory.mktemp("scv-chain")
    store = tmp / "store"
    with _small_groups():
        _build(root, scans, store, tmp / "wb", through=ids[1])
        _add(root, scans, store, tmp / "wa1", ids[2], "-C", "1")
        _add(root, scans, store, tmp / "wa2", ids[3], "-C", "1")
        _add(root, scans, store, tmp / "wa3", ids[4], "-C", "1", "-K")
    prefix = store / sn.PREFIX
    assert (json.loads((prefix / ar.CURRENT).read_text()), [json.loads((prefix / g / scv.MARKER).read_text())["pass"] for g in ("g.c001", "g.c002")]) == (
        {"gen": "g.c002"}, [True, True])
    return {"store": store, "ids": ids}


@pytest.fixture
def gated(chain, tmp_path) -> dict:
    """`chain` copied, a clock past the grace, and markers to put in place of `g.c001`'s (`g` → `g.c001`) and `g.c002`'s."""
    store = _copy(chain, tmp_path)
    prefix = store / sn.PREFIX
    out = {"store": store, "now": time.time() + sg.GRACE_S + 60, "paths": {g: prefix / g / scv.MARKER for g in ("g.c001", "g.c002")}}
    out["markers"] = {g: {"none": None, "failed": {**(good := json.loads(p.read_text())), "pass": False}, "other": {**good, "from": "f"}, "passing": good}
                      for g, p in out["paths"].items()}
    return out


def _put(marker: Path, doc: dict | None) -> None:
    marker.unlink(missing_ok=True)
    if doc is not None:
        marker.write_text(json.dumps(doc) + "\n")


#: Per `g.c001`'s marker (`g.c002`'s passing): `g` waits on it, and `g.c001` with it (the check reads both).
HELD = [("g", "keep", scv.REASON), ("g.c001", "keep", f"needed to verify g ({scv.REASON})"), ("g.c002", "keep", "current")]
GONE = [("g", "delete", None), ("g.c001", "delete", None), ("g.c002", "keep", "current")]
#: `g.c001`'s marker passing, `g.c002`'s not: `g` may go, `g.c001` waits on `g.c002`'s.
WAITING = [("g", "delete", None), ("g.c001", "keep", scv.REASON), ("g.c002", "keep", "current")]


def test_store_gc_waits_on_a_passing_marker(gated):
    """`store-gc -t static-names -k g.c002` past the grace: a compaction's predecessor stays (`compaction not
    content-verified`) until its successor's marker passes and names it, and that successor stays meanwhile."""
    st = Store(str(gated["store"]))
    plan = lambda: [(r["gen"], r["action"], r["reason"]) for r in sg.plan(st, "static-names", ["g.c002"], lineage_only=False, grace_s=0, now=gated["now"])]  # noqa: E731
    plans = {}
    for k, doc in gated["markers"]["g.c001"].items():
        _put(gated["paths"]["g.c001"], doc)
        plans[k] = plan()
    assert plans == {"none": HELD, "failed": HELD, "other": HELD, "passing": GONE}
    _put(gated["paths"]["g.c002"], gated["markers"]["g.c002"]["failed"])
    assert plan() == WAITING


def test_generation_gc_waits_on_a_passing_marker(gated):
    """`generation-gc` over the static store and a copy: a predecessor stays until its successor's marker passes and
    names it, in each copy, and its successor with it."""
    store = gated["store"]
    copy = store.parent / "copy"
    shutil.copytree(store, copy)
    stores = [Store(str(store)), Store(str(copy))]
    plan = lambda: [(r["gen"], r["action"], r["reason"]) for r in ggc.plan(stores, sn.PREFIX, [], now=gated["now"], grace_s=0)[1]]  # noqa: E731
    plans = {}
    for k, doc in gated["markers"]["g.c001"].items():
        for root in (store, copy):
            _put(root / sn.PREFIX / "g.c001" / scv.MARKER, doc)
        plans[k] = plan()
    assert plans == {"none": HELD, "failed": HELD, "other": HELD, "passing": GONE}
    _put(copy / sn.PREFIX / "g.c001" / scv.MARKER, None)
    assert plan() == HELD
    _put(copy / sn.PREFIX / "g.c001" / scv.MARKER, gated["markers"]["g.c001"]["passing"])
    for root in (store, copy):
        _put(root / sn.PREFIX / "g.c002" / scv.MARKER, gated["markers"]["g.c002"]["failed"])
    assert plan() == WAITING


def test_the_gate_is_the_interval_stores(gated):
    """One marker, one gate: the static store's verdicts are `interval_compact_verify`'s over its prefix."""
    st = Store(str(gated["store"]))
    _put(gated["paths"]["g.c001"], None)
    assert (scv.MARKER, scv.REASON, icv.verdict(st, sn.PREFIX, "g", "g.c001"), icv.verdict(st, sn.PREFIX, "g.c001", "g.c002")) == (
        icv.MARKER, icv.REASON, "no marker", None)
