"""`dt-cloud scan retire` (`disky_cloud.scan_retire`): which scans it retires (the keep window, both stores' manifests, a
parity marker or a verify run now), what it deletes and keeps per class, the D1 rows it removes (exactly those, against
SQLite with the branch's D1 schema), the backup it takes first, and a dry run changing nothing."""
from __future__ import annotations

import json
import shutil
import sqlite3
from pathlib import Path

import pytest
from click.testing import CliRunner
from test_interval_local import DATES, local, world  # noqa: F401 (fixtures)

from disky_cloud import index_footer as F
from disky_cloud import scan_retire as sr
from disky_cloud.cli import main
from disky_cloud.d1_schema import replay, schema_file

LAYOUT = "idx/{id}/index/{gen}/path-index.parquet"
LAYER2 = "idx/{id}/*.parquet"
#: Every scan's index dir `g1`: the `path` sort (the store's input, a real parquet) and its siblings, sized by name.
SIBLINGS = {"path-index-bysize.parquet": 50, "path-index.rows.parquet": 30, "path-index.trigrams.parquet": 20,
            "age-pyramid-1h.parquet": 7, "age-pyramid-1h.groups.parquet": 3, "attr.tsv": 5, "meta.json": 2}
#: Scans whose dir also holds footers (unparseable stand-ins: only scans that are never verified get them).
FOOTERS = {"path-index.groups.json": 11, "path-index.groups.parquet": 13}
#: An older generation (a v1 index: its `path` sort and a coarse tier), on the first scan.
OLD_GEN = {"path-index.parquet": 9, "path-index-coarse16.parquet": 17, "path-index-coarse16.groups.json": 4}
STATIC_GEN = "s1"


class D1:
    """Every statement runs on SQLite (as D1 runs it)."""

    def __init__(self, con: sqlite3.Connection):
        self.con = con

    def __call__(self, sql, acct, tok, db_id=None):
        cur = self.con.execute(sql)
        rows = [dict(zip([c[0] for c in cur.description], r)) for r in cur.fetchall()] if cur.description else []
        self.con.commit()
        return rows

    def state(self) -> list[tuple]:
        return [
            *(("index_schema", *r) for r in self.con.execute("SELECT date, variant, gen FROM index_schema ORDER BY 1, 2")),
            *(("index_row_groups", *r) for r in self.con.execute("SELECT date, variant, gen, COUNT(*) FROM index_row_groups GROUP BY 1, 2, 3 ORDER BY 1, 2, 3")),
            *(("footer_cache", *r) for r in self.con.execute("SELECT date, variant, gen FROM footer_cache ORDER BY 1, 2")),
        ]


#: Per scan: `(variant, gen, row groups)`; every one has a pointer, and `path` a footer-LRU entry.
SEEDED = {d: [("path", "g1", 3), ("bysize", "g1", 2), ("age-pyramid-1h", "g1", 1)] for d in DATES}
SEEDED[DATES[0]] += [("coarse16", "g0", 2), ("over-time", "g1", 1)]


@pytest.fixture
def d1(monkeypatch) -> D1:
    db = D1(replay([schema_file().read_text()]))
    for d, vs in SEEDED.items():
        for v, g, n in vs:
            db.con.execute("INSERT INTO index_schema (date, variant, version, schema_json, gen, dir) VALUES (?, ?, 2, '{}', ?, ?)", (d, v, g, f"idx/{d}/index/{g}"))
            db.con.executemany("INSERT INTO index_row_groups (date, variant, gen, rg, d_min, d_max, p_min, p_max, b_max, row_start, row_end, rg_json) "
                               "VALUES (?, ?, ?, ?, 1, 1, 'a', 'b', 1, 0, 1, '[1]')", [(d, v, g, i) for i in range(n)])
        db.con.execute("INSERT INTO footer_cache (date, variant, gen, state, started_ts) VALUES (?, 'path', 'g1', 'hot', 0)", (d,))
    db.con.commit()
    monkeypatch.setattr(F, "_d1_query", db)
    monkeypatch.setattr(F, "_creds", lambda: ("tok", "acct"))
    return db


