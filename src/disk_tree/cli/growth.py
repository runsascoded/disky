"""`disk-tree growth` — what grew (or shrank) between two scans, from their path indexes.

Each scan's ingest publishes a path index (`<root>/<scan id>/index/<gen>/path-index.parquet`).
This reads URI's subtree from two of them and explains the change in its size with the
deepest paths that moved by at least `--min`: a parent whose moving children account for its
change isn't repeated, and what they leave unexplained shows as `<parent>/(other)`. Sizes are
per-path (APFS clones charged to every path), as in `du`.

Free space at each scan comes from its snapshot's `meta.json` (`disk_space`), when present.
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from click import argument, option
from humanize import naturalsize

from disk_tree.cli.base import cli


@dataclass(frozen=True)
class Change:
    path: str  # relative to the URI; '' is the URI itself, `<parent>/(other)` a residual
    before: int
    after: int

    @property
    def delta(self) -> int:
        return self.after - self.before


def _parent(p: str) -> str:
    return p.rsplit('/', 1)[0] if '/' in p else ''


def explain(before: dict[str, int], after: dict[str, int], min_delta: int) -> list[Change]:
    """The deepest paths whose size moved by at least `min_delta`, and each moving parent's
    residual (`<parent>/(other)`, `(other)` for the root '') when the moving paths below it
    leave at least `min_delta` unexplained. Growth first, largest first; then shrinkage."""
    paths = set(before) | set(after)
    delta = {p: after.get(p, 0) - before.get(p, 0) for p in paths}
    moved = {p for p, d in delta.items() if abs(d) >= min_delta}

    def nearest_moved_ancestor(p: str) -> str | None:
        while p:
            p = _parent(p)
            if p in moved:
                return p
        return None

    below: dict[str, list[str]] = {}
    for p in moved:
        anc = nearest_moved_ancestor(p)
        if anc is not None:
            below.setdefault(anc, []).append(p)
    out = []
    for p in moved:
        ks = below.get(p)
        if not ks:
            out.append(Change(p, before.get(p, 0), after.get(p, 0)))
            continue
        b = before.get(p, 0) - sum(before.get(k, 0) for k in ks)
        a = after.get(p, 0) - sum(after.get(k, 0) for k in ks)
        if abs(a - b) >= min_delta:
            out.append(Change(f'{p}/(other)' if p else '(other)', b, a))
    return sorted(out, key=lambda c: (c.delta < 0, -abs(c.delta), c.path))


def _scan_time(scan_id: str) -> datetime:
    """A scan id (`YYYY-MM-DD` or `YYYY-MM-DDTHHMM`, UTC) as a datetime."""
    fmt = '%Y-%m-%dT%H%M' if 'T' in scan_id else '%Y-%m-%d'
    return datetime.strptime(scan_id, fmt).replace(tzinfo=timezone.utc)


_DUR = re.compile(r'(\d+(?:\.\d+)?)([hd])$')


def pick_scans(ids: list[str], before: str | None, after: str | None) -> tuple[str, str]:
    """`(before, after)` scan ids from `ids` (sorted oldest first). `after` defaults to the newest;
    `before` to the scan just before it, or, given as a duration (`12h`, `3d`), the newest scan at
    least that long before `after`."""
    if len(ids) < 2:
        raise SystemExit(f'growth needs two scans; found {len(ids)}')
    a = after or ids[-1]
    if a not in ids:
        raise SystemExit(f'no scan {a!r} (have {ids[0]} … {ids[-1]})')
    earlier = [i for i in ids if i < a]
    if not earlier:
        raise SystemExit(f'no scan before {a}')
    if before is None:
        return earlier[-1], a
    m = _DUR.match(before)
    if m:
        n, unit = float(m[1]), m[2]
        cut = _scan_time(a) - timedelta(hours=n if unit == 'h' else 24 * n)
        ok = [i for i in earlier if _scan_time(i) <= cut]
        if not ok:
            raise SystemExit(f'no scan {before} or more before {a} (oldest is {ids[0]})')
        return ok[-1], a
    if before not in earlier:
        raise SystemExit(f'no scan {before!r} before {a}')
    return before, a


def subtree_sizes(path: str, uri: str, depth: int) -> dict[str, int]:
    """URI's own size (key '') and its descendants' to `depth` levels, from one path index."""
    from disk_tree.path_index import read_subtree
    df, root = read_subtree(path, uri, depth)
    sizes = dict(zip(df['path'], (int(s) for s in df['size'])))
    sizes[''] = root
    return sizes


def snapshot_free(root: str, scan_id: str, snapshots: str | None = None) -> int | None:
    """Free bytes recorded for a scan (its snapshot `meta.json`'s `disk_space.free`), or None.
    `snapshots` defaults to `root` with its `/listing/` segment swapped for `/snapshots/`."""
    from disk_tree import blobfs
    snap = snapshots or (root.rstrip('/').replace('/listing/', '/snapshots/', 1) if '/listing/' in root else None)
    if not snap:
        return None
    meta = blobfs.join(blobfs.join(snap.rstrip('/'), scan_id), 'meta.json')
    try:
        free = (json.loads(blobfs.read_text(meta)).get('disk_space') or {}).get('free')
    except (FileNotFoundError, OSError, ValueError):
        return None
    return int(free) if isinstance(free, (int, float)) else None


@dataclass
class Growth:
    uri: str
    before_id: str
    after_id: str
    before_size: int
    after_size: int
    before_free: int | None
    after_free: int | None
    changes: list[Change]

    def to_json(self) -> dict:
        return {
            'uri': self.uri, 'before': self.before_id, 'after': self.after_id,
            'before_size': self.before_size, 'after_size': self.after_size,
            'before_free': self.before_free, 'after_free': self.after_free,
            'changes': [{'path': c.path, 'before': c.before, 'after': c.after, 'delta': c.delta} for c in self.changes],
        }


def growth(
    root: str,
    uri: str,
    depth: int,
    min_delta: int,
    before: str | None = None,
    after: str | None = None,
    snapshots: str | None = None,
) -> Growth:
    from disk_tree.path_index import path_indexes
    idx = dict(path_indexes(root))
    b, a = pick_scans(sorted(idx), before, after)
    sb, sa = subtree_sizes(idx[b], uri, depth), subtree_sizes(idx[a], uri, depth)
    return Growth(
        uri=uri, before_id=b, after_id=a, before_size=sb[''], after_size=sa[''],
        before_free=snapshot_free(root, b, snapshots), after_free=snapshot_free(root, a, snapshots),
        changes=explain(sb, sa, min_delta),
    )


def _gib(n: int) -> str:
    return naturalsize(n, binary=True, format='%.3g')


def _signed(n: int) -> str:
    return ('+' if n >= 0 else '-') + _gib(abs(n))


def display(uri: str, rel: str) -> str:
    """`uri/rel` with the home dir as `~`."""
    p = os.path.join(uri, rel) if rel else uri
    home = os.path.expanduser('~')
    return '~' + p[len(home):] if p == home or p.startswith(home + '/') else p


def render(g: Growth, top: int = 0) -> list[str]:
    lines = [
        f"{display(g.uri, '')}: {_gib(g.before_size)} → {_gib(g.after_size)} "
        f"({_signed(g.after_size - g.before_size)}), scans {g.before_id} → {g.after_id}",
    ]
    if g.before_free is not None and g.after_free is not None:
        lines.append(f"free: {_gib(g.before_free)} → {_gib(g.after_free)}")
    rows = g.changes if top == 0 else g.changes[:top]
    for c in rows:
        lines.append(f"{_signed(c.delta):>11}  {_gib(c.before):>9} → {_gib(c.after):<9}  {display(g.uri, c.path)}")
    if len(rows) < len(g.changes):
        lines.append(f"… {len(g.changes) - len(rows)} more")
    return lines


@cli.command('growth')
@option('-a', '--after', 'after_id', default=None, help='Scan id to compare to (default: the newest)')
@option('-b', '--before', 'before_id', default=None, help='Scan id to compare from (default: the one before `-a`), or a duration back from it (`12h`, `3d`)')
@option('-d', '--depth', default=5, help='Levels below URI to read (default 5)')
@option('-j', '--json', 'as_json', is_flag=True, help='Emit JSON')
@option('-m', '--min', 'min_size', default='256M', help='Smallest change shown (default 256M)')
@option('-n', '--top', default=25, help='Max rows (0 = all)')
@option('-p', '--path-index', 'root', envvar=['DISKY_PATH_INDEX', 'DISK_TREE_PATH_INDEX'], required=True, help='Root of the scans\' path indexes, `<scan id>/index/<gen>/` (e.g. `r2://disk-tree/listing/laptop`; $DISK_TREE_PATH_INDEX)')
@option('-s', '--snapshots', default=None, help="Root of the scans' snapshots, for free space (default: the `-p` root with `/listing/` → `/snapshots/`)")
@argument('uri', default='~')
def growth_cmd(
    after_id: str | None,
    before_id: str | None,
    depth: int,
    as_json: bool,
    min_size: str,
    top: int,
    root: str,
    snapshots: str | None,
    uri: str,
):
    """What grew under URI (default `~`) between two scans, explained by the deepest paths that moved."""
    from disk_tree.cli.repos import _parse_size
    uri = os.path.abspath(os.path.expanduser(uri))
    g = growth(root, uri, depth, _parse_size(min_size), before_id, after_id, snapshots)
    if as_json:
        print(json.dumps(g.to_json(), indent=2))
        return
    print('\n'.join(render(g, top)))
