#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = ["duckdb>=1.1", "click>=8"]
# ///
"""The full-scan bench's oracle: every query answered by plain DuckDB SQL over the same generation's rows, written
without the scanner's code, and compared with the scanner's answers exactly (same nodes, bytes, counts, remainders).

The semantics are `src/query.rs`'s doc comment. Versions are combined as the reader's `combineLive`: one row per
`(depth, path, vf)` over the base's and every listed run's `path` sort, the smallest `vt`. A view asking for ages
(`ages`) answers them too: each kept node's and the folder's newest write (the max `mtime` of the object versions it
sums) and its own read day (its row's `last_read` at the scan; the root's, its depth-1 rows' max). Owner regions
(`owner_regions`, the live ledger's bands, specs/vm-mode.md §2.1): a file under one is wholly the innermost one's owner's
(a release, `null`: its own slices), and an owner selection picks files by that. The objects a store keeps only in its
directories' rows (a folder placeholder, an object whose key is also a folder's prefix: specs/vm-mode.md §6.1) are object
versions too (`dir_objects`), each found scan by scan from a directory's row less its children's.
"""
import json
import re
import sys
from functools import partial
from pathlib import Path
from time import monotonic

import click
import duckdb

err = partial(print, file=sys.stderr)
OPEN = 4291747200
MANIFEST = re.compile(r"^\d{4}-\d{2}-\d{2}(T\d{4})?(\.m\d{3})?\.json$")
#: A cell rule's `atten_log2` when the request names none: halving per level (`cell.rs`'s `ATTEN_LOG2`).
ATTEN_LOG2 = 1


def generation(gen: Path) -> tuple[list[dict], list[str]]:
    """`(scans, path sorts)`: `scans.json`'s stamped scans then the newest manifest's run scans, and the base's `path`
    sort then each listed run's."""
    scans = [s for s in json.loads((gen / "scans.json").read_text())["scans"] if s.get("ts") is not None]
    files = [str(gen / "served/path.parquet")]
    names = sorted(p.name for p in (gen / "manifests").glob("*.json") if MANIFEST.match(p.name)) if (gen / "manifests").is_dir() else []
    if names:
        m = json.loads((gen / "manifests" / names[-1]).read_text())
        have = {s["id"] for s in scans}
        scans += [{"id": i, "ts": m["stamps"][i]} for i in m["scans"] if i not in have]
        files += [str(gen / r["key"] / "served/path.parquet") for r in m["runs"]]
    return scans, files


#: The most objects a directory's row may hold at its own path in a scan (`load.rs`' `DIR_OBJECTS_MAX`).
DIR_OBJECTS_MAX = 64


def named_sql(us: str, size: str) -> str:
    """A row's named owners as a list of `{u, b}`: `''` none; a name, all its bytes; JSON, each entry (at least 0)."""
    return f"""CASE WHEN {us} = '' THEN []::STRUCT(u VARCHAR, b BIGINT)[]
        WHEN NOT starts_with({us}, '[') THEN [{{'u': {us}, 'b': {size}}}]
        ELSE list_transform(from_json({us}, '[["VARCHAR"]]'), e -> {{'u': e[1], 'b': greatest(e[2]::BIGINT, 0)}}) END"""


