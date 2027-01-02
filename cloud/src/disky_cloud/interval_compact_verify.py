"""A compacted interval-store generation checked against its predecessor (specs/compaction-verify.md, phase 1), and the
marker a predecessor's collection waits on.

A compaction (`interval_compact.fold_gen`) folds a generation's base and its newest manifest's runs into a new one. This
compares the two, per key range of the predecessor's `ranges.json` (the successor keeps it), by statements of its own:

- **Fold**, per versioned table (`pvl`, with the owner axis `sv` and `svt`, the attribution table when present): the
  predecessor's versions (its base's range file and every folded run's delta, one row per version identity,
  `interval_append.IDENT`, the one with the smallest `vt`: `GROUP BY` + `arg_min`, never `interval_compact`'s SQL) against
  the successor's range file, as multisets over every column under the successor's schema (the predecessor's class
  columns read by position, `usr` as '', columns it lacks NULL): rows plus an order-insensitive digest pair (sum and xor
  of `hash(row)`); on a mismatch, `EXCEPT ALL` both ways names the first differing rows.
- **Answers**: `D = Σ h(key, values) · (W(vt) − W(vf)) mod 2⁶⁴`, `W` the prefix sums of a seeded random 64-bit weight per
  scan of the successor's `scans.json` (`W(open) = W(∞)`): the sum over every scan of what each row says at it, so equal
  `D`s are equal answers at every scan (up to hash collisions), whatever the pieces: contiguous equal pieces telescope.
  One `D` per digest (`DIGESTS`) over every relation that answers it: the predecessor's fold, the successor's range files
  (`pvl`, its `pv` and `rd` islands, `sv`, `svt`, attribution) and its served sorts. A served sort holds each range-file
  row once (`interval_store.seg_sql` puts a version in the one dyadic segment holding both its ends: no clipped pieces, no
  repeats), so its `D` is its table's as it stands. The level sort (child transitions, not versions) has none.
- **Roster**: the successor's `scans.json` lists the predecessor's base scans, then the folded runs' scans (their
  `deltas/<id>/scans.json`), the same ids and stamps in the same order; the key ranges are the predecessor's.

The result is `interval-store/<new>/compaction-verify.json` (`MARKER`). A compaction writes it beside the new generation's
files and publishes nothing when it fails (`append_runner.compact_store`'s `verify` hook); `verify-compaction` writes it
for a compaction that already happened. A predecessor leaves the store only once its successor's marker passes and names
it (`gate`: `interval_compact.prune_predecessors`, `generation_gc`, `store_gen_gc`)."""
from __future__ import annotations

import json
import random
import shutil
import sys
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from hashlib import blake2b
from itertools import zip_longest
from pathlib import Path
from threading import Lock
from time import monotonic

import pyarrow.parquet as pq
from click import IntRange, command, option

from . import append_runner as ar
from . import interval_append as ia
from . import interval_store as ist
from . import static_names as sn
from . import tree_mem as tm
from .blobstore import Store, fetch, store_url
from .static_names import OPEN, err, q

PREFIX = ist.PREFIX
#: The check's result in the successor: `{from, gen, manifest, runs, seed, ranges, answers, roster, key_ranges, served,
#: failures, pass, image, time, s}`.
MARKER = "compaction-verify.json"
#: A task's share of a sharded `verify-compaction` (`-i`/`-n`), merged into `MARKER` once every task's is there.
PARTS = "compaction-verify"
#: Why a predecessor is kept (`gate`).
REASON = "compaction not content-verified"
M = 1 << 64
#: `x mod 2⁶⁴` for a nonnegative `UHUGEINT` `x`, as a mask, never `%`: DuckDB divides 128-bit integers in software, and
#: a row's three digests took 17 µs of CPU by `%`, 0.3 µs by the mask (DuckDB 1.5.6, 20M rows). By `%`, cw's first check
#: took 2.2 h of a 3.2 h compaction (2026-12-26).
MASK = M - 1
#: Differing rows named per range and table, each way.
DIFF_ROWS = 5
#: The versioned tables a fold compares.
TABLES = ("pvl", "sv", "svt", ist.ATTRIBUTION)
#: The weights' table, shared by a connection's cursors (`static_names.each`).
W = "__cv_w"
#: `dr` from the stored columns, as `build` derives it (`interval_append.DR`), over a relation aliased `r`.
DR_SQL = "(CASE WHEN r.wb > 0 THEN round(r.wts / r.wb, 0) ELSE 0 END)::DOUBLE"


def qi(name: str) -> str:
    return ist.ident(name)


# ── What each digest hashes, and who answers it ─────────────────────────────


@dataclass(frozen=True)
class Spec:
    """An answer digest: `h(key, values)` over the rows where `where` holds."""
    key: tuple[str, ...]
    values: tuple[str, ...]
    where: str | None = None


def identity_cols(names: Iterable[str]) -> list[str]:
    """A path-version table's object-identity columns (`generation`, `version`): carried, never a change column but the
    string `version`'s."""
    return [c for c in names if c in (ist.GENERATION, ist.OBJECT_VERSION_FIELD.name)]


