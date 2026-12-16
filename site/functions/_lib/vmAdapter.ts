/** VM mode's Worker-side adapter (specs/vm-mode.md §7): a parsed view as `vmd`'s `/v1/view` request, its answer as
 * `/api/subtree`'s or `/api/diff`'s body, a series' `/v1/series` request and its answer as `/api/series`' points, and
 * the signatures both ways (§4.3). Pure (WebCrypto only); `vmServe.ts`
 * is the routes' side (the session's pin, the `vmd` client, the fallback; specs/vm-pilot.md step 4). */
import { descend, type Side } from './descend.js'
import type { ExtrasView } from './extras.js'
import type { QueryAst } from './queryAst.js'
import type { OwnerScope } from './scope.js'
import type { Pt, RootRow } from './series.js'
import { ATTEN_DEFAULT, type Diff, type DiffRow, matchLists, type View, type ViewNode } from './view.js'
import type { VmRegion } from './vmRegions.js'

const { ceil, log2, max, min, round } = Math

/** A generation's pins, as `vmd` echoes them (the pack's header). */
export interface VmPins {
  gen: string
  manifest: string
}

/** The cell rule (specs/vm-mode.md §2.2). */
export interface VmCell {
  share_log2?: number
  /** The exact share `[num, den]`: the page's cell over its canvas (`[minArea, w · h]`), the index reader's own rule. */
  share?: [number, number]
  atten_log2: number
  depth?: number
  floor_bytes?: number
  /** The most nodes the view draws: past it, `vmd` tightens the share (else raises the floor) a power of 2 at a time. */
  max_nodes?: number
  /** A diff's Δ map (specs/vm-mode.md §2.3): its cells by change, as the index reader's descent draws them. */
  measure?: 'delta'
}

export type VmOwners = { in: string[] } | { not_in: string[] }

export interface VmViewRequest {
  pins: VmPins
  scan?: string
  from?: string
  to?: string
  path: string
  q?: QueryAst
  owners?: VmOwners
  /** The live ledger's effective bands under the folder (specs/vm-mode.md §2.1, `vmRegions.ts`): which owner a file's
   *  bytes are under in `owners`' selection. */
  owner_regions?: VmRegion[]
  classes?: number[]
  staged?: string[]
  cell: VmCell
  deadline_ms?: number
  /** A view's: each node's `mtime` and `last_read` too (a diff's rows carry none, as the index reader's). */
  ages?: true
  /** A view's: each node's `owners`, `class_bytes` and, under a class scope, `cl_objects` too (specs/vm-mode.md §7.2). */
  breakdown?: true
}

/** `/v1/view`'s tree: `ViewNode`'s shape, a diff's with the `to` side. */
export interface VmNode {
  name: string
  kind: 'file' | 'dir'
  bytes: number
  objects: number
  bytes_to?: number
  objects_to?: number
  /** A search's match root (the folder's own, when the query matches its path). */
  matched?: true
  children?: VmNode[]
  folded?: number
  /** A Δ map's node that expands (it changed enough to hold a cell below): only these list children. */
  open?: true
  /** A view's ages (`ages`; specs/vm-mode.md §7.2): the newest write at or under the node (epoch seconds; the max over
   *  its live object versions), and its own read day (epoch days). Absent: none; never on an `(other)`. */
  mtime?: number
  last_read?: number
  /** A view's breakdowns (`breakdown`; specs/vm-mode.md §7.2), as the index reader's `display` names them: the named
   *  owners' bytes in the scope, largest first; the classes' after class 1 (class id → bytes); and under a class scope
   *  its objects as the index reader counts them there (`classRow`), which the adapter gives as its `objects`. */
  owners?: [string, number][]
  class_bytes?: Record<string, number>
  cl_objects?: number
}

