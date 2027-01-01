"""Opaque object versions survive the same IS pipeline as native GCS generations."""
import json
from pathlib import Path

import duckdb
import pyarrow as pa
import pyarrow.parquet as pq
import pytest
from click.testing import CliRunner

from disky_cloud import interval_compact as ic
from disky_cloud import interval_local as il
from disky_cloud import interval_store as ist
from disky_cloud import static_names as sn
from test_interval_generation import _newest_runs, _oracle_identities


def test_etag_only_changes_survive_build_append_merge_and_compaction(tmp_path: Path) -> None:
    source, store, work = (tmp_path / name for name in ("source", "store", "work"))
    dates = ["2026-10-01", "2026-10-02", "2026-10-03", "2026-10-04"]
    for date, token in zip(dates, ['"a"', '"b"', '"b"', '"c"']):
        path = source / "index" / date / "path-index.parquet"
        path.parent.mkdir(parents=True)
        pq.write_table(pa.table({
            "path": ["b", "b/f"], "depth": [1, 2], "kind": ["dir", "file"],
            "size": [7, 7], "n_files": [1, 1], "n_children": [1, 0], "n_desc": [1, 0],
            "mtime": [100, 100], "version": pa.array([None, token], pa.string()),
        }), path)
    common = ["-g", "g", "-L", "index/{id}/path-index.parquet", "-s", str(source), "-o", str(store),
              "-w", str(work), "-r", "4", "-p", "1", "-M", "2GB"]
    result = CliRunner().invoke(il.build_cmd, [*common, "-k", "1", "-t", dates[1]], catch_exceptions=False)
    assert result.exit_code == 0, result.output
    gen = store / "interval-store/g"
    assert json.loads((gen / "scans.json").read_text())["object_version"] == {"name": "version", "type": "string"}
    result = CliRunner().invoke(il.add_cmd, [*common, "-C", "none"], catch_exceptions=False)
    assert result.exit_code == 0, result.output
    runs = _newest_runs(gen)
    assert [p.name for p in runs] == [f"{dates[2]}_{dates[3]}"]
    assert [json.loads((gen / 'verify' / f'{date}.json').read_text())['generation'] for date in dates[2:]] == [
        {'objects': 1, 'equal': 1, 'column': 'version'}, {'objects': 1, 'equal': 1, 'column': 'version'},
    ]
    compacted = tmp_path / "compacted"
    ic.compact_gen(gen, compacted, tmp_path / "compact-work", gen="g", new_gen="g.c001", level=None,
                   rg_rows=4, threads=1, mem="2GB")
    rows = duckdb.connect().execute(
        f"SELECT vf, vt, version FROM read_parquet('{compacted}/pvl/*.parquet') WHERE kind = 'file' ORDER BY vf"
    ).fetchall()
    ts = [sn.scan_epoch(d) for d in dates]
    assert rows == [(ts[0], ts[1], '"a"'), (ts[1], ts[3], '"b"'), (ts[3], sn.OPEN, '"c"')]
    assert pq.read_schema(compacted / "served/path.parquet").field("version") == ist.OBJECT_VERSION_FIELD
    from disky_cloud.interval_verify import generation_parity

    with duckdb.connect() as con:
        assert generation_parity(con, str(source / f'index/{dates[0]}/path-index.parquet'), str(compacted / 'served'), [], ts[0]) == {
            'objects': 1, 'equal': 1, 'column': 'version',
        }


