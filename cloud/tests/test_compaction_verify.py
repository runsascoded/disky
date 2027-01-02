"""`disky_cloud.interval_compact_verify`: a compacted interval-store generation checked against its predecessor before it is
published (specs/compaction-verify.md, phase 1). A clean compaction passes with every range's rows and digests equal on
both sides; each corruption of the new generation (a row dropped, a `vt` or a change column changed, a version
duplicated, a run left out of the fold, a scan left out of `scans.json`) fails with its reason, and nothing of it is
published; `pv`'s islands cut differently from `pvl`'s pieces answer the same. `verify-compaction` writes the same marker
for a compaction that already happened (a predecessor held at another root, `-F`; split over tasks), and a predecessor
leaves the store (`prune_predecessors`, `store-gc`, `generation-gc`) only once its successor's marker passes and names
it."""
from __future__ import annotations

import json
import re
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
from disky_cloud import interval_compact as ic
from disky_cloud import interval_compact_verify as icv
from disky_cloud import interval_local as il
from disky_cloud import interval_store as ist
from disky_cloud import static_local as sl
from disky_cloud import store_gen_gc as sg
from disky_cloud.blobstore import Store
from disky_cloud.static_names import OPEN

from test_interval_compact import DATES, RG, add, build, files, make_world

#: Two scans in the base, three appended: runs `D2_D3` (L1, a carry's) and `D4`.
SCANS = DATES[:5]
RUNS = [ar.run_key(DATES[2], DATES[3]), ar.run_key(DATES[4], DATES[4])]
TABLES = ["pvl", "sv", "svt"]
#: Who answers each digest (`interval_compact_verify.ALSO`), with the owner axis and no object identity.
ANSWERS = {
    "pv": ["pred", "pv", "pvl", "served/path"],
    "pvl": ["pred", "pvl", "served/bysize", "served/path"],
    "rd": ["pred", "pvl", "rd", "served/path", "served/reads"],
    "sv": ["pred", "served/slices", "served/slices-bysize-user", "sv"],
    "svt": ["pred", "served/slices-bytotal", "svt"],
}


@pytest.fixture(scope="module")
def pristine(tmp_path_factory) -> dict:
    """A store before its compaction: `g` (the base over two scans, the pointer naming it) and three scans appended."""
    tmp = tmp_path_factory.mktemp("cv")
    world = make_world(tmp / "scans", True)
    store = tmp / "store"
    build(world, store, tmp / "wb", "g", DATES[1])
    for d in DATES[2:5]:
        add(world, store, tmp / "wa", "-t", d, "-C", "none")
    ar.set_current(Store(str(store)), ist.PREFIX, "g")
    return {"world": world, "store": store}


def _copy(pristine: dict, tmp_path: Path) -> Path:
    store = tmp_path / "store"
    shutil.copytree(pristine["store"], store)
    return store


def _compact(store: Path, tmp_path: Path, c: ar.Compactor | None = None) -> dict:
    return ar.run_compaction(Store(str(store)), c or ic.compactor(RG), "g", store, tmp_path / "w", policy=ar.NEVER, force=True, threads=2,
                             mem=tree_mem(), log=lambda m: None, now=0.0)


def _manifest(store: Path) -> str:
    return ar.newest_runs(store / ist.PREFIX / "g")[0]


def _stamps() -> list[int]:
    from disky_cloud import static_names as sn

    return [sn.scan_epoch(d) for d in SCANS]


def _timeless(m: dict) -> dict:
    return {**m, "time": None, "s": None}


