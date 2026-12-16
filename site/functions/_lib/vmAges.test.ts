import { beforeAll, describe, expect, it } from 'vitest'
import type { Env } from './auth'
import { sqliteD1 } from './testD1'
import { fixtureR2, readJson } from './testStore'
import { type Ages, agesAt } from './testVmd'
import { subtreeBody, type VmAnswer, type VmNode } from './vmAdapter'
import { buildView, type ViewNode } from './view'

// VM mode's ages (specs/vm-mode.md §7.2): each node of a `vmd` view carries its newest write (`mtime`, the max over its
// live object versions) and its own read day (`last_read`), which the adapter hands on as the index reader names them,
// an `(other)` taking its parent's. On the interval-store fixture `g10` (`fixtures/iv/gen.py`: writes rewritten, added,
// gone and back, one unknown; read days on directories alone in `ga`, as gcs's access log dates them, and on objects in
// `ob`), `fixtures/vm-ages/answers.json` holds `vmd`'s own answers (written by `bench/full-scan/tests/ages.rs`, which
// holds `vmd` to them): every node's ages are its path's in the store's rows (`agesAt`), and through the adapter
// (`subtreeBody`) the tree is the index reader's (`buildView`) node for node, ages included. Each canvas's cell is an
// exact power of 2 of the view (`minArea / (w · h) = 2^-share_log2`), so both draw the same nodes.

/** `[w, h, minArea]` by share. */
const CANVAS: Record<number, [number, number, number]> = { 2: [8, 8, 16], 8: [64, 64, 16] }

type Case = { gen: string; scan: string; path: string; answer: Pick<VmAnswer, 'cell' | 'total' | 'nodes' | 'tree'> }

let db: D1Database
const at = (gen: string): Env => ({ DB: db, ROOT_LABEL: 'all buckets', PATH_STORE: 'intervals', INTERVAL_STORE_GEN: gen, INDEX_R2: fixtureR2('iv') }) as Env
const ages = new Map<string, Ages>()
const agesOf = async (gen: string, date: string): Promise<Ages> => {
  const k = `${gen}/${date}`
  if (!ages.has(k)) ages.set(k, await agesAt(at(gen), date))
  return ages.get(k)!
}

beforeAll(async () => {
  ;(globalThis as unknown as { caches: unknown }).caches = { default: { match: async () => undefined, put: async () => {} } }
  db = (await sqliteD1()).db
})

const full = (c: Case): VmAnswer => ({
  v: 1, tenant: 't1', pins: { gen: c.gen, manifest: '' }, scan: c.scan, path: c.path, ...c.answer,
  timing: { pass_ms: 0, merge_ms: 0, total_ms: 0, rows: 0, dirs: 0, shards: 1 },
})

/** A drawn node: `[path, bytes, objects, mtime, last_read]` (absent: null). */
type Drawn = [string, number, number, number | null, number | null]

/** A tree's drawn nodes, the folder first then by path, and each `(other)`'s ages by its parent's path. */
function drawn(t: ViewNode | VmNode, path: string): { nodes: Drawn[]; others: Map<string, [number | null, number | null]> } {
  const nodes: Drawn[] = [[path, t.bytes, t.objects, t.mtime ?? null, t.last_read ?? null]]
  const others = new Map<string, [number | null, number | null]>()
  const walk = (n: ViewNode | VmNode, p: string) => {
    for (const c of n.children ?? []) {
      if (c.name === '(other)' && c.folded !== undefined) {
        others.set(p, [c.mtime ?? null, c.last_read ?? null])
        continue
      }
      const q = p ? `${p}/${c.name}` : c.name
      nodes.push([q, c.bytes, c.objects, c.mtime ?? null, c.last_read ?? null])
      walk(c, q)
    }
  }
  walk(t, path)
  nodes.sort((x, y) => (x[0] < y[0] ? -1 : x[0] > y[0] ? 1 : 0))
  return { nodes, others }
}

describe('a view\'s ages through VM mode are the index reader\'s', () => {
  it('vmd\'s answers (`fixtures/vm-ages/answers.json`): each node\'s ages its path\'s in the store\'s rows, and the adapter\'s tree the index reader\'s, ages and all', async () => {
    const { cases } = await readJson<{ cases: Case[] }>('vm-ages/answers.json')
    let nodes = 0, others = 0
    const seen = { mtime: 0, last_read: 0, file_read: 0, other_aged: 0 }
    for (const c of cases) {
      const a = full(c)
      // `vmd`'s ages: every node's the store's rows say (the root's read day: its buckets' max); an `(other)` none.
      const ref = await agesOf(c.gen, c.scan)
      const vm = drawn(a.tree, c.path)
      expect([c.scan, c.path, c.answer.cell, vm.nodes.map(n => [n[0], n[3], n[4]])]).toEqual([c.scan, c.path, c.answer.cell, vm.nodes.map(n => [n[0], ref.get(n[0])?.m || null, ref.get(n[0])?.a ?? null])])
      expect([...vm.others.values()].filter(o => o[0] != null || o[1] != null)).toEqual([])
      // Through the adapter, the index reader's tree at the same rule: the same nodes, bytes, objects and ages; each
      // `(other)` both draw, its parent's ages.
      const [w, h, minArea] = CANVAS[c.answer.cell.share_log2!]!
      const depth = c.answer.cell.depth
      const body = subtreeBody(a, { date: c.scan, w, h, minArea, atten: 2, rootLabel: 'all buckets' })
      const idx = await buildView(at(c.gen), { date: c.scan, path: c.path, w, h, minArea, atten: 2, ...(depth !== undefined ? { maxDepth: depth } : {}) })
      const [got, want] = [drawn(body.tree, c.path), drawn(idx.tree, c.path)]
      expect([c.scan, c.path, c.answer.cell, got.nodes]).toEqual([c.scan, c.path, c.answer.cell, want.nodes])
      const both = [...got.others.keys()].filter(p => want.others.has(p))
      expect([c.scan, c.path, c.answer.cell, both.map(p => [p, got.others.get(p)])]).toEqual([c.scan, c.path, c.answer.cell, both.map(p => [p, want.others.get(p)])])
      nodes += got.nodes.length
      others += both.length
      seen.mtime += got.nodes.filter(n => n[3] != null).length
      seen.last_read += got.nodes.filter(n => n[4] != null).length
      seen.file_read += got.nodes.filter(n => n[4] != null && n[0].startsWith('ob/') && n[0].split('/').pop()!.startsWith('f')).length
      seen.other_aged += both.filter(p => got.others.get(p)!.some(x => x != null)).length
    }
    // Both pinned shares, with and without the first paint's one level, at each of `g10`'s 3 scans and 9 folders: 488
    // nodes (9 without a write time: `ga/zero.bin`; 239 never read), 36 with an object's read day (`ob`'s), and 8
    // `(other)`s both draw, each with its parent's ages.
    expect([cases.length, nodes, others, seen]).toEqual([108, 488, 8, { mtime: 479, last_read: 249, file_read: 36, other_aged: 8 }])
  }, 180_000)
})