@pytest.fixture
def fx(world, local, tmp_path) -> dict:  # noqa: F811
    """A copy of the built store (base: the first four scans, then four runs), a scans root holding every scan's index
    dir (+ a layer-2 on two scans), a static index listing every scan but 07-31, and parity markers: 07-30, 08-04 and
    08-04T1236 pass, 08-02 fails, 08-03 has none."""
    store = tmp_path / "store"
    shutil.copytree(local["store"], store)
    root = tmp_path / "scans"
    by_id = {s["id"]: s for s in world["scans"]}
    for d in DATES:
        g1 = root / "idx" / d / "index" / "g1"
        g1.mkdir(parents=True)
        shutil.copyfile(world["root"] / by_id[d]["src"], g1 / "path-index.parquet")
        files = {**SIBLINGS, **(FOOTERS if d != "2026-08-03" else {})}
        for name, n in files.items():
            (g1 / name).write_bytes(b"x" * n)
    g0 = root / "idx" / DATES[0] / "index" / "g0"
    g0.mkdir()
    for name, n in OLD_GEN.items():
        (g0 / name).write_bytes(b"x" * n)
    for d in (DATES[0], "2026-08-04T1236"):
        (root / "idx" / d / "b1.parquet").write_bytes(b"x" * 100)
    sgen = store / "static-names" / STATIC_GEN
    (sgen / "manifests").mkdir(parents=True)
    (sgen / "scans.json").write_text(json.dumps({"scans": [{"id": d} for d in DATES[:4] if d != "2026-07-31"]}))
    (sgen / "manifests" / f"{DATES[-1]}.json").write_text(json.dumps({"scans": [d for d in DATES if d != "2026-07-31"]}))
    verify = store / "interval-store" / "g" / "verify"
    verify.mkdir(parents=True, exist_ok=True)
    for d, ok in (("2026-07-30", True), ("2026-08-02", False), ("2026-08-04", True), ("2026-08-04T1236", True)):
        (verify / f"{d}.json").write_text(json.dumps({"scan": d, "gen": "g", "pass": ok, "views": 9, "view_eq": 9 if ok else 7, "diffs": 0, "diff_eq": 0}))
    return {"store": store, "root": root, "path_sizes": {d: (root / "idx" / d / "index" / "g1" / "path-index.parquet").stat().st_size for d in DATES}}


def _run(fx, *extra: str) -> dict:
    args = ["scan", "retire", "-j", "-G", STATIC_GEN, "-L", LAYOUT, "-l", LAYER2, "-o", str(fx["store"]), "-s", str(fx["root"]), *extra]
    res = CliRunner().invoke(main, args, catch_exceptions=False)
    assert res.exit_code == 0, res.output
    return json.loads(res.stdout)


def test_review_refuses_changed_plan_before_backup_or_deletion(fx, tmp_path, monkeypatch):
    from disky_cloud.blobstore import Store

    src = Store(str(fx['root']))
    before = src.listing('')
    review = tmp_path / 'review.json'
    review.write_text(json.dumps({'roots': [{'root': src.root, 'files': []}], 'd1_changes': False}))
    backup_calls = []
    monkeypatch.setattr(sr, 'backup', lambda *a, **kw: backup_calls.append(True))
    with pytest.raises(ValueError) as error:
        sr.retire(src.root, [LAYOUT], iv_root=str(fx['store']), static_gen=STATIC_GEN,
                  layer2s=[LAYER2], execute=True, markers_only=True, d1=False, d1_elsewhere=True,
                  backup_root=str(tmp_path / 'backup'), review=review)
    assert str(error.value) == 'deletion review mismatch: 23 extra, 0 missing, 0 size changes; nothing deleted'
    assert backup_calls == []
    assert src.listing('') == before


def test_retirement_follows_a_compacted_static_generation(fx, d1):
    before = _run(fx)
    old = fx["store"] / "static-names" / STATIC_GEN
    target = old.with_name(STATIC_GEN + ".c001")
    old.rename(target)
    old.mkdir()
    (old / "successor.json").write_text(json.dumps({"gen": target.name, "published_at": 0}) + "\n")
    after = _run(fx)
    expected = [{**row, "reason": f"not in the static index's {target.name}"}
                if row["reason"] == f"not in the static index's {STATIC_GEN}" else row for row in before["scans"]]
    assert after == {**before, "static_gen": target.name, "scans": expected}


def _files(root: Path) -> dict[str, int]:
    return {p.relative_to(root).as_posix(): p.stat().st_size for p in sorted(root.rglob("*")) if p.is_file()}