export interface VmAnswer {
  v: 1
  tenant: string
  pins: VmPins
  scan?: string
  from?: string
  to?: string
  path: string
  /** The rule the tree was drawn under: the request's, or, when it drew more than `max_nodes` (`capped`), its
   *  tightened share or raised floor (and the window it kept). */
  cell: VmCell
  capped?: true
  total: { bytes: number; objects: number; bytes_to?: number; objects_to?: number }
  /** A Δ map's total `G` under a share: what the share is of (the index reader's floor is `G · minArea / (w · h)`). */
  delta_total?: number
  nodes: number
  tree: VmNode
  /** A search's lists (specs/vm-mode.md §4.2): every match root the tree draws, then the heaviest others up to the
   *  index reader's `MATCH_LIST_CAP` (heaviest first); `matches_capped` when that leaves some out. A view lists the
   *  roots holding a live object at its scan; a diff those holding one on either side (`on`: 1 `from`, 2 `to`), ranked
   *  and counted at their `to` sums where they hold one there, else their `from` ones. */
  matched?: VmRoot[]
  match_count?: { count: number; bytes: number; objects: number }
  matches_capped?: true
  /** A view's excluded paths (the outermost under a root a negative holds, live at its scan), at most 1,000 (the
   *  heaviest: `excluded_capped`). */
  excluded?: string[]
  excluded_capped?: true
  /** A search's tree was drawn inside each match root from the root's depth (specs/vm-mode.md §2.2); a `vmd` that
   *  predates the rule gives none (`VMD_NO_REBASE`). */
  q_rebased?: true
  /** `brk_ms`: the breakdowns' pass (0 when none was asked); a `vmd` that predates breakdowns and owner regions gives none. */
  timing: { pass_ms: number; merge_ms: number; brk_ms?: number; total_ms: number; rows: number; dirs: number; shards: number }
}

/** A search's match root as `vmd` lists it: its sums at the scan (a diff's `from`) and, a diff's, at `to`, with where it
 *  holds a live object (`on`). */
export interface VmRoot {
  path: string
  bytes: number
  objects: number
  bytes_to?: number
  objects_to?: number
  on?: number
}

/** `⌈log2(viewport area / cell area)⌉`: the cell's share of the viewport rounded down to a power of 2. Only a union
 *  member's window comes from it now (no deeper node clears the composite's floor); views and diffs send the exact
 *  share (`exactShare`). */
export const shareLog2 = (w: number, h: number, minArea: number): number => max(0, ceil(log2((w * h) / minArea)))

/** The cell's exact share of the canvas as integers `[num, den]` (`minArea / (w · h)`): what the index reader's
 *  threshold is (`view.ts`: `total · minArea / (w · h)`), so `vmd` draws the nodes it draws, on any canvas. A
 *  fractional `minArea` is scaled to thousandths. */
export function exactShare(w: number, h: number, minArea: number): [number, number] {
  const k = Number.isInteger(minArea) ? 1 : 1000
  return [round(minArea * k), round(w) * round(h) * k]
}

/** The per-level attenuation as a power of 2 (`atten` 1 → 0, 2 → 1, 4 → 2); anything else has no exact form. */
export function attenLog2(atten: number): number {
  const k = round(log2(atten))
  if (!(atten >= 1) || 2 ** k !== atten) throw new Error(`atten ${atten}: VM mode takes a power of 2`)
  return k
}

/** An owner pool (`o=`) or a user lens as the VM's owner selection: owned = every slice but the unnamed one. */
export function vmOwners(o: { owner?: OwnerScope; lens?: string }): VmOwners | undefined {
  if (o.lens !== undefined) return { in: [o.lens] }
  if (o.owner === undefined) return undefined
  if (o.owner === 'owned') return { not_in: [''] }
  if (o.owner === 'unowned') return { in: [''] }
  return { not_in: ['', ...o.owner.not] }
}

