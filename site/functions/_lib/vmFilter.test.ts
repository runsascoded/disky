import { beforeAll, describe, expect, it } from 'vitest'
import type { Env } from './auth'
import { openIndex, readRows, type Row } from './index'
import { compileQuery } from './pathQuery'
import type { QueryAst } from './queryAst'
import { parseAst, plain } from './querySyntax'
import { termInPath } from './staticAnchors'
import { type HitSource, injectedStores } from './staticFilter'
import { type Hit, scanAt } from './staticNames'
import { sqliteD1 } from './testD1'
import { fixtureR2, readJson } from './testStore'
import { buildDiff, buildView, type Diff, type DiffRow, FILTER_SUBDIV_AREA, FILTER_SUBDIV_LEVELS, tileBudget, type View, type ViewNode } from './view'
import { subtreeBody, type VmAnswer } from './vmAdapter'
import { vmDiffBody } from './vmServe'

// VM mode's name filter (`q=`, specs/vm-mode.md §4.2) against the index reader's, on the interval-store fixtures `g2`
// and `g7` (`fixtures/iv/`): `vmd`'s answers to the cases pinned in `fixtures/vm-filter/answers.json` (written by
// `bench/full-scan/tests/filter.rs`, which holds `vmd` to them over every shard layout and its roots to a brute force
// over the store's objects), through the adapter (`subtreeBody`, `vmDiffBody`), against the index reader's for the same
// requests on an indexed-only deployment (`FILTER_INDEXED_ONLY`, path terms on) whose static name index is a brute force
// over the same store (each literal's first hits on every scan, `HitSource`). Canvases whose cell is an exact power of 2
// of the view (`minArea / (w · h) = 2^-share_log2`), so both draw against the same threshold; a view of the folder also
// as a union member reads it (its floor twin: `floor_bytes`, the index reader's `threshold`).
//
// Equal, every case: the match fields (`q`, `matches`, `matched`, `matchCount`, `matchesCapped`, `excluded`; no
// `partial` / `approximate`), `threshold`, `truncated`, a diff's totals; the tree's root; every node both draw (bytes,
// objects, `matched`; `kind` but below), among them those deep in a match root at a level only the rule attenuated from
// the root's depth clears (both rebase there: the index reader's `rebasedThreshold`, `vmd`'s cell rule under a name
// filter, specs/vm-mode.md §2.2), counted as `rebased`. The trees differ only where the index reader's filter view draws
// by rules of its own (view.ts `readView`'s phase 2), each difference asserted to be one of these and counted:
// - `undivided`: `vmd` draws inside a match root by its cell rule; the index reader subdivides only a drawn root holding
//   more than one object, of at least `FILTER_SUBDIV_AREA` px² (one of the `REGION_READS` heaviest), to
//   `FILTER_SUBDIV_LEVELS` below it: any other is one tile.
// - `folded`: past the canvas's tile budget (`tileBudget`) the index reader folds the lightest nodes into `(other)`;
//   `vmd`'s cap is `VMD.maxNodes`.
// - `kind`: a match root's kind comes from a lookup of its own row for the `ROOT_DETAILS` heaviest roots only; the rest
//   read as folders. `vmd` knows every node's.
// - `other`: `vmd` draws every nonzero rest as an `(other)` (specs/vm-mode.md §2.2, §10 item 2); the index reader only one
//   it can draw.

let db: D1Database
const parentOf = (p: string) => (p.includes('/') ? p.slice(0, p.lastIndexOf('/')) : '')
const depthOf = (p: string) => (p === '' ? 0 : p.split('/').length)
const plainEnv = (gen: string): Env => ({ DB: db, ROOT_LABEL: 'all buckets', PATH_STORE: 'intervals', INTERVAL_STORE_GEN: gen, INDEX_R2: fixtureR2('iv'), FILTER_INDEXED_ONLY: '1', SEARCH_PATH_TERMS: '1' }) as Env
const envs = new Map<string, Env>()

/** `gen`'s env with a static name index of its own: each literal's first hits (its name holds the key, its parent's path
 *  doesn't) under a path, every version of every row of every scan, from the store's own rows. */