def _statuses(report: dict) -> list[tuple]:
    return [(r["id"], r["status"], r["reason"], r["marker"]) for r in report["scans"]]


def _deleted(fx, d: str) -> dict[str, list[int]]:
    """What retiring scan `d` deletes, by class."""
    p = fx["path_sizes"][d]
    out = {"footer": [2, 24], "search": [2, 50], "sort": [2, p + 50]}
    if d == "2026-08-03":
        out["footer"] = None
    if d == DATES[0]:
        out["coarse"] = [2, 21]
        out["sort"] = [3, p + 59]
    if d in (DATES[0], "2026-08-04T1236"):
        out["layer2"] = [1, 100]
    return {k: v for k, v in sorted(out.items()) if v}


KEPT = {"age": [2, 10], "attribution": [1, 5], "snapshot": [1, 2]}


def test_static_coverage_follows_a_compacted_generation(fx, d1):
    before = _run(fx, "-m")
    root = fx["store"] / "static-names"
    (root / STATIC_GEN).rename(root / f"{STATIC_GEN}.c001")
    (root / STATIC_GEN).mkdir()
    (root / STATIC_GEN / "successor.json").write_text(json.dumps({"gen": f"{STATIC_GEN}.c001"}) + "\n")
    after = _run(fx, "-m")
    assert after["static_gen"] == f"{STATIC_GEN}.c001"
    assert [(s["id"], s["status"]) for s in after["scans"]] == [(s["id"], s["status"]) for s in before["scans"]]
    assert after["totals"] == before["totals"]


def test_the_keep_window_counts_the_deployments_scans_not_one_copys(fx, d1):
    """A copy missing the newest scans (a lean scan writes no per-scan files to R2) still keeps only the deployment's
    newest `-k`: its own last ones retire like any other."""
    for d in ("2026-08-05", "2026-08-07"):
        shutil.rmtree(fx["root"] / "idx" / d)
    assert _statuses(_run(fx))[-2:] == [
        ("2026-08-04", "retire", None, "pass"),
        ("2026-08-04T1236", "retire", None, "pass"),
    ]


def test_dry_run_reports_and_deletes_nothing(fx, d1):
    before, db_before = _files(fx["root"]), d1.state()
    store_before = _files(fx["store"])
    rep = _run(fx)
    assert _statuses(rep) == [
        ("2026-07-30", "retire", None, "pass"),
        ("2026-07-31", "skip", "not in the static index's s1", None),
        ("2026-08-02", "skip", "verify failed (7/9 views, 0/0 diffs equal)", "fail"),
        ("2026-08-03", "needs-verify", None, "missing"),
        ("2026-08-04", "retire", None, "pass"),
        ("2026-08-04T1236", "retire", None, "pass"),
        ("2026-08-05", "keep", "one of the newest 2", None),
        ("2026-08-07", "keep", "one of the newest 2", None),
    ]
    retired = ["2026-07-30", "2026-08-04", "2026-08-04T1236"]
    assert {r["id"]: r["delete"] for r in rep["scans"] if r["delete"]} == {d: _deleted(fx, d) for d in retired}
    assert {r["id"]: r["keep"] for r in rep["scans"] if r["id"] in retired} == {d: KEPT for d in retired}
    assert rep["totals"]["pending"] == _deleted(fx, "2026-08-03")
    coarse = lambda t, d: [("coarse16", "g0", 2 if t == "index_row_groups" else 1)] if d == DATES[0] else []  # noqa: E731
    assert rep["d1"] == [
        {"table": t, "date": d, "variant": v, "gen": g, "rows": n}
        for t, rows in (("footer_cache", lambda d: [("path", "g1", 1)]),
                        ("index_row_groups", lambda d: [("bysize", "g1", 2), *coarse("index_row_groups", d), ("path", "g1", 3)]),
                        ("index_schema", lambda d: [("bysize", "g1", 1), *coarse("index_schema", d)]))
        for d in retired
        for v, g, n in rows(d)
    ]
    assert rep["d1_rows"] == {"footer_cache": 3, "index_row_groups": 17, "index_schema": 4}
    assert (_files(fx["root"]), _files(fx["store"]), d1.state()) == (before, store_before, db_before)