def specs(t: str, names: list[str]) -> dict[str, Spec]:
    """Table `t`'s digests, from its successor columns `names`. `pvl`: every value column but the identity (`pvl`; the
    `bysize` sort has no identity), the identity alone (`pvl-id`), the path versions' change columns (`pv`, `dr` derived:
    `pv/`'s islands answer it) and the read day where read (`rd`: `rd/`'s islands). The others: every value column."""
    if t == "pvl":
        ids = identity_cols(names)
        vals = tuple(c for c in names if c not in ("depth", "path", "vf", "vt", *ids))
        out = {"pvl": Spec(("depth", "path"), vals)}
        if ids:
            out["pvl-id"] = Spec(("depth", "path"), tuple(ids))
        out["pv"] = Spec(("depth", "path"), tuple(ist.change_cols(ist.OBJECT_VERSION_FIELD if "version" in ids else False)))
        out["rd"] = Spec(("depth", "path"), ("last_read",), "last_read >= 0")
        return out
    key = ("depth", "path", "usr") if t in ist.SLICE_SUBS else ("depth", "path")
    return {t: Spec(key, tuple(c for c in names if c not in (*key, "vf", "vt")))}


#: Each table's digests' answering relations besides the predecessor's fold (`pred`) and the successor's range file of
#: the table: other range files of the successor, then served sorts (`served/<sort>`).
ALSO = {
    "pvl": ["served/path", "served/bysize"],
    "pvl-id": ["served/path"],
    "pv": ["pv", "served/path"],
    "rd": ["rd", "served/path", "served/reads"],
    "sv": ["served/slices", "served/slices-bysize-user"],
    "svt": ["served/slices-bytotal"],
    ist.ATTRIBUTION: ["served/attribution"],
}
#: Each served sort's table (`interval_store.SORTS`; the level sort answers none).
SERVED_TABLE = {s: ("pvl" if sub in ("pvl", "rd") else sub) for s, (sub, _, _) in ist.SORTS.items() if s != ist.LEVEL}


def participants(digest: str, t: str) -> list[str]:
    """Who answers `digest` (of table `t`): `pred`, the successor's range file of `t`, then `ALSO`."""
    return ["pred", t, *ALSO[digest]]


def value_sql(c: str) -> str:
    """Column `c` of a relation aliased `r`, as a digest hashes it."""
    if c == "dr":
        return DR_SQL
    if c == "usr":
        return "coalesce(r.usr, '')"
    return f"r.{qi(c)}"


# ── The weights ────────────────────────────────────────────────────────────


def default_seed(old: str, new: str) -> int:
    """A compaction's seed when none is given: from the two names, so a rerun draws the same weights."""
    return int.from_bytes(blake2b(f"{old} -> {new}".encode(), digest_size=8).digest(), "big")


def weights(stamps: list[int], seed: int) -> list[tuple[int, int]]:
    """`(stamp, W(stamp))` per scan stamp and `(OPEN, W(∞))`: `W(t)` the sum, mod 2⁶⁴, of the weights of the scans
    before `t`, one seeded random 64-bit weight per scan."""
    rng = random.Random(seed)
    out, acc = [], 0
    for t in stamps:
        out.append((int(t), acc))
        acc = (acc + rng.getrandbits(64)) % M
    return [*out, (OPEN, acc)]


def load_weights(con, stamps: list[int], seed: int) -> None:
    con.execute(f"CREATE OR REPLACE TABLE {W} (t BIGINT, w UBIGINT)")
    con.executemany(f"INSERT INTO {W} VALUES (?, ?)", weights(stamps, seed))


def hx(v: int) -> str:
    return f"{v % M:016x}"


# ── One relation measured in one pass ──────────────────────────────────────


def measure(con, rel: str, digests: dict[str, Spec], cols: list[str] | None = None) -> dict:
    """One pass over relation `rel` (SQL): its rows, the versions whose `vf` or `vt` isn't a stamp of the weights
    (`off`), each digest's `D`, and with `cols` the multiset pair over them (`sum`, `xor` of `hash(row)` mod 2⁶⁴)."""
    dw = f"((b.w::UHUGEINT + {M}::UHUGEINT - a.w::UHUGEINT) & {MASK}::UHUGEINT)"
    exprs = ["count(*)", "count(*) FILTER (WHERE a.w IS NULL OR b.w IS NULL)"]
    if cols is not None:
        h = f"hash({', '.join(f'r.{qi(c)}' for c in cols)})"
        exprs += [f"sum({h}::HUGEINT)", f"bit_xor({h})"]
    for s in digests.values():
        h = f"hash({', '.join(value_sql(c) for c in (*s.key, *s.values))})"
        term = f"((({h})::UHUGEINT * {dw}) & {MASK}::UHUGEINT)::UBIGINT"
        exprs.append(f"sum({term})" + (f" FILTER (WHERE {s.where.replace('last_read', 'r.last_read')})" if s.where else ""))
    got = con.execute(f"SELECT {', '.join(exprs)} FROM ({rel}) r LEFT JOIN {W} a ON a.t = r.vf LEFT JOIN {W} b ON b.t = r.vt").fetchone()
    n, off, rest = got[0], got[1], list(got[2:])
    out: dict = {"rows": n, "off": off}
    if cols is not None:
        out["sum"], out["xor"] = int(rest[0] or 0) % M, int(rest[1] or 0)
        rest = rest[2:]
    out["D"] = {d: int(v or 0) % M for d, v in zip(digests, rest)}
    return out