export interface VmViewOpts {
  pins: VmPins
  date?: string
  from?: string
  to?: string
  path: string
  query?: QueryAst
  owner?: OwnerScope
  lens?: string
  /** The owner selection itself, when the route resolved it (`vmRegions.ts` `vmOwnerScope`: a lens under its canonical
   *  id too), in place of `owner` / `lens`'s; and the ledger's regions under the folder. */
  owners?: VmOwners
  regions?: VmRegion[]
  /** Storage-class ids (any deployment's `ClassScope` fits): sent as sorted numbers. */
  classes?: ReadonlySet<string>
  staged?: string[]
  w: number
  h: number
  minArea: number
  /** The per-level attenuation (a power of 2); default the Worker's own, `ATTEN_DEFAULT` (halving: `atten_log2 = 1`,
   *  Ryan's decision, specs/vm-mode.md §10 item 1). Always sent, so the request names its policy. */
  atten?: number
  maxDepth?: number
  /** An absolute byte floor in place of the viewport's share: a union or group member's read, drawn under the
   *  composite's one threshold (`/api/subtree`'s `threshold`, as the index reader takes it). The window is then
   *  `1 + ⌈share_log2 / atten_log2⌉` (no deeper node clears a floor that is the composite's share), twice that under a
   *  name filter (a match root's insides count their levels from it: specs/vm-mode.md §2.2), unless `maxDepth`. */
  floorBytes?: number
  /** The cap on drawn nodes (`cell.max_nodes`). */
  maxNodes?: number
  /** A diff's Δ map (`cell.measure: delta`, specs/vm-mode.md §2.3): what the index reader's descent answers. Its window
   *  is `vmd`'s to find (its thresholds are shares of the change, not of the view), unless `maxDepth`. */
  delta?: boolean
  deadlineMs?: number
}

export function vmRequest(o: VmViewOpts): VmViewRequest {
  const a = attenLog2(o.atten ?? ATTEN_DEFAULT)
  const s = shareLog2(o.w, o.h, o.minArea)
  const depth = o.maxDepth ? min(64, o.maxDepth) : o.floorBytes !== undefined && a > 0 && !o.delta ? min(64, (o.query ? 2 : 1) * (1 + ceil(s / a))) : undefined
  const rest = { ...(depth ? { depth } : {}), ...(o.maxNodes ? { max_nodes: o.maxNodes } : {}), ...(o.delta ? { measure: 'delta' as const } : {}) }
  const cell: VmCell = o.floorBytes !== undefined
    ? { atten_log2: a, floor_bytes: ceil(o.floorBytes), ...rest }
    : { share: exactShare(o.w, o.h, o.minArea), atten_log2: a, ...rest }
  const owners = o.owners ?? vmOwners(o)
  return {
    pins: o.pins,
    ...(o.date ? { scan: o.date } : { from: o.from, to: o.to }),
    path: o.path.replace(/\/+$/, ''),
    ...(o.query ? { q: o.query } : {}),
    ...(owners ? { owners } : {}),
    ...(owners && o.regions?.length ? { owner_regions: o.regions } : {}),
    ...(o.classes ? { classes: [...o.classes].map(Number).sort((x, y) => x - y) } : {}),
    ...(o.staged ? { staged: o.staged } : {}),
    cell,
    ...(o.deadlineMs ? { deadline_ms: o.deadlineMs } : {}),
    ...(o.date ? { ages: true as const, breakdown: true as const } : {}),
  }
}

/** An object's children in `vmd`'s tree are only its own bytes as an `(other)` (the merge's rest under every drawn node
 *  above the window's last level): no node of the index reader's, so dropped. */
/** A node's drawn children as the index reader draws them (`view.ts` `build`): none under a file (`vmd`'s `(other)`
 *  there is the file's own bytes); none under a frontier folder all of whose children folded, a leaf cell (`vmd`'s lone
 *  `(other)` is the whole folder, which drew as `<name>/(other)` on the map); the view's own folder keeps its lone
 *  `(other)` (`folder`), as the index reader draws a flat folder of small objects. Every other rest stays, whatever
 *  its size (specs/vm-mode.md §2.2, Ryan 2026-11-14), so a node's children sum to it. */
const kidsOf = (n: VmNode, folder = false): VmNode[] => {
  if (n.kind === 'file') return []
  const kids = n.children ?? []
  return !folder && kids.length === 1 && isOther(kids[0]) ? [] : kids
}

const isOther = (n: VmNode) => n.name === '(other)' && n.folded !== undefined

/** A node's ages as the index reader's `display` names them: `mtime` when nonzero (0 is a listing's "unknown"),
 *  `last_read` when the node has one. An `(other)` takes its parent's, as the index reader's fold does (`subtract`: a
 *  max isn't subtractable). */