def dir_objects(con, files: list[str], scans: list[dict], cls: dict[str, str], mt: str) -> None:
    """The objects a store keeps only in its directories' rows (specs/vm-mode.md §6.1), added to `f`: at each scan holding
    an object row, each live directory row whose bytes less its children's rows' (`B`) are at least 0 and whose `n_files`
    less theirs (an object row's 1, `F`) is 1 to `DIR_OBJECTS_MAX` holds `F` objects at its path, live at that scan alone:
    the first `B` bytes, under each owner the row names the bytes beyond its children's (where positive; the rest
    unnamed), in each class column likewise, at the row's `mtime`; the others nothing, unnamed."""
    src = "[" + ", ".join(lit(f) for f in files) + "]"
    ts = sorted(s["ts"] for s in scans)
    nxt = ts[1:] + [OPEN]
    con.execute(f"""CREATE TEMP TABLE da AS SELECT depth, path, kind, vf, min(vt) AS vt, any_value(greatest(size, 0)) AS size,
            any_value(greatest(n_files, 0)) AS n_files, any_value({mt}) AS mtime, any_value(greatest({cls['c2']}, 0)) AS c2,
            any_value(greatest({cls['c3']}, 0)) AS c3, any_value(greatest({cls['c4']}, 0)) AS c4, any_value(us) AS us
        FROM read_parquet({src}, union_by_name = true) GROUP BY depth, path, kind, vf""")
    con.execute(f"CREATE TEMP TABLE ds AS SELECT * FROM (VALUES {', '.join(f'({a}, {b})' for a, b in zip(ts, nxt))}) t(ts, nx)")
    con.execute("""CREATE TEMP TABLE dl AS SELECT row_number() OVER () AS rid, ds.ts, ds.nx, da.* FROM da JOIN ds ON da.vf <= ds.ts AND ds.ts < da.vt
        WHERE ds.ts IN (SELECT ds.ts FROM da JOIN ds ON da.vf <= ds.ts AND ds.ts < da.vt WHERE da.kind = 'file')""")
    con.execute(f"""CREATE TEMP TABLE dk AS SELECT ts, depth - 1 AS pd, regexp_replace(path, '/[^/]*$', '') AS pp, size,
            CASE WHEN kind = 'dir' THEN n_files ELSE 1 END AS nf, c2, c3, c4, {named_sql('us', 'size')} AS named
        FROM dl WHERE depth > 1""")
    n = con.execute(f"""INSERT INTO f
        WITH ks AS (SELECT ts, pd, pp, sum(size) AS b, sum(nf) AS nf, sum(c2) AS c2, sum(c3) AS c3, sum(c4) AS c4 FROM dk GROUP BY ALL),
        ku AS (SELECT ts, pd, pp, x.u AS u, sum(x.b) AS b FROM (SELECT ts, pd, pp, unnest(named) AS x FROM dk) GROUP BY ALL),
        res AS (
            SELECT p.rid, p.ts, p.nx, p.depth, p.path, p.mtime, p.us, p.size AS dsize,
                p.size - coalesce(k.b, 0) AS bb, p.n_files - coalesce(k.nf, 0) AS ff,
                greatest(p.c2 - coalesce(k.c2, 0), 0) AS r2, greatest(p.c3 - coalesce(k.c3, 0), 0) AS r3, greatest(p.c4 - coalesce(k.c4, 0), 0) AS r4
            FROM dl p LEFT JOIN ks k ON k.ts = p.ts AND k.pd = p.depth AND k.pp = p.path
            WHERE p.kind = 'dir'),
        ok AS (SELECT * FROM res WHERE bb >= 0 AND ff BETWEEN 1 AND {DIR_OBJECTS_MAX}),
        own AS (
            SELECT ok.rid, '[' || string_agg('[' || to_json(ok.x.u)::VARCHAR || ',' || (ok.x.b - coalesce(ku.b, 0))::VARCHAR || ']', ',' ORDER BY ok.x.u) || ']' AS us
            FROM (SELECT rid, ts, depth, path, unnest({named_sql('us', 'dsize')}) AS x FROM ok) ok
            LEFT JOIN ku ON ku.ts = ok.ts AND ku.pd = ok.depth AND ku.pp = ok.path AND ku.u = ok.x.u
            WHERE ok.x.b - coalesce(ku.b, 0) > 0 GROUP BY ok.rid)
        SELECT path, depth, ts AS vf, nx AS vt, CASE WHEN k = 0 THEN bb ELSE 0 END AS size, mtime,
            CASE WHEN k = 0 THEN r2 ELSE 0 END AS c2, CASE WHEN k = 0 THEN r3 ELSE 0 END AS c3, CASE WHEN k = 0 THEN r4 ELSE 0 END AS c4,
            CASE WHEN k = 0 THEN coalesce(own.us, '') ELSE '' END AS us
        FROM (SELECT *, unnest(range(ff::BIGINT)) AS k FROM ok) LEFT JOIN own USING (rid)""").fetchone()[0]
    con.execute("DROP TABLE da; DROP TABLE ds; DROP TABLE dl; DROP TABLE dk")
    if n:
        err(f"oracle: {n:,} objects kept in directories' rows")


def lit(s: str) -> str:
    return "'" + s.replace("'", "''") + "'"


def anchors(t: str) -> tuple[str, bool, bool]:
    a = t.startswith("^")
    t = t[1:] if a else t
    z = t.endswith("$")
    return (t[:-1] if z else t), a, z


def search_sql(e: dict) -> str:
    """A file passes when … (over `segs`, its lowercase segments, and `lp`, its lowercase path)."""
    (k, v), = e.items()
    if k == "and":
        return "(" + " AND ".join(search_sql(x) for x in v) + ")"
    if k == "or":
        return "(" + " OR ".join(search_sql(x) for x in v) + ")"
    if k == "not":
        return f"(NOT {search_sql(v)})"
    if k == "re":
        return f"len(list_filter(segs, s -> regexp_matches(s, {lit(v)}))) > 0"
    # A literal's anchors are its fields (a `^` / `$` in its text is the character); `t` / `p` read them in-band.
    body, a, z = (v["text"].lower(), bool(v.get("start")), bool(v.get("end"))) if k == "lit" else anchors(v.lower())
    if k in ("p", "lit") and "/" in body:
        hay = ("'/' || " if a else "") + "lp" + (" || '/'" if z else "")
        return f"contains({hay}, {lit(('/' if a else '') + body + ('/' if z else ''))})"
    pred = {(False, False): "contains(s, {})", (True, False): "starts_with(s, {})", (False, True): "ends_with(s, {})", (True, True): "s = {}"}[(a, z)]
    return f"len(list_filter(segs, s -> {pred.format(lit(body))})) > 0"