def test_a_compaction_is_verified_before_it_is_published(pristine, tmp_path):
    """A clean compaction: its marker in the new generation names the predecessor, its manifest, runs and seed, and
    passes; per range, each table's predecessor fold equals the new range file (rows: the file's); per digest, every
    relation that answers it gives the predecessor's `D`, which recomputed here from `served/reads` agrees."""
    store = _copy(pristine, tmp_path)
    doc = _compact(store, tmp_path)
    new = store / ist.PREFIX / "g.c001"
    m = json.loads((new / icv.MARKER).read_text())
    assert (m["from"], m["gen"], m["manifest"], m["runs"], m["seed"], m["pass"], m["failures"]) == (
        "g", "g.c001", _manifest(pristine["store"]), RUNS, icv.default_seed("g", "g.c001"), True, [])
    assert (m["roster"], m["key_ranges"]) == ({"pred": 5, "succ": 5, "eq": True}, {"k": 3, "eq": True})
    rows = lambda t, i: pq.read_metadata(new / t / f"r{i:04d}.parquet").num_rows  # noqa: E731
    assert [(r["range"], {t: (x["pred"] == x["succ"], x["eq"], x["succ"]["rows"]) for t, x in r["tables"].items()}) for r in m["ranges"]] == [
        (f"r{i:04d}", {t: (True, True, rows(t, i)) for t in TABLES}) for i in range(3)]
    assert {t: sum(r["tables"][t]["succ"]["rows"] for r in m["ranges"]) for t in TABLES} == {t: doc["compact"]["rows"][t] for t in TABLES}
    assert {d: sorted(a["D"]) for d, a in m["answers"].items()} == ANSWERS
    assert {d: (a["eq"], len(set(a["D"].values()))) for d, a in m["answers"].items()} == {d: (True, 1) for d in ANSWERS}
    w = dict(icv.weights(_stamps(), m["seed"]))
    con = duckdb.connect()
    reads = con.execute(f"SELECT hash(depth, path, last_read), vf, vt FROM read_parquet('{new}/served/reads.parquet') WHERE last_read >= 0").fetchall()
    want = sum(h * (w[vt] - w[vf]) for h, vf, vt in reads) % 2**64
    assert (len(reads) > 0, m["answers"]["rd"]["D"]["served/reads"]) == (True, f"{want:016x}")


# ── A corrupted compaction publishes nothing ───────────────────────────────


def _rewrite(path: Path, fn) -> tuple[list[dict], list[dict]]:
    """`path`'s rows rewritten by `fn(rows) -> rows`, its schema kept. Returns (before, after)."""
    t = pq.read_table(path)
    before = t.to_pylist()
    after = fn([dict(r) for r in before])
    pq.write_table(pa.Table.from_pylist(after, schema=t.schema), path)
    return before, after