def multiset(d: dict) -> dict:
    """A summed `measure`'s multiset pair, as the marker records it."""
    return {"rows": d.get("rows", 0), "sum": hx(d.get("sum", 0)), "xor": hx(d.get("xor", 0))}


def add_into(acc: dict, got: dict) -> None:
    """`got` (a `measure`) summed into `acc`."""
    acc["rows"] = acc.get("rows", 0) + got["rows"]
    acc["off"] = acc.get("off", 0) + got["off"]
    if "sum" in got:
        acc["sum"] = (acc.get("sum", 0) + got["sum"]) % M
        acc["xor"] = acc.get("xor", 0) ^ got["xor"]
    for d, v in got["D"].items():
        acc.setdefault("D", {})[d] = (acc.get("D", {}).get(d, 0) + v) % M


# ── The predecessor's versions, under the successor's schema ───────────────


def columns(con, path: str) -> list[tuple[str, str]]:
    """A parquet's columns as DuckDB reads them: `(name, type)`."""
    return [(r[0], r[1]) for r in con.execute(f"DESCRIBE SELECT * FROM read_parquet({q(path)})").fetchall()]


def project(path: str, cols: list[tuple[str, str]]) -> str:
    """A select list reading `path` (a predecessor's range file or delta, or the successor's own) as the columns `cols`
    (the successor's): its storage-class columns by position (they follow `wb`: a generation from before a rename names
    them otherwise), `usr` as '' where NULL, the object version from either identity column, any other column it lacks
    NULL; each cast to the successor's type."""
    from disky.object_version import version_sql

    names = pq.read_schema(path).names
    want = [c for c, _ in cols]
    src = {}
    if "wb" in names and "wb" in want:
        i, j = names.index("wb") + 1, want.index("wb") + 1
        src = {n: o for o, n in zip(names[i:i + len(ist.CLS)], want[j:j + len(ist.CLS)])}
    sel = []
    for c, typ in cols:
        if c == "usr":
            e = "coalesce(usr, '')" if "usr" in names else "''"
        elif c == ist.OBJECT_VERSION_FIELD.name:
            e = version_sql(names)
        elif c in src:
            e = qi(src[c])
        elif c in names:
            e = qi(c)
        else:
            e = "NULL"
        sel.append(f"CAST({e} AS {typ}) AS {qi(c)}")
    return ", ".join(sel)


def union(files: list[str], cols: list[tuple[str, str]], pieces: list[str] | None) -> str:
    """`files`' rows as `cols`, within a key sub-range's predicates (`interval_compact.sub_pieces`; each read on its own
    and the reads concatenated, so a file's row groups prune by their statistics)."""
    parts = [f"SELECT {project(f, cols)} FROM read_parquet({q(f)}) WHERE {p}" for f in files for p in (pieces or ["true"])]
    if parts:
        return " UNION ALL ".join(parts)
    return "SELECT " + ", ".join(f"CAST(NULL AS {typ}) AS {qi(c)}" for c, typ in cols) + " WHERE false"


def fold_sql(files: list[str], t: str, cols: list[tuple[str, str]], pieces: list[str] | None) -> str:
    """The predecessor's versions of table `t` in `files` (its base's range file and the folded runs' deltas): one row
    per version identity (`interval_append.IDENT[t]`), the one with the smallest `vt`."""
    names = [c for c, _ in cols]
    pack = ", ".join(f"{qi(c)} := {qi(c)}" for c in names)
    return f"SELECT unnest(arg_min(struct_pack({pack}), vt)) FROM ({union(files, cols, pieces)}) GROUP BY {', '.join(qi(c) for c in ia.IDENT[t])}"


def rows_json(con, sql: str, order: list[str], n: int) -> list[dict]:
    cur = con.execute(f"SELECT * FROM ({sql}) ORDER BY {', '.join(qi(c) for c in order)} LIMIT {n}")
    names = [d[0] for d in cur.description]
    return [dict(zip(names, r)) for r in cur.fetchall()]


# ── A check's context ──────────────────────────────────────────────────────


@dataclass
class Ctx:
    """What a check reads: the predecessor (`pred`: its base, the folded runs' dirs `runs`, generation-relative) and the
    successor (`succ`), both local dirs (or a mount); the tables compared; each table's successor columns, found from
    the first range file read."""
    pred: Path
    succ: Path
    runs: list[str]
    tables: list[str]
    budget: int | None = None
    cols: dict[str, list[tuple[str, str]]] = field(default_factory=dict)
    lock: Lock = field(default_factory=Lock)

    def inputs(self, t: str, name: str) -> list[str]:
        return [str(f) for f in (self.pred / t / f"{name}.parquet", *(self.pred / r / t / f"{name}.parquet" for r in self.runs)) if f.is_file()]

    def table_cols(self, con, t: str, succ: Path, inputs: list[str]) -> list[tuple[str, str]]:
        with self.lock:
            if t not in self.cols:
                self.cols[t] = columns(con, str(succ) if succ.is_file() else inputs[0])
            return self.cols[t]


def tables_of(pred: Path, succ: Path, runs: list[str]) -> list[str]:
    """The versioned tables either side holds."""
    return [t for t in TABLES if (succ / t).is_dir() or (pred / t).is_dir() or any((pred / r / t).is_dir() for r in runs)]


