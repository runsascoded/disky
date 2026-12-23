# Compaction verification: no predecessor goes until its successor is checked

**Status:** spec, 2026-12-23. Raised by pyrmts with Ryan (r2's retired inputs); #136 in `specs/open-questions.md` holds the parts that need Ryan's say (the interim pause, the input sample, accepting already-collected compactions). Phase 1 (the check and the gate) needs no go: it only makes deletion stricter.

## The gap

A deployment's history is kept by a chain of copies, and each link should be checked before the copy behind it is deleted:

1. **Scan → store (append).** A scan's inputs (per-scan sorts, layer-2, raw listing shards) retire only behind a parity marker, `interval-store/<gen>/verify/<id>.json`. The append writes it: every key range's answer at the scan, over the published store, equals the scan's rows, row for row (path versions, both owner-slice tables, object generations, attribution). Checked ✔.
2. **Store → compacted store (compaction).** Every 2^L scans, `interval_compact.fold_gen` folds the base and its runs into a new generation. The predecessor is then deleted after a 3-day grace, by `interval_compact.prune_predecessors` (in `add`) or `generation-gc` / `store-gc`. Their "verified" means publication only: the forwarding chain, copies agreeing, `compaction.json` `from`. Nothing compares the successor's answers with the predecessor's. **Unchecked ✘.**

Once link 1's inputs and link 2's predecessor are both gone, a compaction that changed rows can be neither detected nor repaired. The only real-data check of compaction so far is the r2 demo's md5 comparison against a fresh `build` (`2026-10-15.c001`, 12-02). A deployment that retires its inputs can't repeat it.

Where each deployment stands (profiles on each branch, 12-23):

| deployment | inputs retired | predecessors collected | exposure |
|---|---|---|---|
| gcs | sorts, layer-2, raw listings (`layer1`), caches; keep 2 | `store-gc`, 3-day grace, GCS + R2 copies | past the newest 2 scans, the current generation alone, 3 days after each compaction |
| cw | sorts, layer-2; raw listings kept | `store-gc`, 3-day grace | rebuildable from raw listings (an index step) |
| hf | sorts, layer-2; raw listings kept | `store-gc`, since 10-19 | as cw |
| r2 | sorts; raw listings kept from 11-10 (30 scans' shards deleted 11-11) | none (no `store-gc` step) | every predecessor kept, so every compaction is still checkable (r2 confirming) |
| m3 | none | none | none |

## Phase 1: check each compaction against its predecessor

### What is compared

Per key range of the predecessor's `ranges.json` (the successor keeps it), for each versioned table `t` ∈ {`pvl`, `sv`, `svt`, attribution when present}:

- **Fold.** The predecessor's versions: the base's range file plus every folded run's delta, one row per version identity (`interval_append.IDENT[t]`) with the smallest `vt`. This is computed by its own statement (`GROUP BY` identity, `arg_min` over `vt`), not by `_versions_sql`. It is compared against the successor's range file as a multiset of rows over every column: row count plus an order-insensitive 64-bit digest pair (sum and xor of `hash(row)`). On a mismatch, an exact `EXCEPT ALL` both ways names the first differing rows.
- **Answers.** This check doesn't depend on representation. Draw a random 64-bit weight `w(s)` per scan stamp of the successor's `scans.json` (seeded, recorded in the marker), and let `W` be its prefix sum, with `W(open) = W(∞)`. Then a table's answer digest is `D = Σ h(key, change columns) · (W(vt) − W(vf)) mod 2^64`. That is the sum, over every scan, of what each row says at that scan, so equal `D` means equal answers at every scan up to hash collisions. Because `W` telescopes, merging contiguous equal pieces leaves `D` unchanged. One `D` therefore covers the predecessor's fold, the successor's `pvl`, its `pv` islands and its `rd` islands (`last_read` as the change column). It also covers its served sorts, if their rows are pieces clipped to the dyadic segments; if instead a version is repeated in each segment it spans, its rows are deduplicated by segment first (to settle in implementation from `interval_store.cut_gen`).
- **Roster.** The successor's `scans.json` lists exactly the predecessor's base scans followed by the folded runs' scans: the same ids, stamps and order.

All of it is O(store) reads of both generations, the same order of work as the compaction itself.

### Where it runs

- **In the compaction, before anything is published.** `run_compaction` (and the staged `compact` stage) holds both the mirrored predecessor and the new generation on local disk, so it checks there, then publishes data, `scans.json`, `successor.json` and `CURRENT.json`. A failing check publishes nothing, exits nonzero (a `batch-events` alert on a `-J` job) and leaves the store as it was: a bad compaction is never served. Its result is written as `interval-store/<new>/compaction-verify.json`: `from`, `runs`, `seed`, per range and table the row counts and digests both sides, `answers`, `roster`, `pass`, the image sha and the time.
- **Standalone, for compactions that already happened:** `dt-cloud interval-store verify-compaction -o STORE -g NEW [-i TASK -n TASKS]`. It needs the predecessor present (`compaction.json` `from`), mirrors both generations range by range, and writes the same marker. It never moves a pointer.

### The gate

Neither `interval_compact.prune_predecessors` nor `generation_gc` deletes a predecessor unless its successor's `compaction-verify.json` has `pass: true` and names it in `from`. Otherwise the reason is `compaction not content-verified`, and the predecessor is kept and reported every run. This replaces "publication verified" as the condition, rather than adding to it, wherever a successor has the marker. Static-name generations get the same gate in phase 3; until then their predecessors stay collectable as they are today.

### Backfill

For every compaction whose predecessor still exists, run `verify-compaction`, oldest first. If r2 has kept everything, that is all of r2's compactions. For gcs, cw and hf it covers those within their grace, plus any predecessor kept by #136's pause. A compaction whose predecessor is already gone gets no marker. It stays unverified and is listed as such in this spec, per deployment (#136 (3)).

## Phase 2: a permanent input sample (pending #136 (2))

Retire deletes raw listings on gcs today, and may elsewhere later. Before deleting a scan's shards, `scan retire` would write `listing-sample/<id>.parquet`: the scan's listing rows under one fixed key slice per deployment, a few whole subtrees chosen to total about 0.5% of objects (recorded in the profile, never changed). With the samples for every scan, `interval-store rebuild-check -g GEN` builds a fresh store over the slice and compares it with GEN's rows under the slice: objects and every directory inside it, row for row, md5 of the served sorts' slice-filtered rows. That is the independent, from-scratch check, at a fraction of the inputs' storage. Each deployment's sizes go in #136 before anything is turned on.

## Phase 3: static names

The same fold and roster check for `static_compact` generations, and the gate in `generation_gc` for them. A static-name generation only indexes names that are paths in the interval store, so losing one breaks search but not history.

## Tests

- A fixture store with a base and runs (including a closed version reopened, an owner slice change, read days and generations) is compacted, and `verify-compaction` passes with exact counts and digests.
- Each corruption of the successor fails and is named: a dropped row, a changed `vt`, a changed change-column value, a duplicated version, a run left out of the fold, a scan left out of `scans.json`. The answer digest stays equal under island re-cutting (`pv` merged differently from `pvl`).
- `prune_predecessors` and `generation_gc` keep a predecessor whose successor has no marker, a failing one, or one naming another `from`; each deletes it once a passing marker names it.
- `run_compaction` with a corrupted fold publishes nothing and leaves `CURRENT.json` alone.