def pos_sql(e: dict) -> str:
    """`search_sql` of the expression's positive part: every `not` term true (`query.rs` `Search::pos_lut`)."""
    (k, v), = e.items()
    if k == "and":
        return "(" + " AND ".join(pos_sql(x) for x in v) + ")"
    if k == "or":
        return "(" + " OR ".join(pos_sql(x) for x in v) + ")"
    if k == "not":
        return "true"
    return search_sql(e)


def owner_cols(sel: dict) -> str:
    """Per live file: its owner slices (`''` → unnamed; a name → all bytes; JSON `j` → each entry, clamped at 0, plus
    the unnamed rest when positive): the selected ones' bytes, whether it holds one, and how many it has."""
    (mode, names), = sel.items()
    inlist = "[" + ", ".join(lit(n) for n in names) + "]::VARCHAR[]"
    t = (lambda x: f"list_contains({inlist}, {x})") if mode == "in" else (lambda x: f"NOT list_contains({inlist}, {x})")
    none = "true" if (("" in names) == (mode == "in")) else "false"
    rest = "(size - list_sum(list_transform(j, e -> greatest(e[2]::BIGINT, 0))))"
    return f"""CASE WHEN us = '' THEN CASE WHEN {none} THEN size ELSE 0 END
                WHEN j IS NULL THEN CASE WHEN {t('us')} THEN size ELSE 0 END
                ELSE coalesce(list_sum(list_transform(list_filter(j, e -> {t('e[1]')}), e -> greatest(e[2]::BIGINT, 0))), 0)
                     + CASE WHEN {rest} > 0 AND {none} THEN {rest} ELSE 0 END END::BIGINT AS own_sel,
           CASE WHEN us = '' THEN {none} WHEN j IS NULL THEN {t('us')}
                ELSE len(list_filter(j, e -> {t('e[1]')})) > 0 OR ({rest} > 0 AND {none}) END AS own_pass,
           CASE WHEN j IS NULL THEN 1 ELSE len(j) + ({rest} > 0)::INT END AS n_own"""


def regioned(regions: list[dict] | None) -> str:
    """`f` with each file's `us` its owner region's owner's where the innermost region holding it names one (a release's
    or no region's: its own)."""
    if not regions:
        return "SELECT rowid, * FROM f"
    rows = ", ".join(f"({lit(r['prefix'])}, {len(r['prefix'].split('/')) if r['prefix'] else 0}, {'NULL' if r.get('owner') is None else lit(r['owner'])})"
                     for r in regions)
    inner = f"""(SELECT o FROM (VALUES {rows}) reg(p, d, o)
        WHERE reg.p = '' OR f.path = reg.p OR starts_with(f.path, reg.p || '/') ORDER BY reg.d DESC LIMIT 1)"""
    return f"SELECT rowid, * REPLACE (coalesce({inner}, us) AS us) FROM f"


def class_cols(cls: list[int]) -> str:
    """Per live file: class slices `c2..c4` where positive, class 1 the rest when positive (neither: class 1, 0 B)."""
    c1 = "(size - greatest(c2, 0) - greatest(c3, 0) - greatest(c4, 0))"
    has = {1: f"({c1} > 0 OR (c2 <= 0 AND c3 <= 0 AND c4 <= 0 AND {c1} <= 0))", 2: "(c2 > 0)", 3: "(c3 > 0)", 4: "(c4 > 0)"}
    byt = {1: f"greatest({c1}, 0)", 2: "greatest(c2, 0)", 3: "greatest(c3, 0)", 4: "greatest(c4, 0)"}
    sel = " + ".join(f"CASE WHEN {has[k]} THEN {byt[k]} ELSE 0 END" for k in cls) or "0"
    ok = " OR ".join(has[k] for k in cls) or "false"
    n = " + ".join(f"{has[k]}::INT" for k in (1, 2, 3, 4))
    return f"({sel})::BIGINT AS cls_sel, ({ok}) AS cls_pass, ({n}) AS n_cls"