async function envOf(gen: string): Promise<Env> {
  if (envs.has(gen)) return envs.get(gen)!
  const env = plainEnv(gen)
  const scans = (await readJson<{ scans: { id: string }[] }>(`iv/interval-store/${gen}/scans.json`)).scans.map(s => s.id)
  const rows = new Map<string, Row[]>()
  for (const d of scans) rows.set(d, await readRows(await openIndex(plainEnv(gen), d, 'path'), 1, 64, '', '￿'))
  const source: HitSource = {
    async hits(key, under) {
      if (termInPath(key, under)) return null
      const hits: Hit[] = []
      for (const [d, rs] of rows) {
        const D = scanAt(d)
        for (const r of rs) {
          if (under && !r.path.startsWith(`${under}/`)) continue
          if (!termInPath(key, r.path) || termInPath(key, parentOf(r.path))) continue
          hits.push({ path: r.path, depth: r.depth, usr: '', vf: D, vt: D + 1, size: BigInt(r.size), n: BigInt(r.n_files) })
        }
      }
      return { hits, io: { from: 'brute' } }
    },
  }
  injectedStores.set(env, { source, scans: async () => scans, gen: `brute-${gen}` })
  envs.set(gen, env)
  return env
}

beforeAll(async () => {
  ;(globalThis as unknown as { caches: unknown }).caches = { default: { match: async () => undefined, put: async () => {} } }
  db = (await sqliteD1()).db
})

type Case = { gen: string; scan?: string; from?: string; to?: string; path: string; q: string; ast: QueryAst; answer: Omit<VmAnswer, 'v' | 'tenant' | 'pins' | 'timing' | 'path'> }
const full = (c: Case): VmAnswer => ({
  v: 1, tenant: 't1', pins: { gen: 'g', manifest: 'm' }, path: c.path, ...(c.scan ? { scan: c.scan } : { from: c.from, to: c.to }), ...c.answer,
  timing: { pass_ms: 0, merge_ms: 0, total_ms: 0, rows: 0, dirs: 0, shards: 1 },
})
/** The case's canvas side: 64 px at 2^-8 (and a floor twin's, drawn at that share's window), 256 px at 2^-12. */
const canvas = (c: Case): number => (c.answer.cell.share_log2 === 12 ? 256 : 64)
/** A floor twin's threshold, as a union member's read passes it to the index reader. */
const floorOf = (c: Case): { threshold?: number } => (c.answer.cell.floor_bytes !== undefined ? { threshold: c.answer.cell.floor_bytes } : {})
/** The listed keys of a body, `undefined`s dropped (as the route's JSON drops them). */
const pick = (b: object, keys: readonly string[]) => JSON.parse(JSON.stringify(Object.fromEntries(keys.map(k => [k, (b as Record<string, unknown>)[k]]))))
const FIELDS = ['q', 'matches', 'matched', 'matchCount', 'matchesCapped', 'excluded', 'rollup', 'interiors', 'partial', 'partialReason', 'approximate', 'approximateReason', 'dirsOnly', 'threshold', 'truncated'] as const
const DIFF_FIELDS = ['q', 'matched', 'matchCount', 'matchesCapped', 'bytes_before', 'bytes_after', 'objects_before', 'objects_after', 'partial', 'partialReason', 'approximate', 'approximateReason', 'dirsOnly', 'threshold'] as const

/** `/api/subtree`'s body for a filtered view as the route writes it (`subtree.ts`), its fields that aren't the backend's. */
const idxSubtree = (v: View, q: string) => ({
  threshold: Math.round(v.threshold), nodes: v.nodes, truncated: v.truncated, q, matches: v.matches ?? [], matched: v.matched ?? [],
  ...(v.matchCount ? { matchCount: v.matchCount } : {}), ...(v.matchesCapped ? { matchesCapped: true } : {}), ...(v.rollup ? { rollup: v.rollup } : {}),
  ...(v.excluded ? { excluded: v.excluded } : {}), ...(v.interiors ? { interiors: v.interiors } : {}),
  partial: v.partial, partialReason: v.partialReason, approximate: v.approximate, approximateReason: v.approximateReason, ...(v.dirsOnly ? { dirsOnly: true } : {}),
  tree: v.tree,
})