def test_markers_only_and_no_d1(fx, d1):
    rep = _run(fx, "-m", "-R")
    assert [(r["id"], r["status"], r["reason"]) for r in rep["scans"] if r["id"] == "2026-08-03"] == [("2026-08-03", "skip", "no verify marker")]
    assert rep["d1"] is None


def test_no_d1_reports_the_rows_its_scans_still_have(fx, d1):
    """`-R` (a second copy) leaves D1 alone; a retired scan whose pointer rows still exist (its first copy was never
    retired with D1, e.g. a scan only this copy holds) is listed in `d1_left`, so its rows don't outlive its files."""
    plan = _run(fx, "-m")["d1"]
    rep = _run(fx, "-m", "-R")
    assert (rep["d1"], rep["d1_left"], sorted({d["date"] for d in plan})) == (None, plan, ["2026-07-30", "2026-08-04", "2026-08-04T1236"])
    # `-D` (the scan step's copies after its D1 pass): that pass covers the rows, so nothing is reported left
    assert _run(fx, "-m", "-R", "-D")["d1_left"] is None


@pytest.mark.parametrize("rows", [F.D1_DELETE_ROWS, 1])
def test_execute_backs_up_verifies_and_deletes(fx, d1, tmp_path, monkeypatch, rows):
    """With D1 deletes of any batch size (`rows` a statement, until one deletes none): the same rows go."""
    monkeypatch.setattr(F, "D1_DELETE_ROWS", rows)
    before = _files(fx["root"])
    backup = tmp_path / "backup"
    rep = _run(fx, "-x", "-b", str(backup), "-w", str(tmp_path / "work"))
    retired = ["2026-07-30", "2026-08-03", "2026-08-04", "2026-08-04T1236"]
    assert [(r["id"], r["status"], r["marker"]) for r in rep["scans"] if r["status"] == "retire"] == [
        ("2026-07-30", "retire", "pass"), ("2026-08-03", "retire", "verified"), ("2026-08-04", "retire", "pass"), ("2026-08-04T1236", "retire", "pass")]
    marker = json.loads((fx["store"] / "interval-store" / "g" / "verify" / "2026-08-03.json").read_text())
    assert (marker["scan"], marker["gen"], marker["pass"], marker["views"] == marker["view_eq"] > 0) == ("2026-08-03", "g", True, True)
    # (`attr.tsv` stays: the store has no attribution table to answer for it)
    gone = {k: n for k, n in before.items() if any(k.startswith(f"idx/{d}/") for d in retired)
            and sr.classify(k.rsplit("/", 1)[-1]) in sr.DELETE and sr.classify(k.rsplit("/", 1)[-1]) != "attribution"
            or k in ("idx/2026-07-30/b1.parquet", "idx/2026-08-04T1236/b1.parquet")}
    assert _files(fx["root"]) == {k: n for k, n in before.items() if k not in gone}
    assert _files(backup) == gone
    assert rep["backup"] == {"objects": len(gone), "bytes": sum(gone.values()), "server_side": False, "present": 0}
    assert rep["deleted"] == {"objects": len(gone), "bytes": sum(gone.values())}
    seeded = [(d, v, g, n) for d, vs in SEEDED.items() for v, g, n in vs]
    assert d1.state() == [
        # Pointers: the sorts' go, but `path` (the site's scan list), the age pyramid's and over-time's stay.
        *sorted(("index_schema", d, v, g) for d, v, g, _ in seeded if not (d in retired and v in ("bysize", "coarse16"))),
        # Row groups: every per-scan sort's go, `path` too.
        *sorted(("index_row_groups", d, v, g, n) for d, v, g, n in seeded if not (d in retired and v in ("path", "bysize", "coarse16"))),
        *(("footer_cache", d, "path", "g1") for d in DATES if d not in retired),
    ]
    assert rep["d1_deleted"] == sum(r["rows"] for r in rep["d1"])


