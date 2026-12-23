"""Superseded store generations (the interval store's, the static name index's), deleted: `dt-cloud store-gc` (constant size over time, specs/lean-scans.md).

(Per-scan index generations no D1 pointer names are `index-gc -F`'s, `gen_gc.py`.) A compaction's predecessors are pruned by the next `add` already (`interval_compact.prune_predecessors`). What nothing
deletes: an interval-store generation another was *backfilled* from (`backfill.json`), one a rebuild replaced (no record
links them), and every static-names generation a rebuild superseded. This lists each store's generations, keeps the live
ones, and deletes the rest whose newest write is older than the grace (a reader mid-flight, a rollback):

- `-t interval-store`: kept are `CURRENT.json`'s generation and its successors, plus `-k`. `-l` (the scan step's mode)
  narrows the candidates to the current one's lineage (what it was compacted or backfilled from): superseded by
  construction. Without `-l`, every other generation is a candidate (a rebuild's predecessor): review the dry run, and
  `-k` any the site pins (`INTERVAL_STORE_GEN`). A compaction's predecessor is kept until its successor's content check
  passed and names it (`interval_compact_verify.gate`: `compaction not content-verified`), and that successor with it
  (`needed to verify <it>`). A lineage generation's parity markers move to the current one first
  (`carry_markers`), and it keeps its `successor.json` (the forwarding record), as a prune does.
- `-t static-names`: kept are the `-k` generations, required: the job can't see which one each site reads
  (`STATIC_GEN`, per store and per env: a dev stack may read a newer one than prod), so the caller names them all; and
  `static-names/CURRENT.json`'s generation (a compaction's pointer) with its successors. A compaction's predecessor
  is kept until its successor's content check passed and names it (`static_compact_verify`, the same gate), and that
  successor with it. A compacted generation keeps its `successor.json` (the forwarding record) in both stores.

A dry run (the default) prints what would go; `-x` deletes. Each line: the generation, objects, bytes, newest write, and
`delete` / `kept (…)`. Directories without a root `scans.json` generation marker stay held: source caches and
unfinished builds are not made deletion candidates by their age or name."""
from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

from click import Choice, IntRange, command, option

from . import append_runner as ar
from . import interval_compact as ic
from . import interval_compact_verify as icv
from . import interval_store as ist
from .blobstore import Store, store_url
from .static_names import err

STATIC_PREFIX = "static-names"
#: Default grace: a generation's newest write at least this old (seconds).
GRACE_S = 3 * 86400


def gen_dirs(store: Store, prefix: str) -> dict[str, dict[str, int]]:
    """`{directory: {key: size}}` under `prefix/`; the planner distinguishes marked generations from other data."""
    out: dict[str, dict[str, int]] = {}
    for k, n in store.listing(prefix).items():
        parts = k.split("/")
        if len(parts) > 2:
            out.setdefault(parts[1], {})[k] = n
    return out


def plan(store: Store, kind: str, keep: list[str], *, lineage_only: bool, grace_s: float, now: float) -> list[dict]:
    """One record per generation of `kind` in `store`: `{gen, objects, bytes, newest, action, reason}`."""
    from .scan_retire import lineage, lineage_record

    cutovers = {}
    if kind == "static-names":
        if not keep:
            raise SystemExit("-t static-names: name every live generation with -k (the job can't see which each site reads)")
        prefix, line = STATIC_PREFIX, set()
        # a compaction's pointer (`static-names/CURRENT.json`) and its successors are live too
        cur = ar.current(store, prefix)
        protected = {*keep, *(ar.chain(store, prefix, cur) if cur else [])}
        # Several independent lineages can share one bucket. `add -g` follows each root's forwarding records.
        protected.update(ar.chain(store, prefix, g)[-1] for g in keep)
    else:
        prefix = ist.PREFIX
        cur, how = ic.resolve(store)
        if cur is None:
            raise SystemExit(f"{store.root}/{prefix}: no current generation ({how}): nothing is known to be live")
        newest = ic.chain(store, cur)[-1]
        protected = {*ic.chain(store, cur), *keep}
        parents = lineage(store, newest)
        line = set(parents) - {newest}
        for child, parent in zip(parents, parents[1:]):
            key = lineage_record(store, child)
            cutovers[parent] = store.mtimes(f'{prefix}/{child}').get(key, now)
        cur = newest
    dirs = gen_dirs(store, prefix)
    # A compaction's predecessor goes only once its successor's content check passed and names it, and its successor
    # stays while it waits (a check reads both).
    live = {g for g, fs in dirs.items() if any(k != f"{prefix}/{g}/{ar.SUCCESSOR}" for k in fs)}
    compacted = {p: s for p, s in icv.successors(store, prefix, dirs).items() if p in live}
    verdict = {p: icv.gate(store, prefix, p, s) for p, s in compacted.items()}
    compacted_into = {s: p for p, s in compacted.items()}
    out = []
    for g, files in sorted(dirs.items()):
        # a compacted generation keeps its forwarding record (`add -g <it>` follows it), in both stores
        files = {k: n for k, n in files.items() if k != f"{prefix}/{g}/{ar.SUCCESSOR}"}
        if not files:
            continue
        mt = max(*store.mtimes(f"{prefix}/{g}").values(), cutovers.get(g, 0))
        rec = {"gen": g, "objects": len(files), "bytes": sum(files.values()),
               "newest": datetime.fromtimestamp(mt, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), "lineage": g in line}
        if f"{prefix}/{g}/scans.json" not in files:
            rec.update(action="keep", reason="not a published generation (missing root scans.json)")
        elif g in protected:
            rec.update(action="keep", reason="current" if g == cur or (kind == "interval-store" and g not in keep) else "kept (-k)")
        elif lineage_only and g not in line:
            rec.update(action="keep", reason="not in the current generation's lineage (-l)")
        elif verdict.get(g) is not None:
            rec.update(action="keep", reason=verdict[g])
        elif (p := compacted_into.get(g)) is not None and verdict[p] is not None:
            rec.update(action="keep", reason=f"needed to verify {p} ({verdict[p]})")
        elif now - mt < grace_s:
            rec.update(action="keep", reason=f"written {round((now - mt) / 3600)}h ago (grace {round(grace_s / 3600)}h)")
        else:
            rec.update(action="delete", reason=None)
        rec["_files"] = sorted(files)
        out.append(rec)
    return out