@pytest.mark.parametrize("legacy", [None, 9007199254740993])
@pytest.mark.parametrize('with_level', [False, True], ids=['without-level', 'backfilled-level'])
def test_adopting_shared_versions_preserves_unknowns_and_opens_at_first_observation(tmp_path: Path, legacy, with_level) -> None:
    from disky_cloud import interval_export as ie
    from disky_cloud.interval_identity import migrate
    from disky_cloud.blobstore import Store
    from disky_cloud import interval_level as lv

    source, store = tmp_path / "source", tmp_path / "store"
    dates = ["2026-10-01", "2026-10-02"]
    for i, date in enumerate(dates):
        file = source / "index" / date / "path-index.parquet"
        file.parent.mkdir(parents=True)
        table = pa.table({"path": ["b", "b/f"], "depth": [1, 2], "kind": ["dir", "file"],
                          "size": [7, 7], "n_files": [1, 1], "n_children": [1, 0], "n_desc": [1, 0], "mtime": [100, 100]})
        if i == 0 and legacy is not None:
            table = table.append_column("generation", pa.array([None, legacy], pa.int64()))
        elif i == 1:
            table = table.append_column("version", pa.array([None, '"first-seen"'], pa.string()))
        pq.write_table(table, file)
    common = ["-L", "index/{id}/path-index.parquet", "-s", str(source), "-o", str(store), "-r", "4", "-p", "1", "-M", "2GB"]
    result = CliRunner().invoke(il.build_cmd, ["-g", "old", *common, "-k", "1", "-t", dates[0]], catch_exceptions=False)
    assert result.exit_code == 0, result.output
    data = Store(str(store))
    if with_level:
        assert json.loads((store / 'interval-store/old/scans.json').read_text()).get('level', False) is False
        lv.backfill(data, 'old', tmp_path / 'backfill-level', threads=1, mem='2GB', rg_rows=4)
    pointer = data.read_bytes("interval-store/CURRENT.json")
    migrate(data, "old", "converted", tmp_path / "migrate", threads=1, mem="2GB", rg_rows=4)
    assert data.read_bytes("interval-store/CURRENT.json") == pointer
    target_level = store / 'interval-store/converted/served/level.parquet'
    assert target_level.is_file() is with_level
    if with_level:
        original = pq.read_table(store / 'interval-store/old/served/level.parquet')
        actual = pq.read_table(target_level)
        assert actual.schema.remove_metadata() == original.schema.remove_metadata()
        assert actual.to_pylist() == original.to_pylist()
    result = CliRunner().invoke(il.add_cmd, ["-g", "converted", *common, "-C", "none"], catch_exceptions=False)
    assert result.exit_code == 0, result.output
    expected = None if legacy is None else str(legacy)
    identities = [ie.object_identities(str(store), date, "b", [""], gen="converted").select(["name", "version"]).to_pylist() for date in dates]
    assert identities == [[{"name": "f", "version": expected}], [{"name": "f", "version": '"first-seen"'}]]
    # String versions: the bounded read still equals the unbounded one, schema included.
    for date in dates:
        got, want = (f(str(store), date, "b", [""], gen="converted") for f in (ie.object_identities, _oracle_identities))
        assert got.schema == want.schema and got.schema.field("version").type == pa.string()
        assert got.to_pylist() == want.to_pylist()
    exported = tmp_path / "exported"
    ie.export_scan(str(store), dates[0], str(exported), gen="converted", tiers=("path",), threads=1, mem="2GB")
    assert pq.read_table(exported / "path-index.parquet").select(["path", "version"]).to_pylist() == [
        {"path": "b", "version": None}, {"path": "b/f", "version": expected},
    ]


def test_migration_preserves_level_support_present_only_on_newer_runs(tmp_path: Path) -> None:
    from disky_cloud.blobstore import Store
    from disky_cloud.interval_identity import migrate
    from disky_cloud import interval_level as lv
    from disky_cloud import interval_export as ie

    source, root = tmp_path / 'source', tmp_path / 'store'
    dates = ['2026-10-01', '2026-10-02']
    for date, size in zip(dates, [7, 8]):
        path = source / 'index' / date / 'path-index.parquet'
        path.parent.mkdir(parents=True)
        pq.write_table(pa.table({'path': ['b', 'b/f'], 'depth': [1, 2], 'kind': ['dir', 'file'],
                                 'size': [size, size], 'n_files': [1, 1], 'n_children': [1, 0],
                                 'n_desc': [1, 0], 'mtime': [100, 100]}), path)
    common = ['-g', 'old', '-L', 'index/{id}/path-index.parquet', '-s', str(source), '-o', str(root), '-r', '4', '-p', '1', '-M', '2GB']
    result = CliRunner().invoke(il.build_cmd, [*common, '-k', '1', '-t', dates[0]], catch_exceptions=False)
    assert result.exit_code == 0, result.output
    result = CliRunner().invoke(il.add_cmd, [*common, '-C', 'none', '-N'], catch_exceptions=False)
    assert result.exit_code == 0, result.output
    store = Store(str(root))
    lv.backfill(store, 'old', tmp_path / 'level', threads=1, mem='2GB', rg_rows=4, runs_only=True)
    assert (root / 'interval-store/old/served/level.json').is_file() is False
    assert [p.relative_to(root).as_posix() for p in sorted(root.glob('interval-store/old/deltas/*/served/level.json'))] == [
        'interval-store/old/deltas/2026-10-02/served/level.json',
    ]
    pointer = store.read_bytes('interval-store/CURRENT.json')
    migrate(store, 'old', 'converted', tmp_path / 'migrate', threads=1, mem='2GB', rg_rows=4)
    assert store.read_bytes('interval-store/CURRENT.json') == pointer
    assert json.loads((root / 'interval-store/converted/scans.json').read_text())['level'] is True
    assert (root / 'interval-store/converted/served/level.parquet').is_file() is True
    out = tmp_path / 'export'
    ie.export_scan(str(root), dates[1], str(out), gen='converted', tiers=('path',), threads=1, mem='2GB')
    assert pq.read_table(out / 'path-index.parquet').select(['path', 'size']).to_pylist() == [
        {'path': 'b', 'size': 8}, {'path': 'b/f', 'size': 8},
    ]
