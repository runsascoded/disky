"""Histogram history preserves every cell while unchanged cells open no new versions."""
import json
import os
import shutil
import time
from pathlib import Path

import duckdb
import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from disky_cloud import age_store as age
from disky_cloud.append_runner import GRACE_S
from disky_cloud.blobstore import Store
from disky_cloud.interval_export import export_scan, store_gen

LAYOUT = "listing/{id}/index/{gen}/age-pyramid-1h.parquet"


def source(root: Path, scan: str, rows: list[tuple[str, int, int, int]]) -> None:
    out = root / "listing" / scan / "index" / "g"
    out.mkdir(parents=True, exist_ok=True)
    table = pa.Table.from_pylist([
        {"path": p, "depth": 0 if not p else p.count("/") + 1, "binstart": t, "b": b, "o": o}
        for p, t, b, o in rows
    ])
    for tier in age.BINS:
        pq.write_table(table, out / f"age-pyramid-{tier}.parquet")


def rows(root: Path, scan: str, work: Path) -> list[tuple]:
    export_scan(str(root), scan, str(work / "out"), tiers=("path",), work=work / "read", threads=2, mem="1GB")
    with duckdb.connect() as con:
        return con.execute("SELECT path,size,n_files FROM read_parquet(?) ORDER BY path", [str(work / "out/path-index.parquet")]).fetchall()


def test_append_compact_and_zero_bytes(tmp_path: Path) -> None:
    src, dst = tmp_path / "source", tmp_path / "age"
    first = [("", 0, 10, 2), ("a/b !", 3600, 0, 3), ("gone", 0, 4, 1)]
    second = [("", 0, 10, 5), ("a/b !", 3600, 0, 3), ("new", 7200, 6, 1)]
    source(src, "2026-10-01", first)
    source(src, "2026-10-02", first)
    source(src, "2026-10-03", second)
    result = age.update(str(src), LAYOUT, str(dst), "g", tmp_path / "build", through="2026-10-02")
    assert result["added"] == [
        {"scan": "2026-10-01", "pass": True, "cells": 24},
        {"scan": "2026-10-02", "pass": True, "cells": 24},
    ]
    with duckdb.connect() as con:
        assert con.execute("SELECT count(*) FROM read_parquet(?)", [str(dst / "interval-store/g/pvl/*.parquet")]).fetchone() == (24,)
    before = rows(dst, "2026-10-01", tmp_path / "before")
    age.update(str(src), LAYOUT, str(dst), "g", tmp_path / "append", compact="every:1s")
    assert rows(dst, "2026-10-01", tmp_path / "old") == before
    assert rows(dst, "2026-10-02", tmp_path / "same") == before
    assert rows(dst, "2026-10-03", tmp_path / "new") == sorted([
        (f"{t}/p=/0", 10, 5) for t in age.BINS
    ] + [
        (f"{t}/p=a%2Fb%20%21/3600", 0, 3) for t in age.BINS
    ] + [
        (f"{t}/p=new/7200", 6, 1) for t in age.BINS
    ])
    assert store_gen(Store(str(dst)), None) != "g"
    assert age.covered(str(dst)) == {"2026-10-01", "2026-10-02", "2026-10-03"}
    assert age.update(str(src), LAYOUT, str(dst), "g", tmp_path / "repeat")["added"] == []


def test_compacted_predecessor_pruned_by_the_targets_times(tmp_path: Path) -> None:
    """An update appends over a fresh local mirror of the store, but a predecessor's age is the target's: once its
    successor's `compaction.json` there is past the grace, the predecessor goes (all but its `successor.json`)."""
    src, dst = tmp_path / "source", tmp_path / "age"
    for scan in ("2026-10-01", "2026-10-02", "2026-10-03"):
        source(src, scan, [("", 0, 10, 2)])
    age.update(str(src), LAYOUT, str(dst), "g", tmp_path / "build", through="2026-10-01")
    age.update(str(src), LAYOUT, str(dst), "g", tmp_path / "compact", through="2026-10-02", compact="every:1s")
    store = Store(str(dst))
    succ = store_gen(store, None)
    assert succ != "g"
    old = time.time() - 2 * GRACE_S
    for key in store.listing(f"interval-store/{succ}"):
        os.utime(dst / key, (old, old))
    age.update(str(src), LAYOUT, str(dst), "g", tmp_path / "append")
    assert store_gen(store, None) == succ
    assert list(store.listing("interval-store/g")) == ["interval-store/g/successor.json"]
    assert age.covered(str(dst)) == {"2026-10-01", "2026-10-02", "2026-10-03"}


