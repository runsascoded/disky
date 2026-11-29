import { beforeAll, describe, expect, it } from 'vitest'
import type { Env } from './auth'
import { sqliteD1 } from './testD1'
import { fixtureR2, readJson } from './testStore'
import { deltaAnswer, rollupOnly, type Sides, sidesAt } from './testVmd'
import { exactShare, shareLog2, type VmAnswer, type VmCell } from './vmAdapter'
import { vmDiffBody } from './vmServe'
import { buildDiff, type Diff } from './view'

// VM mode's Δ map (`cell.measure: delta`, specs/vm-mode.md §2.3) against the index reader's descent (`diffDescent.ts`,
// specs/diff-from-changes.md revision 3), on the interval-store fixtures the descent is tested on (built from per-scan
// listings: `g2`, `g5` base + run, `g7` unowned). The pinned answers' canvases are powers of 2 of the view
// (`minArea / (w · h) = 2^-share_log2`); a page's request carries the exact share (`[minArea, w · h]`, `exactShare`),
// the descent's floor on any canvas, which the last cases check on canvases that aren't. `fixtures/vm-delta/answers.json` holds `vmd`'s own answers (written by
// `bench/full-scan/tests/delta.rs`, which holds `vmd` to them): those, and this file's reference of the same rule
// (`deltaAnswer`) at a finer share, through the adapter (`vmDiffBody`), must give the descent's body (never handing
// off), row for row, at a `top` the descent stops at and one it doesn't.
//
// Except under `bk/m/twin` in `g2` and `g5` (`fixtures/gen.py`: an object at a directory's own path), at the scans that
// hold it (the first and third): the store keeps that object in the directory's row alone, which the descent reads and
// `vmd` (summing object versions) can't see, so every folder above it differs by its 50 KiB on any view, plain ones
// too. Those folders (`rollupOnly`) are compared with nothing but the reference.

const DATES = ['2026-09-30T0007', '2026-09-30T0008', '2026-09-30T0009']
const PATHS = ['', 'bk', 'bk/flat', 'bk/m', 'bk/nest', 'bk/s', 'bk/small', 'bk/w']
/** `[w, h, minArea]` by share. */
const CANVAS: Record<number, [number, number, number]> = { 2: [8, 8, 16], 8: [64, 64, 16], 12: [256, 256, 16] }

type Case = { gen: string; from: string; to: string; path: string; answer: Pick<VmAnswer, 'cell' | 'total' | 'delta_total' | 'nodes' | 'tree'> }

let db: D1Database
const sides = new Map<string, Sides>()
const held = new Map<string, Set<string>>()
const at = (gen: string): Env => ({ DB: db, ROOT_LABEL: 'all buckets', PATH_STORE: 'intervals', INTERVAL_STORE_GEN: gen, INDEX_R2: fixtureR2('iv') }) as Env
const sidesOf = async (gen: string, date: string): Promise<Sides> => {
  const k = `${gen}/${date}`
  if (!sides.has(k)) sides.set(k, await sidesAt(at(gen), date))
  return sides.get(k)!
}
/** Whether `path` holds an object only a directory's row carries, at either scan (see above). */
const rollupOnlyAt = async (gen: string, from: string, to: string, path: string): Promise<boolean> => {
  for (const d of [from, to]) {
    const k = `${gen}/${d}`
    if (!held.has(k)) held.set(k, await rollupOnly(at(gen), d))
    if (held.get(k)!.has(path)) return true
  }
  return false
}

beforeAll(async () => {
  ;(globalThis as unknown as { caches: unknown }).caches = { default: { match: async () => undefined, put: async () => {} } }
  db = (await sqliteD1()).db
})