def check_range(con, ctx: Ctx, i: int) -> dict:
    """Key range `i`: per table the fold's multisets both sides (`pred`, `succ`: rows, sum, xor; `eq`; `subs`, the key
    sub-ranges it was read in; `diff` when unequal), and each digest's `D` per range-file relation (`answers`), with the
    versions bounded off the roster (`off`). `failures` names what differs."""
    from .interval_compact import sub_pieces, sub_ranges

    name = f"r{i:04d}"
    rec: dict = {"range": name, "tables": {}, "answers": {}, "failures": []}
    for t in ctx.tables:
        ins, succ = ctx.inputs(t, name), ctx.succ / t / f"{name}.parquet"
        if not ins and not succ.is_file():
            continue
        cols = ctx.table_cols(con, t, succ, ins)
        names = [c for c, _ in cols]
        digests = specs(t, names)
        pred: dict = {}
        mine: dict = {}
        diff: dict = {"missing": [], "extra": []}
        plan = sub_ranges([*ins, *([str(succ)] if succ.is_file() else [])], ctx.budget)
        order = [*ia.IDENT[t], "vt"]
        for lo, hi, _ in plan:
            pieces = sub_pieces(lo, hi)
            con.execute(f"CREATE OR REPLACE TEMP TABLE __cv_pred AS {fold_sql(ins, t, cols, pieces)}")
            mine_sql = union([str(succ)] if succ.is_file() else [], cols, pieces)
            a, b = measure(con, "SELECT * FROM __cv_pred", digests, names), measure(con, mine_sql, digests, names)
            add_into(pred, a)
            add_into(mine, b)
            if (a["rows"], a["sum"], a["xor"]) != (b["rows"], b["sum"], b["xor"]):
                for k, (x, y) in (("missing", ("SELECT * FROM __cv_pred", mine_sql)), ("extra", (mine_sql, "SELECT * FROM __cv_pred"))):
                    if (room := DIFF_ROWS - len(diff[k])) > 0:
                        diff[k] += rows_json(con, f"({x}) EXCEPT ALL ({y})", order, room)
            con.execute("DROP TABLE __cv_pred")
        eq = multiset(pred) == multiset(mine)
        rec["tables"][t] = {"pred": multiset(pred), "succ": multiset(mine), "eq": eq, "subs": len(plan),
                            **({} if eq else {"diff": diff})}
        if not succ.is_file():
            rec["failures"].append(f"{name} {t}: the successor has no {t}/{name}.parquet")
        elif not eq:
            rec["failures"].append(f"{name} {t}: fold differs: predecessor {pred.get('rows', 0):,} rows, successor {mine.get('rows', 0):,}")
        found = {"pred": pred, t: mine}
        if t == "pvl":
            for sub in ("pv", "rd"):
                f = ctx.succ / sub / f"{name}.parquet"
                if not f.is_file():
                    rec["failures"].append(f"{name} {sub}: the successor has no {sub}/{name}.parquet")
                    continue
                want = {d: s for d, s in digests.items() if sub in ALSO[d]}
                found[sub] = measure(con, f"SELECT * FROM read_parquet({q(str(f))})", want)
        for d in digests:
            got = {p: found[p]["D"][d] for p in participants(d, t) if p in found and d in found[p].get("D", {})}
            rec["answers"][d] = {p: hx(v) for p, v in got.items()}
            for p, v in got.items():
                if p != "pred" and v != got.get("pred"):
                    rec["failures"].append(f"{name} answers {d}: {p} differs from the predecessor's")
        rec.setdefault("off", {}).update({p if p != "pred" else f"pred:{t}": g["off"] for p, g in found.items() if g.get("off")})
        rec.setdefault("_D", {}).update({(t if p == "pred" else p, p == "pred"): g.get("D", {}) for p, g in found.items()})
    if not rec.get("off"):
        rec.pop("off", None)
    return rec


def served_answers(con, succ: Path, scans: dict, cols: dict[str, list[tuple[str, str]]],
                   stage: Callable[[str], None] | None = None) -> tuple[dict[str, dict[str, int]], dict[str, int], list[str]]:
    """Each served sort's `D`s (`{relation: {digest: D}}`, relation `served/<sort>`) over the digests of its table as its
    range files define them (`cols`: each table's columns, `Ctx.cols`), the versions each bounds off the roster, and what
    is missing: a sort the generation serves (`interval_store.served_sorts`, but the level sort) without its file, or
    without a column its digests hash. `stage(rel)`: fetches `succ/<rel>` first, which is removed once read."""
    out: dict[str, dict[str, int]] = {}
    off: dict[str, int] = {}
    failures = []
    for sort in ist.served_sorts(ist.sliced(scans), ist.attributed(scans)):
        if sort == ist.LEVEL:
            continue
        rel = f"served/{sort}"
        f = succ / "served" / f"{sort}.parquet"
        if stage is not None:
            stage(f"{rel}.parquet")
        if not f.is_file():
            failures.append(f"{rel}.parquet: missing")
            continue
        t = SERVED_TABLE[sort]
        have = {c for c, _ in columns(con, str(f))}
        want = {d: sp for d, sp in specs(t, [c for c, _ in cols.get(t, [])] or sorted(have)).items() if rel in ALSO[d]}
        need = {c for sp in want.values() for c in (*sp.key, *sp.values, *(("wts", "wb") if "dr" in sp.values else ())) if c != "dr"}
        if lacking := sorted(need - have):
            failures.append(f"{rel}.parquet: lacks {', '.join(lacking)}")
            continue
        with tm.phase(f"verify served {sort}"):
            got = measure(con, f"SELECT * FROM read_parquet({q(str(f))})", want)
        if stage is not None:
            f.unlink()
        out[rel] = got["D"]
        if got["off"]:
            off[rel] = got["off"]
    return out, off, failures