const ages = (n: VmNode): Pick<ViewNode, 'mtime' | 'last_read'> => ({
  ...(n.mtime ? { mtime: n.mtime } : {}),
  ...(n.last_read != null ? { last_read: n.last_read } : {}),
})

/** A node's breakdowns as the index reader's `display` gives them: `class_bytes` and `owners` where it has any. */
const breakdown = (n: VmNode): Pick<ViewNode, 'class_bytes' | 'owners'> => ({
  ...(n.class_bytes && Object.keys(n.class_bytes).length ? { class_bytes: n.class_bytes } : {}),
  ...(n.owners?.length ? { owners: n.owners } : {}),
})

/** A view's node as the index reader's: under a class scope its objects as the index reader counts them there
 *  (`cl_objects`: each owner slice's objects scaled by its bytes in the classes; an `(other)`'s, its parent's less its
 *  drawn children's). */
const viewNode = (n: VmNode, parent?: VmNode): ViewNode => ({
  name: n.name,
  kind: n.kind,
  bytes: n.bytes,
  objects: n.cl_objects ?? n.objects,
  ...ages(parent && isOther(n) ? parent : n),
  ...breakdown(n),
  ...(kidsOf(n, !parent).length ? { children: kidsOf(n, !parent).map(c => viewNode(c, n)) } : {}),
  ...(n.folded !== undefined ? { folded: n.folded } : {}),
  ...(n.matched ? { matched: true as const } : {}),
})

/** Each drawn node's `provenance` as the index reader gives it (`view.ts` `buildView`): its top owner's (the first of
 *  its `owners`, largest first, holding a byte: the index reader's first strictly largest, its owners sorted stably)
 *  deepest attributing prefix at or above it, from the scan's attribution (`extras.ts` `extrasFor`, which the route
 *  reads as the index reader does); an `(other)` none. `vmd` carries no provenance: the Worker hydrates it from the
 *  owners a node carries. In place; how many nodes got one. */
export function hydrateProvenance(tree: ViewNode, path: string, ex: ExtrasView): number {
  let n = 0
  const walk = (node: ViewNode, p: string) => {
    const top = node.owners?.[0]
    const pv = top && top[1] > 0 ? ex.provenance(p, top[0]) : null
    if (pv) {
      node.provenance = pv
      n++
    }
    for (const c of node.children ?? []) if (!isOtherNode(c)) walk(c, p ? `${p}/${c.name}` : c.name)
  }
  walk(tree, path)
  return n
}

const isOtherNode = (n: ViewNode) => n.name === '(other)' && n.folded !== undefined

/** Whether any node of a tree carries owners (what `hydrateProvenance` needs before the route reads the attribution). */
export const carriesOwners = (n: ViewNode): boolean => !!n.owners?.length || (n.children ?? []).some(carriesOwners)

/** The byte threshold a drawn child of the folder clears (what `/api/subtree`'s `threshold` reports), under the rule
 *  the answer was drawn by (`a.cell`: a capped answer's tightened one). A Δ map's (`/api/diff`'s, as the descent's
 *  floor): its share of the map's total `G`, below the folder's children. */
export const vmThreshold = (a: VmAnswer): number => {
  const t = a.cell.measure === 'delta' ? a.delta_total ?? 0 : max(a.total.bytes, a.total.bytes_to ?? 0)
  const share = a.cell.share ? a.cell.share[0] / a.cell.share[1] : a.cell.share_log2 === undefined ? 0 : 2 ** -a.cell.share_log2
  return max(a.cell.floor_bytes ?? 0, t * share)
}

/** `/api/subtree`'s body from a view's answer (`rootLabel`: the deployment's `ROOT_LABEL`, the root's name). A name
 *  filter's (`query`: `q=` and its `QueryAst`) carries the index reader's match fields (`vmViewMatches`); one whose
 *  matches hold no byte is the index reader's empty view (no tree under the folder, threshold 0). */
