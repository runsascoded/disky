"""`disk-tree growth`: what moved between two scans' path indexes, explained by the deepest paths."""
from __future__ import annotations

import json
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq
from click.testing import CliRunner

from disk_tree.cli.base import cli
from disk_tree.cli.growth import Change, explain, pick_scans
from disk_tree.path_index import path_indexes

GIB = 2**30


def test_explain_reports_the_deepest_movers_and_unexplained_residuals():
    before = {'': 110, 'c': 60, 'c/a': 10, 'c/b': 50, 'c/b/x': 50, 'd': 40, 'p': 10, 'p/q': 10}
    after = {'': 190, 'c': 125, 'c/a': 10, 'c/b': 115, 'c/b/x': 95, 'c/b/y': 20, 'd': 35, 'e': 10, 'p': 10, 'p/r': 10}
    assert explain(before, after, 5) == [
        Change('c/b/x', 50, 95),
        Change('c/b/y', 0, 20),
        Change('(other)', 0, 10),  # the root's +80 less its movers' +70 (c, d, e, p/q, p/r)
        Change('e', 0, 10),
        Change('p/r', 0, 10),  # `p` didn't move, but its children did
        Change('p/q', 10, 0),
        Change('d', 40, 35),
    ]


def test_pick_scans_defaults_to_the_last_two_and_takes_a_duration():
    ids = ['2026-12-28T1128', '2026-12-29T1114', '2026-12-30T1105', '2026-12-31T1106']
    assert pick_scans(ids, None, None) == ('2026-12-30T1105', '2026-12-31T1106')
    assert pick_scans(ids, '1d', None) == ('2026-12-30T1105', '2026-12-31T1106')
    assert pick_scans(ids, '2d', None) == ('2026-12-28T1128', '2026-12-31T1106')
    assert pick_scans(ids, '2026-12-29T1114', '2026-12-30T1105') == ('2026-12-29T1114', '2026-12-30T1105')


def _index(root: Path, scan_id: str, rows: dict[str, int], free: int | None = None) -> None:
    path = root / 'listing' / 'laptop' / scan_id / 'index' / scan_id.replace('-', '').replace('T', '') / 'path-index.parquet'
    path.parent.mkdir(parents=True)
    rs = sorted(rows.items(), key=lambda r: (r[0].count('/') + 1, r[0]))
    pq.write_table(pa.table({
        'path': [p for p, _ in rs],
        'size': [s for _, s in rs],
        'depth': pa.array([p.count('/') + 1 for p, _ in rs], pa.int32()),
        'kind': ['dir'] * len(rs),
        'n_desc': [0] * len(rs),
        'mtime': [1_790_000_000] * len(rs),
    }), path, row_group_size=3)
    if free is not None:
        meta = root / 'snapshots' / 'laptop' / scan_id / 'meta.json'
        meta.parent.mkdir(parents=True)
        meta.write_text(json.dumps({'disk_space': {'free': free}}))


def test_path_indexes_lists_each_scans_newest_generation(tmp_path: Path):
    _index(tmp_path, '2026-12-30T1105', {'u': 1})
    _index(tmp_path, '2026-12-31T1106', {'u': 1})
    root = tmp_path / 'listing' / 'laptop'
    assert path_indexes(str(root)) == [
        ('2026-12-30T1105', str(root / '2026-12-30T1105' / 'index' / '202612301105' / 'path-index.parquet')),
        ('2026-12-31T1106', str(root / '2026-12-31T1106' / 'index' / '202612311106' / 'path-index.parquet')),
    ]


def test_cli_prints_growth_and_free_space(tmp_path: Path, monkeypatch):
    monkeypatch.setenv('HOME', str(tmp_path / 'home'))
    _index(tmp_path, '2026-12-30T2312', {
        'u': 40 * GIB, 'u/c': 30 * GIB, 'u/c/a': 30 * GIB, 'u/lib': 10 * GIB,
    }, free=20 * GIB)
    _index(tmp_path, '2026-12-31T1106', {
        'u': 52 * GIB, 'u/c': 40 * GIB, 'u/c/a': 30 * GIB, 'u/c/new': 10 * GIB, 'u/lib': 12 * GIB,
    }, free=8 * GIB)
    r = CliRunner().invoke(cli, ['growth', '-p', str(tmp_path / 'listing' / 'laptop'), '-m', '1G', '/u'])
    assert r.exit_code == 0, r.output
    assert r.output.splitlines() == [
        '/u: 40 GiB → 52 GiB (+12 GiB), scans 2026-12-30T2312 → 2026-12-31T1106',
        'free: 20 GiB → 8 GiB',
        '    +10 GiB    0 Bytes → 10 GiB     /u/c/new',
        '     +2 GiB     10 GiB → 12 GiB     /u/lib',
    ]