def _failing(pristine: dict, tmp_path: Path, fold) -> dict:
    """A compaction whose fold is `fold(c.fold)`: it raises (the check failed) and nothing of `g.c001` reaches the
    store, the pointer and `g` as they were. Returns the marker left in the work dir, with the error."""
    store = _copy(pristine, tmp_path)
    c = ic.compactor(RG)
    with pytest.raises(SystemExit) as e:
        _compact(store, tmp_path, replace(c, fold=fold(c.fold)))
    root = store / ist.PREFIX
    assert (json.loads((root / ar.CURRENT).read_text()), sorted(p.name for p in root.iterdir()), files(root / "g")) == (
        {"gen": "g"}, [ar.CURRENT, "g"], files(pristine["store"] / ist.PREFIX / "g"))
    out = tmp_path / "w" / "store" / ist.PREFIX / "g.c001"
    m = json.loads((out / icv.MARKER).read_text())
    more = len(m["failures"]) - 1
    assert (m["pass"], str(e.value)) == (False, f"compact g → g.c001: {icv.REASON}: {m['failures'][0]}" + (f" (+{more} more)" if more else "")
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


def _row_edit(fn):
    """Edits `pvl/r0000.parquet` by `fn(rows) -> (rows, missing, extra)`; records what it did in `done`."""
    done: dict = {}

    def edit(out: Path) -> None:
        def apply(rows):
            rows, done["missing"], done["extra"] = fn(rows)
            done["n"] = len(rows)
            return rows
        before, _ = _rewrite(out / "pvl" / "r0000.parquet", apply)
        done["was"] = len(before)
    return edit, done


def _drop(rows):
    return rows[1:], [rows[0]], []


def _reopen(rows):
    j = next(j for j, r in enumerate(rows) if r["vt"] != OPEN)
    changed = {**rows[j], "vt": OPEN}
    return [*rows[:j], changed, *rows[j + 1:]], [rows[j]], [changed]


def _resize(rows):
    changed = {**rows[0], "size": rows[0]["size"] + 1}
    return [changed, *rows[1:]], [rows[0]], [changed]


def _duplicate(rows):
    return [rows[0], *rows], [], [rows[0]]


@pytest.mark.parametrize("fn", [_drop, _reopen, _resize, _duplicate], ids=["dropped-row", "changed-vt", "changed-size", "duplicated-version"])
def test_a_corrupted_range_file_fails(pristine, tmp_path, fn):
    """One row of the new `pvl/r0000` dropped, reopened (`vt` open), resized, or duplicated: the fold differs (its rows,
    the predecessor's and the successor's, named), and so does each digest the row's columns feed, as `pvl` answers it
    (`rd` only for a read row, never for a size); `pv`, `rd` and the served sorts still agree."""
    edit, done = _row_edit(fn)
    m = _failing(pristine, tmp_path, _after(edit))
    row = (done["missing"] or done["extra"])[0]
    digests = ["pvl", "pv", *(["rd"] if row["last_read"] >= 0 and fn is not _resize else [])]
    assert m["failures"] == [f"r0000 pvl: fold differs: predecessor {done['was']:,} rows, successor {done['n']:,}",
                             *(f"r0000 answers {d}: pvl differs from the predecessor's" for d in digests)]
    assert m["ranges"][0]["tables"]["pvl"]["diff"] == {"missing": done["missing"], "extra": done["extra"]}
    assert [(r["range"], [t for t, x in r["tables"].items() if not x["eq"]]) for r in m["ranges"]] == [("r0000", ["pvl"]), ("r0001", []), ("r0002", [])]


def _kinds(failures: list[str]) -> list[str]:
    """Each failure without its range or counts: `<table>: fold differs`, `answers <digest>: <who> differs …`,
    `answers: <who>: versions bounded outside …`, `roster: …`; sorted, once each."""
    out = set()
    for f in failures:
        f = re.sub(r"^r\d{4} ", "", f)
        f = re.sub(r"fold differs: .*", "fold differs", f)
        f = re.sub(r": [\d,]+ versions", ": versions", f)
        out.add(f)
    return sorted(out)


def _without_last_run(fold):
    def go(gen_dir, out, work, **kw):
        return fold(gen_dir, out, work, **{**kw, "runs": kw["runs"][:-1]})
    return go


def test_a_run_left_out_of_the_fold_fails(pristine, tmp_path):
    """The newest run (`D4`) left out: its scan is missing from the roster, every table's fold differs, the
    predecessor's versions bounded at that scan lie outside the successor's, and every digest differs."""
    m = _failing(pristine, tmp_path, _without_last_run)
    assert m["roster"] == {"pred": 5, "succ": 4, "eq": False, "first": {"at": 4, "pred": [DATES[4], _stamps()[4]], "succ": None}}
    assert _kinds(m["failures"]) == sorted([
        *(f"{t}: fold differs" for t in TABLES),
        *(f"answers {d}: {p} differs from the predecessor's" for d, ps in ANSWERS.items() for p in ps if p != "pred"),
        *(f"answers: pred:{t}: versions bounded outside the successor's scans" for t in TABLES),
        f"roster: scan 4 differs: predecessor {DATES[4]} @ {_stamps()[4]}, successor none",
    ])


def test_a_scan_left_out_of_scans_json_fails(pristine, tmp_path):
    """`scans.json` without the newest scan: the roster differs, and every relation's versions bounded at that scan lie
    outside the successor's scans; the folds still agree. A piece bounded there drops out of its sum, an island spanning
    it doesn't, so the islands (`pv`, `rd` and the `reads` sort cut from `rd`) no longer answer as the pieces do."""
    def drop_scan(out: Path) -> None:
        doc = json.loads((out / "scans.json").read_text())
        (out / "scans.json").write_text(json.dumps({**doc, "scans": doc["scans"][:-1]}, indent=1) + "\n")

    m = _failing(pristine, tmp_path, _after(drop_scan))
    assert m["roster"] == {"pred": 5, "succ": 4, "eq": False, "first": {"at": 4, "pred": [DATES[4], _stamps()[4]], "succ": None}}
    assert [t for r in m["ranges"] for t, x in r["tables"].items() if not x["eq"]] == []
    assert _kinds(m["failures"]) == sorted([
        "answers pv: pv differs from the predecessor's",
        "answers rd: rd differs from the predecessor's",
        "answers rd: served/reads differs from the predecessor's",
        *(f"answers: {p}: versions bounded outside the successor's scans" for p in {*(f"pred:{t}" for t in TABLES), *(p for ps in ANSWERS.values() for p in ps if p != "pred")}),
        f"roster: scan 4 differs: predecessor {DATES[4]} @ {_stamps()[4]}, successor none",
    ])


def _split_island(shift: int, done: dict):
    """Splits `pv/r0000`'s first island spanning a scan into two at that scan, the second's size moved by `shift`;
    `done["rows"]`: the file's rows before."""
    def edit(out: Path) -> None:
        stamps = _stamps()

        def split(rows):
            j, m = next((j, s) for j, r in enumerate(rows) for s in stamps if r["vf"] < s < r["vt"])
            return [*rows[:j], {**rows[j], "vt": m}, {**rows[j], "vf": m, "size": rows[j]["size"] + shift}, *rows[j + 1:]]
        done["rows"] = len(_rewrite(out / "pv" / "r0000.parquet", split)[0])
    return edit


def test_pv_islands_cut_otherwise_answer_the_same(pristine, tmp_path):
    """An island of `pv` split in two at a scan inside it (the same values both sides): the same answers at every scan,
    so the check passes, `pv`'s `D` the predecessor's; the second half's size moved, it fails on `pv` alone."""
    store = _copy(pristine, tmp_path)
    c = ic.compactor(RG)
    done: dict = {}
    _compact(store, tmp_path, replace(c, fold=_after(_split_island(0, done))(c.fold)))
    new = store / ist.PREFIX / "g.c001"
    m = json.loads((new / icv.MARKER).read_text())
    assert (m["pass"], m["answers"]["pv"]["eq"], pq.read_metadata(new / "pv" / "r0000.parquet").num_rows) == (True, True, done["rows"] + 1)
    bad = _failing(pristine, tmp_path / "shifted", _after(_split_island(1, {})))
    assert bad["failures"] == ["r0000 answers pv: pv differs from the predecessor's"]


# ── verify-compaction: a compaction that already happened ─────────────────


def _verify(store: Path, tmp_path: Path, *extra: str):
    return CliRunner().invoke(icv.verify_compaction_cmd, ["-o", str(store), "-g", "g.c001", "-w", str(tmp_path / "wv"), "-p", "2", "-M", tree_mem(), *extra],
                              catch_exceptions=False)


def test_verify_compaction_reads_a_held_predecessor(pristine, tmp_path):
    """The predecessor pruned from the store but held at another root (`-F`, laid out as the generation itself):
    `verify-compaction` writes the marker the compaction wrote (`from_root` added), and moves no pointer. Without `-F`
    it has nothing to read; a root holding another generation is refused."""
    store = _copy(pristine, tmp_path)
    _compact(store, tmp_path)
    root = store / ist.PREFIX
    inline = json.loads((root / "g.c001" / icv.MARKER).read_text())
    hold = tmp_path / "hold" / "g"
    shutil.copytree(root / "g", hold)
    for p in [p for p in (root / "g").rglob("*") if p.is_file() and p.name != ar.SUCCESSOR]:
        p.unlink()
    (root / "g.c001" / icv.MARKER).unlink()
    pointers = files(root / "g"), (root / ar.CURRENT).read_text()
    with pytest.raises(SystemExit) as e:
        icv.verify_store(Store(str(store)), "g.c001", tmp_path / "w0", log=lambda m: None)
    assert str(e.value) == f"{store}/{ist.PREFIX}/g: no scans.json: the predecessor g isn't there to verify g.c001 against"
    with pytest.raises(SystemExit) as e:
        icv.verify_store(Store(str(store)), "g.c001", tmp_path / "w1", from_root=str(root / "g.c001"), log=lambda m: None)
    assert str(e.value) == f"{root / 'g.c001'}: no {_manifest(pristine['store'])}, the manifest g.c001's {ar.COMPACTION} folded"
    res = _verify(store, tmp_path, "-F", str(hold))
    assert res.exit_code == 0, res.output
    written = json.loads((root / "g.c001" / icv.MARKER).read_text())
    assert (_timeless(json.loads(res.stdout)), _timeless(written)) == ({**_timeless(inline), "from_root": str(hold)},) * 2
    assert (files(root / "g"), (root / ar.CURRENT).read_text()) == pointers


def test_verify_compaction_split_over_tasks(pristine, tmp_path):
    """`-i`/`-n 2`: each task checks its share of the key ranges (task 0 the served sorts and the roster too) into a part;
    the second to finish merges them into the one-task marker, and removes the parts."""
    store = _copy(pristine, tmp_path)
    _compact(store, tmp_path)
    new = store / ist.PREFIX / "g.c001"
    inline = json.loads((new / icv.MARKER).read_text())
    (new / icv.MARKER).unlink()
    part = icv.verify_store(Store(str(store)), "g.c001", tmp_path / "w1", task=1, tasks=2, log=lambda m: None)
    assert ([r["range"] for r in part["ranges"]], (new / icv.MARKER).exists(), sorted(p.name for p in (new / icv.PARTS).iterdir())) == (
        ["r0001", "r0002"], False, ["part-1-of-2.json"])
    merged = icv.verify_store(Store(str(store)), "g.c001", tmp_path / "w0", task=0, tasks=2, log=lambda m: None)
    assert (_timeless(merged), _timeless(json.loads((new / icv.MARKER).read_text())), sorted((new / icv.PARTS).glob("*"))) == (
        _timeless(inline), _timeless(inline), [])


# ── The gate: a predecessor goes only once its successor is verified ──────


@pytest.fixture
def compacted(pristine, tmp_path) -> dict:
    """A store compacted into `g.c001` (its marker passing), a clock past the grace, and markers to put in its place."""
    store = _copy(pristine, tmp_path)
    _compact(store, tmp_path)
    marker = store / ist.PREFIX / "g.c001" / icv.MARKER
    good = json.loads(marker.read_text())
    return {"store": store, "marker": marker, "now": time.time() + sg.GRACE_S + 60, "markers": {
        "none": None, "failed": {**good, "pass": False}, "other": {**good, "from": "f"}, "passing": good}}


def _put(marker: Path, doc: dict | None) -> None:
    marker.unlink(missing_ok=True)
    if doc is not None:
        marker.write_text(json.dumps(doc) + "\n")


def test_prune_waits_on_a_passing_marker(compacted, monkeypatch):
    """`prune_predecessors` past the grace: `g` is kept (`held`) with no marker, a failing one, or one naming another
    predecessor; due with a passing one, and then deleted but for its forwarding record. `prune -n` says why."""
    st, root = Store(str(compacted["store"])), compacted["store"] / ist.PREFIX
    plans = {}
    for k, doc in compacted["markers"].items():
        _put(compacted["marker"], doc)
        plans[k] = [(p["gen"], p["into"], p["due"], p.get("held"), p["deleted"])
                    for p in ic.prune_predecessors(st, "g.c001", now=compacted["now"], dry_run=True, log=lambda m: None)]
    held = [("g", "g.c001", False, icv.REASON, 0)]
    assert plans == {"none": held, "failed": held, "other": held, "passing": [("g", "g.c001", True, None, 0)]}
    _put(compacted["marker"], None)
    monkeypatch.setattr(sl, "now", lambda: compacted["now"])
    res = CliRunner().invoke(il.prune_cmd, ["-o", str(compacted["store"]), "-n"], catch_exceptions=False)
    lines = [re.sub(r"\([\d,]+ s ago\): [\d,]+ objects, [\d,]+ B", "(<age>): <n> objects, <b> B", ln) for ln in res.stdout.splitlines() if ln.startswith("  generation ")]
    assert (res.exit_code, lines) == (0, [f"  generation g → g.c001 (<age>): <n> objects, <b> B, kept ({icv.REASON})"])
    _put(compacted["marker"], compacted["markers"]["passing"])
    done = ic.prune_predecessors(st, "g.c001", now=compacted["now"], log=lambda m: None)
    assert ([(p["gen"], p["deleted"] == p["objects"] > 0) for p in done], sorted(files(root / "g"))) == ([("g", True)], [ar.SUCCESSOR])


def test_store_gc_waits_on_a_passing_marker(compacted):
    """`store-gc -l` past the grace: the compaction's predecessor stays (`compaction not content-verified`) until its
    successor's marker passes and names it."""
    st = Store(str(compacted["store"]))
    plans = {}
    for k, doc in compacted["markers"].items():
        _put(compacted["marker"], doc)
        plans[k] = [(r["gen"], r["action"], r["reason"]) for r in sg.plan(st, "interval-store", [], lineage_only=True, grace_s=0, now=compacted["now"])]
    held = [("g", "keep", icv.REASON), ("g.c001", "keep", "current")]
    assert plans == {"none": held, "failed": held, "other": held, "passing": [("g", "delete", None), ("g.c001", "keep", "current")]}


def test_generation_gc_waits_on_a_passing_marker(compacted):
    """`generation-gc` over the interval store and a copy (the current generation's record carrying the file inventory
    it wants; the marker left out of it, so each case can put its own): the predecessor stays until its successor's
    marker passes and names it, in each copy."""
    store = compacted["store"]
    new = store / ist.PREFIX / "g.c001"
    inventory = {k: v for k, v in ar.md5s(new).items() if k != icv.MARKER}
    (new / ar.COMPACTION).write_text(json.dumps({**json.loads((new / ar.COMPACTION).read_text()), "files": inventory}) + "\n")
    copy = store.parent / "copy"
    shutil.copytree(store, copy)
    plans = {}
    for k, doc in compacted["markers"].items():
        for root in (store, copy):
            _put(root / ist.PREFIX / "g.c001" / icv.MARKER, doc)
        _, recs = ggc.plan([Store(str(store)), Store(str(copy))], ist.PREFIX, [], now=compacted["now"], grace_s=0)
        plans[k] = [(r["gen"], r["action"], r["reason"]) for r in recs]
    held = [("g", "keep", icv.REASON), ("g.c001", "keep", "current")]
    assert plans == {"none": held, "failed": held, "other": held, "passing": [("g", "delete", None), ("g.c001", "keep", "current")]}
    _put(copy / ist.PREFIX / "g.c001" / icv.MARKER, None)
    _, recs = ggc.plan([Store(str(store)), Store(str(copy))], ist.PREFIX, [], now=compacted["now"], grace_s=0)
    assert [(r["gen"], r["action"], r["reason"]) for r in recs] == held


def test_the_check_keeps_no_cache_of_what_it_read(tmp_path):
    """The check reads each file once, so its connection keeps no cache of the parquet bytes it read. With the cache
    on, gcs's c003 → c004 check grew toward DuckDB's limit while it read the served sorts."""
    con, _ = icv.connect(tmp_path, 1, tree_mem())
    assert con.execute("SELECT current_setting('enable_external_file_cache')").fetchone() == (False,)