export function subtreeBody(a: VmAnswer, o: { date: string; w: number; h: number; minArea: number; atten?: number; rootLabel: string; query?: { q: string; ast: QueryAst } }) {
  const drawn = viewNode(a.tree)
  if (a.path === '') drawn.name = o.rootLabel
  const empty = !!o.query && a.total.bytes <= 0
  const tree: ViewNode = empty ? { name: drawn.name, kind: 'dir', bytes: 0, objects: 0 } : drawn
  return {
    date: o.date,
    path: a.path,
    w: o.w,
    h: o.h,
    minArea: o.minArea,
    atten: o.atten ?? ATTEN_DEFAULT,
    tier: 'vm',
    index: `vm:${a.pins.gen}/${a.pins.manifest}`,
    threshold: empty ? 0 : round(vmThreshold(a)),
    nodes: empty ? 0 : a.nodes,
    truncated: false,
    ...(o.query ? { q: o.query.q, ...vmViewMatches(a, o.query.ast) } : {}),
    tree,
  }
}

/** The drawn nodes `vmd` marks as match roots, by path: the index reader's `kept` roots (the folder, its own root when
 *  the query matches its path, isn't among them). */
function drawnRoots(a: VmAnswer): Map<string, true> {
  const out = new Map<string, true>()
  const walk = (n: VmNode, p: string) => {
    for (const c of n.children ?? []) {
      if (c.name === '(other)' && c.folded !== undefined) continue
      const cp = p ? `${p}/${c.name}` : c.name
      if (c.matched) out.set(cp, true)
      walk(c, cp)
    }
  }
  walk(a.tree, a.path)
  return out
}

/** `{ path, b, o }`s heaviest first, ties by path: the index reader's ranking of match roots. */
const heaviest = (rs: { path: string; b: number; o: number }[]) => rs.sort((x, y) => y.b - x.b || (x.path < y.path ? -1 : x.path > y.path ? 1 : 0))

/** A filtered view's match fields as the index reader's body carries them (`view.ts` `buildView`): `matchLists` over
 *  `vmd`'s roots (the drawn ones always, then the heaviest others), `excluded` when the negatives exclude any. Its two
 *  answers without lists, mirrored: matches holding no byte (an empty view: `matches` and `matched` empty), and the
 *  folder as the one root of a query with no negatives (it draws the plain view, listing the folder in `matches` alone). */
export function vmViewMatches(a: VmAnswer, ast: QueryAst): Pick<View, 'matches' | 'matched' | 'matchCount' | 'matchesCapped' | 'excluded'> {
  if (a.total.bytes <= 0) return { matches: [], matched: [] }
  const roots = a.matched ?? []
  if (!ast.neg.length && roots.length === 1 && roots[0].path === a.path && a.match_count?.count === 1) return { matches: [a.path], matched: [] }
  const c = a.match_count
  return {
    ...matchLists(heaviest(roots.map(r => ({ path: r.path, b: r.bytes, o: r.objects }))), drawnRoots(a), c ? { n: c.count, b: c.bytes, o: c.objects } : undefined),
    ...(a.excluded?.length ? { excluded: [...a.excluded].sort() } : {}),
  }
}

/** A filtered diff's match fields as the index reader's body carries them (`view.ts` `buildDiff`): the union of both
 *  scans' roots, each at its `to` sums where it holds a live object there, else its `from` ones, cut as `matchLists`
 *  cuts a view's and listed by path. A side whose matches hold no byte is no side to the index reader (its read is
 *  empty): its roots aren't listed, and only a single literal's count (`foldPhase1`'s, over both scans' roots) still
 *  holds them. */
export function vmDiffMatches(a: VmAnswer, ast: QueryAst): Pick<Diff, 'matched' | 'matchCount' | 'matchesCapped'> {
  const sides = (a.total.bytes > 0 ? 1 : 0) | ((a.total.bytes_to ?? 0) > 0 ? 2 : 0)
  if (!sides) return { matched: [] }
  const listed = (a.matched ?? []).flatMap(r => {
    const on = (r.on ?? 0) & sides
    if (!on) return []
    return [on & 2 ? { path: r.path, b: r.bytes_to ?? 0, o: r.objects_to ?? 0 } : { path: r.path, b: r.bytes, o: r.objects }]
  })
  const single = !ast.neg.length && ast.alts.length === 1 && ast.alts[0].length === 1
  const c = a.match_count
  const total = c && (single || a.matches_capped) ? { n: c.count, b: c.bytes, o: c.objects } : undefined
  const { matched, matchCount, matchesCapped } = matchLists(heaviest(listed), drawnRoots(a), total)
  return { matched: matched!.sort((x, y) => (x.path < y.path ? -1 : 1)), matchCount: matchCount!, ...(matchesCapped ? { matchesCapped } : {}) }
}