def roster(pred: Path, succ_scans: dict, runs: list[dict]) -> dict:
    """The successor's scans against the predecessor's base scans, then the folded runs' (each run scan's
    `deltas/<id>/scans.json`): `{pred, succ, eq, first?}` (`first`: the first position that differs, each side's
    `[id, ts]` there or None)."""
    want = [[s["id"], s["ts"]] for s in json.loads((pred / "scans.json").read_text())["scans"]]
    for r in runs:
        for sid in r["scans"]:
            p = pred / ar.run_key(sid, sid) / "scans.json"
            want.append([sid, json.loads(p.read_text())["scans"][0]["ts"] if p.is_file() else None])
    got = [[s["id"], s["ts"]] for s in succ_scans["scans"]]
    first = next((j for j, (a, b) in enumerate(zip_longest(want, got)) if a != b), None)
    return {"pred": len(want), "succ": len(got), "eq": first is None,
            **({} if first is None else {"first": {"at": first, "pred": want[first] if first < len(want) else None,
                                                   "succ": got[first] if first < len(got) else None}})}


def summarize(*, old: str, new: str, manifest: str, runs: list[dict], seed: int, ranges: list[dict], served: dict, served_off: dict,
              served_failures: list[str], roster_doc: dict, key_ranges: dict, k: int, t0: float, extra: dict | None = None) -> dict:
    """The marker: every range's record, the answers summed over the ranges beside the served sorts' (`answers`: per digest
    each relation's `D` and `eq`), the roster, `failures` and `pass`, the image's revision and the time."""
    from .image_sha import stamp

    failures = [f for r in ranges for f in r["failures"]]
    totals: dict[str, dict[str, int]] = {}
    for r in ranges:
        for (rel, is_pred), ds in r.get("_D", {}).items():
            for d, v in ds.items():
                p = "pred" if is_pred else rel
                totals.setdefault(d, {})[p] = (totals.get(d, {}).get(p, 0) + v) % M
    for rel, ds in served.items():
        for d, v in ds.items():
            totals.setdefault(d, {})[rel] = v
    answers = {}
    for d in sorted(totals):
        got = totals[d]
        answers[d] = {"D": {p: hx(v) for p, v in got.items()}, "eq": all(v == got.get("pred") for v in got.values())}
        # The range files' are compared range by range (`check_range`): the served sorts, whole, here.
        failures += [f"answers {d}: {p} differs from the predecessor's" for p, v in got.items() if p.startswith("served/") and v != got.get("pred")]
    off: dict[str, int] = {}
    for r in ranges:
        for p, n in r.get("off", {}).items():
            off[p] = off.get(p, 0) + n
    off.update(served_off)
    failures += [f"answers: {p}: {n:,} versions bounded outside the successor's scans" for p, n in sorted(off.items())]
    failures += served_failures
    if not roster_doc["eq"]:
        f = roster_doc["first"]
        at = lambda x: f"{x[0]} @ {x[1]}" if x else "none"  # noqa: E731
        failures.append(f"roster: scan {f['at']} differs: predecessor {at(f['pred'])}, successor {at(f['succ'])}")
    if not key_ranges["eq"]:
        failures.append("key ranges: the successor's ranges.json isn't the predecessor's")
    if len(ranges) != k:
        failures.append(f"ranges: {len(ranges)} of {k} checked")
    return {"from": old, "gen": new, "manifest": manifest, "runs": [r["key"] for r in runs], "seed": seed,
            "ranges": [{key: v for key, v in r.items() if key != "_D"} for r in ranges], "answers": answers, "roster": roster_doc,
            "key_ranges": key_ranges, "failures": failures, "pass": not failures, **(extra or {}),
            "image": str(stamp()), "time": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), "s": round(monotonic() - t0, 1)}


# ── The check over two local generations ──────────────────────────────────


def connect(work: Path, threads: int, mem: str):
    """A DuckDB connection for the check: what `mem` (the process tree's) leaves this process (`tree_mem.stage_mem`)."""
    limit = tm.stage_mem(tm.Budget.measure(sn.mem_bytes(mem)), "the compaction check")
    con = sn.connect(threads, limit, work / "duckdb-verify")
    # The check reads every file once. With DuckDB's cache of the parquet bytes it read, the served sorts' pass only filled
    # the buffer pool toward the limit (gcs's c003 → c004: tree PSS 67 → 152 GiB over ~120 GB of sorts).
    con.execute("SET enable_external_file_cache=false")
    return con, sn.mem_bytes(limit)