def test_coverage_reads_the_stores_state_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The retirement check runs over every scan kept, so the pointer, the scan list and the manifests are read once
    whatever their number; only the markers are read one per scan. A marker that doesn't say it passed covers nothing."""
    def reads(n: int) -> tuple[set[str], list[str], list[str]]:
        src, dst = tmp_path / f"source{n}", tmp_path / f"age{n}"
        for i in range(1, n + 1):
            source(src, f"2026-10-{i:02}", [("", 0, i, 1)])
        # a base over all but the last scan, then that one as a run beside it
        age.update(str(src), LAYOUT, str(dst), "g", tmp_path / f"build{n}", through=f"2026-10-{n - 1:02}")
        age.update(str(src), LAYOUT, str(dst), "g", tmp_path / f"append{n}", compact="none")
        (dst / "verified/2026-10-01.json").write_text('{"pass": false}\n')
        seen: list[str] = []
        read = Store.read_json
        with monkeypatch.context() as m:
            m.setattr(Store, "read_json", lambda self, key: (seen.append(key), read(self, key))[1])
            held = age.covered(str(dst))
        state = [k.replace(f"2026-10-{n:02}", "<newest>") for k in seen if not k.startswith("verified/")]
        return held, state, sorted(k for k in seen if k.startswith("verified/"))

    (held2, state2, markers2), (held5, state5, markers5) = reads(2), reads(5)
    assert (held2, held5) == ({"2026-10-02"}, {f"2026-10-{i:02}" for i in range(2, 6)})
    assert state5 == state2
    assert (markers2, markers5) == ([f"verified/2026-10-{i:02}.json" for i in (1, 2)], [f"verified/2026-10-{i:02}.json" for i in range(1, 6)])


def test_failed_verification_publishes_nothing(tmp_path: Path, monkeypatch) -> None:
    src, dst = tmp_path / "source", tmp_path / "age"
    source(src, "2026-10-01", [("", 0, 1, 1)])

    def fail(*args, **kwargs):
        raise ValueError("comparison failed")

    monkeypatch.setattr(age, "verify", fail)
    with pytest.raises(ValueError, match="^comparison failed$"):
        age.update(str(src), LAYOUT, str(dst), "g", tmp_path / "build")
    assert Store(str(dst)).listing("") == {}


@pytest.mark.parametrize("retry_bytes", [1, 2])
def test_first_publication_can_retry_after_data_uploaded(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    retry_bytes: int,
) -> None:
    src, dst = tmp_path / "source", tmp_path / "age"
    source(src, "2026-10-01", [("", 0, 1, 1)])
    put = Store.put

    def fail_catalog(
        self: Store,
        path: Path,
        key: str,
    ) -> None:
        if self.root == str(dst) and key == "interval-store/g/scans.json":
            raise OSError("upload interrupted")
        return put(self, path, key)

    monkeypatch.setattr(Store, "put", fail_catalog)
    with pytest.raises(OSError, match="^upload interrupted$"):
        age.update(str(src), LAYOUT, str(dst), "g", tmp_path / "build")
    assert Store(str(dst)).exists("interval-store/CURRENT.json") is False
    assert age.covered(str(dst)) == set()
    monkeypatch.setattr(Store, "put", put)
    source(src, "2026-10-01", [("", 0, retry_bytes, 1)])
    result = age.update(str(src), LAYOUT, str(dst), "g", tmp_path / "build")
    assert result["added"] == [{"scan": "2026-10-01", "pass": True, "cells": 8}]
    assert age.covered(str(dst)) == {"2026-10-01"}
    assert rows(dst, "2026-10-01", tmp_path / "retried") == sorted([
        (f"{tier}/p=/0", retry_bytes, 1) for tier in age.BINS
    ])