const status = (r: Pick<DiffRow, 'bytes_before' | 'bytes_after' | 'objects_before' | 'objects_after'>): DiffRow['status'] =>
  r.objects_before === 0 && r.bytes_before === 0 ? 'added'
  : r.objects_after === 0 && r.bytes_after === 0 ? 'removed'
  : r.bytes_before !== r.bytes_after || r.objects_before !== r.objects_after ? 'changed'
  : 'unchanged'

/** `/api/diff`'s rows and totals from a diff's answer: every node (pre-order), its path relative to the folder, an
 *  `(other)` under its parent's path; `expanded` where rows of its children are kept. A subtree with no change in it is
 *  its top node alone, unexpanded, as the index reader's walk leaves it: `vmd` draws by max(before, after), so it sends
 *  every unchanged node its cell rule passes, and `capDiffRows` keeps each expanded one, its whole drawn subtree (40,763
 *  rows for a folder of r2's that hadn't changed). An unexpanded unchanged row is filler: `capDiffRows` counts it as
 *  drawn (out of its parent's `(other)`) and leaves it out of the answer. */
export function diffBody(a: VmAnswer): { rows: DiffRow[]; bytes_before: number; bytes_after: number; objects_before: number; objects_after: number } {
  /** `n`'s children's rows, and whether any node below `n` changed. */
  const walk = (n: VmNode, rel: string, depth: number): { rows: DiffRow[]; changed: boolean } => {
    const rows: DiffRow[] = []
    let changed = false
    for (const c of kidsOf(n)) {
      const p = rel ? `${rel}/${c.name}` : c.name
      const sides = { bytes_before: c.bytes, bytes_after: c.bytes_to ?? 0, objects_before: c.objects, objects_after: c.objects_to ?? 0 }
      const st = status(sides)
      const below = walk(c, p, depth + 1)
      const row: DiffRow = { path: p, depth: depth + 1, kind: c.kind, status: st, ...sides }
      if (st === 'unchanged' && !below.changed) {
        rows.push(row)
        continue
      }
      changed = true
      rows.push(below.rows.length ? { ...row, expanded: true } : row, ...below.rows)
    }
    return { rows, changed }
  }
  const { rows } = walk(a.tree, '', 0)
  return { rows, bytes_before: a.total.bytes, bytes_after: a.total.bytes_to ?? 0, objects_before: a.total.objects, objects_after: a.total.objects_to ?? 0 }
}

/** `/v1/series`'s request (specs/vm-mode.md §4.5): a path's bytes and objects at each of `scans`, in that order; with
 *  `roots`, each top-level child's too (the store root's only). `q`: only the objects a name filter holds on; `paths`:
 *  a filter's match roots, each summed whole (not with `q` or `roots`). `owners` (with `owner_regions`): an owner
 *  scope, as a view's (not with `roots`). */
export interface VmSeriesRequest {
  pins: VmPins
  path: string
  scans: string[]
  roots?: true
  q?: QueryAst
  paths?: string[]
  /** A class scope (class ids, sorted): the path's (or each of `paths`') bytes in them, and its objects as the index
   *  reader counts them there. Never with `q` (a filter's class-scoped series is its match roots') or `roots`. */
  classes?: number[]
  /** An owner scope: the owners it keeps, and the live ledger's bands (`vmRegions.ts`), as a view's (§2.1). */
  owners?: VmOwners
  owner_regions?: VmRegion[]
  deadline_ms?: number
}

/** `/v1/series`'s answer: per asked scan (each array aligned with `scans`), the path's bytes and objects (every
 *  object version under it live at the scan, or each one a name filter holds on), and each top-level child's holding
 *  one at any of them. `folder_objects`: a filter's that holds on the path itself (the folder is its one match root),
 *  the folder's objects whatever it holds on. `q` / `paths`: the request's, echoed. */