def test_a_corrupted_store_file_fails_the_append_check_and_blocks_deletion(world, local, fx, d1, tmp_path, monkeypatch):  # noqa: F811
    """End to end, markers only: `add` appends the scans with one run's served `path` sort cut a row short (a corrupted
    store file); that scan's append marker fails, so `retire -m -x` keeps every file of it, while the scan before it,
    whose marker passed, retires."""
    from test_interval_local import _add

    from disky_cloud import interval_store as ist

    bad = "2026-08-04T1236"
    real = ist.write_served

    def short(con, src, sort, out, *a, **k):
        if sort == "path" and f"/deltas/{bad}/" in str(out):
            src = f"(SELECT * FROM {src} QUALIFY row_number() OVER () > 1)"
        return real(con, src, sort, out, *a, **k)
    monkeypatch.setattr(ist, "write_served", short)
    store = tmp_path / "bad-store"
    shutil.copytree(local["base_only"], store)
    _add(world, store, tmp_path / "work")
    monkeypatch.setattr(ist, "write_served", real)
    shutil.copytree(fx["store"] / "static-names", store / "static-names")
    marker = json.loads((store / "interval-store" / "g" / "verify" / f"{bad}.json").read_text())
    assert (marker["pass"], marker["cut"]["path"]["missing"], marker["cut"]["path"]["extra"]) == (False, 1, 0)
    before = _files(fx["root"])
    rep = _run({**fx, "store": store}, "-m", "-x")
    assert _statuses(rep) == [
        ("2026-07-30", "skip", "no verify marker", "missing"),
        ("2026-07-31", "skip", "not in the static index's s1", None),
        ("2026-08-02", "skip", "no verify marker", "missing"),
        ("2026-08-03", "skip", "no verify marker", "missing"),
        ("2026-08-04", "retire", None, "pass"),
        (bad, "skip", "verify failed (cut path 1 missing, 0 extra)", "fail"),
        ("2026-08-05", "keep", "one of the newest 2", None),
        ("2026-08-07", "keep", "one of the newest 2", None),
    ]
    after = _files(fx["root"])
    assert {k: n for k, n in before.items() if k.startswith(f"idx/{bad}/")} == {k: n for k, n in after.items() if k.startswith(f"idx/{bad}/")}
    # (its `attr.tsv` stays: the store has no attribution table)
    assert sorted(k for k in before if k not in after) == sorted(
        k for k in before if k.startswith("idx/2026-08-04/") and sr.classify(k.rsplit("/", 1)[-1]) in sr.DELETE and not k.endswith("attr.tsv"))


def test_drop_path_pointer(fx, d1):
    _run(fx, "-x", "-m", "-P")
    assert [r for r in d1.state() if r[0] == "index_schema" and r[2] == "path"] == [
        ("index_schema", d, "path", "g1") for d in DATES if d not in ("2026-07-30", "2026-08-04", "2026-08-04T1236")]


LAYER1 = "listing/{id}/*/shard-*.parquet"


@pytest.mark.parametrize('record', ['backfill-churn.json', 'object-version-migration.json'])
def test_history_conversion_preserves_its_predecessors_retirement_proofs(tmp_path, record):
    from disky_cloud.blobstore import Store
    from disky_cloud.interval_compact import COMPACTION

    store = Store(str(tmp_path))
    store.write_text(f'interval-store/new/{record}', json.dumps({'from': 'prior'}))
    store.write_text(f'interval-store/prior/{COMPACTION}', json.dumps({'from': 'base'}))
    proof = {'pass': True, 'scan': '2026-10-12T1809', 'generation': {'objects': 2, 'equal': 2}}
    store.write_text('interval-store/prior/verify/2026-10-12T1809.json', json.dumps(proof))
    lineage = sr.lineage(store, 'new')
    assert lineage == ['new', 'prior', 'base']
    assert sr.find_marker_in(store, lineage, '2026-10-12T1809') == ('prior', proof)


def _shard(path: Path, generation: list[int | None]) -> int:
    import pyarrow as pa
    import pyarrow.parquet as pq

    path.parent.mkdir(parents=True, exist_ok=True)
    n = len(generation)
    pq.write_table(pa.table({"bucket": ["b"] * n, "name": [f"o{i}" for i in range(n)], "size_bytes": [1] * n,
                             "generation": pa.array(generation, pa.int64())}), path)
    return path.stat().st_size


