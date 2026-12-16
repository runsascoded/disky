# VM mode, phase 1: an exact in-memory query server beside the Worker

Status: phase 1 built, tested and measured on `w/vm-mode`, 2026-11-14 (§ 11); Ryan's decisions of 2026-11-14 on § 10 items 1, 2, 4 and 6 implemented (the cell rule's default, `(other)`, the writer's own Batch job, `fsb` behind a build arg); not wired to any site, and no deployment's profile or image config turns the step on yet. Ryan's go: "#28: yes go" (2026-11-13), including a standing VM (one shared n2-highmem-16, ~$230–770/month, 24/7 for a few months, then re-evaluated). Builds on [full-scan-serving-bench.md] (the engine and its measurements) and [serverless-tiers.md] §5 (the hand-off contract), §6 (phasing) and §7 (Ryan's decisions), which bind this work. Nothing here changes a deployment: no live site wiring, no serving VM, no D1, secret or Pulumi apply. Class columns come from the deployment's `CLASS_COLS` and are recorded in the pack (§ 6.1; 2026-11-28, after hf's first `vm-pack` step failed on `no column 'c2'`). Owner-scoped series, and the objects a store keeps only in a directory's row: 2026-11-29 (§ 4.5, § 6.1).

## 0. Summary

- One server binary, `vmd`, holds each deployment's **slim pack** (the bench's slim index as a file, [full-scan-serving-bench.md] § Slim index) memory-mapped, and answers the site's views exactly: the plain map, a diff, owner / class / staged scopes, and search, under the request's scan pins. Measured on one n2-highmem-16 holding gcs's pack and a second gcs-sized one (§ 11.3): gcs's pack is 32.4 GB; at 3 levels the root's plain view takes 92 ms and a root search ~0.9 s; under a phone's cell rule (16 levels) 0.21 s and 1.2–2.1 s.
- **Tenants** are deployments. One process serves several, each with its own key, pack and pins; a tenant is added, replaced (a new pack after a scan) or dropped without a restart (§ 5).
- **The cell rule** is the index reader's: a node is drawn when its bytes are at least `minArea / (w · h)` of the view's total (halving per level below the folder's children), exactly: the site sends the share as `[minArea, w · h]` (`share`), so either backend draws the same nodes on any canvas (2026-11-29; until then the share was rounded down to a power of 2, [serverless-tiers.md] §7 item 1, which drew up to 2× more on most canvases and bought no cache sharing, since both backends key by the canvas's 128-px buckets). `vmd` applies the integer test (§ 2).
- **Shards and merge are separate layers** (§ 3). A pack splits into N path-range shards, each answering on its own with partial rollups; the merge sums them by path and applies the global cell cut. One `vmd` runs every shard in-process; a fan-out over serverless functions (Cloud Run beside GCS, Lambda beside S3) would run one shard per function behind a merging caller. N = 1 and N > 1 give identical answers (tested).
- **The pack writer** is a scan step (`vm-pack`) after the interval store's append: it mirrors the current generation's newest manifest, writes the slim pack, and publishes it next to the store under `vm-pack/` with a pointer; a large deployment's step submits it as a Batch job of its own (a spot n2-highmem-16 by default) and doesn't wait (§ 6).
- **Parity:** the DuckDB oracle (`bench/full-scan/oracle/oracle.py`, no shared code) checks `vmd`'s answers on the repo's fixtures (14,976 answers through HTTP, every shard layout) and on gcs (134 / 134 against the bench's oracle-checked answers); a comparison with the live Worker on real gcs requests is written and waits for a read grant (§ 8, § 10 item 3).

## 1. Scope

In phase 1 (this branch):
1. `vmd`: the HTTP server, multi-tenant, signed requests and responses, shards + merge, the cell rule, the answer shape (§ 2–5).
2. The pack writer: `fsb pack-slim` (store → slim pack without the full pack), `dt-cloud vm-pack build` (mirror, write, publish), `dt-cloud vm-pack submit` (the writer as its own Batch job), the `vm-pack` scan step, and `fsb` in the job image behind a build arg (§ 6).
3. The Worker adapter, `site/functions/_lib/vmAdapter.ts`: request from a parsed view, response to `/api/subtree`'s and `/api/diff`'s bodies; pure and unit-tested, not called by any route (§ 7).
4. Parity: the oracle on the cell rule; fixtures through `vmd` at N = 1 and N = 4; gcs against the oracle and against the live Worker (§ 8).
5. Measurements on the bench VM: per-query latency at 16 threads with two deployments' packs loaded together, RSS, cold start (§ 11).

Out of scope (each its own go):
- **Wiring the live site** to `vmd`: the lane decision ([serverless-tiers.md] §3), the route changes, the 202 state, caching VM answers.
- **The serving VM's infrastructure**: the instance, its disk, the Tunnel, the waker, the status object's writer service, Pulumi, secrets.
- **The Worker-scan lanes** ([serverless-tiers.md] §6 phase 3): not built; the long-term goal is an engine fast and cheap enough that lanes aren't needed.
- Incremental pack appends (each scan rewrites the pack), regex (not in the language), the hex-run rule (cw; § 4.4), provenance in `vmd`'s answer (§ 7.2: the Worker hydrates it from the per-node owners `vmd` gives).

## 2. The query and the cell rule

### 2.1 Request semantics

A view is the bench's query ([full-scan-serving-bench.md] "Query"; `src/query.rs`'s doc comment is normative), with the cell rule replacing `min_ppm`:
- **Scans:** `scan` (a view), or `from` and `to` (a diff). Scan ids, never timestamps; the pack's scans are its generation's.
- **Folder** `path` (`""` = the deployment's root).
- **Search** `q`: the Worker's parsed `QueryAst` (`site/functions/_lib/queryAst.ts`), never the raw text (§ 4.4).
- **Owners** `{"in": [...]}` / `{"not_in": [...]}` (`""` = no owner); **classes** by the deployment's class ids, those its pack holds (§ 6.1: gcs 1–4, hf 1, 5, 6); **staged** prefixes (the overlay's regions inside D, resolved by the Worker at the overlay head, [serverless-tiers.md] §5.1).
- **Owners are the store's attribution** (each object version's folded `us` slices, [interval-store.md] §2.2) **with the live ledger on top**: `owner_regions: [{prefix, owner}]`, the ledger's effective bands under the folder, which the Worker folds from D1's `owner_prefixes` / `actions` (`site/functions/_lib/vmRegions.ts`: each assigned path's owner is the newest assignment on its ancestor-or-self chain, as the index reader's fold `owners.ts` takes it; a view gets the bands strictly under its folder and the deepest at or above it, less those repeating their enclosing band's owner). A file under a region belongs wholly to the innermost one's owner; under a release (`owner: null`) or under none, to its own slices. `vmd` maps the regions onto row spans once per query (`brk.rs` `regions`: disjoint spans in row order, each one owner's), and the pass applies them like staged spans: `flat` sums each region's rows with the owner decided once (only the class scope splits them; a region whose owner the selection drops is skipped unread), `filtered` (row by row) looks a row's region up by a cursor. An owner name the pack doesn't hold extends the query's owner table. The Worker sends them with every lens and pool (`lens`, `o`, `by` mapped as the index reader maps them: a `by=` keeps that assigner's assignments under a lens, a pool ignores it), none where the deployment keeps no ledger (cw) or nothing is assigned; the cache key already carries the ledger's head.
- **Cell rule** `cell`: `share_log2`, `atten_log2`, `depth`, `max_nodes` (below); a diff's `measure: "delta"`, the Δ map's rule (§2.3).

### 2.2 The cell rule

For a folder at depth `dp`, a node at depth `d` (`r = d − dp ≥ 1`) with bytes `x` (in a diff, `max(x_from, x_to)`), in a view whose total is `T` (in a diff, `max(T_from, T_to)`), is **drawn** when it is nonempty, `r ≤ depth`, and

```
x · 2^share_log2  ≥  T · 2^(atten_log2 · (r − 1))
```

in exact integer arithmetic (u128). Every drawn node's parent is drawn (bytes only shrink down a path and the right side only grows), so the drawn set is a tree.
- `share = [num, den]`: the exact share `num / den`, the site's `[minArea, w · h]`; the test is `x · den ≥ T · num · 2^(atten_log2 · (r − 1))` in u128 (a right side past u128 draws nothing nonzero). Its default window is `1 + ⌊log2(den / num)⌋ / atten_log2` levels. `share_log2 = ⌈log2(viewport area / cell area)⌉` (the share rounded down to a power of 2) stays for the bench and its checks; a request names one or the other. A 390×844 phone at 8 px² cells: `[8, 329160]` (2^-15.3; `share_log2` 16); today's default canvas, 1280×768 at `minArea` 12: `[12, 983040]` (2^-16.3; 17).
- `atten_log2`: the share halves per level below the folder's children, as today's Worker's does (`ATTEN_DEFAULT = 2`, i.e. `atten_log2 = 1`): the default everywhere (Ryan, 2026-11-14: § 10 item 1). `vmd` and the oracle take an absent `atten_log2` as 1 (`cell.rs` `ATTEN_LOG2`); the adapter always sends it, from the view's `atten` (default `ATTEN_DEFAULT`). `0` (the pure share) is still accepted, asked for by name.
- `depth`: the window, at most 64 levels below the folder. Default: `1 + ⌊share_log2 / atten_log2⌋` when `atten_log2 > 0` (no deeper node can pass: 17 levels for a phone's 2^-16), else 8.
- **Under a name filter** (`q`, built 2026-11-30) the levels restart at each match root (§4.2), as the index reader draws a filtered view (`view.ts` `readView` phase 2, `filter.ts` `rebasedThreshold`): a node strictly below a match root at depth `d_R` is tested with `r = d − d_R` (its root's children against `T`'s first level again), and is drawn only if its root is; the roots and their ancestors keep `r = d − dp` (where the folder is the one root, the two coincide). Every form (`share`, `share_log2`, `floor_bytes`) and a diff (by the larger side). A root's insides pass a lower threshold than the root itself, so the set is a tree by the parent rule alone, which the pass, a shard and the merge each apply; tightening past `max_nodes` raises every level's threshold, so it still only drops nodes. Without a `depth`, a search's window is twice the default from the folder, each node at most the default below its base (a drawn root is within the default, its insides within as many levels again: `Cut::levels`); a `depth` given (the first paint's `depth=1`) caps from the folder, as the index reader's `maxDepth` does. The answer says `q_rebased: true`; a `vmd` built before it draws a deep root as a leaf (r2, 2026-11-30: 931 nodes under `marin-na/marin/grug/<run>/checkpoints/step-N/d` the index reader drew), and the Worker falls back on its filtered views and diffs (`VMD_NO_REBASE`). A union member's read under a name filter (`floor_bytes`) is sent twice the floor's window (`vmRequest`).
- `max_nodes` (optional): the most nodes the view draws (the folder and `(other)`s not counted). When the rule draws more, the merge draws under the **largest** `share_log2' ≤ share_log2` (an exact share: the smallest `num · 2^k`) whose drawn set has at most `max_nodes` (with only `floor_bytes`, the smallest `floor_bytes · 2^k`), found by binary search over the merge's candidates (`merge.rs` `tighten_by`, at most 7 counts). The cut stays a power of 2 and the window stays the request's; tightening only drops nodes, and the set stays a tree (each test is monotone). A dropped node is one more undrawn child: its bytes go to its parent's `(other)` and it counts in `folded` (`kids` counts every nonempty child, drawn or not). Shards ignore it (they keep a superset of any tighter cut's nodes). If even `share_log2' = 0` draws more (a view of 0 B, where every nonempty node passes), the answer is that tightest cut's. The site sends 50,000 (`VMD.maxNodes`), the index reader's own bound (`view.ts` `HARD_CAP`): with the exact share nothing short of it trims a view. (4096 until 2026-11-29: it drew r2's `marin-na/iris` at 3,081 nodes where the index reader drew 4,637–41,824, and before it the rounded share drew `marin-na/marin/datakit` at 18,346 nodes against 686.)
- **`(other)`**: under every drawn node above the window's deepest level (and the folder), one `(other)` child holds the exact rest (its bytes and objects less its drawn children's, per side) exactly when it is nonzero (on either side of a diff), with `folded` = its nonempty children not drawn. It is returned whatever its size, never cut by the share; the renderer may decline to *label* a tiny one, never drop or resize it (Ryan, 2026-11-14: § 10 item 2). Signed per side: directory totals don't enter, so on object sums a rest is never negative.
- Legacy forms, for the bench and the oracle only: `min_ppm` (`x · 10^6 ≥ min_ppm · T`) and `floor_bytes` (`x ≥ floor_bytes · 2^(atten_log2 · (r − 1))`, an absolute threshold, used to compare with today's Worker, whose threshold is `T · minArea / (w · h)`, § 8.3).

### 2.3 The Δ map (`measure: "delta"`)

The site's default diff map (`dm=delta`) lays its cells out by change, and where the index reader answers it by its lazy descent (`DIFF_DESCENT`, `site/functions/_lib/diffDescent.ts`, specs/diff-from-changes.md revision 3) it reads only what can hold a cell by change: the folder's children, then the children of the children whose net |Δ| can hold a cell, level by level. `cell.measure: "delta"` (default `"max"`, the rule above) is that rule for a diff, the same tests in the same integer arithmetic against the change's totals instead of the view's. For a folder P at depth `dp` with sides `(a_P, b_P)` (bytes and objects at `from` and `to`):

- **P's children** are drawn against `|Δ_P| = |bytes(b_P) − bytes(a_P)|`: a child `c` with `max(bytes a_c, bytes b_c) · 2^share_log2 ≥ |Δ_P|` (the descent's first floor, `|Δ P| · minArea / (w · h)`).
- **The map's total** `G = max(|Δ_P|, Σ |Δ_c|)` over those children (their changes cancel in P's: `G ≥` both). The answer carries it, `delta_total` (when the cut has a share).
- **Below P's children**, a node `r ≥ 2` levels down is drawn against `G` by §2.2's test (`x · 2^share_log2 ≥ G · 2^(atten_log2 · (r − 1))`, `x` its larger side), and only under a parent that **opens**.
- **A node opens** when it is a directory that changed (its bytes or objects differ between the sides) and its `|Δ bytes|` passes the same test at its children's level (`|Δ| · 2^share_log2 ≥ G · 2^(atten_log2 · r)`): a smaller change can't hold a drawn cell below it. P opens when it changed at all. An unchanged P draws nothing (`G = |Δ_P|`, 0). The answer marks each node that opens `open: true`, whatever the window (one at the window's deepest level opens with nothing listed under it), since a caller limiting the levels still needs to know which nodes would expand.
- **`(other)`** is under each node that opens, above the window's deepest level (P when it opens), exactly as §2.2's; a node that doesn't open has no children and no `(other)`: it is a leaf of the map.
- **`floor_bytes`** (a union member's, the composite's one threshold): every level against it, doubling per level as in §2.2, and nodes open by it; no `G` is needed or reported.
- **The window** is `depth` when given (the first paint's `depth=1`); else `/v1/view` finds it: the last level whose threshold is at most the view's larger total, against `|Δ_P|` (no node passes beyond it under `G ≥ |Δ_P|`, nor opens at it). A Δ map's thresholds are shares of the change, not of the view, so `1 + share_log2 / atten_log2` would cut it short.
- **`max_nodes`** tightens as in §2.2 (a smaller `share_log2`, else a doubled `floor_bytes`), with `|Δ_P|` and `G` fixed by the requested cut; tightening raises every threshold, so it only drops nodes and openings.

**How `vmd` draws it.** Its thresholds need the change, which only a pass knows, and a pass prunes nothing without a lower bound on them, so `/v1/view` runs a **totals round** first (`delta::prepass`: a pass that drops every node, `Floor::Totals`, pruning maximally) for P's sides. An unchanged P's draw round is another totals round. Else the draw round's shards cut against `|Δ_P|` (`Floor::Total(|Δ_P|)`): exactly the first level's rule, and a lower bound on `G` below it, so they keep a superset of what the merge draws; a whole directory that doesn't open against it drops what its subtree drew, in the pass (`Chunk::pop`) and in the shard's answer (`shard_answer`), so an unchanged subtree costs its walk but sends nothing. The merge (§3.2) fixes `G` from the first level and draws. Over HTTP shards (§3.3) a merging caller does the same: `floor: "totals"`, then `floor: {"total": |Δ_P|}`, then `/v1/merge`; `local` or `all` cut against nothing (correct, unpruned). Cost: the totals round is about a flat pass (P's rows summed, almost no directory walked); the draw round walks the window as a plain diff at the lower threshold `|Δ_P| / 2^share_log2` does (`dever` still prunes), so a Δ map costs more than a plain diff where `G ≪ max(T_from, T_to)`. Not measured on real data yet.

**The site** (`vmAdapter.ts` `deltaRows`, §7.1) draws the map's rows with the descent's own loop (`site/functions/_lib/descend.ts`, shared): best first by `|Δ|`, at most 64 nodes a round, each round's children a taken node's drawn ones, a child expanding where `vmd` marked it `open`, stopping once the changed leaves drawn reach `top`. So the expanded skeleton, the stop, `expansions` and `expansions_skipped` are the descent's, and `capDiffRows` cuts both the same way.

**Parity with the descent** holds on any canvas: the exact share is the descent's floor (`minArea / (w · h)`). Tested on the descent's fixtures row for row, at power-of-2 canvases and at three that aren't (`vmDelta.test.ts`; specs/vm-pilot.md "Tests"). Where it differs:
- **The cap**: past `max_nodes` (50,000 from the site) `vmd` draws under a tighter share; the descent instead stops expanding at `top` changed leaves (and the adapter then stops where it would, on whatever `vmd` drew). A map that opens more than 50,000 nodes under its requested share differs.
- **The descent hands off** to the as-of walk (a max-rule answer) when P has more than 2 children to expand or past its time and row budgets; `vmd` never does, so there it answers the Δ map the descent declined: a different, not a worse, answer. Parity is with the descent's own answer (`noHandOff`). The walk answers at the descent's floor, so the two agree on totals and on every row both draw, but it draws a drawn node's children by their larger side whatever that node's change: a changed directory whose |Δ| is under its children's level (`threshold · 2^(atten_log2 · r)`) is a leaf of the Δ map and opened by the walk, so its children (and its `(other)`) are rows only the index reader draws. r2's root diffs on dev, 2026-11-28 (`vm-bench -m delta`, a union root: both readers at its one floor, `threshold` 570,489,624 on the 1-day diff): 7, 27 and 6 such rows on the 1-, 7- and 27-day diffs, e.g. `marin-na/finelog/cw-us-east-08a-vnext` (|Δ| 3.05 GB under its children's 8 × 570 MB) with its `telemetry_v1.marinskyrl` and `(other)`. No rule of the descent's draws them: with `noHandOff` its rows are `vmd`'s, row for row, at a union's fixed floor too (`vmDelta.test.ts`); the hand-off's are the walk's (the same test hands 14 fixture diffs off at their first read and finds 6 such rows, each under a parent that doesn't open, and none the other way). r2's busy folders are past the descent's row budget (`DESCENT_BUDGET_ROWS`, 8,000: `marin-na` read ≥ 9,261), so its deep root diffs are presumably the walk's; the bench didn't record which reader answered them. That is the index reader's body's `tier` (`descent`, else the walk's sort) and its `Server-Timing` `handoff` (why, in its `desc`).
- **Zero-byte sides**: the descent takes a side of P with objects but no bytes as absent (`readRootAgg`), `vmd` as present; only a folder of zero-byte objects tells them apart.
- **An object at a directory's own path** that the store keeps only in that directory's row (the fixtures' `bk/m/twin`, `fixtures/gen.py`: `g2` and `g5` have no object row for it): no difference since 2026-11-29, as the pack carries it (§ 6.1, "Objects in a directory's row"); the parity tests compare every folder, those above it too (57 folders where they left out 18).

## 3. Shards and merge

Two layers with a serialized boundary between them, so the same code runs them in one process or across machines.

### 3.1 A shard

A **shard** is a contiguous range of a pack's object rows `[lo, hi)` (rows are in depth-first path order, so a range is a path range). It answers a query by the slim pass over the folder's rows inside its range, and returns a **partial answer** (`ShardAnswer`, `src/shard.rs`):
- `total`: its bytes and objects per side;
- `nodes`: the window nodes it can't rule out, each `{path, depth, file, matched, partial, a, b, kids}`, sorted by path (segment order). `partial` marks a node whose rows cross the shard's edge (always sent); `kids` counts its nonempty children wholly inside the shard. A directory whose every version's bytes together (`dever`, § 11.4) can't reach its depth's threshold is summed flat, so nothing under it is sent;
- `root_kids`: the folder's nonempty children wholly inside the shard.

What a shard may leave out depends on its `floor`:
- `local` (one round): a node wholly inside the shard is dropped when it fails the cell rule against the shard's **own** total. The global total is at least the shard's, so this keeps a superset of what the merge draws. Partial nodes are always kept.
- `totals`, then `{"total": T}` (two rounds): the first returns the shard's totals alone; the caller sums them and asks again with the global total, and the shard drops what fails the rule against it, sending the fewest nodes.
- `all`: every node the pass emitted (tests).
- A Δ map (§2.3): `{"total": T}` is a lower bound on its totals (the caller's `|Δ_P|`), cut against from the pass's start; `local` and `all` cut against nothing, since no shard's change is the view's.

A shard is either **logical** (a row range of a mapped pack; `vmd` splits one pack into its configured shard count) or **physical** (`fsb shard PACK -n N -o DIR`: N self-contained slim packs, each a row range with the directories its rows sit under, its own sub-dictionary, and the edge it was cut at: which directories and which object path continue past either end). A physical shard pack answers on its own, with the same partial answers as the logical one (tested).

### 3.2 The merge

`merge(answers, cell) → Tree` (`src/merge.rs`):
1. A k-way merge of the shards' node lists by path (each sorted), summing each path's sides and `kids`.
2. Each node that was partial in some shard and is nonempty after the sum counts once toward its parent's `kids` (or `root_kids`).
3. The global total is the sum of the shards' totals; the cell rule (§ 2.2) runs against it, top down (a node is drawn only under a drawn parent), tightened when it draws more than `max_nodes`. A Δ map's (§ 2.3): `G` from the first level's summed nodes, then drawn only under a parent that opens.
4. The tree: drawn nodes as children, sorted by bytes then name; each drawn node above the window's deepest level gets its `(other)` (a Δ map's: each that opens).

The merge is the only place the cut is final, which is why it is two-phase across machines: the cut needs the global total. In one process the shards' passes run on one thread pool and share a running total (only ever a lower bound on the final one), so in-process "phase 1" costs nothing extra.

### 3.3 A function fan-out (not built)

The boundary is what a fan-out over big serverless functions would use ([serverless-tiers.md] §7 item 5):
- Each function holds one physical shard pack (`fsb shard`; gcs's 30.3 GB at N = 8 is ~3.8 GB per shard, plus its sub-dictionary), mapped from local disk or read into memory at cold start, and runs `vmd` with that pack as its one tenant: `POST /v1/shard` (`shard: 0`) is its partial answer.
- A merging caller sends the request to every shard with `floor: local` (one round, more nodes back) or `floor: totals` then `floor: {total: T}` (two rounds, fewer nodes), then merges them: `POST /v1/merge` on any `vmd` (or `src/merge.rs` linked in), the same code `/v1/view` runs in-process. `check-vmd` runs exactly this across HTTP (7 physical shards, both round counts) and requires the in-process view's answer.
- Cost and latency of that deployment (cold starts per shard, per-request price, the merge's bytes) are measured when it's proposed; nothing here assumes it.

## 4. The server's API

### 4.1 Endpoints

| Method, path | Who | What |
|---|---|---|
| `POST /v1/view` | the Worker | one view or diff, answered whole (shards merged) |
| `POST /v1/shard` | a merging caller | one shard's partial answer (`shard`: its index; `floor`) |
| `POST /v1/merge` | a merging caller | shards' partial answers (`answers`, from any machines) merged and cut: the view's answer (no pack needed) |
| `POST /v1/series` | the Worker | a path's bytes and objects at each asked scan, and the store root's per top-level child (§ 4.5) |
| `GET /v1/status` | the Worker, the waker, ops | per tenant: `state`, `gen`, `manifest`, `scans`, `classes` (the class ids a request may name, § 6.1), `loaded_at`, `pack_bytes`, `shards` |
| `POST /v1/sync` | the Worker | a request that the tenant's pack be pulled now (`{"scan"}`, optional), recorded for the host's pack sync (§ 5): `202 {tenant, triggered, at}` |
| `GET /healthz` | the load balancer | `ok` (unsigned, no tenant data) |

Every `/v1/*` call is signed (§ 4.3) for one tenant (`x-disky-tenant`); `status` lists only that tenant.

### 4.2 `POST /v1/view`

Request body (JSON):

```json
{
  "pins": {"gen": "2026-10-09b.g3.c001", "manifest": "2026-11-13T1734.m001.json"},
  "scan": "2026-11-13T1734",
  "path": "marin-us-central2",
  "q": {"alts": [[{"kind": "sub", "text": "ckpt"}]], "neg": []},
  "owners": {"in": ["alice"]},
  "classes": [2],
  "staged": ["marin-us-central2/old"],
  "cell": {"share_log2": 15, "atten_log2": 1, "depth": 8, "max_nodes": 4096},
  "deadline_ms": 5000,
  "ages": true
}
```

`from` + `to` instead of `scan` for a diff. Every field but `pins`, the scan(s) and `cell` is optional. `ages` (a view's; a diff ignores it, as the index reader's diff rows carry none): each node's ages too (§ 7.2), at the cost of one more column on the rows the pass reads (`mtime`, 4 B a row). `owner_regions` (with `owners`): the ledger's bands (§ 2.1). `breakdown` (a view's): each node's `owners`, `class_bytes` and, under a class scope, `cl_objects` (§ 7.2), at the cost of a second pass over the folder's rows (`timing.brk_ms`).

Response `200`:

```json
{
  "v": 1, "tenant": "gcs",
  "pins": {"gen": "…", "manifest": "…"},
  "scan": "2026-11-13T1734",
  "total": {"bytes": 0, "objects": 0},
  "tree": {"name": "marin-us-central2", "kind": "dir", "bytes": 0, "objects": 0,
           "children": [{"name": "checkpoints", "kind": "dir", "bytes": 0, "objects": 0, "matched": true, "children": []},
                        {"name": "(other)", "kind": "dir", "bytes": 0, "objects": 0, "folded": 12}]},
  "nodes": 2,
  "timing": {"compile_ms": 0.1, "pass_ms": 107.0, "merge_ms": 0.4, "total_ms": 108.0, "rows": 0, "shards": 1}
}
```

A view asking for `ages` gives each node (the folder too) `mtime`, the newest write at or under it (epoch seconds: the max over the live object versions it counts, under its filters), and `last_read`, its own read day at the scan (epoch days; the root's, its top-level directories' and objects' max); absent where there is none, never on an `(other)` (a max doesn't subtract: the Worker gives it its parent's, as the index reader's fold does). A diff's nodes and total carry `bytes_to` / `objects_to` beside `bytes` / `objects` (the `from` side). `tree.name` is the folder's last segment, `""` at the root (the Worker substitutes its `ROOT_LABEL`). The answer echoes the request's `cell`; one the `max_nodes` cap tightened carries `"capped": true` and, as `cell`, the rule it was drawn under (the tighter `share_log2` or `floor_bytes`, and the window as `depth`), which the Worker's `threshold` reads (`/v1/merge` adds both only when capped).

A Δ map (`"cell": {"share_log2": 17, "atten_log2": 1, "max_nodes": 4096, "measure": "delta"}`, § 2.3) answers with its total, `"delta_total": G` (under a share), and marks each node that opens `"open": true` (the folder too, when it changed); only those list `children`:

```json
{"tree": {"name": "bk", "kind": "dir", "bytes": 1000, "objects": 10, "bytes_to": 1300, "objects_to": 12, "open": true,
          "children": [{"name": "g", "kind": "dir", "bytes": 400, "objects": 4, "bytes_to": 800, "objects_to": 7, "open": true, "children": […]},
                       {"name": "s", "kind": "dir", "bytes": 500, "objects": 5, "bytes_to": 400, "objects_to": 4}]},
 "delta_total": 500, "nodes": 6, …}
```

A search (`q`) answers its **match roots** as the index reader lists them (`site/functions/_lib/view.ts` `matchLists`). A match root is the shallowest path at or under the folder where the query's positive part (`(OR of ANDs)`, its `not` terms taken as true: `query.rs` `Search::pos_lut`) and the query hold: the outermost paths it matches, the folder itself when it matches the folder's path. A root's sums are its objects the query (and the scopes) pass; under it, the outermost paths a negative holds are its **excluded** paths. A root is listed on a side where it holds a live object, counted or excluded (so a root whose every object is excluded is listed at 0 B, as the index reader's is):
- `matched`: every root the tree draws, then the heaviest others (bytes, then path in UTF-16 order, as JavaScript sorts) up to 200 (the Worker's `MATCH_LIST_CAP`), heaviest first; `matches_capped: true` when that leaves some out. A diff's carry both sides and `on` (bit 1: listed at `from`, 2: at `to`), ranked and counted at their `to` sums where they hold an object there, else their `from` ones (the index reader's diff list).
- `match_count`: `{count, bytes, objects}` over every root.
- `excluded` (a view's): its excluded paths holding a live object at the scan, in path order, at most 1,000 (the heaviest; `excluded_capped: true`).
- Each drawn node that is a root carries `"matched": true` (the tree's root too, when the folder is one).

The pass names each object's root as it enters each prefix of its path (`slim_scan.rs` `Chunk::rk`) and sums a root's rows in one register (a root's rows are contiguous), never a per-row lookup; an excluded directory's rows, which the query skips, are summed flat for their liveness alone. Roots and excluded paths are kept by key (a directory's id, an object's first row), never by path, and summed per shard by a sort of their keys. A shard sends only those an answer may list, with their paths (`slim_scan.rs` `listable`): every root a node it sends is (a drawn root is one), every one across its edge (the merge sums those by path), and its 200 heaviest others (ties at the cut broken by building the tied ones' paths alone), and counts the rest with their listed sums (`roots_rest`); excluded paths likewise, its 1,000 heaviest live ones and the rest counted (`excluded_rest`). A root wholly in one shard is that shard's alone, so the global 200 heaviest are among what the shards send, and the lists are exactly those from every root (`tests/roots_bench.rs`, `tests/filter.rs`: every fixture case both ways, every shard layout). The flat answer (`flat: true`) has its shards send every root (`SCompiled::all_roots`; `[path, bytes, objects, bytes_to, objects_to, excluded, excluded_to]`) and excluded path, which the oracle checks (`oracle.py -r`, `check-vmd`). Before 2026-11-29 every root's path was built in the pass and summed and sorted by path in the merge: dev.r2's `marin-na` under `q=parquet` (3.28M roots) overran the Worker's 8 s view timeout. Measured (`tests/roots_bench.rs`: 3M objects named `*.parquet`, each its own root, 16 threads on the dev node): 15.0 s a view (pass 1.3 s, merge 13.7 s; 5.0 s per million roots) before, 0.43–0.56 s after (0.15–0.19 s per million).

Every reply says its own length on the wire, `x-disky-bytes` (the bytes sent: gzipped when `content-encoding: gzip`), since a proxy that re-chunks it (the Cloudflare tunnel, on large replies) drops its `content-length`; the Worker's `vmd-bytes` timing reads it first (`serve.rs` `wire`).

Errors (JSON `{"error": code, "message": …}`):
- `400 bad-request`: malformed, an unknown scan, a class the pack doesn't hold (`class 2: this store's classes are 1, 5, 6`; § 6.1), more than 16 search atoms.
- `401 bad-signature` / `401 stale`: § 4.3.
- `404 unknown-tenant`.
- `409 pins`: the tenant's loaded pins differ from the request's; the body carries the loaded ones (`have`), so the Worker can answer 202 and wait for the reload ([serverless-tiers.md] §5.2).
- `422 unsupported`: a request outside phase 1's language (a regex or glob matcher, a hex-run deployment's search; § 4.4).
- `503 loading` (with `retry-after`): the tenant is mapping a new pack.
- `504 deadline`: the answer took longer than `deadline_ms`; nothing partial is returned ([serverless-tiers.md] §3.4). Phase 1 checks after the pass (a pass isn't interrupted).

### 4.3 Authentication

Both directions are HMAC-SHA256 under a **per-tenant** key (`VMD_KEY_<TENANT>` in `vmd`'s environment, the same value as the Worker's `VM_KEY` secret on that deployment), so one deployment's Worker can't read another's pack:
- Request: `x-disky-tenant`, `x-disky-ts` (Unix seconds), `x-disky-sig` = hex `HMAC(key, "v1\n{method}\n{path}\n{tenant}\n{ts}\n{sha256hex(body)}")`. Rejected when the signature differs (constant-time compare) or `|now − ts| > 60 s`.
- Response: `x-disky-sig` = hex `HMAC(key, "v1-resp\n{tenant}\n{x-disky-ts of the request}\n{sha256hex(body)}")`. The Worker checks it and the echoed `pins` before caching ([serverless-tiers.md] §5.1).
- Transport: a Cloudflare Tunnel from the VM (no public port), or HTTPS with an allowlist; either way the signature is what authorizes. Path-restricted links never reach `vmd` (the Worker refuses them first).

### 4.4 Search: a fixed contract

The search language is the site's, and which backend answers never changes what is accepted or what it means:
- The Worker parses `q=` under its syntax (`querySyntax.ts`) and sends the resulting `QueryAst`. `vmd` never sees the text, so no syntax can exist only when the VM is up.
- `vmd` maps the AST onto the bench's atoms: `sub` → a literal (`{"lit": {"text", "start", "end"}}`, `query.rs`), its anchors apart from its text, so a `^` or `$` the Worker parsed as a character (`"a$"`, `\^x`, a bare `$`) stays one; without `/` a name term, with one a path term; `alts` → OR of ANDs; `neg` → AND NOT (OR of them). The semantics are the search language's: case-insensitive, a match of any segment covers its subtree; the root has no segment. (Until 2026-11-29 a `sub` went in-band as `{"t"}` / `{"p"}` text, its anchors spelled `^` / `$`, which read a literal `$` back as an anchor: `q=$`, the character, matched every name.)
- `glob` and `regex` matchers are not in the indexed-only language today and are refused with `422 unsupported`; the language version pins when they enter.
- The hex-run rule ([static-hex-runs]) isn't implemented in `vmd`: a tenant configured `hex_runs: true` refuses searches (`422`) until it is, rather than answering differently from the Worker. The Worker sends no query the rule changes (a hex-affected literal: `hexNote`) to `vmd` at all (`vmServe.ts` `vmWhyNot`); any other matches exactly as without the rule.
- What the index reader refuses outright (`rejectQuery`, `rejectScope`: a form or scope the language lacks) is refused before either backend is asked. What only its index can't answer (`term-too-common`, `too-broad`, `diff-too-broad`, `scan-not-indexed`) `vmd` answers whole.

### 4.5 `POST /v1/series`

The size-over-time chart's numbers (`/api/series`): a path's bytes and objects at each scan, and at the store root each top-level child's (`/api/series`' `split=roots`, one trace per bucket). Built 2026-11-28 (`src/series.rs`).

Request body (JSON):

```json
{
  "pins": {"gen": "…", "manifest": "…"},
  "path": "marin-us-central2/checkpoints",
  "scans": ["2026-11-12T1734", "2026-11-13T1734"],
  "roots": false,
  "deadline_ms": 6000
}
```

`scans` are scan ids, answered in the order given (absent: every scan the pack holds, oldest first); `roots: true` only with `path: ""`; `classes` (class ids, not with `roots`): a class scope (below). Response `200`:

```json
{
  "v": 1, "tenant": "gcs", "pins": {"gen": "…", "manifest": "…"}, "path": "marin-us-central2/checkpoints",
  "scans": ["2026-11-12T1734", "2026-11-13T1734"],
  "bytes": [0, 0], "objects": [0, 0],
  "roots": [{"name": "marin-us-central2", "bytes": [0, 0], "objects": [0, 0]}],
  "timing": {"pass_ms": 0.0, "total_ms": 0.0, "rows": 0, "shards": 1}
}
```

Every array is aligned with `scans`. `roots` (only when asked) lists, by name, each top-level child holding an object at any asked scan.

**A name filter and its match roots** (built 2026-11-29). `q` (the Worker's `QueryAst`, as `/v1/view` takes it, refused alike: `422` outside the language or where the tenant's hex-run rule changes it) sums only the object versions the query holds on, on their full paths; with `roots`, each top-level child's too (the name summary's per-bucket totals). `paths` (a filter's match roots) sums each path's series whole and adds them (`path` unused). Not both, and `roots` never with `paths` (`400`). Where `q` holds on the path itself (the folder is its one match root), the answer also carries `folder_objects`: the folder's objects at each scan, whatever the query (the index reader's point there is the folder's own row less what the negatives exclude, so a scan without the folder has none). The answer echoes the request's `q` / `paths`: a `vmd` that predates them ignores both and sums the path whole, and the Worker, finding no echo, falls back (`VMD_NO_FILTER`).

**Semantics.** Under `q`, a scan's point is the sum over the object versions under the path whose full path the query holds on (per object: its atoms over every segment, the query's `lut`): the match roots' totals less what the negatives exclude, which is what the static name index answers per scan (each scan's own roots, not the page's current ones), so the Worker draws a point at every scan, 0 where nothing it holds on is live (`seriesPoints`), unless `folder_objects` says the folder is absent. The pass walks the directories under the path once (their names count; a directory whose matched atoms decide the query for every descendant, `slim_scan::decided`, is one span or none, a big one's children on the pool), then sums the spans as below. Unfiltered, a scan's point is the sum over every object version under the path (the path itself when it is an object, a directory's subtree, and a directory's own versions where the path was also an object) that is live at the scan (`vf ≤ s < vt`, as the view's pass counts it): what the index reader's row(s) for the path hold, its directory row and its object row together (`readRootAgg` sums every row at the path). A path absent from a scan sums to 0 objects; the Worker drops that scan's point, as the index reader has no row there (`vmAdapter.ts` `seriesPoints`). A root's entry is 0 where it holds nothing.

**The pass.** One pass over the path's rows: each version is added at its `vf` and taken away at its `vt` in a difference array over scan ordinals (one per 64K-row piece, the pieces in parallel on the pool, then summed), and a prefix sum gives every scan's total: O(rows + scans), however many scans are asked. `roots` runs it per top-level child (each child's rows are contiguous) and sums them for the total. Physical shard packs each sum their own rows and the sums add (roots by name; an object path whose versions straddle a cut is found by its rows' names, not its first row); logical shards don't enter. Cost, estimated and not measured: the whole root is gcs's 720M rows (§ 11.3), four scattered adds per row into a difference array that stays in L1, so ~0.1–0.3 s on 16 threads; a bucket proportionally less.

**Errors**: as `/v1/view`'s (`409 pins` with `have`, `503 loading`, `504 deadline` checked after the pass), and `400 bad-request` for an unknown scan (`no scan <id>`; the Worker then answers from the indexes, naming it) or `roots` below the root.

**A class scope** (`classes`, built 2026-11-29: `brk.rs` `scoped_series`): `bytes` are the path's bytes in the classes, `objects` its files holding any, and two more arrays: `cl_objects`, its objects as the index reader counts them in a class scope (`classRow` on each owner slice of the path's row, `round(n_files · class bytes / bytes)`, summed; at the store root, of each top-level child's slices), and `live`, its files of any class (the path is in the scan where nonzero, as the index reader has a point only where it has a row). Each owner slice's sums per scan come from per-owner difference arrays over the path's rows (a top-level child's, at the root), summed across shard packs by name before they are scaled. With `paths` (a filter's match roots), each root is counted on its own and the roots added, as the index reader reads one row per root (`readRootAgg`); the scope echoes `paths`. Not with `roots` or `q` (`400`): the index reader has no per-root split of a class scope, and sums a filter's class-scoped series over its match roots (`paths=`), refusing one without them, so the Worker sends a filter's match roots and never its query (`vmSeriesWhyNot` falls back where there are none, `api/series.ts`). The Worker's points take `cl_objects` and `live` (`vmAdapter.ts` `seriesPoints`), equal to the index reader's on every case of `g11` (`vmOwners.test.ts`).

**An owner scope** (`owners`, with the live ledger's `owner_regions`; built 2026-11-29): a user lens, an owner pool, or either in a class scope, over a path, a filter's match roots (`paths`) or, a pool's, a name filter (`q`). A scan's point sums what a view's pass would count of the path's live object versions under the same scope (`brk.rs` `kept`: a file under a region wholly its owner's, under a release or none its own slices), and `live` gives the path's files whatever the scope (whether it is in the scan); a class scope adds `cl_objects`, its slices keyed by the region's owner where one holds them. A filter holding on the folder still gives `folder_objects`, unscoped. The answer echoes `owners` (a `vmd` that predates them ignores both fields and sums every owner's; the Worker, finding no echo, falls back: `VMD_NO_OWNER_SERIES`). `owner_regions` without `owners`, and an owner scope with `roots`, are `400`. The ledger the Worker sends is the live one, as the index reader applies it to every scan (`ownerAssignments(env, date)` prices the current head's assignments against each scan's rows, so the bands are the same at every scan and only their bytes move): `vmRegions.ts` `vmOwnerScope` at the request's folder (for a filter's match roots, at the root: their regions anywhere). `by=` doesn't enter: the index reader's series doesn't read it. A lens has a point at every scan (the index reader reads the lens's rows of the path, empty where it holds none: a point of 0); a pool where the path is in the scan (`live`). Not sent (the index reader refuses them too): a lens or a class scope under a name filter with no match roots (the static name index holds no lens; its class scope is its match roots'). Under a name filter on a deployment without a static name index the index reader refuses a filter that doesn't hold on its folder unless the page sends its match roots, and answers one that does by the folder's plain series in the scope; the Worker sends `vmd` the same (`vmSeriesWhyNot`, `api/series.ts`).

**Parity** of owner scopes: `bench/full-scan/tests/owners.rs` holds 142 owner-scoped series on `g2` and `g11` under their ledgers (each lens and pool, `g11`'s pool in a class scope; a path's, a filter's match roots', a pool's name filter, one holding on its folder) over one pack, 3 logical and 3 physical shards to a brute force over the store's rows (426 points), and pins them (`fixtures/vm-owners/answers.json` `owner_series`). Through `/api/series` (`vmOwners.test.ts`, the ledger in D1): every request carries the regions `owners.rs` asked with; 133 bodies against the index reader's, their 336 points 316 equal, and the rest the index reader's own: 15 class-scoped points under the ledger (it folds the bands' unscoped totals into class-scoped sums, as in the views, § 7.2), 4 a lens's floating-point residue (`lensAgg` scales bytes, `3788800.0000000005` against `vmd`'s `3788800`), 1 it fails to read (`owner lens: total bytes needed at bk/a/f2`: a lens's covering assignment wanting the total of a path the scan doesn't hold; its body says `failed` and isn't cached). The pools' name filters aren't held to the index reader here (it reads them from the static name index's owner slices, which this test's deployment doesn't have); `vmd`'s are the brute force's.

**Parity** (`bench/full-scan/tests/series.rs`, `site/functions/_lib/vmSeries.test.ts`): a hand-made store (anchors, path terms, AND / OR / NOT, negatives alone, a `$` that is a character, a path an object then a directory) over one pack, logical shards and physical cuts at every row, each answer a brute force's; the fixtures `g2` and `g7` (the filter parity's queries at its folders, match roots, the name summary's literals by bucket) pinned in `fixtures/vm-series/answers.json`, and through the routes the index reader's bodies byte for byte (an indexed-only deployment with a brute-force static index), every one of the 86 cases (since 2026-11-29 `g2`'s `bk/m/twin` too, an object its folder's row alone holds, which the pack now carries: § 6.1; until then its 5 cases were short by exactly the object's bytes and objects). The name summary: every literal at every scan and between consecutive scans, the static index's totals by bucket. Where the deployment has no static name index, the index reader's filtered series sums the page's current match roots (`paths=`) at every scan, a gap where none exists; `vmd`'s is each scan's own matches, a 0 there.

## 5. Multi-tenant layout

`vmd -c vmd.json [-s DIR]`:

```json
{
  "listen": "127.0.0.1:7340",
  "threads": 16,
  "tenants": [
    {"name": "gcs", "pack": "/packs/gcs/current.fsb", "shards": 1, "key_env": "VMD_KEY_GCS"},
    {"name": "cw", "pack": "/packs/cw/current.fsb", "shards": 1, "key_env": "VMD_KEY_CW"},
    {"name": "r2-demo", "pack": "/packs/r2-demo/current.fsb", "key_env": "VMD_KEY_R2_DEMO"}
  ]
}
```

- One process, one thread pool for every tenant's passes (a request uses all threads; concurrent requests share them). Each tenant's pack is memory-mapped; the page cache holds the pages its queries touch (gcs: 24 GB of its 30.3 GB; [full-scan-serving-bench.md] § Page-cache serving).
- **Sync on demand:** `vmd` never pulls a pack; the host's pack sync writes it (on the VM pilot's box, `disky-pack-sync`: every 10 minutes). `POST /v1/sync`, which the Worker sends when a tenant's pack holds no scan as new as a request's, records the request as `DIR/<tenant>` (`vmd -s DIR`: `{"tenant", "at", "scan"}`), at most one per tenant a minute (`SYNC_EVERY_S`; a later one is a `202` with `triggered: false`); the host's pack sync watches `DIR` and pulls that tenant's pack at once (specs/vm-pilot.md "The box"). Without `-s`, the route is a `404`.
- **Hot swap:** a watcher re-reads the config and stats each tenant's pack file(s) every `watch_s` (default 5 s). A tenant whose pack file changed (length, mtime: a new pack is written beside the old and renamed over it, or the config names a new file) is mapped anew (header + columns, ~1 ms) and prefaulted on a background thread; its state is `loading` until then, while the old pack keeps answering requests pinned to it. The swap is an `Arc` exchange; the old map is dropped when its last request finishes. Added tenants load; removed tenants stop answering (`404`). A deployment moves onto or off the shared VM by editing the config: no restart, no other tenant disturbed.
- **Memory:** gcs 32.4 GB (slim pack + `dever`, 138 scans, 720M object versions). cw's is about 4–5 GB, estimated, not measured: its bucket `marin-us-east-02a` holds 92.8M objects / 960 TB ([cw adaptive-listing]) and its store 93.2M coalesced versions ([cw-static-names]), roughly 1/8 of gcs's versions (its longer paths, mean 172 characters to gcs's 119, cost a little more per version); cw has no owner axis (every `usr` empty), and does have staging. hf / r2 / the r2 demo / m3 each well under 1 GB. Two gcs-sized tenants and the small ones: 69 GB of pages measured (§ 11.3), a worst case for a second large deployment; an n2-highmem-16 (128 GB) holds every tenant's pages hot with room for page-cache churn, and the slim pack's measured 32 GB-per-tenant working set means even two gcs-sized tenants' searches stay resident (§ 11). A process or container per deployment on the same VM is equally supported (one tenant per config); the shared process is the default because one thread pool uses the cores better than two pools fighting.
- **Status object:** `vmd` writes `GET /v1/status`'s content per tenant; the serving deployment's publisher (out of scope) copies it to the store the Worker reads ([serverless-tiers.md] §5.2: `{state, generation, manifest, loaded_at}`).

## 6. The pack writer

### 6.1 `fsb pack-slim GEN -o FILE [-C K=COLUMN,…]`

The store → slim pack in one process: the loader (§ As built in [full-scan-serving-bench.md]), then the slim index, written without the full pack (saves the full pack's 237 s write and its 48 GB). The loader's peak was 117 GB for gcs (§ 11.3), so gcs's writer ran on a 128 GB machine; the ages (format 2, below) add ~4 B per version read and per row held (`mtime`), an estimated 8–10 GB more on gcs's (not run), past what that machine gives a task (120 GiB): gcs's `vm-pack` job wants a larger one (`options.vm-pack.batch.machine`). cw's, at ~1/8 of gcs's versions, should peak near 15 GB (an estimate: not run); the small deployments on anything.

**Format 2: the ages** (`pack.rs` `VERSION`; `fsb pack-format` prints it, `fsb pack-slim` reports it as `format`, and `vm-pack/CURRENT.json` records it). A pack of another format is refused by every reader (`pack version 1, this reader reads 2`): `vmd` keeps its tenant's last pack, and the box's pack sync (`vm-pack pull`) doesn't fetch a pack whose pointer names another format than `fsb pack-format` says (nor keep one whose header does), so a pack and a binary of different formats never meet. The slim pack's age sections, each left out where no version has a value (a store without the column):
- `mtime` (u32 per object version): its newest write, epoch seconds, 0 for none (the store's `-1` or `0`), past 2106 clamped (`LoadStats.ages_clamped`). Read by a pass only for a view that asks (`ages`): a node's is the max over the live versions it counts, as a directory's row is its objects' max.
- `last_read` (u16 per object version, `day + 1`, 0: never read): an object's read day, where the store dates objects (the interval store splits a path's versions where its read day moves).
- `drd_off` (u32 per directory + 1) into `drd_vf` / `drd_vt` (u16 scan ordinals) / `drd_day` (u16, `day + 1`): each directory's own read days as versions (adjacent equal days joined), where the store dates directories (gcs's access log dates directories only: its objects have none). A read day is a path's own, never a sum, so a drawn directory's is looked up when the pass enters it, an object's read off its live version.

What it costs (fixture `g10`, 35 object versions and 9 directories, 19 directory read versions): 140 B of `mtime`, 70 of `last_read`, 40 + 114 of directory read days; per object version 4 B (`mtime`) + 2 (`last_read`, where objects are dated), per directory 4 B + 6 per read version. On gcs's last measured pack (720M object versions, 244M directories; objects undated): ~2.9 GB of `mtime` on 32.4 GB (+9%), plus its directories' read versions.

**Class columns and slots** (`src/classes.rs`). An object version's bytes split into storage classes: each of the store's class columns holds one class's bytes, and class 1 is the rest of `size`. The store doesn't record which class a column holds (its `scans.json` and served sorts carry the names only), so the deployment names them:
- **Which columns:** a `path` sort's class columns are those between `wb` and `us` (where every interval-store version table holds them, `interval_store.CLASS_COLS`). `-C K=COLUMN,…` gives each one's class id; `dt-cloud vm-pack build` passes the deployment's `interval_store.CLASS_COLS`, the one definition its store was written by. Without `-C` each must be named `c<K>`. In a file, class K's column is its named column, else `c<K>` (a generation written before the deployment renamed them).
- **Per deployment** (each branch's `CLASS_COLS`): gcs `-C 2=nearline_bytes,3=coldline_bytes,4=archive_bytes`; cw and r2 `-C 2=c2,3=c3,4=c4` (S3 tiers, the cloud default; the r2 demo the same); hf `-C 5=private_bytes,6=git_bytes` (`disk_tree.listing.HF_CLASS_IDS`: public 1, private 5, unbilled git 6). An empty `-C` means none.
- **Slots:** the index keeps a version's class in one of 4 slots (2 bits of its flags; a split version's slices per slot): slot 0 is class 1, slots 1–3 the class columns by ascending id. So at most 3 class columns: more is an error naming them, as is a class column `-C` doesn't name (never a silent drop). A store with none packs everything as class 1.
- **Recorded in the pack:** the header's `meta.classes` lists each slot's class (hf `[1, 5, 6]`, none `[1]`), and is left out when it is `[1, 2, 3, 4]`, which a pack without it means: gcs's, cw's and r2's packs are byte for byte what they were (the nine fixtures' packs, as committed and under gcs's names with gcs's `-C`, equal digests taken from the writer before slots were recorded: `tests/packs.rs`). `vmd` maps a request's class ids onto slots through it (`classes::mask`), answers `400` for a class the pack doesn't hold, and lists them in `/v1/status` (`classes`).

**Objects in a directory's row** (built 2026-11-29: `load.rs` `residuals`; no format change). Two kinds of object have no object row of their own in the store, only bytes and a count in their directory's row: a folder placeholder (a `…/` key: the listing's aggregation makes it its directory's own row, counted in `n_files`, `disk_tree.find.aggregate_duckdb`: TensorBoard's `plugins/profile/<ts>/`, console-made folders), and an object whose key is also a folder's prefix (`a/b` beside `a/b/c`: the interval store keys a scan's rows by `(depth, path)` and folds the object's row into the directory's, `interval_store.path_rows_into`; the fixtures' `bk/m/twin`). The index reader counts them (it reads the directory's row); a pack summing object versions didn't, so every folder above one was short by its bytes and objects, in views, diffs and series. The loader now finds them, a level at a time once the level below is read: per directory version and each span of scans in which its children's versions don't change, its row's bytes less its children's rows' (`B`) and its `n_files` less theirs (an object row's 1, `F`). Where `B ≥ 0` and `1 ≤ F ≤ 64` (`DIR_OBJECTS_MAX`: an object and a placeholder at one path, a few `a//b` keys besides; a row past that doesn't add up), the pack gets `F` object versions at the directory's own path (its own versions, `dself`, as a path an object at other scans has): the first holds `B` bytes, under each owner the row names the bytes it gives them beyond its children's rows (where positive; the unnamed rest) and in each class column likewise, at the row's `mtime`; the others hold nothing, unnamed, in class 1. Anything else (a row smaller than its children, a scan whose rows don't add up) holds none, and nothing is ever taken away. Scans holding no object row at all (a directory-only source's, an old v1 scan's, where every leaf directory would otherwise read as objects) get none. Owners only a directory's row names aren't the pack's owner table's. What it changes: a store whose directory rows are their children's sums holds no such object, so its pack is byte for byte what it was (`g7`–`g11`); the fixtures that do moved (`g2`, `g5`: `bk/m/twin`'s 50 KiB; `g1`, `g3`, `g4`, `g6`: 16 objects from rows of theirs that don't add up), and the DuckDB oracle (`oracle.py` `dir_objects`) and the parity tests' brute force (`tests/common/mod.rs`) derive the same objects from the rows scan by scan, with no code of the loader's (`tests/dir_objects.rs` holds each case: a twin, a placeholder, both at one path, owners and a class split, a row too small, one with too many, a directory-only scan). What it costs: each directory row's own slices and `mtime` are read (as an object's are) and kept for two levels at a time, then dropped; the pass over each level's children is a sort of their versions' ends per directory. A zero-byte placeholder is unowned (its row's `us` says bytes, and it has none), so under an owner scope its count can differ from the index reader's (whose owner slices count it); a placeholder beside an object at one path counts twice (`F = 2`), as the index reader's `n_files` does.

### 6.2 `dt-cloud vm-pack build -o STORE [-w WORK] [--fsb PATH] [-C K=COLUMN,…]`

1. Read `<STORE>/interval-store/CURRENT.json` and the generation's newest manifest (as `fetch-gen` / the site's `newestManifest` choose it).
2. Skip when `<STORE>/vm-pack/CURRENT.json` already names this generation and manifest (idempotent: a rerun or a later scan's catch-up does nothing twice).
3. Mirror what `fsb` reads (`scans.json`, the manifest, the base's and each listed run's `served/path.parquet`) into `WORK`, through `blobstore.Store` (gs://, s3://, r2://, a dir).
4. Run `fsb pack-slim -C <the store's class columns>` (§ 6.1: `-C`, else this checkout's `interval_store.CLASS_COLS`, which is the deployment's in its own image; a shared box's checkout packing another deployment's store passes that store's), then upload `vm-pack/<gen>/<manifest stem>.fsb` and, last, `vm-pack/CURRENT.json` = `{gen, manifest, key, bytes, sha256, scans, written}`. Before the pointer, the store's newest is read again: when another manifest (or generation) landed while this one was packed (two scans' jobs overlapping), the pack stays written but the pointer and pruning are left to the newer job (`"superseded": true`), so a late job never moves the pointer back. (A read-then-write, not a compare-and-swap: two jobs finishing within the same second could still race; the next scan's job repairs it.)
5. Keep the previous pack (the VM may still serve it); `--keep N` (default 2) deletes older ones under `vm-pack/`.

`fsb` comes from `--fsb`, `$FSB`, or `PATH`; the job image carries it when built with `FSB=build` (§ 6.4).

### 6.3 The `vm-pack` scan step and its Batch job

A soft step after `interval-store` (`cloud/src/dt_cloud/scan_steps.py`), over `options.vm-pack.store`, else the interval store's own `store` option, else `R2_ARCHIVE`. Off unless a deployment's profile lists it (`steps`). It never fails the scan: a failure leaves the VM on the previous pack, and the next scan's run catches up (`converges`). Options: `store`, `keep`, `batch`.

**With `batch` (Ryan, 2026-11-14, "sg go": § 10 item 4)**, the step submits the writer as a Batch job of its own and returns: `dt-cloud vm-pack submit -o <store> -k <keep> …` (`vm_pack.submit`):
- Nothing is submitted when `vm-pack/CURRENT.json` already names the store's current generation and newest manifest.
- One job per pack: its id is `vm-pack-<deployment>-<gen>-<manifest stem>` (`job_id`: lowercased to Batch's rule; past 63 characters cut, with 8 hex of the whole id's sha256), so a resubmit for the same pack (a resumed run, a retried step) meets the job already there: a 409, counted as submitted (`exists_ok`). Rate limits and 5xx are retried for 5 minutes (`retry_for`).
- Through `batch.submit_job`: cost-labelled `app` / `deployment` from `$DISKY_LABELS`, `component=vm-pack`, and the scan's `scan_id` / `scan_run` (`label_batch_spec`); a `gs://` store's bucket region is checked against the job's (`check_region`) unless `cross_region`.
- The job: `bash -c 'dt-cloud image-sha >&2; exec dt-cloud vm-pack build -o <store> -w /stage/vm-pack -k <keep>'` in the image, one task, default a **spot n2-highmem-16** (`machine`, `spot`), 7,700 MiB per vCPU for a highmem machine (3,700 standard, 900 highcpu; another family names `memory_mib`), a 375 GB local SSD for the work dir (`ssd_gb`; 0: the 100 GB boot disk, `/tmp/vm-pack`), 2 retries when spot (a preemption; a rerun after the pack is published is a no-op), 4 h cap.
- **Not waited on.** The step's outcome is the submit's, never the job's: a failed job leaves the VM on the previous pack, and the next scan's job writes the newest (the job builds the store's newest manifest when it starts, not the one it was submitted for, and leaves the pointer alone when a newer one landed meanwhile: § 6.2 step 4). A failed job's id is taken until Batch deletes it, so that same pack isn't retried automatically; the next scan's is a new id. By hand: `dt-cloud vm-pack submit` again after `gcloud batch jobs delete <id>`, or `vm-pack build` anywhere with the memory.
- `batch`'s keys (`vm_pack.BATCH_KEYS`, checked when the profile is read) are `submit`'s options: `image` (default `$JOB_IMAGE`, the scan task's own: then `fsb` must be in it, and the step checks), `service_account` (`$JOB_SA`), `region` (`$BATCH_REGION`; put it beside the store), `project` (`$GCP_PROJECT`), `machine`, `spot`, `ssd_gb`, `memory_mib`, `env` (`{VAR: value}`), `secrets` (`{VAR: secret name}` from the project's Secret Manager, or a `projects/…` path), `cross_region`. A store outside GCS needs its credentials and endpoint in `env` / `secrets`; nothing is copied from the scan task's environment but `$DISKY_LABELS` / `$SCAN_ID` / `$SCAN_RUN_ID`.

**Without `batch`**, the step builds in its own task (`dt-cloud vm-pack build -w <work>/vm-pack`): for a small deployment, whose pack takes little memory and which may have no Batch (the r2 demo's GHA ingest). Needs `fsb` in the task's image; skipped (said in the note) without it.

An example profile fragment (generic: each deployment names its own region, store and machine):

```yaml
steps: [vm-pack]
options:
  vm-pack:
    keep: 2
    batch:
      region: <the store bucket's region>
      # machine: n2-highmem-16   # the default; cw's ~4–5 GB pack would fit an n2-highmem-4
      # env / secrets: a non-GCS store's endpoint and credentials
```

### 6.4 `fsb` in the job image

`job/Dockerfile`'s build arg `FSB` (Ryan, 2026-11-14, "behind an arg sg": § 10 item 6): `build` adds a stage on `rust:1.91-slim-bookworm` that compiles `bench/full-scan` (`cargo build --release --locked --bin fsb`, debug info off) and copies `fsb` to `/usr/local/bin/fsb`; `none` (the default) leaves it out, so no deployment's image changes until it opts in. A deployment turns it on in its own `job/build.json`:

```json
{"build_args": {"FSB": "build", "…": "…"},
 "context": ["…", "bench/full-scan/Cargo.toml", "bench/full-scan/Cargo.lock", "bench/full-scan/src"]}
```

(`context` only when the config narrows it; the default `.` holds them.) The bookworm build stage keeps the binary's glibc floor at 2.36, below the final `python:3.12-slim` image's.

Checked on the bench VM (2026-11-14, Docker 29 + BuildKit, this branch's tree with a placeholder `site/wrangler.toml`): `FSB=build` and the default both build; the default image has no `/usr/local/bin/fsb`, the `FSB=build` one a 14.8 MB `fsb` (glibc, libm, libgcc only; the image's content +5 MB) that writes fixture `g1`'s pack in the image; there, the job's own command (`dt-cloud vm-pack build -o <store>`) published the pack and the pointer, a second run and `vm-pack submit -n` were no-ops (`skipped`), and `submit -n` on the unpublished store gave the id `vm-pack-demo-g1-base` with the expected labels. The crate builds on Rust 1.91 (`--locked`, 50 s on 16 vCPUs).

## 7. The Worker side (adapter only)

### 7.1 `site/functions/_lib/vmAdapter.ts`

Pure functions, unit-tested; the routes call them through `vmServe.ts` (a session pinned `vm`, beside the index reader: specs/vm-pilot.md "Serving beside the indexes (step 4)"):
- `vmRequest(view)`: a parsed `/api/subtree` or `/api/diff` request (scan(s), path, `QueryAst`, owner scope, classes, staged regions, `w`, `h`, `minArea`, `atten`) → the `/v1/view` body. `share_log2 = ⌈log2(w · h / minArea)⌉`, `atten_log2 = log2(atten)` (an integer; a non-power-of-2 `atten` is refused).
- `subtreeBody(answer, ctx)`: the `/v1/view` answer → `/api/subtree`'s JSON (`tree` with the deployment's `ROOT_LABEL` at the root, `nodes`, `threshold`, `tier: "vm"`, `index: "vm:<gen>/<manifest>"`).
- `diffRows(answer)`: → `/api/diff`'s `rows` (`DiffRow`: path relative to the folder, depth, kind, status from the two sides, `expanded` where it has children) and its four totals.
- `vmSeriesRequest` / `seriesPoints(answer, split, filtered, lens)`: an `/api/series` request → the `/v1/series` body (§ 4.5: the query the response is keyed by as `q`, else `paths=` as `paths`; a class scope as `classes`; an owner scope as `owners` with the ledger's `owner_regions`), and its answer → the index reader's points (a scan where the path holds no object has none, a class or pool scope's by `live`; with `split=roots`, every scan has one and its roots are those holding an object then; under `q`, every scan has one, unless `folder_objects` says the folder is absent; under a lens, every scan has one). `nameTotals`: a literal's series at the root by bucket as the name summary's per-scan totals (`nameSummaryStatic.ts` `staticSummary`'s `vm`: the request resolved and refused as the static index's, its body the static index's but for its execution fields, `plan: "vm-pass"` and `source_identity: {kind: "vm-pack-v1", gen, manifest}`, which `src/nameModel.ts` reads). The route builds its body from them exactly as from the index reader's (`api/series.ts` `bodyOf`: the tier-less scans' `meta.json` points, scan order), so a `vm` series body is the index reader's byte for byte, with no `vm` block (`Server-Timing` says who answered).
- `deltaRows(answer, {top, depth})`: a Δ map's (§ 2.3) rows, by the descent's own best-first loop (`descend.ts`, which `diffDescent.ts` runs over the interval store) over `vmd`'s tree: a taken node's children are its drawn ones, a child expands where it is `open`, the loop stops at `top` changed leaves; with `expansions` and the expansions the stop skipped. `vmServe.ts` `vmDiffBody` cuts them with `capDiffRows` as the descent does, and reports `threshold` as `delta_total / 2^share_log2` (the descent's floor below P's children). `vmRequest` sends `measure: "delta"` when the route's answer would be the descent's (`dm=delta`, unscoped, `DIFF_DESCENT`), and no window unless the request caps it (`depth=1`).
- `signRequest` / `checkResponse`: § 4.3, over WebCrypto.
- A search's fields (§ 4.2) as the index reader's bodies carry them: `vmViewMatches` (`matches`, `matched`, `matchCount`, `matchesCapped`, `excluded`: `view.ts` `matchLists` over `vmd`'s roots, its drawn ones the tree's marked nodes) and `vmDiffMatches` (`matched` by path, `matchCount`). The index reader's answers without lists are mirrored: matches holding no byte are its empty view (no tree, threshold 0; a diff side with none is no side, its objects uncounted), and the folder as the one root of a query with no negatives draws the plain view and lists the folder in `matches` alone. An object's `(other)` (its own bytes: the merge's rest under every drawn node above the window's last level) is dropped from a view's tree and a diff's rows.

### 7.2 What the answer carries

The slim pack holds sizes, validity, names, owners, classes and ages. A VM answer's nodes carry the breakdowns (below); `provenance` is the Worker's, hydrated from them.

**Breakdowns (built 2026-11-29, no pack change).** A view asking `breakdown` (the Worker asks on every view, `vmRequest`) gives each drawn node, its `(other)`s too, the index reader's `display` fields: `owners` (`[name, bytes]`, the named owners holding a counted file under the node, a zero-byte one included as a path's `us` lists it, by bytes in the scope, largest first; an `(other)`'s, those its rest holds bytes of), `class_bytes` (per class after class 1, by the pack's class ids, nonzero, the scope's classes only) and, under a class scope, `cl_objects`: the objects as the index reader counts them there (`classRow` scales each owner slice of a node's row by its bytes in the classes, rounds, sums; the store root's are its top-level children's; an `(other)`'s its parent's less its drawn children's), which the adapter gives as the node's `objects`. `unknown_owner_bytes` is the index reader's for a static rollup that knows only some owners; `vmd` knows every owner and never gives it. How (`brk.rs` `apply`): after the merge, one more pass over the folder's rows. The drawn nodes' rows are found top down (a drawn node's direct children read once and matched by name), and cut the folder's rows into segments, each its deepest drawn node's; a segment's rows the view counts (staged spans, and under a search its match roots less their excluded paths, which the pass hands on as row spans: `ShardAnswer::hits`) are summed per owner (run-length, no per-row allocation) and per class slot, in 64K-row batches on the pool; physical shard packs each sum their own and merge by owner name. Owner regions key a file by the region's owner. A pack that names no owner and holds class 1 alone (`brk::plain`, read once at load: `Loaded::plain`) needs no pass: its nodes list no owner and no class, and a class scope's objects are its counted ones. `/v1/shard` and `/v1/merge` carry none.

Cost, measured on a synthetic store (`fsb synth -x 450`: 28.2M object rows, 8 owners, a nearline and an archive bucket; one `vmd` on `mgu`, 16 vCPUs; warm medians of 6; 2026-11-29): the root's view at today's default canvas (9,154 nodes) 115–160 ms plain, its breakdowns 50 ms more (`brk_ms`: ~15 ms finding the drawn nodes' rows, ~20 ms summing the rows on the pool, the rest rolling them up); a bucket's (4.6M rows, 6,387 nodes) 21 ms more; owner regions cost the pass nothing measurable (the root owned 116 ms, with two buckets in regions 122 ms). The row sums scale with the folder's rows (~0.7 ns a row on 16 threads), the rest with the drawn nodes: gcs's root (720M object rows) would take ~0.5 s more, an estimate, not measured.

**Parity** (`bench/full-scan/tests/owners.rs`, `site/functions/_lib/vmOwners.test.ts`): on `g2` (multi-owner directories) and `g11` (owners × classes, `fixtures/iv/gen.py`), each with a ledger (repainting ancestors, newer assignments inside older ones, releases, an object), 314 views (plain, three lenses each, three pools, class scopes, a pool with a class scope; two shares; every scan), over one pack, 3 logical and 3 physical shards: every drawn node's and `(other)`'s bytes, objects, owners, classes and `cl_objects` equal a brute force over the store's object rows with the same regions, as do 94 views under a search (with and without a negative) or a staged scope, plain and in a pool, both sides of 48 diffs under each lens and pool, 44 class-scoped series, 12 over a filter's match roots (`400` under `q` or with `roots`), and 142 owner-scoped series (§ 4.5; all pinned in `fixtures/vm-owners/answers.json`); `check-vmd` holds every fixture's owner-scoped cell twins under three nested regions (`fsb plan -c`'s `r…`) to the DuckDB oracle, which applies them too. Through the adapter, against `buildView` with the same ledger in D1: the regions `vmd` was asked are the Worker's fold's, 1,179 of the 1,727 nodes both draw are equal field for field, every class-scoped series point is the index reader's (through `/api/series` too, its body byte for byte, a filter's under a class scope its match roots', never its query, and with none the index reader's refusal), and every other difference is the index reader's own rule, counted: under a lens or pool where the ledger moves bytes it keeps the scan's attribution scaled to the node (`poolAgg`, `lensAgg`: owners and classes in proportion, fractional; a pool excluding alice can even list alice) where `vmd` names each file's owner by the ledger (487 nodes, 18 `(other)`s; their bytes and objects equal); with a class scope too it folds the bands' unscoped totals into class-scoped sums (42 nodes, 3 `(other)`s, and 4 nodes only `vmd` draws under its smaller total); a lens values an unread ancestor of an assigned region by its bands alone (3, `vmd` larger); and a quirk of the fixture's: `g2`'s second scan, whose `bk` row names no owner over objects that do (38). The diffs' totals and the rows both list (205) are the index reader's (`buildDiff`), but for 4 of that scan's. (`g2`'s `bk/m/twin`, an object its folder's row alone holds, differed in 76 nodes and 24 diff rows until the pack carried it, § 6.1: 32 of those nodes are now equal, the others under the ledger's rule above.)

**Provenance** is the Worker's (`vmAdapter.ts` `hydrateProvenance`, `api/subtree.ts`): each drawn node's top owner (the first of its `owners`, largest first, holding a byte) and the deepest attributing prefix at or above it for that owner, from the scan's attribution as the index reader reads it (`extras.ts` `extrasFor` over the scan, the view's subtree and its ancestors; read only when the scan has extras and some node carries owners). The same as the index reader's given the same owners (`vmSeries.test.ts`: 24 views of `g2`, 4,556 nodes attributed, 4,436 with tied top owners, where the first listed is the index reader's top: its owners sort stably). Over `vmd`'s own owners (`vmOwners.test.ts`, every view of `fixtures/vm-owners/answers.json` with an attribution sidecar on `g2` and `g11`): of the 1,727 nodes both draw, 1,535 carry the index reader's provenance, every plain, class-scoped and lens view's node among them; the other 192 are owner pools' nodes whose owners the ledger moves (the `ledger-mix` above), where each side's top owner is its own rule's and `vmd`'s may be one the scan's attribution has no prefix for (the index reader attributes 1,088, the hydration 1,037). So a `vm` node now carries everything an `idx` node does (`unknown_owner_bytes` aside, an index-reader estimate), and a `vm` view's answer has no note.

A search's answer is the index reader's in every list and total (`vmFilter.test.ts`, specs/vm-pilot.md "Name filter parity"). Where they differ, `vmd` is complete and the index reader is bounded or draws by a rule of its filter view's own:
- **Its tree.** `vmd` draws a filtered view by its cell rule over the matching objects, attenuating inside each match root from the root's depth as the index reader does (§ 2.2, since 2026-11-30; until then from the folder's, so a deep root's insides reached levels `vmd`'s didn't). The index reader's filter view (`view.ts` `readView`, phase 2) subdivides only a drawn root of more than one object and at least `FILTER_SUBDIV_AREA` px², among its `REGION_READS` heaviest, to `FILTER_SUBDIV_LEVELS` below it (any other root is one tile, where `vmd` draws inside it), folds past its tile budget (`tileBudget`; `vmd`'s cap is `max_nodes`), and draws an `(other)` only where it can draw one (`vmd`: every nonzero rest, § 2.2). A diff's rows differ the same ways, each side subdividing on its own.
- **Its budgets.** A root's kind (file or folder) is looked up for the 48 heaviest drawn roots only (`ROOT_DETAILS`; the rest read as folders), the views' `truncated` past 50,000 roots (`HARD_CAP`), `partial`, `approximate`, `interiors`, `searchLate`, `detailsLate`, `firstPaint`, a heavy literal's `rollup` (P's children's totals in place of its roots), and the refusals its index can't avoid (§ 4.4): none of them `vmd`'s.
- **Past the list cap** (200 roots): both list the drawn roots and then the heaviest others, so the lists differ where the trees do. A diff side whose matches hold no byte isn't listed by the index reader, but a single literal's count still holds its roots (`foldPhase1`'s union over both scans); the adapter mirrors that within the cap, and past it counts them for any query. Past 1,000 excluded paths `vmd` lists the heaviest 1,000 (`excluded_capped`); the index reader lists every one, or refuses the query as too broad.
- **Its ages.** The index reader dates a filtered view's nodes from its drawn match roots' own rows, looked up for the `ROOT_DETAILS` heaviest within `FILTER_DETAILS_MS` (`detailsLate` past it; any other root undated), an ancestor the max of theirs. `vmd` dates every drawn node (§ "Ages" below): its `mtime` the newest of the matching objects under it, its `last_read` its own read day (an ancestor's own too, not its roots' max). The `matched` list carries no ages on either side.

**Ages (built: pack format 2, § 6.1).** A view's nodes carry `mtime` and `last_read` as the index reader's do (`view.ts` `display`): a node's `mtime` the newest write at or under it (the index reader's is its row's, a directory's rolled up as its objects' max; `vmd`'s the max over its live object versions, the same number, and under an owner scope or a search the max over what it counts, as the slice rows' are), omitted when 0; its `last_read` its own row's read day (the root's, its depth-1 rows' max), from the pack's directory read days or the object's version; an `(other)` its parent's, as the index reader's fold (`subtract`) gives it. The Worker asks for them on every view (`ages: true`, `vmRequest`), never on a diff (the index reader's diff rows have none); `vmAdapter.ts` `viewNode` names them; `VM_RESPONSE_V` 9. Parity: `bench/full-scan/tests/ages.rs` (every view of fixture `g10` over one pack, logical and physical shards, held to the store's rows read directly; its answers pinned in `site/functions/_lib/fixtures/vm-ages/answers.json`) and `site/functions/_lib/vmAges.test.ts` (those answers through the adapter, node for node the index reader's). A class scope differs: the index reader scales a row's bytes and keeps its whole `mtime`; `vmd` gives the newest write of that class's objects.

## 8. Parity

### 8.1 The oracle

`bench/full-scan/oracle/oracle.py` answers every query by DuckDB SQL over the same generation's rows with no shared code; it gains the cell rule (`share_log2`, `atten_log2`, `floor_bytes`) as a `HAVING` over each node's depth, under a search counted from the match root above the node (each object's root from its path's prefixes, `roots_sql`), then keeps only nodes under a kept parent. A difference fails the run.

### 8.2 Fixtures (CI-sized)

For all nine interval-store fixture generations, the exhaustive query mix with cell-rule twins (`fsb plan -c`) through `vmd`'s HTTP API at N = 1 and N = 4 logical shards and N = 3 and 7 physical shard packs, every answer equal across layouts and to the oracle's; every 5th also merged across HTTP from the 7 shards' `/v1/shard` answers (`bench/full-scan/check-vmd`). Not yet in CI: it needs DuckDB beside Rust on a runner; today it runs on a bench node. CI's `full-scan` job (`.github/workflows/ci.yml`, the Dockerfile's Rust 1.91) runs `cargo test` (the unit tests; `tests/packs.rs`, every fixture's slim pack against its pinned digest; `tests/classes.rs`, an hf-shaped store and one without class columns through the loader, both passes, the pack and `vmd`) and the release build of `fsb` and `vmd`.

### 8.3 Real data

- **Oracle:** gcs's pack through `vmd`, the bench's 69 object-sum queries (their answers already oracle-checked); the cell-rule mix with and without the pruning bound (the bound's own check).
- **Worker:** a sample of real gcs requests (the probe's and warm-cache's page loads: the root, each bucket, drilled folders; plain, a month diff, an owner pool, a class scope) asked of the live Worker (`gcs.oa.dev`, the job's read grant) and of `vmd` at the same scan with `floor_bytes` = the Worker's own `threshold` and `atten_log2 = 1`: every node the Worker draws must exist in `vmd`'s tree with equal bytes and objects (`bench/full-scan/worker_parity.py`). The node sets differ only where the Worker's own policy differs (its tile cap, coarsening), which the script reports.
- **Shadow parity** in production ([serverless-tiers.md] §5.4 item 3) comes with the site wiring.

## 9. Labels and cost

- The serving VM (out of scope here) carries `app=disky`, `deployment=shared`, `component=vm-mode` (multi-tenant; per-tenant cost is split by pack bytes in the digest, later). A per-deployment VM carries that deployment.
- `vm-pack` with `options.vm-pack.batch` is its own Batch job (§ 6.3), through `batch.submit_job`: `component=vm-pack` beside the deployment's `app` / `deployment` and the scan's `scan_id` / `scan_run`, on the job and its allocation policy, with the bucket-region check, in the store's region. Without `batch` it runs inside the scan's task and its cost is the scan's.
- The bench VM used for phase 1's measurements carries `app=disky, deployment=gcs, component=full-scan-bench, purpose=bench`, and is stopped when idle.
- Standing cost: n2-highmem-16 on-demand ~$690/month at list price, spot a fraction (check current prices before the infra go); a 200 GB pd-balanced disk for packs (~$20/month) or local NVMe for the 4–10 s cold start ([full-scan-serving-bench.md] cold-start table).

## 10. Open questions (Ryan's)

1. **Attenuation. Decided (Ryan, 2026-11-14: "ok sg"): keep halving, `atten_log2 = 1`.** Today's Worker halves the share per level below the folder's children (`atten = 2`); decision 1 named a share of the total only. Without halving nothing bounds the window but a cap, and the pure share draws more, smaller cells for the same screen: measured at the gcs root, a phone's rule with halving (16 levels) 0.21 s and 1,519 cells, the pure share capped at 8 levels 0.41 s and 12,079 cells (§ 11.3). Done: the default in `vmd` (`cell.rs` `ATTEN_LOG2`, an absent `atten_log2`), the oracle, and the adapter (`atten` defaults to `ATTEN_DEFAULT`, always sent); `atten_log2: 0` stays available by name.
2. **`(other)` visibility. Decided (Ryan, 2026-11-14: "sg"): always returned, exactly when nonzero; the renderer may skip labelling tiny ones.** The Worker hides an `(other)` under its threshold; `vmd` returns the exact rest (Ryan: "exact `(other)` per parent") whatever its size (§ 2.2), and the adapter passes it through. Whether to label a tiny one is the renderer's, in the wiring phase. Summary statistics beside it (e.g. how much of the view is in `(other)`s) are under discussion, not built.
3. **A read grant for real-data Worker parity.** `worker_parity.py` needs to call `gcs.oa.dev` from the bench VM. Options: let it read the scan job's grant (`gcs-snapshot-site-token`, read-only) from Secret Manager there, or mint a personal agent token (`/api/token`) for it. Recommendation: a dedicated read grant for VM-mode checks (it becomes the shadow-parity job's later). **Decided (Ryan, 2026-11-14): a dedicated grant.** He minted a read-only gcs share link (30-day expiry, memo "VM mode parity checks"), stored as Secret Manager secret `disky-vm-parity-link` (project `oa-internal-450019`, labels `app=disky`, `deployment=gcs`, `component=vm-mode`). `worker_parity.py -T FILE` now takes either a Bearer token or such a `?key=` link, exchanged once (`POST /api/auth/exchange`) for its session cookie, never printed; `-n N [-D]` adds the root's N largest children (and each one's largest child) from the Worker's own root view, so no gcs path is named on its command line. The bench VM's scopes don't include Secret Manager, so the link is piped from the laptop into a `0600` file there (`gcloud secrets versions access … | gcloud compute ssh … 'umask 077; cat > ~/.disky-parity-link'`) and deleted after the run. Not run yet: that delivery was refused by this session's permission check (§ 11.2).
4. **The pack writer's memory. Decided (Ryan, 2026-11-14: "sg go"): `vm-pack` runs as its own Batch job on an n2-highmem-16 (spot, in the store's region, `component=vm-pack`), not inside `post`.** `fsb pack-slim` peaks at 117 GB on gcs (the loader holds every version row once, as the bench's did); gcs's `post` machine (e2-highmem-16, 128 GB) would have fit it with ~10 GB to spare. cw's, at ~1/8 of gcs's versions, should need ~15 GB (estimated). Done (§ 6.3): `options.vm-pack.batch` makes the step submit the job (`dt-cloud vm-pack submit`, one id per pack, labels from `$DISKY_LABELS`, the region check) and return without waiting; nothing fails the scan. Opt-in per deployment; no deployment's profile is changed here. A later lever: the loader streaming levels to disk, which would let the writer back onto a smaller machine.
5. **cw's pack on a GCP box.** cw's store is on CoreWeave object storage; a shared VM in GCP would pull cw's pack (~4–5 GB, estimated from its 93.2M coalesced versions, [cw-static-names]) per cw scan across clouds (egress on CoreWeave's side, ingress free), or cw's `vm-pack` job writes it there and the VM pulls it. A cw `vm-pack` job on GCP Batch would itself read cw's `path` sorts across clouds; cw's own store being smaller, the transfer is smaller than first estimated. Alternatives: a second, CoreWeave-side `vmd` for cw (same binary, its own tenant config), or a shared box placed where the larger daily transfer is cheaper. Not decided here; the multi-tenant design works either way. **Tabled (Ryan, 2026-11-18).** Where it stood: a CoreWeave-side box was the leading option ("either wfm", Ryan, 2026-11-14), and the request, once the site wiring is ready, would be 8 vCPU / 32 GB + ~50 GB disk, read access to cw's bucket, an outbound-only Cloudflare Tunnel. Why 8 / 32 and not 16 / 64: the pack is ~4–5 GB (estimated), so RAM holds two packs during a swap with room to grow; scaled from gcs, root ≈ 0.02–0.05 s and the slowest search ≈ 0.2–0.4 s on 8 vCPU (no owner axis on cw, whose owner scopes were among the slower queries; staging yes). Cores set how many viewers are served at a given latency (a query uses every core, so k simultaneous queries each take about k× as long); with cw's few viewers overlaps are rare and single-query speed dominates. Picking it back up starts with the site wiring, then that VM request.
6. **`fsb` in the job image. Decided (Ryan, 2026-11-14: "behind an arg sg").** Done (§ 6.4): `job/Dockerfile`'s `FSB` build arg, `none` by default; a deployment sets `"FSB": "build"` in its own `job/build.json`'s `build_args` (gcs and cw in their own sessions). No deployment's build config is changed here.
7. **Where the crate lives.** `bench/full-scan/` is now production code (the pack writer in the job image, the server `vmd`) beside its bench drivers and results. Proposal: when the site is wired (the server's first live use), move the crate to `vm/` (or `engine/`) at the repo root, keeping `src/`, `tests/`, `oracle/` and the `check-*` drivers there, and leave `bench/full-scan/` the bench's (its `run-*` drivers, `results/`, the summaries, `batch/`), pointing at the crate by path. Not moved now: it would touch the Dockerfile's `COPY`s, every driver's `cargo build` and the specs' paths in one go, for no behaviour change while nothing serves from it; a deployment turning `FSB` on names the paths in its `context` once (§ 6.4), and the move would rename them.

## 11. As built and measured

### 11.1 Where the code is

The engine and the server are `bench/full-scan/` (the crate graduates to its own directory when the site is wired):
- `src/cell.rs` the cell rule (`Measure::Delta`, `Cut::opens`: § 2.3); `src/delta.rs` a Δ map's totals round and window; `src/classes.rs` the class columns and slots (§ 6.1); `src/shard.rs` / `src/merge.rs` the two layers; `src/slim_scan.rs` the pass (`shard_pass`, `run_sharded`); `src/slim.rs` the slim index (+ `slice`: physical shards; `dever`: § 11.4); `src/serve.rs` + `src/bin/vmd.rs` the server; `src/series.rs` `/v1/series` (§ 4.5; its end-to-end test `tests/series.rs`).
- `fsb pack-slim`, `fsb shard`, `fsb plan -c` (the exhaustive mix plus cell-rule twins).
- `check-vmd` (+ `oracle/vmd_check.py`), `run-vmd` + `vmd_bench.py` + `vmd_summary.py` (the measurements), `vmd_client.py` (the signed client), `worker_parity.py` (§ 11.3).
- `cloud/src/dt_cloud/vm_pack.py` (`dt-cloud vm-pack build|submit|current`: `job_id`, `job_spec`, `submit`), the `vm-pack` step (`scan_steps.py`, `options.vm-pack.batch`), tests `cloud/tests/test_vm_pack.py` + `test_scan_steps.py`.
- `job/Dockerfile`'s `FSB` build arg (the `fsb-build` stage).
- `site/functions/_lib/vmAdapter.ts` (+ `.test.ts`).

### 11.2 Parity

- **Fixtures, through HTTP** (`check-vmd`, the nine interval-store generations): every query of `fsb plan -c` (the exhaustive mix and its cell-rule twins, legacy `min_ppm` included; directory-total views excluded, regexes refused with `422` as the language requires: 864 of them) asked of four tenants serving the same store: one pack, 4 logical shards, 3 and 7 physical shard packs. **14,976 answers, every tenant's equal, and every one equal to the DuckDB oracle's.** Every 5th (2,999) was also answered by the 7 physical shards one by one (`/v1/shard`) and merged by `/v1/merge`, in one round (`floor: local`) and in two (`totals`, then `{total}`): equal to the in-process answer each time.
- **After the attenuation default** (§ 10 item 1: an absent `atten_log2` is 1 in `vmd` and the oracle), `check-vmd` again: 14,976 answers, every tenant's equal and every one equal to the oracle's (`fsb plan -c` names `atten_log2` on every cell-rule query, so the mix itself is unchanged); `cargo test` 18 / 18 with the new default's test.
- **The refactored pass** (`check-slim`: the slim pack's answers against the full index's, at 1 and 4 threads and with 1-row chunks): 0 different on every fixture, with the pruning bound and the fast object path on.
- **gcs, through HTTP:** the bench's 69 object-sum queries (67 answerable; its two regexes refused) on the gcs pack and on its stand-in, against the bench's oracle-checked answers (the bench's final-code rerun, `results/2026-11-12.jsonl`'s queries; the pack holds 138 scans, those answers' scans among them): **134 / 134 equal**; at 8 logical shards 67 / 67; with both tenants queried at once 134 / 134. The synthetic x1800 tenant's 69 answerable queries: equal to its oracle-checked answers.
- **Pruned against walked:** the cell-rule mix on gcs with the `dever` bound and without (`FSB_NO_PRUNE`): 51 / 51 equal; the deep-window searches against the first build too: 12 / 12.
- **Today's Worker, fixtures:** not a usable comparison. `expected.json` (what `intervalStore.test.ts` requires of `buildView` over fixture `g1`) draws each directory from its own rolled-up row and paths only directory rows hold, while `vmd` sums object versions; the fixture's directory rows are built not to add up (`gen.py`), so 44 of its 125 object tiles and none of its 114 directory tiles have a `vmd` counterpart with the same sums. On gcs the two agree (the bench's `dirs_vs_files.py`: 27 / 27 views equal), which is what the real-data check below is for.
- **Today's Worker, real gcs requests (2026-11-14):** run from the bench VM with Ryan's dedicated read link (§ 10 item 3; exchanged by the script, deleted after), `vmd` serving gcs's pack (`2026-10-09b.g3.c001` + `2026-11-13T1734.m001`, 138 scans): `worker_parity.py -s https://gcs.oa.dev -T ~/.disky-parity-link -k VMD_KEY_BENCH -t gcs -d 2026-11-13T1734 -m 2026-10-13T1300 -n 4 -D`. `-d`/`-m` take exact scan ids (the site's `date=` / `from=`; a bare day 404s). 63 requests (the root, its 4 largest buckets, each one's largest child; 7 scopes each), 62 answered by both (one `o=owned` drill the Worker refused, 413 "query too wide"), 169,650 Worker nodes compared:

  | scope | requests | Worker p50 / max | `vmd` p50 / max | nodes | differing |
  |---|---|---|---|---|---|
  | plain | 9 | 1.31 / 2.15 s | 0.10 / 3.10 s | 43,989 | 0 |
  | `q=ckpt` | 9 | 1.38 / 4.91 s | 0.26 / 5.86 s | 6,885 | 0 |
  | `q=zarr.json` | 9 | 2.66 / 6.79 s | 0.23 / 0.94 s | 4,536 | 0 |
  | month diff | 9 | 2.23 / 5.16 s | 0.10 / 0.56 s | 6,921 | 0 |
  | `o=owned` | 8 | 2.29 / 7.02 s | 0.10 / 0.70 s | 43,571 | 11,425 |
  | `o=unowned` | 9 | 1.98 / 2.79 s | 0.13 / 0.42 s | 29,008 | 57 |
  | `cl=n` | 9 | 4.34 / 27.90 s | 0.11 / 0.97 s | 34,740 | 31,095 |

  Plain, search and diff answers are identical node for node. Both kinds of difference are the ones this spec predicts, not pack bugs:
  - **Owners:** `vmd` applied the store's attribution only; the Worker also folds the live ledger's claims. The two pools partition the same bytes on both sides (root: owned + unowned = 1,802,995,535,178,172 B on each), and the Worker's owned pool is the larger (root 705.9 TB vs 441.2 TB; `marin-us-central2/documents` 111.8 TB vs 0: a claim the attribution doesn't have). The `owner_regions` wiring (§ 2.1, built 2026-11-29) closes it; not re-measured on gcs.
  - **Classes:** bytes agree on every node; file counts don't. The Worker can't count objects per class, so it scales each row's `n_files` by the class's byte share (`classRow`, `_lib/scope.ts`); `vmd` counts each file holding a selected slice, exactly. Serving `cl=` from VM mode made those counts exact (root `cl=n`: 50,556,846 estimated vs 16,148,486 counted), a visible change to the tooltip's file counts. Since 2026-11-29 the adapter shows the index reader's count instead (`cl_objects`, § 7.2), so the two backends' tooltips and series agree; `vmd`'s exact count stays in its answer's `objects`.
  - **Latency:** `vmd`'s two slow answers are both at the root: the plain view (3.10 s, the first request after its load) and `q=ckpt` (5.86 s, a name search over the whole tree; the Worker's 4.91 s reads a prebuilt index). Every other `vmd` answer took under 1 s.


### 11.3 Measured (bench VM, 2026-11-14)

`disky-full-scan-bench`: n2-highmem-16 (8 cores × 2 threads, 125 GB), us-east1-c, spot, a 200 GB pd-balanced boot disk (196 MiB/s). gcs's store: generation `2026-10-09b.g3.c001` with the `2026-11-13T1734.m001` manifest (138 scans), read in region. Every latency is a client's wall time over HTTP to `vmd` on the same VM (signing and JSON included), 16 threads. Drivers: `run-vmd`, `vmd_bench.py`; raw lines `bench/full-scan/results/2026-11-14-vmd/` (the query files stay on the bench node: they name gcs's paths); tables from `vmd_summary.py` (`summary.md` there). The three-tenant cold start's 312 s is from its run log (its JSONL stops before the line).

**Tenants.** "Two deployments" is gcs's pack plus a second gcs-sized pack (a copy of gcs's): a worst case for a second large deployment, not cw's size. cw's store holds ~93.2M coalesced versions ([cw-static-names]; its bucket 92.8M objects, [cw adaptive-listing]), about 1/8 of gcs's, so its pack should be ~4–5 GB, near the x1800 tenant's; it isn't readable from GCP without egress, so it wasn't loaded. Plus the synthetic x1800 fleet (113M object versions, 3.8 GB pack) as a small third. All three mapped in one `vmd`.

**The pack writer** (`fsb pack-slim`, the store → the slim pack): 553 s (load 363 s, build 24 s, write 160 s to pd-balanced); peak RSS 117 GB (the loader's, as the bench's); the pack 32.37 GB (30.41 GB of columns + 1.95 GB of `dever`), 720,399,014 object versions, 244M directories, 172M names. x1800: 50 s, 3.8 GB.

**Memory.** Mapped, `vmd` holds no anonymous memory to speak of (0.3–0.8 GB after a mix: answers and buffers); its RSS is the packs' pages: 68.6 GB with both gcs-sized packs and x1800 resident (prefaulted). The VM's 125 GB leaves ~55 GB of page cache headroom; a third gcs-sized tenant would not fit hot.

**Cold start** (caches dropped, `vmd` started, every tenant prefaulted from pd-balanced, then the root's plain view):

| Tenants | Packs | Until every tenant is hot | Then the root's first answer |
|---|---:|---:|---:|
| gcs | 30.4 GB | 148 s | 94 ms |
| gcs + stand-in + x1800 | 64.6 GB | 312 s | 109 / 106 ms |

(The rate is the disk's: 196 MiB/s. On local NVMe the bench measured 10.5 s per slim pack; on a 1 TB pd-ssd 40 s.)

**gcs's object-sum mix, both large tenants loaded**, one query at a time (`two-objects-v2`: the bench's 67 answerable queries, `min_ppm` 500, 3 levels; warm median of 5 (cold) ms; every answer equal to the bench's oracle-checked one):

| Query | gcs | stand-in | bench, in-process (2026-11-13, slim, 16 vCPU, on the NVMe twin) | Rows summed | Nodes |
|---|---:|---:|---:|---:|---:|
| `root` | 91.9 (95.8) | 93.6 (106) | 107 | 720,399,014 | 290 |
| `root-depth6` | 128 (129) | 135 (133) | 404 | 720,399,014 | 939 |
| `root-month` | 91.9 (92.9) | 94.8 (93.6) | 104 | 720,399,014 | 401 |
| `bucket0` | 46.9 (49.5) | 47.6 (49.8) | 55.7 | 338,179,283 | 372 |
| `bucket3` | 19.7 (18.4) | 31.5 (25.1) | 60.4 | 83,287,054 | 353 |
| `d3-0` | 23.6 (22.6) | 22.7 (22.8) | 23.1 | 142,013,740 | 286 |
| `d6-0` | 64.3 (72.1) | 62.5 (59.6) | 48.6 | 4,184,357 | 9 |
| `diff-day-root` | 113 (114) | 114 (116) | 127 | 720,399,014 | 287 |
| `diff-month-root` | 115 (115) | 115 (115) | 116 | 720,399,014 | 425 |
| `rare0` | 918 (947) | 917 (950) | 1,018 | 228,816 matched | 3 |
| `common-zarr.json` | 948 (908) | 936 (939) | 1,081 | 71,044,981 matched | 28 |
| `and` | 1,079 (1,065) | 1,089 (1,060) | 1,245 | 230,476 matched | 14 |
| `anchor-exact` | 936 (947) | 937 (947) | 1,059 | 71,045,101 matched | 28 |
| `path-term` | 1,740 (1,746) | 1,742 (1,732) | 1,771 | 2,022,280 matched | 13 |
| `search-diff-month` | 929 (904) | 928 (937) | 1,111 | 71,045,695 matched | 44 |
| `owner-one` | 167 (167) | 167 (167) | 251 | 720,399,014 | 30 |
| `unowned` | 169 (171) | 169 (170) | 252 | 720,399,014 | 255 |
| `class-one` | 167 (167) | 168 (167) | 158 | 720,399,014 | 216 |
| `class-owner` | 246 (246) | 246 (246) | 356 | 720,399,014 | 16 |
| `staged` | 2.8 (4.1) | 2.9 (4.5) | 3.5 | 10,339 | 27 |
| `staged-search` | 110 (113) | 113 (116) | 1,261 | 255 matched | 0 |

Over all 67: gcs p50 113 ms, p90 1,048 ms, max 1,740 ms; the stand-in p50 114, p90 1,032, max 1,742. HTTP, JSON and signing add under 1 ms; the gains over the bench's in-process numbers are the pruning bound (`root-depth6`: 404 → 128 ms; a staged search 1.26 s → 0.11 s, which now walks only the staged rows' directories).

**The cell rule's windows** (`two-cells`): the site's kinds of query under a phone's rule (share 2^-15, halving per level: 16 levels), a desktop's (2^-19, 20 levels), and a pure share (2^-15, no attenuation, 8 levels). Warm median ms on gcs (the stand-in within noise), `v1` the first build (26bf4f69d), `now` with the pruning bound (`dever`, § 11.4), the fast object path and the staged skip; both builds' answers equal (51 / 51 on gcs with the bound against without it, `FSB_NO_PRUNE`):

| Query | phone (16 levels): v1 → now | desktop (20): v1 → now | pure share (8): v1 → now |
|---|---:|---:|---:|
| `root` | 1,631 → 222 | 1,804 → 493 | 980 → 449 |
| `bucket0` | 481 → 147 | 624 → 315 | 437 → 235 |
| `bucket3` | 224 → 125 | 372 → 264 | 329 → 237 |
| `d3-0` | 831 → 275 | 854 → 299 | 831 → 286 |
| `d6-0` | 148 → 139 | 252 → 243 | 147 → 141 |
| `root-month` | 1,605 → 250 | 1,805 → 477 | 992 → 427 |
| `diff-day-root` | 1,880 → 313 | 2,005 → 595 | 1,158 → 552 |
| `diff-month-root` | 1,852 → 290 | 2,077 → 583 | 1,177 → 548 |
| `rare0` | 1,720 → 2,806 | 1,772 → 2,881 | 1,399 → 1,612 |
| `common-ckpt` | 1,734 → 1,347 | 1,756 → 1,489 | 1,470 → 1,397 |
| `and` | 1,931 → 2,967 | 1,909 → 3,030 | 1,586 → 1,771 |
| `anchor-exact` | 1,977 → 1,445 | 1,967 → 1,705 | 1,512 → 1,627 |
| `search-diff-month` | 1,873 → 1,455 | 1,855 → 1,738 | 1,537 → 1,639 |
| `owner-one` | 1,400 → 505 | 1,556 → 774 | 1,257 → 971 |
| `unowned` | 1,941 → 474 | 2,028 → 736 | 1,185 → 694 |
| `class-one` | 1,415 → 410 | 1,514 → 603 | 946 → 629 |
| `staged` | 1,383 → 5 | 1,382 → 10 | 763 → 22 |

The searches in that table ran on an intermediate build; the final one, warm median of 3, gcs alone (the deep-window searches and two plain/scoped references), all three builds' answers equal (12 / 12):

| Query | v1 | final, bound on | final, `FSB_NO_PRUNE` |
|---|---:|---:|---:|
| `root@phone` | 1,632 | 209 | 1,422 |
| `root@flat8` | 978 | 408 | 802 |
| `owner-one@phone` | 1,386 | 495 | 1,572 |
| `owner-one@flat8` | 1,248 | 954 | 1,300 |
| `rare0@phone` | 1,700 | 1,940 | 1,837 |
| `rare0@flat8` | 1,415 | 1,424 | 1,350 |
| `and@phone` | 1,896 | 2,120 | 2,000 |
| `and@flat8` | 1,602 | 1,550 | 1,499 |
| `common-ckpt@phone` | 1,685 | 1,245 | 1,830 |
| `common-ckpt@flat8` | 1,452 | 1,255 | 1,372 |
| `search-diff-month@phone` | 1,858 | 1,325 | 2,040 |
| `search-diff-month@flat8` | 1,452 | 1,365 | 1,431 |

**Both large tenants at once** (`pair`: the object-sum mix on gcs and on the stand-in from two clients at the same time): p50 227 ms, p90 1.90 s, max 3.30 s on gcs (alone: 113 ms / 1.05 s / 1.74 s), the stand-in alike; the root's plain view 179 ms (92 alone), a rare term 1.68 s (0.92), an owner scope 332 ms (167). Two passes share the 16 vCPUs, so each takes about twice as long; every answer still equal to the oracle-checked one (67 + 67).

**8 logical shards** (one pack, `shards: 8`, run one after another in-process): the root's plain view 101 ms (92 as one shard), a rare term 879 ms (918), an owner scope 171 ms (167), a staged scope 4.4 ms (2.8); all 67 answers equal to the oracle-checked ones. Splitting into shards costs little: each shard's pass is the same chunks, and the merge handles a few hundred nodes.

**What it shows:**
- **Two gcs-sized tenants on one n2-highmem-16 serve at single-tenant speed** when queried one at a time: gcs and its stand-in are within noise of each other and of the bench's in-process numbers. The packs' 69 GB of pages fit the 125 GB box with room to spare, and `vmd` itself holds under 1 GB.
- **Against the targets on the gcs root** (p50 ≤ 0.5 s, max ≤ 2 s, [full-scan-serving-bench.md] "Cost model"): the object-sum mix meets both (p50 113 ms, max 1.74 s). Under the cell rule, plain views, diffs and owner / class / staged scopes stay at or under ~0.6 s at the root with a phone's or a desktop's window; searches take 1.2–2.1 s there, and a path term 1.74 s even at 3 levels.
- **The cell rule's deep windows cost what the walk costs.** A phone's rule draws nodes up to 16 levels down and a desktop's 20, so every directory in the window is walked unless something rules it out. The `dever` bound rules out a directory whose every version's bytes together can't reach its depth's threshold: plain views 4–8× faster at the root (1.63 → 0.21 s), scopes 2–3×, staged scopes 100× (only staged rows' directories are walked). It can't help a rare search much: the threshold is a share of the *matched* total, which is small, so few directories fall under it; there the final build is ~12% slower than the first (1.94 vs 1.70 s at a phone's window), common terms 26–29% faster.
- **Concurrency shares the cores**: two large tenants queried at once each run at about half speed (p50 227 ms, max 3.3 s). The box serves one heavy query at a time at full speed; queueing (or a second box) is the lever when demand overlaps.
- **Cold start is the disk's**: 148 s per 30 GB pack from 200 GB pd-balanced, 312 s for both large packs and the small one; local NVMe brings a pack to ~10 s ([full-scan-serving-bench.md]). The first answer after that is the in-RAM time.
- **The writer needs a 128 GB machine for gcs** (117 GB peak, 9 minutes).

### 11.4 The pruning bound (`dever`)

The slim index gains one column, `dever` (per directory, u64: the sum of `size` over every object version under it, whatever its scan; gcs 1.95 GB). It is an upper bound on the directory's bytes at any scan, under any owner, class, staged or search filter, so a directory with `dever < thr(depth)` can't be drawn, nor can anything under it (a node never outweighs its parent); its rows are summed flat (or, under an undecided search, by the below-window loop, which still decides each path's match). `thr(depth)` is `Cut::min_bytes` against the running total, a lower bound on the view's, so the bound only ever keeps more than it needs; the merge's cut is exact. Packs written before it have no `dever` and aren't pruned. `FSB_NO_PRUNE` turns it off, which is how the answers were compared (51 / 51 on gcs's cell mix, 12 / 12 on the deep searches, and every fixture through `check-vmd`).

Tighter bounds would prune more, at more pack bytes: the maximum over scans of the directory's live bytes (exact for plain views at any scan), or a per-directory name filter for searches ([full-scan-serving-bench.md] "Open": renumbering names by folder). Not built.

[full-scan-serving-bench.md]: full-scan-serving-bench.md
[serverless-tiers.md]: serverless-tiers.md
[static-hex-runs]: done/static-hex-runs.md
[interval-store.md]: interval-store.md
[cw adaptive-listing]: https://github.com/Open-Athena/disky/blob/cw/specs/done/adaptive-listing.md
[cw-static-names]: https://github.com/Open-Athena/disky/blob/cw/specs/cw-static-names.md
