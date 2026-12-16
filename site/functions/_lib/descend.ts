/** The Δ map's best-first descent (specs/diff-from-changes.md revision 3), shared by its two readers: the index
 *  reader's lazy descent (`diffDescent.ts`, each round's children read from the interval store) and VM mode's adapter
 *  (`vmAdapter.ts`, each round's children read off `vmd`'s tree, specs/vm-mode.md §2.3). Pure: a reader brings each
 *  round's children and the rule that says which of them expand; this decides the order, when to stop and what is
 *  drawn, so both readers draw the same rows from the same children. */
import type { DiffRow } from './view.js'

/** A path's bytes and objects at one scan (null: absent there). */
export type Side = { b: number; o: number; kind: 'file' | 'dir'; vf?: number; vt?: number } | null

/** A path on the descent's frontier: its depth (absolute), kind and both sides. */
export type Item = { p: string; d: number; k: 'file' | 'dir'; a: Side; b: Side }

/** Directories one round expands at most (largest |Δ| first). */
export const ROUND_PARENTS = 64

/** |Δ bytes| of two sides. */
export const dlt = (a: Side, b: Side): number => Math.abs((b?.b ?? 0) - (a?.b ?? 0))

/** Both sides present, with the same bytes and objects. */
export const same = (a: Side, b: Side): boolean => !!(a && b && Math.round(a.b) === Math.round(b.b) && Math.round(a.o) === Math.round(b.o))

export const parentOf = (p: string): string => {
  const i = p.lastIndexOf('/')
  return i < 0 ? '' : p.slice(0, i)
}

export interface DescendOpts {
  /** The folder P, its depth and its two sides (a side with no bytes is absent). */
  path: string
  dP: number
  ra: Side
  rb: Side
  /** The changed leaves drawn past which no further round runs. */
  top: number
  /** Expand at most this many levels below P. */
  depth?: number
  /** One round (`round`: 1, 2, …): the children of each of `take` drawn on either side, by path, both sides each. */
  level: (take: Item[], round: number) => Promise<Map<string, { a: Side; b: Side }>>
  /** Whether a drawn child directory expands (its sides as its parent holds them), asked after its round's `level`. */
  expands: (c: Item) => boolean
}

/** Best first: each round expands the frontier's largest |Δ| first (at most `ROUND_PARENTS`), until the changed rows
 *  drawn would fill `top` (the client draws no more) or nothing left can expand. What is left on the frontier is drawn as
 *  a leaf (its bytes counted; the tail's `(other)` keeps every parent exact); `skipped` counts those the stop left (not
 *  the depth cap's). A taken directory with no drawn children is drawn unexpanded. */
export async function descend(o: DescendOpts): Promise<{ rows: DiffRow[]; expansions: number; skipped: number }> {
  const { path, dP } = o
  const rows: DiffRow[] = []
  let expansions = 0
  let round = 0
  const rel = (p: string) => (path === '' ? p : p.slice(path.length + 1))
  const status = (a: Side, b: Side): DiffRow['status'] =>
    !a ? 'added' : !b ? 'removed' : Math.round(a.b) !== Math.round(b.b) || Math.round(a.o) !== Math.round(b.o) ? 'changed' : 'unchanged'
  const emit = (p: string, d: number, k1: 'file' | 'dir', a: Side, b: Side, x: boolean) => rows.push({
    path: p, depth: d, kind: k1, status: status(a, b), bytes_before: Math.round(a?.b ?? 0), bytes_after: Math.round(b?.b ?? 0), objects_before: Math.round(a?.o ?? 0), objects_after: Math.round(b?.o ?? 0),
    ...(x ? { expanded: true as const } : {}),
  })
  let frontier: Item[] = (o.ra || o.rb) && !same(o.ra, o.rb) ? [{ p: path, d: dP, k: 'dir', a: o.ra, b: o.rb }] : []
  let drawnChanged = 0
  const expandable = (it: Item) => o.depth == null || it.d - dP < o.depth
  while (frontier.length && drawnChanged < o.top) {
    frontier.sort((x, y) => dlt(y.a, y.b) - dlt(x.a, x.b) || (x.p < y.p ? -1 : 1))
    const take = frontier.filter(expandable).slice(0, ROUND_PARENTS)
    if (!take.length) break
    const out = await o.level(take, ++round)
    const kids = new Map<string, string[]>()
    for (const p of [...out.keys()].sort()) {
      const q = parentOf(p)
      const l = kids.get(q)
      if (l) l.push(p)
      else kids.set(q, [p])
    }
    const taken = new Set(take.map(it => it.p))
    const next: Item[] = frontier.filter(it => !taken.has(it.p))
    for (const it of take) {
      const names = kids.get(it.p) ?? []
      if (it.p !== path) emit(rel(it.p), it.d - dP, it.k, it.a, it.b, !!names.length)
      if (!names.length) continue
      expansions++
      for (const cp of names) {
        const c = out.get(cp)!
        // A side the parent is absent on holds none of its children.
        const a = it.a ? c.a : null, b = it.b ? c.b : null
        const kind = b?.kind ?? a?.kind ?? 'dir'
        const child: Item = { p: cp, d: it.d + 1, k: kind, a, b }
        if (kind === 'dir' && o.expands(child)) next.push(child)
        else {
          emit(rel(cp), child.d - dP, kind, a, b, false)
          if (!same(a, b)) drawnChanged++
        }
      }
    }
    frontier = next
  }
  // The frontier left (the stop, the depth cap): drawn as leaves. Those the stop left (not the cap) are counted: the
  // answer is cut, not complete.
  const skipped = frontier.filter(expandable).length
  for (const it of frontier) if (it.p !== path) emit(rel(it.p), it.d - dP, it.k, it.a, it.b, false)
  return { rows, expansions, skipped }
}