type Sides = { bytes: number; objects: number; bytes_to?: number; objects_to?: number }
type Drawn = { nodes: Map<string, Sides & { kind: string; matched: boolean }>; others: Map<string, Sides> }
/** A tree's named nodes by path (the folder's too) and each node's `(other)`. */
function drawnOf(t: ViewNode, root: string): Drawn {
  const out: Drawn = { nodes: new Map(), others: new Map() }
  const walk = (n: ViewNode, p: string) => {
    out.nodes.set(p, { bytes: n.bytes, objects: n.objects, kind: n.kind, matched: !!n.matched })
    for (const c of n.children ?? []) {
      if (c.name === '(other)' && c.folded !== undefined) out.others.set(p, { bytes: c.bytes, objects: c.objects })
      else walk(c, p ? `${p}/${c.name}` : c.name)
    }
  }
  walk(t, root)
  return out
}
/** A diff's rows the same way: by path, `(other)`s by their parent's (`''` the folder's). */
function rowsOf(rows: DiffRow[]): Drawn {
  const out: Drawn = { nodes: new Map(), others: new Map() }
  for (const r of rows) {
    const s = { bytes: r.bytes_before, objects: r.objects_before, bytes_to: r.bytes_after, objects_to: r.objects_after }
    if (r.path === '(other)' || r.path.endsWith('/(other)')) out.others.set(parentOf(r.path === '(other)' ? '/(other)' : r.path), s)
    else out.nodes.set(r.path, { ...s, kind: r.kind, matched: false })
  }
  return out
}
const big = (s: Sides) => Math.max(s.bytes, s.bytes_to ?? 0)
const same = (a: Sides, b: Sides) => a.bytes === b.bytes && a.objects === b.objects && (a.bytes_to ?? 0) === (b.bytes_to ?? 0) && (a.objects_to ?? 0) === (b.objects_to ?? 0)

/** Every difference between the index reader's drawing (`a`) and `vmd`'s (`b`) of one case, by category; `bad`: those
 *  none explains. `roots`: the match roots; `T`: the threshold; `dP`: the folder's depth; `rel`: paths relative to the
 *  folder (a diff's rows); `capped`: the index reader drew its tile budget; `sides` (a diff's): a root's sides, `vmd`'s,
 *  where the index reader decides on each side whether to subdivide it. */