def window(q: dict) -> tuple[int, int]:
    """The query's depth window from the folder, and the most levels a node may be below its base (the folder, or under
    a search the match root above it): its `depth` for both, or its cell rule's (specs/vm-mode.md §2.2: given, else as
    deep as a node can pass under attenuation, else 8; a search's twice that from the folder, as many below a base)."""
    c = q.get("cell")
    if c is None:
        return q["depth"], q["depth"]
    if c.get("depth") is not None:
        return c["depth"], c["depth"]
    s, a = c.get("share_log2"), c.get("atten_log2", ATTEN_LOG2)
    if s is None and c.get("share") is not None:
        n, d = c["share"]
        s = (d // n).bit_length() - 1 if d >= n else 0  # ⌊log2(den / num)⌋
    plain = min(1 + s // a, 64) if s is not None and a > 0 else 8
    if q.get("q") and c.get("measure", "max") == "max":
        return min(2 * plain, 64), plain
    return plain, plain


def keep_sql(q: dict, x: str, total: int, lvl: str = "k") -> str:
    """Whether a node `lvl` levels below its base (the folder, or under a search the match root above it), with bytes
    `x` (the larger side's), passes in a view whose total (the larger side's) is `total`: the cell rule (`share_log2` or
    the exact `share`, `atten_log2`, `floor_bytes`), else `min_ppm`."""
    c = q.get("cell")
    if c is None:
        return f"({x})::HUGEINT * 1000000 >= {q['min_ppm']}::HUGEINT * {total}"
    a = c.get("atten_log2", ATTEN_LOG2)
    conds = ["true"]
    if c.get("share_log2") is not None:
        conds.append(f"({x})::HUGEINT << {c['share_log2']} >= {total}::HUGEINT << ({a} * ({lvl} - 1))")
    if c.get("share") is not None:
        n, d = c["share"]
        conds.append(f"({x})::HUGEINT * {d} >= ({total}::HUGEINT * {n}) << ({a} * ({lvl} - 1))")
    if c.get("floor_bytes"):
        conds.append(f"({x})::HUGEINT >= {c['floor_bytes']}::HUGEINT << ({a} * ({lvl} - 1))")
    return " AND ".join(conds)


def roots_sql(e: dict, dp: int) -> str:
    """CTEs over `live` (after a `WITH … live AS (…)`): each live object's path prefixes from the folder down (`pre`,
    `k` segments), whether each is a match root's (`pf.rootable`: the positive part and the query hold) and holds the
    query (`pf.ok`), and its match root's depth (`r.rk`, the first rootable prefix)."""
    # The root (`k = 0`) has no segment: `string_split('', '/')` is `['']`, a segment every empty-anchored term holds
    # (`{"t": "$"}`), which would make the root a match root where no name holds (`query.rs`).
    return f"""pre AS (
            SELECT key, k,
                CASE WHEN k = 0 THEN []::VARCHAR[] ELSE string_split(array_to_string(string_split(lower(path), '/')[1:k], '/'), '/') END AS segs,
                array_to_string(string_split(lower(path), '/')[1:k], '/') AS lp
            FROM live, range(0, 65) t(k) WHERE k BETWEEN {dp} AND depth),
        pf AS (SELECT key, k, ({pos_sql(e)}) AND ({search_sql(e)}) AS rootable, ({search_sql(e)}) AS ok FROM pre),
        r AS (SELECT key, min(k) FILTER (WHERE rootable) AS rk FROM pf GROUP BY key HAVING min(k) FILTER (WHERE rootable) IS NOT NULL)"""


def answer(con, q: dict, scans: dict[str, int], roots: bool = False) -> dict:
    p = q.get("path", "")
    dp = 0 if p == "" else p.count("/") + 1
    K, L = window(q)
    if "scan" in q:
        ta, tb = scans[q["scan"]], -1
    else:
        ta, tb = scans[q["from"]], scans[q["to"]]
    where = [f"((vf <= {ta} AND {ta} < vt) OR (vf <= {tb} AND {tb} < vt))"]
    if p:
        where.append(f"starts_with(path, {lit(p + '/')})")
    if q.get("staged") is not None:
        ors = " OR ".join(f"path = {lit(s)} OR starts_with(path, {lit(s + '/')})" for s in q["staged"]) or "false"
        where.append(f"({ors})")
    owners, classes = q.get("owners"), q.get("classes")
    lower = ", string_split(lower(path), '/') AS segs, lower(path) AS lp" if q.get("q") else ""
    if q.get("owners"):
        lower += """, CASE WHEN starts_with(us, '[') THEN from_json(us, '[["VARCHAR"]]') END AS j"""
    ctes = [f"""live AS (
        SELECT rowid AS key, path, depth, size, mtime, c2, c3, c4, us,
            (vf <= {ta} AND {ta} < vt) AS la, (vf <= {tb} AND {tb} < vt) AS lb{lower}
        FROM ({regioned(q.get("owner_regions"))}) WHERE {' AND '.join(where)})"""]
    cls_sql = class_cols(classes) if classes else "size::BIGINT AS cls_sel, true AS cls_pass, 1 AS n_cls"
    join = ""
    own_cols = owner_cols(owners) if owners else "size::BIGINT AS own_sel, true AS own_pass, 1 AS n_own"
    if owners and classes:
        b = """CASE WHEN n_cls = 1 THEN CASE WHEN cls_pass THEN own_sel ELSE 0 END
                    WHEN n_own = 1 THEN CASE WHEN own_pass THEN cls_sel ELSE 0 END
                    ELSE error('several owner and class slices') END"""
    elif owners:
        b = "own_sel"
    elif classes:
        b = "cls_sel"
    else:
        b = "size"
    srch = search_sql(q["q"]) if q.get("q") else "true"
    ctes.append(f"""m AS (
        SELECT key, path, depth, la, lb, size, mtime, {own_cols}, {cls_sql} FROM live {join} WHERE {srch})""")
    ctes.append(f"""sel AS (SELECT key, path, depth, la, lb, ({b})::BIGINT AS b, mtime FROM m WHERE own_pass AND cls_pass)""")
    base = "WITH " + ",\n".join(ctes)
    tot = con.execute(f"""{base}
        SELECT coalesce(sum(b) FILTER (WHERE la), 0), count(*) FILTER (WHERE la),
               coalesce(sum(b) FILTER (WHERE lb), 0), count(*) FILTER (WHERE lb) FROM sel""").fetchone()
    tot = [int(x) for x in tot]
    # Under a search a node strictly below a match root counts its levels from the root's depth (`base`); its rows all
    # share that root, which a match root (`is_root`) is the depth of.
    roots = f",\n        {roots_sql(q['q'], dp)}" if q.get("q") else ""
    rk = "r.rk" if q.get("q") else "NULL::INT"
    join = "LEFT JOIN r USING (key)" if q.get("q") else ""
    lvl = f"({dp} + k - max(base))"
    rows = con.execute(f"""{base}{roots},
        nodes AS (
            SELECT array_to_string(string_split(path, '/')[1:{dp} + k], '/') AS node, k, la, lb, b,
                CASE WHEN {rk} < {dp} + k THEN {rk} ELSE {dp} END AS base, coalesce({rk} = {dp} + k, false) AS is_root
            FROM sel {join} CROSS JOIN range(1, {K + 1}) t(k) WHERE k <= depth - {dp})
        SELECT node, k, {dp} + k - max(base), bool_or(is_root), coalesce(sum(b) FILTER (WHERE la), 0), count(*) FILTER (WHERE la),
               coalesce(sum(b) FILTER (WHERE lb), 0), count(*) FILTER (WHERE lb)
        FROM nodes GROUP BY node, k
        HAVING {lvl} <= {L} AND {keep_sql(q, "greatest(coalesce(sum(b) FILTER (WHERE la), 0), coalesce(sum(b) FILTER (WHERE lb), 0))", max(tot[0], tot[2]), lvl)}""").fetchall()
    # A node is drawn only under a drawn parent (below a match root a level's threshold is lower than the root's own).
    kept: dict = {}
    for node, k, lv, is_root, *v in sorted(rows, key=lambda r: r[1]):
        if k == 1 or node.rsplit("/", 1)[0] in kept:
            kept[node] = (k, [int(x) for x in v], k if is_root else k - lv)
    out = finish(q, tot, kept)
    if roots and q.get("q"):
        out.update(match_roots(con, base, q["q"], dp))
    if q.get("ages") and "scan" in q:
        out["ages"] = ages(con, base, p, dp, K, ta, [n[0] for n in out["nodes"]])
    return out


def match_roots(con, base: str, e: dict, dp: int) -> dict:
    """A search's match roots and excluded paths, as `vmd`'s flat answer lists them (`serve.rs` `flat_answer`): per live
    object, its path's prefixes from the folder down (`k`: how many segments); its root the first where the positive part
    and the query hold, its sums there when it passes the query and the scopes (`sel`), else, failing the query, excluded
    at the first prefix below its root where the query fails (its live objects counted there and toward the root, whatever
    the scopes). Rows `[path, bytes, objects, bytes_to, objects_to, excluded, excluded_to]` and `[path, bytes, objects,
    bytes_to, objects_to]` in path order, each key only when it has a row."""
    pre = f"""{base},
        {roots_sql(e, dp)},
        e AS (SELECT pf.key, min(pf.k) FILTER (WHERE NOT pf.ok AND pf.k > r.rk) AS ek FROM pf JOIN r USING (key) GROUP BY pf.key),
        x AS (SELECT live.key, live.path, live.size, live.la, live.lb, r.rk, e.ek,
                array_to_string(string_split(live.path, '/')[1:r.rk], '/') AS rpath,
                array_to_string(string_split(live.path, '/')[1:e.ek], '/') AS epath
            FROM live JOIN r USING (key) JOIN e USING (key))"""
    roots = con.execute(f"""{pre}
        SELECT rpath, coalesce(sum(s.b) FILTER (WHERE s.la), 0), count(s.key) FILTER (WHERE s.la),
               coalesce(sum(s.b) FILTER (WHERE s.lb), 0), count(s.key) FILTER (WHERE s.lb),
               count(*) FILTER (WHERE x.ek IS NOT NULL AND x.la), count(*) FILTER (WHERE x.ek IS NOT NULL AND x.lb)
        FROM x LEFT JOIN sel s USING (key) GROUP BY rpath
        HAVING count(s.key) FILTER (WHERE s.la OR s.lb) + count(*) FILTER (WHERE x.ek IS NOT NULL) > 0""").fetchall()
    excl = con.execute(f"""{pre}
        SELECT epath, coalesce(sum(size) FILTER (WHERE la), 0), count(*) FILTER (WHERE la),
               coalesce(sum(size) FILTER (WHERE lb), 0), count(*) FILTER (WHERE lb)
        FROM x WHERE ek IS NOT NULL GROUP BY epath""").fetchall()
    order = lambda rows: sorted(([r[0], *(int(v) for v in r[1:])] for r in rows), key=lambda r: r[0].split("/"))
    out = {}
    if roots:
        out["roots"] = order(roots)
    if excl:
        out["excluded"] = order(excl)
    return out


def ages(con, base: str, p: str, dp: int, K: int, ta: int, kept: list[str]) -> list:
    """`[path, mtime, last_read]` for the folder and each kept node, by path: the newest `mtime` (> 0, else 0) of the
    object versions it sums (`sel`'s live rows), and its own read day at `ta` (`rd`; null: never read; the root's, its
    depth-1 rows' max). Read days are only a path's that holds an object version at some scan: the pack keeps only
    those directories (a directory with no object under it, which only a synthetic store has, isn't one `vmd` knows)."""
    m = dict(con.execute(f"""{base},
        nodes AS (
            SELECT array_to_string(string_split(path, '/')[1:{dp} + k], '/') AS node, mtime
            FROM sel, range(1, {K + 1}) t(k) WHERE k <= depth - {dp} AND la)
        SELECT node, max(mtime) FROM nodes GROUP BY node""").fetchall())
    m[p] = con.execute(f"{base} SELECT max(mtime) FILTER (WHERE la) FROM sel").fetchone()[0]
    paths = [p, *kept]
    held = "EXISTS (SELECT 1 FROM f WHERE f.path = rd.path OR starts_with(f.path, rd.path || '/'))"
    live = f"vf <= {ta} AND {ta} < vt AND last_read >= 0 AND {held}"
    reads = dict(con.execute(f"SELECT path, max(last_read) FROM rd WHERE {live} AND path IN ({', '.join(lit(x) for x in paths)}) GROUP BY path").fetchall())
    if p == "":
        reads[""] = con.execute(f"SELECT max(last_read) FROM rd WHERE {live} AND depth = 1").fetchone()[0]
    return sorted([x, int(m.get(x) or 0), reads.get(x)] for x in paths)


def finish(q: dict, tot: list[int], kept: dict) -> dict:
    """The answer from the kept nodes (`{path: (relative depth, [bytes a, files a, bytes b, files b], the relative
    depth its children count their levels from)}`: its own when it is a match root, else its base's)."""
    p, (K, L) = q.get("path", ""), window(q)
    nodes = sorted([n, *v[1]] for n, v in kept.items())
    # Each kept node whose children are in the window, and the folder itself: what its kept children leave.
    kids: dict[str, list[int]] = {}
    for n, (k, v, _) in kept.items():
        par = n.rsplit("/", 1)[0] if k > 1 else p
        if par != p and par not in kept:
            continue
        acc = kids.setdefault(par, [0, 0, 0, 0])
        for i in range(4):
            acc[i] += v[i]
    rest = []
    for n, (k, v, cb) in [(p, (0, tot, 0)), *kept.items()]:
        if k < K and k + 1 - cb <= L:
            c = kids.get(n, [0, 0, 0, 0])
            r = [v[i] - c[i] for i in range(4)]
            if any(r):
                rest.append([n, *r])
    rest.sort()
    return {"id": q["id"], "total": tot, "nodes": nodes, "rest": rest}


def answer_dirs(con, q: dict, scans: dict[str, int], files: list[str]) -> dict:
    """An unfiltered view from each path's own row (a directory's rolled-up totals, an object's bytes and 1) at the
    scan, over the depth window; the folder's total its own row's (the root's: its buckets')."""
    p = q.get("path", "")
    dp = 0 if p == "" else p.count("/") + 1
    K = q["depth"]
    ta, tb = (scans[q["scan"]], -1) if "scan" in q else (scans[q["from"]], scans[q["to"]])
    under = f"starts_with(path, {lit(p + '/')})" if p else "true"
    side = lambda t, col: f"""coalesce(max({col}) FILTER (WHERE vf <= {t} AND {t} < vt AND kind = 'dir'),
                                      max({col}) FILTER (WHERE vf <= {t} AND {t} < vt AND kind = 'file'), 0)"""
    nf = "CASE WHEN kind = 'dir' THEN n_files ELSE 1 END"
    vals = f"{side(ta, 'size')}, {side(ta, nf)}, {side(tb, 'size')}, {side(tb, nf)}"
    # Only the window's depths are read (the sorts' `depth` statistics prune the rest); a version's rows across the
    # base and runs are one, with the smallest `vt`.
    # The depth range alone first, so the sorts' `depth` statistics prune row groups.
    window = f"depth BETWEEN {dp} AND {dp + K} AND ((depth > {dp} AND {under}) OR (depth = {dp} AND path = {lit(p)}))"
    src = "[" + ", ".join(lit(f) for f in files) + "]"
    rows = con.execute(f"""WITH a AS (
            SELECT depth, path, vf, min(vt) AS vt, any_value(kind) AS kind, any_value(size) AS size, any_value(n_files) AS n_files
            FROM read_parquet({src}, union_by_name = true) WHERE {window} GROUP BY depth, path, vf)
        SELECT path, depth, {vals} FROM a
        WHERE (vf <= {ta} AND {ta} < vt) OR (vf <= {tb} AND {tb} < vt)
        GROUP BY path, depth""").fetchall()
    rows = [(r[0], r[1] - dp, [int(x) for x in r[2:]]) for r in rows]
    if p:
        own = [v for n, k, v in rows if k == 0]
        tot = own[0] if own else [0, 0, 0, 0]
    else:
        tot = [sum(v[i] for _, k, v in rows if k == 1) for i in range(4)]
    thr = q["min_ppm"] * max(tot[0], tot[2])
    kept = {n: (k, v, 0) for n, k, v in rows if k >= 1 and any(v) and max(v[0], v[2]) * 1_000_000 >= thr}
    return finish(q, tot, kept)


@click.command()
@click.option("-c", "--cache", help="DuckDB database to keep the combined object versions in (built once)")
@click.option("-i", "--only", help="Comma-separated query ids to check")
@click.option("-m", "--memory", default="48GB", help="DuckDB memory limit")
@click.option("-o", "--out", help="Write the oracle's answers here (JSONL)")
@click.option("-r", "--roots", is_flag=True, help="Also check a search's match roots and excluded paths (`vmd`'s flat answers carry them)")
@click.option("-t", "--threads", default=16, type=int, help="DuckDB threads")
@click.option("-T", "--tmp", default="tmp/duckdb", help="DuckDB spill dir")
@click.argument("gen")
@click.argument("queries")
@click.argument("answers")
def main(cache, only, memory, out, roots, threads, tmp, gen, queries, answers):
    """Check the scanner's ANSWERS (JSONL) for QUERIES (JSONL) against SQL over generation GEN; exit 1 on any
    difference."""
    gen = Path(gen)
    scans, files = generation(gen)
    stamps = {s["id"]: s["ts"] for s in scans}
    con = duckdb.connect(cache or ":memory:")
    con.execute(f"SET memory_limit = {lit(memory)}; SET threads = {threads}; SET temp_directory = {lit(tmp)}; SET preserve_insertion_order = false")
    # The SQL below writes lambdas as `x -> …`, which DuckDB ≥ 1.5 refuses unless asked; older versions have no such
    # setting (and accept them), so both outcomes are expected.
    try:
        con.execute("SET lambda_syntax = 'ENABLE_SINGLE_ARROW'")
    except duckdb.CatalogException:
        pass
    t0 = monotonic()
    qs = [json.loads(l) for l in Path(queries).read_text().splitlines() if l.strip()]
    ids = set(only.split(",")) if only else None
    # Object versions, combined, only when a query sums them (the directory-total view reads the sorts per query).
    need_f = any(not q.get("dirs") for q in qs if not ids or q["id"] in ids)
    have = con.execute("SELECT count(*) FROM information_schema.tables WHERE table_name = 'f'").fetchone()[0]
    if need_f and not have:
        names = {r[0] for r in con.execute(f"DESCRIBE SELECT * FROM read_parquet({lit(files[0])})").fetchall()}
        # gcs names storage classes 2–4 by name.
        cls = {c: c if c in names else a for c, a in (("c2", "nearline_bytes"), ("c3", "coldline_bytes"), ("c4", "archive_bytes"))}
        # An object's newest write as the pack keeps it (`index::mtime_of`: none is 0, past u32 clamped).
        mt = "least(greatest(coalesce(mtime, 0), 0), 4294967295)" if "mtime" in names else "0"
        cols = f"depth, path, vf, vt, size, {mt} AS mtime, {cls['c2']} AS c2, {cls['c3']} AS c3, {cls['c4']} AS c4, us"
        # A version is one `(depth, path, vf)`: the base holds each once; a run may repeat it (a close record, or a
        # merged run's copy), so the runs' rows are combined first (smallest `vt`), then joined to the base's.
        con.execute(f"CREATE TABLE b AS SELECT {cols} FROM read_parquet({lit(files[0])}) WHERE kind = 'file'")
        runs = "[" + ", ".join(lit(f) for f in files[1:]) + "]"
        con.execute(f"""CREATE TABLE r AS SELECT depth, path, vf, min(vt) AS vt, any_value(size) AS size, any_value(mtime) AS mtime, any_value(c2) AS c2,
                any_value(c3) AS c3, any_value(c4) AS c4, any_value(us) AS us
            FROM (SELECT {cols} FROM read_parquet({runs}) WHERE kind = 'file') GROUP BY depth, path, vf""" if files[1:] else
            "CREATE TABLE r AS SELECT * FROM b LIMIT 0")
        con.execute("""CREATE TABLE f AS
            SELECT b.path, b.depth, b.vf, least(b.vt, coalesce(r.vt, b.vt)) AS vt, b.size, b.mtime, b.c2, b.c3, b.c4, b.us
            FROM b LEFT JOIN r USING (depth, path, vf)
            UNION ALL SELECT r.path, r.depth, r.vf, r.vt, r.size, r.mtime, r.c2, r.c3, r.c4, r.us FROM r ANTI JOIN b USING (depth, path, vf)""")
        con.execute("DROP TABLE b; DROP TABLE r")
        dir_objects(con, files, scans, cls, mt)
    # Every path's read days (objects' and directories'), each version once, when a query asks for ages.
    need_rd = any(q.get("ages") for q in qs if not ids or q["id"] in ids)
    have_rd = con.execute("SELECT count(*) FROM information_schema.tables WHERE table_name = 'rd'").fetchone()[0]
    if need_rd and not have_rd:
        src = "[" + ", ".join(lit(f) for f in files) + "]"
        con.execute(f"""CREATE TABLE rd AS SELECT depth, path, kind, vf, min(vt) AS vt, any_value(last_read) AS last_read
            FROM read_parquet({src}, union_by_name = true) GROUP BY depth, path, kind, vf""")
    if need_f:
        n = con.execute("SELECT count(*) FROM f").fetchone()[0]
        err(f"oracle: {n:,} object versions from {len(files)} sorts, {len(scans)} scans ({monotonic() - t0:.1f}s)")
    got = {a["id"]: a for a in (json.loads(l) for l in Path(answers).read_text().splitlines() if l.strip())}
    bad = []
    outf = open(out, "w") if out else None
    for q in qs:
        if ids and q["id"] not in ids:
            continue
        t1 = monotonic()
        if q.get("dirs"):
            want = answer_dirs(con, q, stamps, files)
        else:
            want = answer(con, q, stamps, roots)
        have = got.get(q["id"])
        ok = have == want
        if outf:
            outf.write(json.dumps(want) + "\n")
        err(f"{'ok  ' if ok else 'DIFF'} {q['id']}: total {want['total']}, {len(want['nodes'])} nodes, {len(want['rest'])} rests ({monotonic() - t1:.1f}s)")
        if not ok:
            bad.append(q["id"])
            if have is None:
                err("  no scanner answer")
            else:
                for k in ("total", "nodes", "rest", "roots", "excluded", "ages"):
                    if have.get(k) == want.get(k):
                        continue
                    a = {tuple(x) if isinstance(x, list) else x for x in (have.get(k, []) if k != "total" else [tuple(have[k])])}
                    b = {tuple(x) if isinstance(x, list) else x for x in (want.get(k, []) if k != "total" else [tuple(want[k])])}
                    err(f"  {k}: scanner-only {sorted(a - b)[:5]}, oracle-only {sorted(b - a)[:5]}")
    checked = len([q for q in qs if not ids or q["id"] in ids])
    print(json.dumps({"checked": checked, "equal": checked - len(bad), "different": bad}))
    sys.exit(1 if bad else 0)


if __name__ == "__main__":
    main()