export interface VmSeries {
  v: 1
  tenant: string
  pins: VmPins
  path: string
  scans: string[]
  bytes: number[]
  objects: number[]
  /** A class scope's: the objects as the index reader counts them in it (`classRow`). A class or owner scope's: the live
   *  files of any class and owner (the path is in the scan where nonzero). */
  cl_objects?: number[]
  live?: number[]
  roots?: { name: string; bytes: number[]; objects: number[] }[]
  folder_objects?: number[]
  /** The request's scope, echoed (a `vmd` that predates it echoes none). */
  q?: QueryAst
  paths?: string[]
  owners?: VmOwners
  timing: { pass_ms: number; total_ms: number; rows: number; shards: number }
}

export const vmSeriesRequest = (o: { pins: VmPins; path: string; scans: readonly string[]; roots?: boolean; query?: QueryAst; paths?: readonly string[]; classes?: ReadonlySet<string>; owners?: VmOwners; regions?: readonly VmRegion[]; deadlineMs?: number }): VmSeriesRequest => ({
  pins: o.pins,
  path: o.path.replace(/\/+$/, ''),
  scans: [...o.scans],
  ...(o.roots ? { roots: true as const } : {}),
  ...(o.query ? { q: o.query } : {}),
  ...(o.paths?.length ? { paths: [...o.paths] } : {}),
  ...(o.classes ? { classes: [...o.classes].map(Number).sort((x, y) => x - y) } : {}),
  ...(o.owners ? { owners: o.owners, ...(o.regions?.length ? { owner_regions: [...o.regions] } : {}) } : {}),
  ...(o.deadlineMs ? { deadline_ms: o.deadlineMs } : {}),
})

/** `/api/series`' points from a series' answer, as the index reader reads them (`readRootAgg`, `readRootRows`): a scan
 *  where the path (or every one of `paths=`) holds no object has no point (none is in that scan). With `split`
 *  (`split=roots`, the store root's), every scan has one, the sum of its roots, and its roots are those holding an
 *  object then. A name filter's (`filtered`: the request's `q`), as the static name index answers it: a point at every
 *  scan, its match roots' totals less what its negatives exclude (0 where none is live); but where the query holds on
 *  the folder itself (`folder_objects`), the folder's own point less those, so a scan without the folder has none. A
 *  class scope's or an owner pool's (`live`, the path's or each of `paths=`'): a point wherever one holds a file of any
 *  class and owner, its objects (a class scope's: `cl_objects`) counted as the index reader counts them there. A user
 *  lens's (`lens`): a point at every scan, as the index reader reads the lens's rows of the path (none where it holds
 *  nothing, a point of 0). */
export function seriesPoints(a: VmSeries, split: boolean, filtered = false, lens = false): { points: Pt[]; roots: Map<string, RootRow[]> } {
  const points: Pt[] = []
  const roots = new Map<string, RootRow[]>()
  a.scans.forEach((date, i) => {
    if (split) roots.set(date, (a.roots ?? []).filter(r => r.objects[i] > 0).map(r => ({ path: r.name, b: r.bytes[i], o: r.objects[i] })))
    const held = lens || (filtered ? !a.folder_objects || a.folder_objects[i] > 0 : a.live ? a.live[i] > 0 : a.objects[i] > 0)
    if (split || held) points.push({ date, b: a.bytes[i], o: a.cl_objects ? a.cl_objects[i] : a.objects[i] })
  })
  return { points, roots }
}

/** A name summary's bucket totals per scan (`staticNames.ts` `Totals`, keyed by scan id) from a series' answer at the
 *  root by bucket (`roots`) under its literal: each bucket's bytes and objects where it holds a match. */
export function nameTotals(a: VmSeries): Record<string, Record<string, [bigint, bigint]>> {
  return Object.fromEntries(a.scans.map((date, i) => [
    date,
    Object.fromEntries((a.roots ?? []).filter(r => r.objects[i] > 0).map(r => [r.name, [BigInt(r.bytes[i]), BigInt(r.objects[i])] as [bigint, bigint]])),
  ]))
}