def test_empty_listing_shards_do_not_claim_to_hold_object_identities(tmp_path):
    import pyarrow as pa
    import pyarrow.parquet as pq
    from disky_cloud.blobstore import Store

    pq.write_table(pa.table({'generation': pa.array([], pa.int64()), 'version': pa.array([], pa.string())}), tmp_path / 'empty.parquet')
    pq.write_table(pa.table({'generation': pa.array([None], pa.int64()), 'version': pa.array([None], pa.string())}), tmp_path / 'null.parquet')
    pq.write_table(pa.table({'generation': pa.array([7], pa.int64()), 'version': pa.array(['"etag"'], pa.string())}), tmp_path / 'known.parquet')
    store = Store(str(tmp_path))
    assert {column: sr.has_identity(store, ['empty.parquet', 'null.parquet'], column) for column in ('generation', 'version')} == {
        'generation': False, 'version': False,
    }
    assert {column: sr.has_identity(store, ['empty.parquet', 'known.parquet'], column) for column in ('generation', 'version')} == {
        'generation': True, 'version': True,
    }


def test_layer1_goes_unless_it_carries_generation_no_marker_vouches_for(fx, d1):
    """Raw listing shards (`-1`) retire with their scan. One whose shards carry a non-null `generation` keeps them unless
    its marker compared every object's generation equal; an all-null column (S3, an older GCS listing) is no
    generation. Keys the template doesn't match (a sibling cache) stay."""
    root, verify = fx["root"], fx["store"] / "interval-store" / "g" / "verify"
    sizes = {
        "2026-07-30": _shard(root / "listing/2026-07-30/b/shard-000.parquet", [None, None]),
        "2026-08-04": _shard(root / "listing/2026-08-04/b/shard-000.parquet", [None, 7]),
        "2026-08-04T1236": _shard(root / "listing/2026-08-04T1236/b/shard-000.parquet", [5, 6]),
    }
    _shard(root / "listing/2026-07-30/dir-cache/age-days.parquet", [1])
    m = verify / "2026-08-04T1236.json"
    m.write_text(json.dumps({**json.loads(m.read_text()), "generation": {"objects": 2, "equal": 2}}))
    rep = _run(fx, "-m", "-1", LAYER1)
    # every scan's `attr.tsv` stays too: the store has no attribution table
    at = "attribution: the interval store's attribution table doesn't cover the scan"
    held = f"layer1: its listing has `generation`, which its marker didn't compare equal; {at}"
    assert {r["id"]: (r["delete"].get("layer1"), r["keep"].get("layer1"), r.get("held")) for r in rep["scans"] if r["status"] == "retire"} == {
        "2026-07-30": ([1, sizes["2026-07-30"]], None, at),
        "2026-08-04": (None, [1, sizes["2026-08-04"]], held),
        "2026-08-04T1236": ([1, sizes["2026-08-04T1236"]], None, at),
    }
    before = _files(root)
    _run(fx, "-x", "-m", "-1", LAYER1)
    assert sorted(k for k in before if k.startswith("listing/") and k not in _files(root)) == [
        "listing/2026-07-30/b/shard-000.parquet", "listing/2026-08-04T1236/b/shard-000.parquet"]


def test_layer1_string_versions_require_a_string_identity_comparison(fx, d1):
    import pyarrow as pa
    import pyarrow.parquet as pq

    root = fx["root"]
    dates = ["2026-07-30", "2026-08-04", "2026-08-04T1236"]
    keys = [f"listing/{date}/b/shard-000.parquet" for date in dates]
    for key, token in zip(keys, ['"etag"', '"etag"', None]):
        path = root / key
        path.parent.mkdir(parents=True, exist_ok=True)
        pq.write_table(pa.table({'bucket': ['b'], 'name': ['f'], 'size_bytes': [1],
                                 'generation': pa.array([None], pa.int64()), 'version': pa.array([token], pa.string())}), path)
    markers = fx["store"] / "interval-store/g/verify"
    for date, proof in zip(dates, [{'objects': 1, 'equal': 1}, {'objects': 1, 'equal': 1, 'column': 'version'}, None]):
        path = markers / f'{date}.json'
        marker = json.loads(path.read_text())
        if proof:
            marker['generation'] = proof
        path.write_text(json.dumps(marker))
    report = _run(fx, '-m', '-1', LAYER1)
    assert {r['id']: (bool(r['delete'].get('layer1')), bool(r['keep'].get('layer1'))) for r in report['scans'] if r['status'] == 'retire'} == {
        dates[0]: (False, True), dates[1]: (True, False), dates[2]: (True, False),
    }
    assert next(r['held'] for r in report['scans'] if r['id'] == dates[0]) == (
        "layer1: its listing has `version`, which its marker didn't compare equal; "
        "attribution: the interval store's attribution table doesn't cover the scan"
    )
    _run(fx, '-x', '-m', '-1', LAYER1)
    assert [key for key in keys if (root / key).exists()] == [keys[0]]