function classify(a: Drawn, b: Drawn, o: { roots: Set<string>; T: number; dP: number; folder: string; rel: boolean; capped: boolean; sides?: (R: string) => Sides | undefined }) {
  const abs = (p: string) => (o.rel ? (o.folder ? (p ? `${o.folder}/${p}` : o.folder) : p) : p)
  // A diff's side subdivides a root holding more than one object there, of at least `FILTER_SUBDIV_AREA` px² of the canvas.
  const subdivides = (R: string, s: 0 | 1) => {
    const x = o.sides?.(R)
    return !!x && (s ? x.bytes_to ?? 0 : x.bytes) >= (o.T * FILTER_SUBDIV_AREA) / 16 && (s ? x.objects_to ?? 0 : x.objects) > 1
  }
  const onSides = (y: Sides): (0 | 1)[] => [...(y.bytes || y.objects ? [0 as const] : []), ...(y.bytes_to || y.objects_to ? [1 as const] : [])]
  const rootOf = (p: string): string | null => {
    for (let q = abs(p); ; q = parentOf(q)) {
      if (o.roots.has(q)) return q
      if (q === '' || depthOf(q) <= o.dP) return null
    }
  }
  const inside = (p: string, R: string) => R === '' ? p !== '' : abs(p).startsWith(`${R}/`)
  const aInside = (R: string) => [...a.nodes.keys()].some(p => inside(p, R))
  const n: Record<string, number> = { undivided: 0, rebased: 0, folded: 0, kind: 0, other: 0 }
  const bad: string[] = []
  for (const [p, x] of a.nodes) {
    const y = b.nodes.get(p)
    if (y) {
      if (!same(x, y) || x.matched !== y.matched) bad.push(`differs: ${p} ${JSON.stringify(x)} ${JSON.stringify(y)}`)
      else if (x.kind !== y.kind) {
        if (o.roots.has(abs(p)) && x.kind === 'dir' && y.kind === 'file') n.kind++
        else bad.push(`kind: ${p}`)
      }
      // Deep in a root, at a level the threshold attenuated from the root's depth clears and the folder's doesn't.
      const R = rootOf(p), d = depthOf(abs(p))
      if (R !== null && inside(p, R) && big(x) < o.T * 2 ** (d - o.dP - 1) && big(x) >= o.T * 2 ** (d - depthOf(R) - 1)) n.rebased++
      continue
    }
    bad.push(`idx only: ${p}`)
  }
  for (const [p, y] of b.nodes) {
    if (a.nodes.has(p)) continue
    // Drawn by `vmd` alone: inside a root the index reader leaves one tile, or past its levels; else folded by its budget.
    const R = rootOf(p), d = depthOf(abs(p))
    if (R !== null && inside(p, R) && (!aInside(R) || d - depthOf(R) > FILTER_SUBDIV_LEVELS || (o.sides && onSides(y).every(s => !subdivides(R, s))))) n.undivided++
    else if (o.capped && a.others.has(parentOf(p)) && big(a.others.get(parentOf(p))!) >= big(y)) n.folded++
    else bad.push(`vm only: ${p}`)
  }
  for (const [p, x] of a.others) {
    const y = b.others.get(p)
    const kids = (d: Drawn) => [...d.nodes.keys()].filter(q => q !== p && parentOf(q) === p).sort().join()
    if (kids(a) !== kids(b)) continue
    if (!y || !same(x, y)) bad.push(`(other) under ${p}: ${JSON.stringify(x)} ${JSON.stringify(y)}`)
  }
  for (const p of b.others.keys()) if (!a.others.has(p) && a.nodes.has(p)) n.other++
  return { n, bad }
}