def test_retirement_requires_marker_manifest_and_d1_before_deleting(tmp_path: Path, monkeypatch) -> None:
    from disky_cloud import index_footer as F

    src, dst = tmp_path / "source", tmp_path / "age"
    dates = ["2026-10-01", "2026-10-02", "2026-10-03", "2026-10-04"]
    for date in dates:
        source(src, date, [("", 0, 1, 1)])
        (src / "listing" / date / "index/g/attr.tsv").write_text("provenance\n")
    age.update(str(src), LAYOUT, str(dst), "g", tmp_path / "build")
    (dst / "verified/2026-10-02.json").unlink()
    # A forged marker for a scan the manifest doesn't hold is insufficient.
    source(src, "2026-09-30", [("", 0, 1, 1)])
    (dst / "verified/2026-09-30.json").write_text('{"pass":true}\n')
    first_keys = [f"listing/2026-10-01/index/g/age-pyramid-{tier}.parquet" for tier in sorted(age.BINS)]
    held = age.covered(str(dst))
    assert held == {"2026-10-01", "2026-10-03", "2026-10-04"}
    plan = age.retire(str(src), LAYOUT, held, 2)
    assert (plan["execute"], plan["scans"], plan["files"], plan["d1_rows"]) == (False, ["2026-10-01"], first_keys, 0)
    before = Store(str(src)).listing("")
    monkeypatch.setattr(F, "_creds", lambda: ("", ""))
    with pytest.raises(ValueError, match=r"^age-store retirement requires D1 credentials \(or explicit --no-d1\)$"):
        age.retire(str(src), LAYOUT, held, 2, execute=True)
    assert Store(str(src)).listing("") == before
    result = age.retire(str(src), LAYOUT, held, 2, execute=True, site_store=None)
    assert (result["scans"], result["files"]) == (["2026-10-01"], first_keys)
    assert sorted(Store(str(src)).listing("")) == sorted(set(before) - set(first_keys))


@pytest.mark.parametrize("no_d1", [False, True])
def test_each_retired_scans_footers_go_once_whichever_copy_holds_it(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, no_d1: bool) -> None:
    """A scan only a later copy still holds (r2, 2026-12-10: nine scans whose files were on R2 alone) loses its D1 footers with
    its files; a scan on both is cleared once. `--no-d1` clears none."""
    from click.testing import CliRunner

    from disky_cloud import index_footer as F

    src, copy, dst = tmp_path / "source", tmp_path / "copy", tmp_path / "age"
    for date in ("2026-10-01", "2026-10-02", "2026-10-03", "2026-10-04"):
        source(src, date, [("", 0, 1, 1)])
    age.update(str(src), LAYOUT, str(dst), "g", tmp_path / "build")
    shutil.copytree(src, copy)
    shutil.rmtree(src / "listing/2026-10-01")
    deletes: list[tuple[str, str]] = []
    monkeypatch.setattr(F, "_creds", lambda: ("tok", "acct"))
    monkeypatch.setattr(F, "footer_cache_present", lambda acct, tok: False)
    monkeypatch.setattr(F, "d1_delete", lambda table, where, acct, tok: deletes.append((table, where)) or 8)
    res = CliRunner().invoke(age.age_store_cmd, ["-g", "g", "-L", LAYOUT, "-o", str(dst), "-s", str(src), "-r", str(src), "-r", str(copy),
                                                 "-w", str(tmp_path / "w"), "-x", *(["-D"] if no_d1 else [])], catch_exceptions=False)
    assert res.exit_code == 0, res.output
    retired = json.loads(res.stdout.splitlines()[-1])["retired"]
    assert [(r["root"], r["scans"], r["d1_rows"]) for r in retired] == [
        (str(src), ["2026-10-02"], 0 if no_d1 else 16),
        (str(copy), ["2026-10-01", "2026-10-02"], 0 if no_d1 else 16),
    ]
    age_rows = "(variant = 'age' OR variant LIKE 'age-pyramid-%')"
    assert deletes == ([] if no_d1 else [
        ("index_row_groups", f"date = '2026-10-02' AND {age_rows}"),
        ("index_schema", f"date = '2026-10-02' AND {age_rows} AND store = 'primary'"),
        ("index_row_groups", f"date = '2026-10-01' AND {age_rows}"),
        ("index_schema", f"date = '2026-10-01' AND {age_rows} AND store = 'primary'"),
    ])
    assert [sorted(p.name for p in (root / "listing").iterdir() if any(p.rglob("*.parquet"))) for root in (src, copy)] == [["2026-10-03", "2026-10-04"]] * 2


@pytest.mark.parametrize("argv, threads, mem", [([], age.THREADS, age.MEM), (["-p", "16", "-M", "96GB"], 16, "96GB")])
def test_cli_passes_duckdb_sizing_to_every_step(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, argv: list[str], threads: int, mem: str) -> None:
    """`-p` / `-M` reach `update` (its cells, interval build / add and verification); the defaults stay hf's."""
    from click.testing import CliRunner

    got: list[dict] = []
    monkeypatch.setattr(age, "update", lambda *a, **kw: got.append(kw) or {"gen": "g", "added": [], "files": 0})
    res = CliRunner().invoke(age.age_store_cmd, ["-g", "g", "-L", LAYOUT, "-o", str(tmp_path / "o"), "-s", str(tmp_path / "s"),
                                                 "-w", str(tmp_path / "w"), *argv], catch_exceptions=False)
    assert res.exit_code == 0, res.output
    assert got == [{"through": None, "compact": "level:5", "threads": threads, "mem": mem}]