/** What both bodies say of the map: its rows, totals, expansions, cut and floor. */
const body = (d: Pick<Diff, 'rows' | 'bytes_before' | 'bytes_after' | 'objects_before' | 'objects_after' | 'expansions' | 'truncated' | 'expansions_skipped' | 'threshold'>) => ({
  rows: d.rows, bytes_before: d.bytes_before, bytes_after: d.bytes_after, objects_before: d.objects_before, objects_after: d.objects_after,
  expansions: d.expansions, truncated: d.truncated, expansions_skipped: d.expansions_skipped ?? 0, threshold: Math.round(d.threshold),
})

/** The descent's body and the adapter's over `a`, for one view at each `top`. */
async function both(gen: string, from: string, to: string, path: string, a: VmAnswer, top: number, canvas = CANVAS[a.cell.share_log2!]!) {
  const [w, h, minArea] = canvas
  const depth = a.cell.depth
  const descent = await buildDiff(at(gen), { from, to, path, w, h, minArea, atten: 2, top, ...(depth !== undefined ? { depth } : {}), descent: true, noHandOff: true })
  const vm = await vmDiffBody(a, { from, to, path, top, summary: false, ...(depth !== undefined ? { depth } : {}) })
  return { descent: body(descent), vm: body(vm) }
}

const full = (c: Case): VmAnswer => ({
  v: 1, tenant: 't1', pins: { gen: '', manifest: '' }, from: c.from, to: c.to, path: c.path, ...c.answer,
  timing: { pass_ms: 0, merge_ms: 0, total_ms: 0, rows: 0, dirs: 0, shards: 1 },
})