def check(pred: Path, succ: Path, work: Path, *, old: str, new: str, manifest: str, threads: int = 4, mem: str = "4GB", jobs: int = 1,
          seed: int | None = None, budget: int | None = None, extra: dict | None = None, log: Callable[[str], None] = err) -> dict:
    """Generation `new` (a local dir `succ`) checked against `old` (`pred`: its base and the runs of its manifest
    `manifest`, generation-relative): every key range, `jobs` at a time, each table in key sub-ranges of at most `budget`
    estimated input bytes (default `interval_compact.sub_budget` of DuckDB's limit), then the served sorts and the roster.
    Returns the marker (`summarize`); writes nothing."""
    from .interval_compact import sub_budget

    t0 = monotonic()
    runs = json.loads((pred / manifest).read_text())["runs"]
    succ_scans = json.loads((succ / "scans.json").read_text())
    seed = default_seed(old, new) if seed is None else seed
    ranges_doc = json.loads((pred / "ranges.json").read_text())
    key_ranges = {"k": ranges_doc["k"], "eq": (succ / "ranges.json").is_file() and json.loads((succ / "ranges.json").read_text()) == ranges_doc}
    con, duck = connect(work, threads, mem)
    load_weights(con, [s["ts"] for s in succ_scans["scans"]], seed)
    ctx = Ctx(pred, succ, [r["key"] for r in runs], tables_of(pred, succ, [r["key"] for r in runs]),
              sub_budget(duck, jobs) if budget is None else budget)
    k = ranges_doc["k"]
    lock, done = Lock(), [0]

    def one(cur, i: int) -> dict:
        t1 = monotonic()
        got = check_range(cur, ctx, i)
        with lock:
            done[0] += 1
            log(f"verify {old} → {new}: range {i + 1}/{k} " + ("ok" if not got["failures"] else f"FAILED ({got['failures'][0]})")
                + f" in {monotonic() - t1:.1f}s ({done[0]}/{k} done)")
        return got

    with tm.phase("verify ranges"):
        ranges = sn.each(con, one, list(range(k)), jobs)
    served, served_off, served_failures = served_answers(con, succ, succ_scans, ctx.cols)
    con.close()
    doc = summarize(old=old, new=new, manifest=manifest, runs=runs, seed=seed, ranges=ranges, served=served, served_off=served_off,
                    served_failures=served_failures, roster_doc=roster(pred, succ_scans, runs), key_ranges=key_ranges, k=k, t0=t0, extra=extra)
    log(f"verify {old} → {new}: " + note(doc))
    return doc


def note(doc: dict) -> str:
    """A check's one line: what it covered, or its first failure."""
    if doc["pass"]:
        return (f"pass: {len(doc['ranges'])} ranges, {len({t for r in doc['ranges'] for t in r['tables']})} tables, "
                f"{len(doc['answers'])} answer digests, {doc['roster']['succ']} scans in {doc['s']}s")
    more = len(doc["failures"]) - 1
    return f"FAILED: {doc['failures'][0]}" + (f" (+{more} more)" if more else "")


def write(doc: dict, path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(doc, indent=1, default=str) + "\n")
    return path


def compaction_hook(gen_dir: Path, out: Path, work: Path, *, gen: str, new: str, manifest: str, threads: int = 4, mem: str = "4GB",
                    jobs: int = 1, log: Callable[[str], None] = err) -> dict:
    """`append_runner.Compactor.verify` for the interval store: `check`, its marker written into the new generation (`out`,
    published with it), `{pass, note, failure}` back (`failure`: why nothing is published)."""
    doc = check(gen_dir, out, work, old=gen, new=new, manifest=manifest, threads=threads, mem=mem, jobs=jobs, log=log)
    write(doc, out / MARKER)
    return {"pass": doc["pass"], "note": note(doc), "failure": None if doc["pass"] else f"{REASON}: {note(doc).removeprefix('FAILED: ')}"}


# ── The gate ───────────────────────────────────────────────────────────────


def verdict(store, prefix: str, old: str, into: str) -> str | None:
    """None when `into`'s marker passes and names `old` (it was compacted from it); else what is wrong with it: `no
    marker`, `marker failed`, `marker names <gen>`."""
    key = f"{prefix}/{into}/{MARKER}"
    if not store.exists(key):
        return "no marker"
    doc = store.read_json(key)
    if doc.get("from") != old:
        return f"marker names {doc.get('from')}"
    return None if doc.get("pass") is True else "marker failed"


def gate(store, prefix: str, old: str, into: str) -> str | None:
    """`append_runner.prune_predecessors`' gate: None when `old` may go (its successor `into` is content-verified), else
    `REASON`."""
    return None if verdict(store, prefix, old, into) is None else REASON


def successors(store, prefix: str, gens: Iterable[str]) -> dict[str, str]:
    """`{predecessor: successor}` over `gens`: each generation's forwarding record (`successor.json`: a published
    compaction's), else the generation whose `compaction.json` names it (a candidate's, or a record gone missing)."""
    gens = list(gens)
    out: dict[str, str] = {}
    for g in gens:
        if store.exists(key := f"{prefix}/{g}/{ar.COMPACTION}"):
            out.setdefault(store.read_json(key)["from"], g)
    for g in gens:
        if store.exists(key := f"{prefix}/{g}/{ar.SUCCESSOR}"):
            out[g] = store.read_json(key)["gen"]
    return out


# ── verify-compaction: a compaction that already happened ─────────────────