def test_the_attribution_map_goes_only_covered_and_vouched_for(fx, d1, monkeypatch):
    """A scan's `attr.tsv` (and `attribution.parquet`) retire only when the interval store's attribution table covers the
    scan and its marker compared the table with the scan's map, equal; else they stay (`held`) while the rest retires."""
    root, verify = fx["root"], fx["store"] / "interval-store" / "g" / "verify"
    monkeypatch.setattr(sr, "attribution_covered", lambda store, gen: {"2026-07-30", "2026-08-04"})
    m = verify / "2026-07-30.json"
    m.write_text(json.dumps({**json.loads(m.read_text()), "attribution": {"rows": 1, "store": 1, "missing": 0, "extra": 0}}))
    rep = _run(fx, "-m")
    assert {r["id"]: (r["delete"].get("attribution"), r["keep"].get("attribution"), r.get("held")) for r in rep["scans"] if r["status"] == "retire"} == {
        "2026-07-30": ([1, 5], None, None),
        "2026-08-04": (None, [1, 5], "attribution: its marker didn't compare the attribution table equal"),
        "2026-08-04T1236": (None, [1, 5], "attribution: the interval store's attribution table doesn't cover the scan"),
    }
    before = _files(root)
    _run(fx, "-x", "-m")
    assert sorted(k for k in before if k.endswith("attr.tsv") and k not in _files(root)) == ["idx/2026-07-30/index/g1/attr.tsv"]


def test_cache_goes_with_its_scan(fx, d1):
    """A scan's rollup cache (`-c`; `path-index -c`'s `dir-cache/`, a sharded index's one dir per part) retires with the
    scan, and its bytes alone make an otherwise clean scan worth retiring; a scan kept keeps its cache."""
    root = fx["root"]
    caches = [
        "listing/2026-07-30/dir-cache/dir-stats.parquet", "listing/2026-07-30/dir-cache/age-days.parquet",
        "listing/2026-08-04/dir-cache/p0/dir-stats.parquet",
    ]
    for k in caches:
        _shard(root / k, [1])
    newest = sorted(DATES)[-1]
    kept = f"listing/{newest}/dir-cache/dir-stats.parquet"
    _shard(root / kept, [1])
    tmpl = ["-c", "listing/{id}/dir-cache/*.parquet", "-c", "listing/{id}/dir-cache/*/*.parquet"]
    rep = _run(fx, "-m", *tmpl)
    assert {r["id"]: r["delete"]["cache"][0] for r in rep["scans"] if r["status"] == "retire" and "cache" in r["delete"]} == {
        "2026-07-30": 2, "2026-08-04": 1}
    before = _files(root)
    _run(fx, "-x", "-m", *tmpl)
    after = _files(root)
    assert sorted(k for k in before if "dir-cache" in k and k not in after) == sorted(caches)
    assert kept in after


def test_backup_within_one_store_copies_server_side(monkeypatch, tmp_path):
    """Two buckets of one filesystem: the copy never comes through the host (`get`/`put` refused here), sizes checked."""
    from disky_cloud.blobstore import Store

    src, dst = Store("memory://retire-src"), Store("memory://retire-bk")
    src.write_bytes("a/x.parquet", b"x" * 10)
    src.write_bytes("a/y.parquet", b"y" * 20)

    def refuse(*a, **k):
        raise AssertionError("copied through the host")
    monkeypatch.setattr(Store, "get", refuse)
    monkeypatch.setattr(Store, "put", refuse)
    objs = {"a/x.parquet": 10, "a/y.parquet": 20}
    rep = sr.backup(src, dst, objs, tmp_path)
    assert (rep, dst.listing("a")) == ({"objects": 2, "bytes": 30, "server_side": True, "present": 0}, objs)
    # A rerun (its first run stopped after the backup, e.g. on a D1 failure) copies only what isn't there at its size.
    dst.write_bytes("a/y.parquet", b"y" * 5)
    monkeypatch.setattr(src.fs, "copy", lambda a, b: (_ for _ in ()).throw(AssertionError(f"copied {a}")) if a.endswith("x.parquet") else
                        dst.write_bytes("a/y.parquet", b"y" * 20))
    assert (sr.backup(src, dst, objs, tmp_path), dst.listing("a")) == ({"objects": 2, "bytes": 30, "server_side": True, "present": 1}, objs)