def run(store: Store, kind: str, keep: list[str], *, lineage_only: bool = False, grace_s: float = GRACE_S, now: float,
        execute: bool = False, review: Path | None = None) -> list[dict]:
    cur = ic.chain(store, ic.resolve(store)[0])[-1] if kind == "interval-store" else None
    recs = plan(store, kind, keep, lineage_only=lineage_only, grace_s=grace_s, now=now)
    if review is not None:
        from .delete_review import validate

        files = {key: store.size(key) for r in recs if r['action'] == 'delete' for key in r['_files']}
        validate(review, store.root, files)
    for r in recs:
        files = r.pop("_files")
        if r["action"] == "delete" and execute:
            if r["lineage"]:
                if ic.chain(store, ic.resolve(store)[0])[-1] != cur:
                    raise RuntimeError('interval-store: current changed during GC; stopped before deleting ' + r['gen'])
                r["markers"] = ic.carry_markers(store, r["gen"], cur)
                forwarding = f'{ist.PREFIX}/{r["gen"]}/{ar.SUCCESSOR}'
                if not store.exists(forwarding):
                    store.write_text(forwarding, json.dumps({'gen': cur}) + '\n')
            r["deleted"] = store.delete(files)
        err(f"{kind}/{r['gen']}: {r['objects']:,} objects, {r['bytes']:,} B, newest {r['newest']}: "
            + (("deleted" if execute else "would delete") if r["action"] == "delete" else f"kept ({r['reason']})"))
    return recs


@command("store-gc")
@option("-G", "--grace", "grace_s", default=GRACE_S, type=IntRange(min=0), help="Keep a generation written within this many seconds (default 3 days)")
@option("-k", "--keep", multiple=True, help="A generation to keep whatever else holds (repeat): every one a site reads (`STATIC_GEN`, a pinned `INTERVAL_STORE_GEN`)")
@option("-l", "--lineage-only", is_flag=True, help="interval-store: only what the current generation was compacted or backfilled from (the scan step's mode)")
@option("-o", "--out", "store_root", required=True, help="The store: a dir or URL (where `interval-store/` / `static-names/` live)")
@option("-r", "--review", help="Require exact keys and sizes from a reviewed JSON manifest before deleting")
@option("-t", "--kind", type=Choice(["interval-store", "static-names"]), required=True, help="Which generations")
@option("-x", "--execute", is_flag=True, help="Delete (default: a dry run)")
def store_gc_cmd(grace_s, keep, lineage_only, store_root, review, kind, execute) -> None:
    """Delete superseded generations of a store's interval store or static name index, past a grace (a dry run unless
    -x). Prints a JSON summary."""
    import time

    if lineage_only and kind != "interval-store":
        raise SystemExit("-l: interval-store only")
    recs = run(Store(store_url(store_root)), kind, list(keep), lineage_only=lineage_only, grace_s=grace_s, now=time.time(), execute=execute,
               review=Path(review) if review else None)
    print(json.dumps({"kind": kind, "execute": execute, "generations": recs}, indent=1))