describe('the Δ map through VM mode is the descent\'s', () => {
  it('vmd\'s answers (`fixtures/vm-delta/answers.json`): this file\'s reference draws them, and the adapter the descent\'s rows', async () => {
    const { cases } = await readJson<{ cases: Case[] }>('vm-delta/answers.json')
    const seen = new Set<string>()
    const unseen = new Set<string>()
    let compared = 0, cut = 0
    for (const c of cases) {
      const [A, B] = await Promise.all([sidesOf(c.gen, c.from), sidesOf(c.gen, c.to)])
      const ref = deltaAnswer(A, B, { path: c.path, cell: c.answer.cell, from: c.from, to: c.to })
      const drawn = { cell: ref.cell, total: ref.total, ...(ref.delta_total !== undefined ? { delta_total: ref.delta_total } : {}), nodes: ref.nodes, tree: ref.tree }
      expect([c.gen, c.from, c.to, c.path, c.answer]).toEqual([c.gen, c.from, c.to, c.path, drawn])
      seen.add(`${c.answer.cell.share_log2}/${c.answer.cell.depth ?? ''}`)
      if (await rollupOnlyAt(c.gen, c.from, c.to, c.path)) {
        unseen.add(`${c.gen} ${c.path}`)
        continue
      }
      for (const top of [500, 3]) {
        const { descent, vm } = await both(c.gen, c.from, c.to, c.path, full(c), top)
        expect([c.gen, c.from, c.to, c.path, c.answer.cell, top, vm]).toEqual([c.gen, c.from, c.to, c.path, c.answer.cell, top, descent])
        compared++
        if (vm.truncated) cut++
      }
    }
    // Both pinned shares, with and without the first paint's one level; `top` 3 stopping some descents; the folders
    // above `bk/m/twin` left out.
    expect([cases.length, compared, cut, [...seen].sort(), [...unseen].sort()])
      .toEqual([228, 312, 34, ['2/', '2/1', '8/', '8/1'], ['g2 ', 'g2 bk', 'g2 bk/m', 'g5 ', 'g5 bk', 'g5 bk/m']])
  }, 180_000)

  it('the reference at a finer share (2^-12, up to ~1,500 nodes a view)', async () => {
    expect(Object.entries(CANVAS).map(([s, c]) => [Number(s), shareLog2(...c)])).toEqual([[2, 2], [8, 8], [12, 12]])
    const cell: VmCell = { share_log2: 12, atten_log2: 1, max_nodes: 4096, measure: 'delta' }
    let compared = 0, cut = 0
    for (const gen of ['g2', 'g5', 'g7']) for (let i = 0; i < DATES.length; i++) for (let j = i + 1; j < DATES.length; j++) for (const path of PATHS) {
      const [from, to] = [DATES[i], DATES[j]]
      const [A, B] = await Promise.all([sidesOf(gen, from), sidesOf(gen, to)])
      if ((path !== '' && !A.has(path) && !B.has(path)) || await rollupOnlyAt(gen, from, to, path)) continue
      const a = deltaAnswer(A, B, { path, cell, from, to })
      for (const top of [500, 3]) {
        const { descent, vm } = await both(gen, from, to, path, a, top)
        expect([gen, from, to, path, top, vm]).toEqual([gen, from, to, path, top, descent])
        compared++
        if (vm.truncated) cut++
      }
    }
    // 39 folders a pair holds (`g2`'s and `g5`'s above the twin left out), at both `top`s, 38 answers cut.
    expect([compared, cut]).toEqual([78, 38])
  }, 180_000)

  it('the exact share draws the descent\'s rows on canvases that aren\'t a power of 2 of the view', async () => {
    // A page's canvases: the cell is 2^-9.3, 2^-10.9 and 2^-14.3 of the view, where a power-of-2 share drew up to 2×
    // lower than the descent's floor.
    const canvases: [number, number, number][] = [[96, 80, 12], [200, 150, 16], [640, 384, 12]]
    let compared = 0
    for (const canvas of canvases) {
      const cell: VmCell = { share: exactShare(...canvas), atten_log2: 1, max_nodes: 50_000, measure: 'delta' }
      for await (const { gen, from, to, path, A, B } of folders()) {
        const a = deltaAnswer(A, B, { path, cell, from, to })
        for (const top of [500, 3]) {
          const { descent, vm } = await both(gen, from, to, path, a, top, canvas)
          expect([gen, from, to, path, canvas, top, vm]).toEqual([gen, from, to, path, canvas, top, descent])
          compared++
        }
      }
    }
    // The 39 folders, both `top`s, three canvases.
    expect(compared).toEqual(234)
  }, 300_000)

  /** Every folder a pair holds (not one the twin's), in `g2`, `g5` and `g7`. */
  async function* folders() {
    for (const gen of ['g2', 'g5', 'g7']) for (let i = 0; i < DATES.length; i++) for (let j = i + 1; j < DATES.length; j++) for (const path of PATHS) {
      const [from, to] = [DATES[i], DATES[j]]
      const [A, B] = await Promise.all([sidesOf(gen, from), sidesOf(gen, to)])
      if ((path !== '' && !A.has(path) && !B.has(path)) || await rollupOnlyAt(gen, from, to, path)) continue
      yield { gen, from, to, path, A, B }
    }
  }
  /** A union root's floors (`/api/diff`'s member reads: `floor_bytes` to `vmd`, `threshold` to the descent). */
  const FLOORS = [1 << 20, 1 << 23, 1 << 26]

  it('a union member\'s Δ map (one fixed floor, `floor_bytes`): the descent\'s at that threshold, row for row', async () => {
    let compared = 0
    for await (const { gen, from, to, path, A, B } of folders()) for (const T of FLOORS) {
      const a = deltaAnswer(A, B, { path, cell: { atten_log2: 1, floor_bytes: T, max_nodes: 4096, measure: 'delta' }, from, to })
      for (const top of [500, 3]) {
        const descent = await buildDiff(at(gen), { from, to, path, w: 1280, h: 768, minArea: 12, atten: 2, top, threshold: T, descent: true, noHandOff: true })
        const vm = await vmDiffBody(a, { from, to, path, top, summary: false })
        expect([gen, from, to, path, T, top, body(vm)]).toEqual([gen, from, to, path, T, top, body(descent)])
        compared++
      }
    }
    // 39 folders × 3 floors × 2 `top`s.
    expect(compared).toBe(234)
  }, 180_000)

  // Where the index reader's descent declines (its planner, its time or row budget: `HandOff`), the as-of walk answers
  // at the same floor, and it draws by each node's larger side under every node it drew, whatever that node's change:
  // a changed directory whose |Δ| is under its children's level is a leaf of the descent's map (and of `vmd`'s) but
  // opened by the walk. Those children are the rows only the index reader draws (r2's 1-day root diff on dev, 2026-11-28:
  // `marin-na/finelog/cw-us-east-08a-vnext`, |Δ| 3.05 GB under its children's 8 · 570 MB, its `telemetry_v1.marinskyrl`
  // and `(other)` drawn by the walk alone).
  it('a descent that hands off answers by the walk, which opens what doesn\'t clear its children\'s level: the rows only the index reader draws', async () => {
    type R = Diff['rows'][number]
    const changed = (r: R) => r.status !== 'unchanged'
    const key = (r: R) => `${r.path}|${r.bytes_before}|${r.bytes_after}|${r.objects_before}|${r.objects_after}`
    const parentOf = (p: string) => (p.includes('/') ? p.slice(0, p.lastIndexOf('/')) : '')
    const only: string[] = [], bad: string[] = [], descentOnly: string[] = []
    let handed = 0
    for await (const { gen, from, to, path, A, B } of folders()) for (const T of FLOORS) {
      const o = { from, to, path, w: 1280, h: 768, minArea: 12, atten: 2, top: 1e6, threshold: T }
      // Past its row budget at its first read: what a deep, busy diff does on real data.
      const answer = await buildDiff(at(gen), { ...o, descent: true, descentBudgetRows: 0 })
      if (answer.tier === 'descent') continue
      handed++
      expect([gen, path, T, answer]).toEqual([gen, path, T, await buildDiff(at(gen), o)])
      const descent = await buildDiff(at(gen), { ...o, descent: true, noHandOff: true })
      const vm = await vmDiffBody(deltaAnswer(A, B, { path, cell: { atten_log2: 1, floor_bytes: T, max_nodes: 4096, measure: 'delta' }, from, to }), { from, to, path, top: 1e6, summary: false })
      expect(vm.rows).toEqual(descent.rows)
      const inDescent = new Set(descent.rows.filter(changed).map(key))
      const inWalk = new Set(answer.rows.filter(changed).map(key))
      descentOnly.push(...descent.rows.filter(r => changed(r) && !inWalk.has(key(r))).map(r => `${gen} /${path} ${T}: ${r.path}`))
      for (const r of answer.rows.filter(r => changed(r) && !inDescent.has(key(r)))) {
        // Its parent: opened by the walk, a leaf of the descent's (an unexpanded row, or unchanged filler), and changed
        // by less than its children's level (`T · 2^(r − 1)`, `r` the child's depth below P), or not at all.
        const q = parentOf(r.path)
        const [wp, dp] = [answer.rows.find(x => x.path === q), descent.rows.find(x => x.path === q)]
        const d = wp ? Math.abs(wp.bytes_after - wp.bytes_before) : 0
        const level = T * 2 ** (r.depth - 1)
        only.push(`${gen} ${from}→${to} /${path} ${T}: ${r.path} under ${q} (|Δ| ${d} < ${level})`)
        if (q === '' || !wp?.expanded || dp?.expanded || (wp.status !== 'unchanged' && d >= level)) bad.push(only.at(-1)!)
      }
    }
    // 14 diffs handed off; 6 rows the walk alone draws, each under a parent that doesn't open (none otherwise); none
    // the descent alone draws.
    expect([handed, only.length, only[0], bad, descentOnly])
      .toEqual([14, 6, 'g7 2026-09-30T0007→2026-09-30T0008 / 8388608: bk/flat under bk (|Δ| 7890747 < 16777216)', [], []])
  }, 180_000)
})
