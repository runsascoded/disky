"""`dt-cloud vm-bench`'s parsing and comparison (`vm_bench.py`): what it reads off an answer's headers and what it
counts as drawn alike by both backends."""
from __future__ import annotations

from disky_cloud.vm_bench import Compare, compare, server_timing, tree_nodes


def test_server_timing_reads_every_header():
    assert server_timing(['mw-gate;dur=0, mw;dur=120, be;desc="vm", primary.vmd;dur=517, primary.vmd-total;dur=45',
                          'cfEdge;dur=21,cfOrigin;dur=172']) == (
        {"mw-gate": 0.0, "mw": 120.0, "primary.vmd": 517.0, "primary.vmd-total": 45.0, "cfEdge": 21.0, "cfOrigin": 172.0}, "vm")


def _tree(*kids: tuple[str, int, int]) -> dict:
    return {"name": "R", "bytes": sum(k[1] for k in kids), "objects": sum(k[2] for k in kids),
            "children": [{"name": n, "bytes": b, "objects": o, "mtime": 1} for n, b, o in kids]}


def test_tree_nodes_keys_by_path():
    t = _tree(("a", 3, 1))
    t["children"][0]["children"] = [{"name": "b", "bytes": 3, "objects": 1}]
    assert tree_nodes(t) == {"": (3, 1), "a": (3, 1), "a/b": (3, 1)}


def test_compare_views_ignores_fields_vmd_leaves_out():
    idx, vm = {"tree": _tree(("a", 3, 1), ("b", 2, 1))}, {"tree": _tree(("a", 3, 1), ("c", 2, 1))}
    for c in vm["tree"]["children"]:
        del c["mtime"]
    vm["tree"]["children"].append({"name": "(other)", "bytes": 0, "objects": 0})
    vm["tree"]["children"][0]["children"] = [{"name": "(other)", "bytes": 3, "objects": 1}]
    assert compare("/api/subtree", idx, vm) == Compare(True, 1, 1, 2, 0, (0, 2), ["idx only b"])


def _diff(rows: list[tuple[str, int, int]]) -> dict:
    return {"bytes_before": 10, "bytes_after": 12, "objects_before": 2, "objects_after": 3,
            "rows": [{"path": p, "store": "primary", "bytes_before": b, "bytes_after": a, "status": "unchanged" if a == b else "changed"}
                     for p, b, a in rows]}


def test_compare_diffs_counts_changed_rows_and_sets_unchanged_aside():
    assert compare("/api/diff", _diff([("x", 5, 6), ("y", 5, 6)]) | {"tier": "descent"}, _diff([("x", 5, 7), ("y", 5, 6), ("w", 2, 3), ("z", 1, 1)])) == Compare(
        True, 0, 1, 2, 1, (0, 1), ["primary:x: idx (5, 6) vm (5, 7)"], "descent")