/** A Δ map's rows (`cell.measure: delta`, specs/vm-mode.md §2.3), as the index reader's descent draws them: its
 *  best-first rounds (`descend`) over `vmd`'s tree, each round's children a taken node's drawn ones, a child expanding
 *  where `vmd` marked it `open`; so the stop at `top` changed leaves, and what it leaves unexpanded (`skipped`), are the
 *  descent's. `depth`: the request's cap on levels below the folder. */
export async function deltaRows(a: VmAnswer, o: { top: number; depth?: number }): Promise<{ rows: DiffRow[]; expansions: number; skipped: number }> {
  const join = (p: string, name: string) => (p ? `${p}/${name}` : name)
  const byPath = new Map<string, VmNode>()
  const index = (n: VmNode, p: string) => {
    byPath.set(p, n)
    for (const c of n.children ?? []) if (!isOther(c)) index(c, join(p, c.name))
  }
  index(a.tree, a.path)
  // A side with nothing on it is absent; the folder's, as the descent reads it, with no bytes.
  const sideOf = (bytes: number, objects: number, kind: 'file' | 'dir'): Side => (bytes || objects ? { b: bytes, o: objects, kind } : null)
  const ra = a.total.bytes ? sideOf(a.total.bytes, a.total.objects, 'dir') : null
  const rb = a.total.bytes_to ? sideOf(a.total.bytes_to, a.total.objects_to ?? 0, 'dir') : null
  return descend({
    path: a.path,
    dP: a.path === '' ? 0 : a.path.split('/').length,
    ra,
    rb,
    top: o.top,
    ...(o.depth != null ? { depth: o.depth } : {}),
    level: async take => {
      const out = new Map<string, { a: Side; b: Side }>()
      for (const it of take) {
        for (const c of byPath.get(it.p)?.children ?? []) {
          if (!isOther(c)) out.set(join(it.p, c.name), { a: sideOf(c.bytes, c.objects, c.kind), b: sideOf(c.bytes_to ?? 0, c.objects_to ?? 0, c.kind) })
        }
      }
      return out
    },
    expands: c => byPath.get(c.p)?.open === true,
  })
}

const enc = new TextEncoder()
const hex = (b: ArrayBuffer): string => [...new Uint8Array(b)].map(x => x.toString(16).padStart(2, '0')).join('')
export const sha256Hex = async (body: string): Promise<string> => hex(await crypto.subtle.digest('SHA-256', enc.encode(body)))
const hmac = async (key: string, s: string): Promise<string> => {
  const k = await crypto.subtle.importKey('raw', enc.encode(key), { name: 'HMAC', hash: 'SHA-256' }, false, ['sign'])
  return hex(await crypto.subtle.sign('HMAC', k, enc.encode(s)))
}

/** The request's headers (specs/vm-mode.md §4.3): the tenant, the time, the HMAC over method, path, tenant, time and
 *  the body's SHA-256. */
export async function signRequest(key: string, tenant: string, method: string, path: string, body: string, ts = Math.floor(Date.now() / 1000)): Promise<Record<string, string>> {
  const t = String(ts)
  return { 'x-disky-tenant': tenant, 'x-disky-ts': t, 'x-disky-sig': await hmac(key, `v1\n${method}\n${path}\n${tenant}\n${t}\n${await sha256Hex(body)}`) }
}

/** A reply's signature as `vmd` writes it (tests' fake `vmd`). */
export const signResponse = async (key: string, tenant: string, ts: string, body: string): Promise<string> =>
  hmac(key, `v1-resp\n${tenant}\n${ts}\n${await sha256Hex(body)}`)

/** Whether a reply's signature is the server's: over the tenant, the request's time and the reply's body. */
export async function checkResponse(key: string, tenant: string, ts: string, body: string, sig: string | null): Promise<boolean> {
  if (!sig) return false
  const want = await signResponse(key, tenant, ts, body)
  if (want.length !== sig.length) return false
  let d = 0
  for (let i = 0; i < want.length; i++) d |= want.charCodeAt(i) ^ sig.charCodeAt(i)
  return d === 0
}

/** The answer's pins equal the request's (the Worker caches only then, specs/serverless-tiers.md §5.1). */
export const pinsMatch = (a: VmPins, b: VmPins): boolean => a.gen === b.gen && a.manifest === b.manifest