@pytest.mark.parametrize("name,cls", [
    ("path-index.parquet", "sort"), ("path-index-bysize-by-user.parquet", "sort"), ("path-index.v1.parquet", "sort"),
    ("path-index-bysize.groups.parquet", "footer"), ("path-index.groups.json", "footer"),
    ("path-index-coarse20.parquet", "coarse"), ("path-index-coarse20.groups.json", "coarse"),
    ("path-index.rows-search.parquet", "search"), ("path-index.rows.groups.parquet", "search"),
    ("age-pyramid-8d.parquet", "age"), ("age-pyramid-8d.groups.json", "age"), ("age-index.parquet", "age"),
    ("attr.tsv", "attribution"), ("attr.tsv.gz", "attribution"), ("attribution.parquet", "attribution"), ("ck.txt", "extras"), ("meta.json", "snapshot"),
    ("verification.json", "snapshot"), ("over-time.parquet", "over-time"), ("shard-000.parquet", "other"), ("path-index.txt", "other"),
])
def test_classify(name, cls):
    assert sr.classify(name) == cls


def test_an_earlier_generations_failed_marker_is_verified_again(fx, d1, tmp_path):
    """08-03's marker failed in `g0`, the generation `g` was backfilled from; `g` has none. The fail doesn't hold for
    `g`: the scan is verified against it (a pass), where a fail in the current generation keeps it (08-02's)."""
    iv = fx["store"] / "interval-store"
    (iv / "g0" / "verify").mkdir(parents=True)
    failed = {"scan": "2026-08-03", "gen": "g0", "pass": False, "views": 9, "view_eq": 7, "diffs": 0, "diff_eq": 0}
    (iv / "g0" / "verify" / "2026-08-03.json").write_text(json.dumps(failed))
    (iv / "g" / "backfill.json").write_text(json.dumps({"from": "g0"}) + "\n")
    assert [r for r in _statuses(_run(fx)) if r[0] in ("2026-08-02", "2026-08-03")] == [
        ("2026-08-02", "skip", "verify failed (7/9 views, 0/0 diffs equal)", "fail"),
        ("2026-08-03", "needs-verify", "verify failed in g0, none in g", "stale-fail")]
    assert [r for r in _statuses(_run(fx, "-m")) if r[0] == "2026-08-03"] == [
        ("2026-08-03", "skip", "verify failed in g0, none in g", "stale-fail")]
    rep = _run(fx, "-x", "-b", str(tmp_path / "backup"), "-w", str(tmp_path / "work"))
    assert [r for r in _statuses(rep) if r[0] == "2026-08-03"] == [("2026-08-03", "retire", None, "verified")]
    marker = json.loads((iv / "g" / "verify" / "2026-08-03.json").read_text())
    assert (marker["scan"], marker["gen"], marker["pass"]) == ("2026-08-03", "g", True)


def test_scans_needing_verify_are_verified_in_parallel_shares(fx, d1, tmp_path):
    """Markers of 07-30, 08-04 and 08-04T1236 removed (and their footers' unparseable stand-ins, as 08-03 has none): with
    08-03's, four scans need verify; `-J 2` verifies them in two processes (contiguous shares), each writing its scans'
    markers, and every one retires as `verified`, as at `-J 1`."""
    verify = fx["store"] / "interval-store" / "g" / "verify"
    for d in ("2026-07-30", "2026-08-04", "2026-08-04T1236"):
        (verify / f"{d}.json").unlink()
        for name in FOOTERS:
            (fx["root"] / "idx" / d / "index" / "g1" / name).unlink()
    rep = _run(fx, "-x", "-J", "2", "-w", str(tmp_path / "work"))
    assert [(r["id"], r["status"], r["marker"]) for r in rep["scans"] if r["status"] == "retire"] == [
        ("2026-07-30", "retire", "verified"), ("2026-08-03", "retire", "verified"), ("2026-08-04", "retire", "verified"),
        ("2026-08-04T1236", "retire", "verified")]
    assert [json.loads((verify / f"{d}.json").read_text())["pass"] for d in ("2026-07-30", "2026-08-03", "2026-08-04", "2026-08-04T1236")] == [True] * 4