def task_ranges(k: int, task: int, tasks: int) -> list[int]:
    """Task `task` of `tasks`' key ranges: a contiguous share."""
    return list(range(task * k // tasks, (task + 1) * k // tasks))


def _fetch(src: Store, prefix: str, listing: dict[str, int], rels: Iterable[str], dst: Path, label: str) -> None:
    keys = {rel: listing[rel] for rel in rels if rel in listing and not ((dst / rel).is_file() and (dst / rel).stat().st_size == listing[rel])}
    if keys:
        fetch(src, prefix, keys, dst, label=label, log=lambda m: err(m))


def rel_listing(src: Store, prefix: str) -> dict[str, int]:
    """`{generation-relative key: size}` of a generation at `prefix` of `src` (`""`: the root is the generation)."""
    n = len(prefix) + 1 if prefix else 0
    return {k[n:]: v for k, v in src.listing(prefix).items()}


def verify_store(store: Store, new: str, work: Path, *, from_root: str | None = None, task: int = 0, tasks: int = 1, threads: int = 4,
                 mem: str = "4GB", seed: int | None = None, log: Callable[[str], None] = err) -> dict:
    """`verify-compaction`: generation `new` of `store` against its predecessor (`compaction.json` `from`; with `from_root`,
    read from that root, laid out as the generation itself, after checking it is that generation: its manifest the record's,
    its runs and base scans the record's, its `successor.json`, if any, naming `new`), range by range: each range's files
    mirrored into `work`, checked, removed. With `tasks` > 1, this task's ranges (`task_ranges`; the served sorts and the
    roster with task 0's) go to `<new>/compaction-verify/part-<task>-of-<tasks>.json`, and the task that finds every part
    there merges them into the marker (and deletes them). Never moves a pointer. Returns the marker, or this task's part while others are
    missing."""
    from .interval_compact import sub_budget

    t0 = monotonic()
    new_prefix = f"{PREFIX}/{new}"
    if not store.exists(f"{new_prefix}/{ar.COMPACTION}"):
        raise SystemExit(f"{store.root}/{new_prefix}: no {ar.COMPACTION}: not a compacted generation")
    comp = store.read_json(f"{new_prefix}/{ar.COMPACTION}")
    old, manifest = comp["from"], comp["manifest"]
    src, old_prefix = (Store(store_url(from_root)), "") if from_root else (store, f"{PREFIX}/{old}")
    where = from_root or f"{store.root}/{old_prefix}"
    pred_list = rel_listing(src, old_prefix)
    if "scans.json" not in pred_list:
        raise SystemExit(f"{where}: no scans.json: the predecessor {old} isn't there to verify {new} against")
    pred, succ = work / "pred", work / "succ"
    for d in (pred, succ):
        if d.exists():
            shutil.rmtree(d)
    succ_list = rel_listing(store, new_prefix)
    _fetch(src, old_prefix, pred_list, ["scans.json", "ranges.json", manifest, ar.SUCCESSOR], pred, f"verify {old}: read")
    if manifest not in pred_list:
        raise SystemExit(f"{where}: no {manifest}, the manifest {new}'s {ar.COMPACTION} folded")
    runs = json.loads((pred / manifest).read_text())["runs"]
    # The predecessor is the one the record names: its manifest's runs, its base's scans and its forwarding record.
    base = len(json.loads((pred / "scans.json").read_text())["scans"])
    nxt = json.loads((pred / ar.SUCCESSOR).read_text())["gen"] if (pred / ar.SUCCESSOR).is_file() else new
    if [r["key"] for r in runs] != comp["runs"] or base != comp["base_scans"] or nxt != new:
        raise SystemExit(f"{where}: not {old} as {new}'s {ar.COMPACTION} records it (its runs, base scans or successor differ)")
    run_scans = [ar.run_key(s, s) + "/scans.json" for r in runs for s in r["scans"]]
    _fetch(src, old_prefix, pred_list, run_scans, pred, f"verify {old}: read")
    _fetch(store, new_prefix, succ_list, ["scans.json", "ranges.json"], succ, f"verify {new}: read")
    succ_scans = json.loads((succ / "scans.json").read_text())
    seed = default_seed(old, new) if seed is None else seed
    ranges_doc = json.loads((pred / "ranges.json").read_text())
    k = ranges_doc["k"]
    con, duck = connect(work, threads, mem)
    load_weights(con, [s["ts"] for s in succ_scans["scans"]], seed)
    run_keys = [r["key"] for r in runs]
    has = lambda listing, t: any(rel.startswith(f"{t}/") for rel in listing)  # noqa: E731
    tables = [t for t in TABLES if has(succ_list, t) or has(pred_list, t) or any(has(pred_list, f"{r}/{t}") for r in run_keys)]
    ctx = Ctx(pred, succ, run_keys, tables, sub_budget(duck, 1))
    mine = task_ranges(k, task, tasks)
    ranges = []
    for i in mine:
        name, t1 = f"r{i:04d}", monotonic()
        rels = [f"{d}{t}/{name}.parquet" for t in tables for d in ("", *(f"{r}/" for r in run_keys))]
        _fetch(src, old_prefix, pred_list, rels, pred, f"verify {old}: {name}")
        _fetch(store, new_prefix, succ_list, [f"{t}/{name}.parquet" for t in (*tables, "pv", "rd")], succ, f"verify {new}: {name}")
        with tm.phase("verify ranges"):
            ranges.append(got := check_range(con, ctx, i))
        log(f"verify {old} → {new}: range {i + 1}/{k} " + ("ok" if not got["failures"] else f"FAILED ({got['failures'][0]})")
            + f" in {monotonic() - t1:.1f}s")
        for d in (pred, succ):
            for p in d.rglob(f"{name}.parquet"):
                p.unlink()
    served: dict = {}
    served_off: dict = {}
    served_failures: list[str] = []
    if task == 0:
        stage = lambda rel: _fetch(store, new_prefix, succ_list, [rel], succ, f"verify {new}: {rel}")  # noqa: E731
        served, served_off, served_failures = served_answers(con, succ, succ_scans, ctx.cols, stage)
    con.close()
    extra = {"from_root": from_root} if from_root else {}
    key_ranges = {"k": k, "eq": json.loads((succ / "ranges.json").read_text()) == ranges_doc if (succ / "ranges.json").is_file() else False}
    common = dict(old=old, new=new, manifest=manifest, runs=runs, seed=seed, roster_doc=roster(pred, succ_scans, runs), key_ranges=key_ranges, k=k, extra=extra)
    if tasks == 1:
        doc = summarize(ranges=ranges, served=served, served_off=served_off, served_failures=served_failures, t0=t0, **common)
        store.write_text(f"{new_prefix}/{MARKER}", json.dumps(doc, indent=1, default=str) + "\n")
        log(f"verify {old} → {new}: {note(doc)}; {store.root}/{new_prefix}/{MARKER}")
        return doc
    part = {"task": task, "tasks": tasks, "seed": seed, "ranges": [{**r, "_D": [[rel, p, ds] for (rel, p), ds in r["_D"].items()]} for r in ranges],
            **({"served": served, "served_off": served_off, "served_failures": served_failures} if task == 0 else {}), "s": round(monotonic() - t0, 1)}
    store.write_text(f"{new_prefix}/{PARTS}/part-{task}-of-{tasks}.json", json.dumps(part, default=str) + "\n")
    keys = [f"{new_prefix}/{PARTS}/part-{j}-of-{tasks}.json" for j in range(tasks)]
    if not all(store.exists(key) for key in keys):
        log(f"verify {old} → {new}: part {task} of {tasks} written; the marker waits on the others")
        return part
    parts = [store.read_json(key) for key in keys]
    if {p["seed"] for p in parts} != {seed}:
        raise SystemExit(f"{store.root}/{new_prefix}/{PARTS}: parts drawn under different seeds: rerun every task with one -s")
    every = sorted((r for p in parts for r in p["ranges"]), key=lambda r: r["range"])
    for r in every:
        r["_D"] = {(rel, p): ds for rel, p, ds in r["_D"]}
    head = parts[0]
    doc = summarize(ranges=every, served=head["served"], served_off=head["served_off"], served_failures=head["served_failures"],
                    t0=monotonic() - max(p["s"] for p in parts), **common)
    store.write_text(f"{new_prefix}/{MARKER}", json.dumps(doc, indent=1, default=str) + "\n")
    store.delete(keys)
    log(f"verify {old} → {new}: {note(doc)}; {store.root}/{new_prefix}/{MARKER} (merged from {tasks} parts)")
    return doc


@command("verify-compaction")
@option("-F", "--from-root", help="Read the predecessor from this root (a dir or URL laid out as the generation itself: `<root>/scans.json`, …) instead of `<store>/interval-store/<from>/`: a predecessor copied to a hold before its prune")
@option("-g", "--gen", "new", required=True, help="The compacted generation (`<store>/interval-store/GEN/`): its `compaction.json` names the predecessor")
@option("-i", "--task", default=0, envvar="BATCH_TASK_INDEX", type=IntRange(min=0), help="This task's index (default $BATCH_TASK_INDEX, else 0)")
@option("-M", "--mem", default="4GB", help="Memory budget of the process tree (`tree_mem`): DuckDB gets what this process leaves")
@option("-n", "--tasks", default=1, envvar="BATCH_TASK_COUNT", type=IntRange(min=1), help="Tasks the key ranges are split over (default $BATCH_TASK_COUNT, else 1): each writes its part, the last to finish the marker")
@option("-o", "--out", "store_root", required=True, help="The store: a dir or URL (where `interval-store/` lives)")
@option("-p", "--threads", default=4, type=IntRange(min=1), help="DuckDB threads")
@option("-s", "--seed", type=int, help="The weights' seed (default: from the two generations' names, so every task and rerun draws the same)")
@option("-w", "--work", help="Local work dir (default: a temporary one, removed after); one key range's files of each generation at a time")
def verify_compaction_cmd(from_root, new, task, mem, tasks, store_root, threads, seed, work) -> None:
    """Check compacted generation GEN against its predecessor (specs/compaction-verify.md): per key range the fold of the
    predecessor's base and folded runs against GEN's range files (rows and a digest pair, the first differing rows), the
    answer digests of every range file and served sort, and the roster; then `interval-store/GEN/compaction-verify.json`,
    which a predecessor's prune waits on. Never moves a pointer. Prints the marker (or this task's part); exit 1 when it
    fails."""
    from .static_local import _check_gen, workdir

    if task >= tasks:
        raise SystemExit(f"-i {task}: one of -n {tasks} tasks (0 … {tasks - 1})")
    _check_gen(new)
    with tm.watch(mem, f"verify-compaction {new}"), workdir(work) as w:
        doc = verify_store(Store(store_url(store_root)), new, w, from_root=from_root, task=task, tasks=tasks, threads=threads, mem=mem, seed=seed)
    print(json.dumps(doc, indent=1, default=str))
    if doc.get("pass") is False:
        sys.exit(1)
