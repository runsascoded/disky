# Compaction verification: no predecessor goes until its successor is checked

**Status:** phase 1 built on `cloud` (2026-12-23): the check (`interval_compact_verify.py`), run in every interval-store compaction before anything is published, `dt-cloud interval-store verify-compaction` for compactions that already happened, and the gate in `prune_predecessors`, `store-gc` and `generation-gc`. Not deployed. Phases 2 and 3: spec. Raised by pyrmts with Ryan (r2's retired inputs); #136 in `specs/open-questions.md` holds the parts that need Ryan's say (the interim pause, the input sample, accepting already-collected compactions). Phase 1 needs no go: it only makes deletion stricter.

## The gap

A deployment's history is kept by a chain of copies, and each link should be checked before the copy behind it is deleted:

1. **Scan → store (append).** A scan's inputs (per-scan sorts, layer-2, raw listing shards) retire only behind a parity marker, `interval-store/<gen>/verify/<id>.json`. The append writes it: every key range's answer at the scan, over the published store, equals the scan's rows, row for row (path versions, both owner-slice tables, object generations, attribution). Checked ✔.
2. **Store → compacted store (compaction).** Every 2^L scans, `interval_compact.fold_gen` folds the base and its runs into a new generation. The predecessor is then deleted by the append itself, 1 h after the compaction (`append_runner.GRACE_S = 3600`): `interval_compact.compactor` (`prune=True`) → `prune_predecessors`, on every deployment (also `interval-store prune`). `store-gc` / `generation-gc` (a 3-day grace, `store_gen_gc.GRACE_S`) collect static-names generations, and interval-store generations a backfill or rebuild left. Their "verified" means publication only: the forwarding chain, copies agreeing, `compaction.json` `from`. Nothing compared the successor's answers with the predecessor's. **Unchecked ✘** (until phase 1).

Once link 1's inputs and link 2's predecessor are both gone, a compaction that changed rows can be neither detected nor repaired. The only real-data check of compaction so far is the r2 demo's md5 comparison against a fresh `build` (`2026-10-15.c001`, 12-02). A deployment that retires its inputs can't repeat it.

Where each deployment stands (profiles on each branch, 12-23):

| deployment | inputs retired | interval-store predecessors | static-names generations | exposure |
|---|---|---|---|---|
| gcs | sorts, layer-2, raw listings (`layer1`), caches; keep 2 | pruned by the append 1 h after each compaction | `store-gc`, 3-day grace, GCS + R2 copies | past the newest 2 scans, the current generation alone, 1 h after each compaction |
| cw | sorts, layer-2; raw listings kept | pruned by the append, 1 h | `store-gc`, 3-day grace | rebuildable from raw listings (an index step) |
| hf | sorts, layer-2; raw listings kept | pruned by the append, 1 h | `store-gc`, since 10-19 | as cw |
| r2 | sorts; raw listings kept from 11-10 (30 scans' shards deleted 11-11) | pruned by the append, 1 h; `2026-11-08r2v.c003` (current `c004`'s predecessor) copied to a hold before its prune | no `store-gc` step | scans before 11-10 live in the store alone; `c004` is checkable against the held `c003` (`verify-compaction -F`) |
| m3 | per-scan sorts past the newest 7 (`retire`, profile `m3.yml`) | pruned by the append, 1 h | none | what `retire` leaves of each scan; not checked here |

## Phase 1: check each compaction against its predecessor

### What is compared

Per key range of the predecessor's `ranges.json` (the successor keeps it), for each versioned table `t` ∈ {`pvl`, `sv`, `svt`, attribution when present}:

- **Fold.** The predecessor's versions: the base's range file plus every folded run's delta, one row per version identity (`interval_append.IDENT[t]`) with the smallest `vt`. This is computed by its own statement (`GROUP BY` identity, `arg_min` over `vt`), not by `_versions_sql`. It is compared against the successor's range file as a multiset of rows over every column: row count plus an order-insensitive 64-bit digest pair (sum and xor of `hash(row)`). On a mismatch, an exact `EXCEPT ALL` both ways names the first differing rows.
- **Answers.** This check doesn't depend on representation. Draw a random 64-bit weight `w(s)` per scan stamp of the successor's `scans.json` (seeded, recorded in the marker), and let `W` be its prefix sum, with `W(open) = W(∞)`. Then a table's answer digest is `D = Σ h(key, change columns) · (W(vt) − W(vf)) mod 2^64`. That is the sum, over every scan, of what each row says at that scan, so equal `D` means equal answers at every scan up to hash collisions. Because `W` telescopes, merging contiguous equal pieces leaves `D` unchanged. One `D` therefore covers the predecessor's fold, the successor's `pvl`, its `pv` islands and its `rd` islands (`last_read` as the change column). It also covers its served sorts, if their rows are pieces clipped to the dyadic segments; if instead a version is repeated in each segment it spans, its rows are deduplicated by segment first (to settle in implementation from `interval_store.cut_gen`).
- **Roster.** The successor's `scans.json` lists exactly the predecessor's base scans followed by the folded runs' scans: the same ids, stamps and order.

All of it is O(store) reads of both generations, the same order of work as the compaction itself.

### Where it runs

- **In the compaction, before anything is published.** `run_compaction` (and the staged `compact` stage) holds both the mirrored predecessor and the new generation on local disk, so it checks there, then publishes data, `scans.json`, `successor.json` and `CURRENT.json`. A failing check publishes nothing, exits nonzero (a `batch-events` alert on a `-J` job) and leaves the store as it was: a bad compaction is never served. Its result is written as `interval-store/<new>/compaction-verify.json`: `from`, `runs`, `seed`, per range and table the row counts and digests both sides, `answers`, `roster`, `pass`, the image sha and the time.
- **Standalone, for compactions that already happened:** `dt-cloud interval-store verify-compaction -o STORE -g NEW [-F ROOT] [-i TASK -n TASKS]`. It needs the predecessor (`compaction.json` `from`): at `<store>/interval-store/<from>/`, or, with `-F`, at another root laid out as the generation itself (a predecessor copied to a hold before its prune). It mirrors both generations range by range, and writes the same marker. It never moves a pointer.

### The gate

Neither `interval_compact.prune_predecessors` nor `generation_gc` deletes a predecessor unless its successor's `compaction-verify.json` has `pass: true` and names it in `from`. Otherwise the reason is `compaction not content-verified`, and the predecessor is kept and reported every run. Its main target is `prune_predecessors`, which every deployment's append runs 1 h after each compaction; `store-gc` and `generation-gc` get it where they touch interval-store generations. Static-name generations get the same gate in phase 3; until then their predecessors stay collectable as they are today.

### Backfill

For every compaction whose predecessor still exists, run `verify-compaction`, oldest first. With the append pruning each predecessor 1 h after its compaction, that is at most the newest compaction per deployment, plus any predecessor held elsewhere: r2's `c003` → `c004` with `-F <hold>`, and any kept by #136's pause. A compaction whose predecessor is already gone gets no marker. It stays unverified and is listed as such in this spec, per deployment (#136 (3)).

### As built

- **Module** `cloud/src/dt_cloud/interval_compact_verify.py`: `check` (two local generations, ranges `jobs` at a time on cursors of one DuckDB database, each table in the fold's key sub-ranges, `interval_compact.sub_ranges` / `sub_pieces`, so its memory is bounded as the fold's), `compaction_hook` (`append_runner.Compactor.verify`), `gate` (`Compactor.gate`), `verify_store` and the `verify-compaction` command.
- **Fold.** Per table the predecessor's base range file and the manifest's runs' deltas, projected to the successor's columns and types: class columns by position after `wb` (a generation from before a rename), `usr` as '' (the range files write NULL, the fold groups ''), the object version through `disk_tree.object_version.version_sql`, a column the input lacks as NULL. Then `unnest(arg_min(struct_pack(…), vt))` `GROUP BY` `interval_append.IDENT[t]`. Each side measured as rows, `Σ hash(row) mod 2^64` and `xor`; on a mismatch, up to 5 rows each way from `EXCEPT ALL` (`diff: {missing, extra}`), ordered by identity and `vt`. The runs come from the predecessor's manifest that `compaction.json` names, never from the fold's own list, so a run the fold left out is caught.
- **Answer digests** (`specs`, `ALSO`), each over every relation that answers it, the predecessor's fold (`pred`) first:

  | digest | key | hashed values | answered by |
  |---|---|---|---|
  | `pvl` | depth, path | every `pvl` column but `vf`, `vt` and the object identity (`wts`, `last_read`, churn included) | `pvl`, `served/path`, `served/bysize` |
  | `pvl-id` | depth, path | the object identity (`generation` or `version`), where the generation carries it | `pvl`, `served/path` (the only sort that carries it) |
  | `pv` | depth, path | `interval_store.change_cols` (`dr` derived from `wts` / `wb` as `build` does; `version` when it is the string field) | `pvl`, `pv`, `served/path` |
  | `rd` | depth, path | `last_read`, rows with `last_read ≥ 0` | `pvl`, `rd`, `served/path`, `served/reads` |
  | `sv` / `svt` | depth, path, usr ('') | every other column | the range file, `served/slices` + `served/slices-bysize-user` / `served/slices-bytotal` |
  | `attribution` | depth, path | `user`, `source`, `evidence` | the range file, `served/attribution` |

  `W` is drawn from `random.Random(seed)`, one `getrandbits(64)` per scan of the successor's `scans.json` in order; `W(t)` sums the weights of the scans before `t`, and `W(open) = W(∞)`. The seed defaults to the first 8 bytes of `blake2b("<from> -> <new>")`, so every task and rerun draws the same weights. The sum is DuckDB integer arithmetic reduced explicitly: `hash(…)::UHUGEINT · ((W(vt) − W(vf) + 2^64) mod 2^64) mod 2^64`, summed as `HUGEINT`, then mod 2^64 (a test recomputes `served/reads`' `D` in Python). Each range file's `D` is compared range by range; each served sort's, whole, against the predecessor's summed over the ranges. Digests are 16 hex digits in the marker.
- **Served sorts (the open question in "What is compared").** `interval_store.seg_sql` puts each version in exactly one segment: open versions in segment 0, a closed one live at scans `i..j` in the smallest dyadic block holding both (`1 + k·SEG_LEVEL + (i >> k)`), and `write_served` writes each range-file row once. Versions are neither clipped to segments nor repeated across them, so a sort's `D` is its table's as it stands; no dedup by segment is needed. The level sort holds child transitions (`ts`), not versions, and has no `D`; nothing checks it in phase 1.
- **Versions off the roster.** A row whose `vf` or `vt` is no stamp of the successor's roster has no `W`: its term is left out, and the count per relation (`off`) is a failure (`answers: <relation>: N versions bounded outside the successor's scans`). A scan dropped from `scans.json` shows as the roster failure, that, and the islands disagreeing with the pieces (an island spanning the dropped scan keeps its term; the pieces bounded there lose theirs).
- **Roster:** the predecessor's base scans, then each run scan's `deltas/<id>/scans.json`, as `[id, ts]`, against the successor's (`{pred, succ, eq}`, and `first`: the first position that differs). The successor's `ranges.json` must be the predecessor's (`key_ranges`).
- **The marker:** `{from, gen, manifest, runs, seed, ranges: [{range, tables: {t: {pred, succ, eq, subs, diff?}}, answers, failures, off?}], answers: {digest: {D: {relation: hex}, eq}}, roster, key_ranges, failures, pass, image, time, s}` (`from_root` when `-F` read the predecessor). `failures` lists every difference, the first leading the error.
- **In the compaction:** `append_runner.compact_store` runs `Compactor.verify` as phase `verify`, after the fold and before `compaction.json` (so a compactor's md5 inventory would list the marker) and the upload. The interval compactor (`interval_compact.compactor`) sets it, so the inline `add`, the `-J` job (`interval-store compact`) and the staged `compact` stage all check. A failure raises `compact <gen> → <new>: compaction not content-verified: <first failure> (+N more); nothing published, CURRENT.json unchanged (the check: <work dir>)`; the failing marker stays in the work dir, not the store (nothing of the generation is published, and a later attempt replaces it). A candidate's `candidate.json` is deleted with it. `interval_compact.compact_gen` (the unpublished path the generation and object-version tests use) checks too.
- **The gate**, three places, each taking every verdict before anything is deleted: `append_runner.prune_predecessors(gate=…)` (`add`'s prune, `run_compaction`'s, `interval-store prune`; the record's `held`, and `prune -n` prints `kept (<why>)`), `store_gen_gc.plan` (interval-store kind: a generation another's `successor.json` or `compaction.json` names as its predecessor) and `generation_gc.plan` (the interval-store prefix only, per copy). One addition to the spec: the successor of a held predecessor is held too (`needed to verify <predecessor> (compaction not content-verified)`), since a later `verify-compaction` reads both; without it, the next compaction's prune would delete that successor and leave its predecessor unverifiable, held for good. The existing `from` check in `generation_gc` stays; with a passing marker it is implied. A backfill's parent (churn, attribution, object generation or version: their own records, no `compaction.json` or `successor.json`) isn't a compaction's predecessor and isn't gated.
- **Standalone:** `verify_store` reads `compaction.json` (`from`, `manifest`), checks the predecessor it reads is that generation (its manifest's runs and base scans as recorded, its `successor.json`, if any, naming the new one), then fetches one key range's files of each side at a time (`blobstore.fetch`) and the served sorts one at a time. With `-n N`, task `i` checks a contiguous share of the ranges (task 0 also the served sorts and the roster) into `<new>/compaction-verify/part-<i>-of-<N>.json`; the task that finds every part merges them into the marker and deletes them. Exit 1 when the marker fails.
- **Rollout:** a predecessor that exists when this ships has no marker on its successor, so it is held (with that successor) from the first prune until `verify-compaction` writes one. Cost is not yet measured on real data: the check reads the predecessor's base and runs, the successor's range files and its served sorts once each, about one more pass over both generations than the fold; the `verify` phase's note and log give its seconds on each deployment's first compaction.

## Phase 2: a permanent input sample (pending #136 (2))

Retire deletes raw listings on gcs today, and may elsewhere later. Before deleting a scan's shards, `scan retire` would write `listing-sample/<id>.parquet`: the scan's listing rows under one fixed key slice per deployment, a few whole subtrees chosen to total about 0.5% of objects (recorded in the profile, never changed). With the samples for every scan, `interval-store rebuild-check -g GEN` builds a fresh store over the slice and compares it with GEN's rows under the slice: objects and every directory inside it, row for row, md5 of the served sorts' slice-filtered rows. That is the independent, from-scratch check, at a fraction of the inputs' storage. Each deployment's sizes go in #136 before anything is turned on.

## Phase 3: static names

The same fold and roster check for `static_compact` generations, and the gate in `generation_gc` for them. A static-name generation only indexes names that are paths in the interval store, so losing one breaks search but not history.

## Tests

`cloud/tests/test_compaction_verify.py`, over a store with an owner axis (base over 2 scans, 3 appended: a carry's L1 run and an L0 run; versions closed and reopened, owner slices changing, read days):

- A clean compaction passes: per range and table the predecessor's rows equal the successor's file's, every digest's relations agree, `served/reads`' `D` recomputed in Python.
- Each corruption fails, publishes nothing, leaves `CURRENT.json` and the predecessor as they were, and is named: a dropped row, a `vt` reopened, a changed size, a duplicated version (the fold's rows both sides, the `EXCEPT ALL` rows, and exactly the digests the row feeds); a run left out of the fold; a scan left out of `scans.json`.
- `pv` islands split at a scan inside them pass with the predecessor's `D`; the same split with a changed size fails on `pv` alone.
- `verify-compaction -F <hold>` writes the compaction's own marker (plus `from_root`) after the predecessor was pruned from the store; without `-F` there is nothing to read; a root holding another generation is refused. `-n 2` merges to the one-task marker.
- `prune_predecessors` (+ `prune -n`'s line), `store-gc` and `generation-gc` (two copies) keep a predecessor whose successor has no marker, a failing one, or one naming another `from`, and delete it once a passing one names it.

Object identities (`generation`, the string `version`) and churn are checked through `interval_compact.compact_gen` in `test_interval_generation.py` and `test_interval_object_version.py`; the attribution table through the compactions in `test_interval_attribution.py`. Existing compaction tests now also assert the `verify` phase and the marker file, and `test_gc_lineage.py` holds a compaction's parent (`store-gc -l`) until a passing marker names it.
