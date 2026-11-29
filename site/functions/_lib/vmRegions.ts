/** The live ownership ledger as VM mode's owner regions (specs/vm-mode.md §2.1): `vmd` applies the scan's attribution,
 * and an owner scope (a user lens, an owner pool) is the index reader's only with the ledger's assignments on top
 * (`owners.ts`). The Worker folds the ledger into its effective bands and sends those under the view's folder as
 * `owner_regions: [{prefix, owner}]`; `vmd` counts a file under a band wholly as the band's owner's, under a release
 * (`owner: null`) or under none as its own slices (`bench/full-scan/src/brk.rs` `regions`).
 *
 * - **Bands** (`effectiveBands`): each live assignment's path (`ownerBands.ts` `idxKey`; a folder's or an object's) with
 *   the owner of the newest assignment on its ancestor-or-self chain (`newer`: recency beats specificity, as the index
 *   reader's fold, `owners.ts` `ledgerFold`, takes it), canonical (`canonId`), or null for a release.
 * - **A view's regions** (`viewRegions`): the bands strictly under the folder and the deepest at or above it (its rows'
 *   band where nothing nested says otherwise), in path order, less each band whose owner is its nearest kept enclosing
 *   band's (none: a release's), which repeats what is already so. Every row `vmd` reads of the view is then under the
 *   innermost of them that holds it, as under the ledger.
 * - **A request's scope** (`vmOwnerScope`): what the index reader folds for it (`view.ts` `ownerLensFor`,
 *   `poolLensFor`): no ledger on the deployment (`hasLedger`) or no assignment, no regions; a `by=` keeps only the
 *   assignments that assigner made, under a lens (a pool ignores it, as the index reader's does). */
import type { Env } from './auth.js'
import { canonId, loadRegistry } from './identity.js'
import { hasLedger, loadLedger } from './ledger.js'
import { foldLatest, idxKey, newer, type OwnerRow } from './ownerBands.js'
import type { OwnerScope } from './scope.js'
import { assignerMap } from './view.js'
import type { VmOwners } from './vmAdapter.js'

/** One of `vmd`'s owner regions: the rows at or under `prefix` are wholly `owner`'s (null: their own slices). */
export interface VmRegion {
  prefix: string
  owner: string | null
}

const parentOf = (p: string): string => {
  const cut = p.lastIndexOf('/')
  return cut === -1 ? '' : p.slice(0, cut)
}

/** `p` at or under `q` (`''`: the root, over everything). */
const under = (p: string, q: string): boolean => q === '' || p === q || p.startsWith(`${q}/`)

/** Paths in tree order: segment by segment (code units), so a folder precedes what's under it. */
export const segCmp = (a: string, b: string): number => {
  const [x, y] = [a.split('/'), b.split('/')]
  for (let i = 0; i < Math.min(x.length, y.length); i++) if (x[i] !== y[i]) return x[i] < y[i] ? -1 : 1
  return x.length - y.length
}

/** The ledger's effective bands (`rows`: its live rows, the latest per prefix, `foldLatest`): each assigned path with
 *  its chain's newest assignment's owner (`canon`: the owner's canonical id), in tree order. Two rows at one path (a
 *  folder's and an object's, the GCS corner `ownerBands.ts` describes) are one band, the newer's. */
export function effectiveBands(rows: Iterable<OwnerRow>, canon: (who: string) => string = w => w): VmRegion[] {
  const at = new Map<string, OwnerRow>()
  for (const r of rows) {
    const p = idxKey(r.prefix).path
    const cur = at.get(p)
    if (!cur || newer(r, cur)) at.set(p, r)
  }
  const out: VmRegion[] = []
  for (const p of at.keys()) {
    let win: OwnerRow | null = null
    for (let q = p; ; q = parentOf(q)) {
      const c = at.get(q)
      if (c && (!win || newer(c, win))) win = c
      if (q === '') break
    }
    out.push({ prefix: p, owner: win!.owner == null ? null : canon(win!.owner) })
  }
  return out.sort((a, b) => segCmp(a.prefix, b.prefix))
}

/** The regions a view of `path` asks `vmd` with (the module doc). */
export function viewRegions(bands: readonly VmRegion[], path: string): VmRegion[] {
  const sorted = [...bands].sort((a, b) => segCmp(a.prefix, b.prefix))
  let cover: VmRegion | undefined
  for (const b of sorted) if (under(path, b.prefix) && (!cover || b.prefix.length > cover.prefix.length)) cover = b
  const inside = sorted.filter(b => b.prefix !== path && under(b.prefix, path))
  const st: VmRegion[] = []
  const out: VmRegion[] = []
  for (const b of [...(cover ? [cover] : []), ...inside]) {
    while (st.length && !under(b.prefix, st[st.length - 1].prefix)) st.pop()
    const enclosing = st.length ? st[st.length - 1].owner : null
    st.push(b)
    if (b.owner !== enclosing) out.push({ prefix: b.prefix, owner: b.owner })
  }
  return out
}

/** A request's owner scope as `vmd` takes it: the selection (`in` / `not_in` over owners: a lens its user, under the
 *  user's canonical id too, which regions name; the pools as `vmOwners`) and the ledger's regions under the view's
 *  folder (none without a ledger or an assignment). Undefined without a lens or a pool. */
export async function vmOwnerScope(env: Env, o: { path: string; lens?: string; owner?: OwnerScope; by?: string }): Promise<{ owners: VmOwners; regions?: VmRegion[] } | undefined> {
  if (o.lens === undefined && o.owner === undefined) return undefined
  const ledger = await hasLedger(env)
  const reg = ledger ? await loadRegistry(env) : {}
  const canon = (w: string) => canonId(w, reg)
  const owners: VmOwners = o.lens !== undefined
    ? { in: [...new Set([o.lens, canon(o.lens)])] }
    : o.owner === 'owned' ? { not_in: [''] }
    : o.owner === 'unowned' ? { in: [''] }
    : { not_in: [...new Set(['', ...o.owner!.not, ...o.owner!.not.map(canon)])] }
  if (!ledger) return { owners }
  let rows = [...foldLatest((await loadLedger(env)).ownerRows).values()]
  if (o.lens !== undefined && o.by) {
    const emap = await assignerMap(env)
    rows = rows.filter(c => c.who != null && (emap.get(c.who.toLowerCase()) ?? c.who) === o.by)
  }
  const regions = viewRegions(effectiveBands(rows, canon), o.path.replace(/\/+$/, ''))
  return { owners, ...(regions.length ? { regions } : {}) }
}