describe('a name filter through VM mode is the index reader\'s', () => {
  it('the pinned cases\' queries are the Worker\'s (`plain`, an indexed-only deployment\'s syntax)', async () => {
    const { cases } = await readJson<{ cases: Case[] }>('vm-filter/answers.json')
    const qs = [...new Map(cases.map(c => [c.q, c.ast])).entries()]
    expect(qs.map(([q]) => [q, parseAst(q, plain)])).toEqual(qs)
    expect(qs.length).toBe(18)
  })

  it('views: the match fields, threshold and root equal; the trees differ only by the index reader\'s own drawing rules', async () => {
    const { cases } = await readJson<{ cases: Case[] }>('vm-filter/answers.json')
    const totals: Record<string, number> = { undivided: 0, rebased: 0, folded: 0, kind: 0, other: 0 }
    const bad: unknown[] = []
    let views = 0, identical = 0, excluded = 0, empty = 0, folderRoot = 0
    for (const c of cases.filter(c => c.scan)) {
      const w = canvas(c)
      const v = await buildView(await envOf(c.gen), { date: c.scan!, path: c.path, w, h: w, minArea: 16, atten: 2, query: compileQuery(c.ast), ...floorOf(c) })
      const idx = idxSubtree(v, c.q)
      const vm = subtreeBody(full(c), { date: c.scan!, w, h: w, minArea: 16, atten: 2, rootLabel: 'all buckets', query: { q: c.q, ast: c.ast } })
      expect([c.gen, c.scan, c.path, c.q, w, pick(vm, FIELDS)]).toEqual([c.gen, c.scan, c.path, c.q, w, pick(idx, FIELDS)])
      expect([c.gen, c.scan, c.path, c.q, w, vm.tree.name, vm.tree.bytes, vm.tree.objects, vm.tree.matched]).toEqual([c.gen, c.scan, c.path, c.q, w, idx.tree.name, idx.tree.bytes, idx.tree.objects, idx.tree.matched])
      views++
      if (idx.excluded?.length) excluded++
      if (!idx.tree.bytes) empty++
      if (idx.matches.length === 1 && idx.matches[0] === c.path) folderRoot++
      if (JSON.stringify(vm.tree) === JSON.stringify(idx.tree)) identical++
      const roots = new Set(idx.matches)
      const r = classify(drawnOf(idx.tree, c.path), drawnOf(vm.tree, c.path), { roots, T: v.threshold, dP: depthOf(c.path), folder: c.path, rel: false, capped: v.nodes >= tileBudget(w, w) })
      for (const k in r.n) totals[k] += r.n[k]
      if (r.bad.length) bad.push([c.gen, c.scan, c.path, c.q, w, r.bad.slice(0, 5)])
    }
    // Every view's difference explained, and how many of each: 187 views (23 of them floor twins), 34 trees identical, 19
    // with excluded paths, 30 matching nothing that holds a byte (the empty view), 9 with the folder its one root; and the
    // nodes both draw deep in a root at a level only the rebased rule clears (`g2` `big`'s `bk/m/big/b/f0`, both scans).
    expect([bad, views, identical, excluded, empty, folderRoot, totals])
      .toEqual([[], 187, 34, 19, 30, 9, { undivided: 225, rebased: 2, folded: 194, kind: 252, other: 49 }])
  }, 300_000)

  it('diffs: the match fields, totals and threshold equal; the rows differ only by the index reader\'s own drawing rules', async () => {
    const { cases } = await readJson<{ cases: Case[] }>('vm-filter/answers.json')
    const totals: Record<string, number> = { undivided: 0, rebased: 0, folded: 0, kind: 0, other: 0 }
    const bad: unknown[] = []
    let diffs = 0, identical = 0
    for (const c of cases.filter(c => c.from)) {
      const w = canvas(c)
      const d: Diff = await buildDiff(await envOf(c.gen), { from: c.from!, to: c.to!, path: c.path, w, h: w, minArea: 16, atten: 2, top: 500, query: compileQuery(c.ast) })
      const idx = { q: c.q, ...d, threshold: Math.round(d.threshold) }
      const vm = await vmDiffBody(full(c), { from: c.from!, to: c.to!, path: c.path, top: 500, summary: false, query: { q: c.q, ast: c.ast } })
      expect([c.gen, c.from, c.to, c.path, c.q, pick(vm, DIFF_FIELDS)]).toEqual([c.gen, c.from, c.to, c.path, c.q, pick(idx, DIFF_FIELDS)])
      diffs++
      // Rows as both draw them: changed ones (the index reader's skeleton also lists unchanged ones), `expanded` aside.
      const changed = (rows: DiffRow[]) => rows.filter(r => r.status !== 'unchanged')
      const [ra, rb] = [rowsOf(changed(idx.rows)), rowsOf(changed(vm.rows))]
      if (JSON.stringify([...ra.nodes]) === JSON.stringify([...rb.nodes]) && JSON.stringify([...ra.others]) === JSON.stringify([...rb.others])) identical++
      const roots = new Set(idx.matched!.map(m => m.path))
      const relOf = (R: string) => (R === c.path ? '' : c.path ? R.slice(c.path.length + 1) : R)
      const sides = (R: string): Sides | undefined => (R === c.path ? { bytes: vm.bytes_before, objects: vm.objects_before, bytes_to: vm.bytes_after, objects_to: vm.objects_after } : rb.nodes.get(relOf(R)))
      const r = classify(ra, rb, { roots, T: d.threshold, dP: depthOf(c.path), folder: c.path, rel: true, capped: true, sides })
      for (const k in r.n) totals[k] += r.n[k]
      if (r.bad.length) bad.push([c.gen, c.from, c.to, c.path, c.q, r.bad.slice(0, 5)])
    }
    // Every diff's difference explained: 119 diffs, 50 with the same changed rows. The index reader decides a root's
    // subdivision on each side (`undivided` where neither side it changed on subdivides it). Both draw `g2` `big`'s
    // `bk/m/big/b/f0`, at a level only the rebased rule clears (`rebased`).
    expect([bad, diffs, identical, totals]).toEqual([[], 119, 50, { undivided: 138, rebased: 1, folded: 97, kind: 0, other: 0 }])
  }, 300_000)
})
