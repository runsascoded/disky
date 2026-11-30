import { beforeAll, describe, expect, it, vi } from 'vitest'
import { onRequestGet as series } from '../api/series'
import type { Env } from './auth'
import { extrasFor } from './extras'
import { asOfScans, IV_CLASS_COLS } from './index'
import { loadLedger } from './ledger'
import { foldLatest } from './ownerBands'
import { type ClassScope, classKey, type OwnerScope } from './scope'
import { clearIsolate } from './shared'
import { sqliteD1, withLedger } from './testD1'
import { fixtureR2, readJson, withAttribution } from './testStore'
import { fakeVmd, VM_ENV } from './testVmd'
import { carriesOwners, hydrateProvenance, seriesPoints, subtreeBody, type VmAnswer, type VmNode, type VmOwners, type VmSeries } from './vmAdapter'
import { effectiveBands, type VmRegion, viewRegions, vmOwnerScope } from './vmRegions'
import { buildDiff, buildView, readRootAgg, type ViewNode } from './view'
import { beOfResponse, resetVmd, vmDiffBody } from './vmServe'
import type { QueryAst } from './queryAst'

vi.mock('@rdub/file-tree/stores/s3', async () => ({ S3Store: (await import('./testStore')).S3Store }))

// VM mode's owner scopes and breakdowns (specs/vm-mode.md §2.1, §7.2): on the interval-store fixtures `g2` (multi-owner
// directories) and `g11` (owners × storage classes, `fixtures/iv/gen.py`), each with a ledger of assignments (`LEDGER`:
// a newer ancestor repainting an older assignment, a newer one inside an older, releases, an object), `fixtures/vm-owners/
// answers.json` holds `vmd`'s answers (written by `bench/full-scan/tests/owners.rs`, which holds them to the store's rows):
// plain views, each lens and owner pool with the regions the Worker's fold gives the view (`vmRegions.ts`; checked here
// against what `vmd` was asked), class scopes, a pool with one; diffs under each lens and pool; and `g11`'s class-scoped
// series (a path's, and a filter's match roots'). Through the adapter, every node both draw is the index reader's
// (`buildView`): bytes, objects, `owners`, `class_bytes`, and `provenance` hydrated over them as `/api/subtree` does; a
// diff's totals and rows its (`buildDiff`); and the series' points its (`readRootAgg`), through `/api/series` too. Where
// they differ the index reader estimates and `vmd` doesn't, or the fixtures hold a quirk of their own, each difference is
// classified and counted below.

/** A storage class id as this deployment's `ClassScope` holds them. */
type ClassId = ClassScope extends ReadonlySet<infer K> ? K : never

/** The pinned answers are of cloud's classes 1–4 (`g11`'s columns `c2`..`c4`): a deployment whose classes are others
 *  (hf: 5, 6) skips the cases pinned on them (`owners.rs` holds them to its store's rows there). */
const CLOUD_CLASSES = Object.keys(IV_CLASS_COLS).join(',') === '2,3,4'

/** `[w, h, minArea]` by share: each canvas's cell an exact power of 2 of the view. */
const CANVAS: Record<number, [number, number, number]> = { 2: [8, 8, 16], 8: [64, 64, 16] }

/** The cases' ledgers (`owners.rs` `bands` is their fold). `g2`: `bk/m` (alice, 1) repainted by `bk` (bob, 2), `bk/nest`
 *  released (3), `bk/flat/f00016` an object (carol, 4), `bk/s` newer than `bk` (alice, 5), `bk/m/split` newer than both
 *  (carol, 6), `bk/w/d0003` released (7). `g11`: `bk/a` (bob, 1) with `bk/a/x` released (2), `bk/c` (erin, 3), `bk/m/r`
 *  an object (carol, 4), `zz` (alice, 5) over an older `zz/d` (bob, 4), `zz/g` released (6), `bk/b/k` (dave, 8). */
const LEDGER: Record<string, [number, string, string | null, number, 'object'?][]> = {
  g2: [[1, 'gs://bk/m/', 'alice', 1], [2, 'gs://bk/', 'bob', 2], [3, 'gs://bk/nest/', null, 3], [4, 'gs://bk/flat/f00016', 'carol', 4, 'object'], [5, 'gs://bk/s/', 'alice', 5], [6, 'gs://bk/m/split/', 'carol', 6], [7, 'gs://bk/w/d0003/', null, 7]],
  g11: [[1, 'gs://bk/a/', 'bob', 1], [2, 'gs://bk/a/x/', null, 2], [3, 'gs://bk/c/', 'erin', 3], [4, 'gs://bk/m/r', 'carol', 4, 'object'], [5, 'gs://zz/', 'alice', 5], [6, 'gs://zz/g/', null, 6], [7, 'gs://zz/d/', 'bob', 4], [8, 'gs://bk/b/k/', 'dave', 8]],
}

const sql = (rows: (typeof LEDGER)[string]) => rows.map(([id, prefix, owner, ts, kind]) => {
  const o = owner == null ? 'NULL' : `'${owner}'`
  const k = kind ? `'${kind}'` : 'NULL'
  return `INSERT INTO actions (id, actor, ts, scan, pattern, set_owner, owner, kind) VALUES (${id}, 'ops', ${ts}, 's', '${prefix}', 1, ${o}, ${k});
    INSERT INTO owner_prefixes (action_id, prefix, owner, ts, kind) VALUES (${id}, '${prefix}', ${o}, ${ts}, ${k});`
}).join('\n')

type Case = { gen: string; scan: string; path: string; scope: string; owners: VmOwners | null; classes: number[] | null; regions: VmRegion[]; answer: Pick<VmAnswer, 'cell' | 'total' | 'nodes' | 'tree'> }
type SeriesCase = { gen: string; path: string; paths?: string[]; classes: number[]; answer: Pick<VmSeries, 'scans' | 'bytes' | 'objects' | 'cl_objects' | 'live'> }
type DiffCase = { gen: string; from: string; to: string; path: string; scope: string; owners: VmOwners; regions: VmRegion[]; answer: Pick<VmAnswer, 'cell' | 'total' | 'nodes' | 'tree'> }
type OwnerSeriesCase = { gen: string; scope: string; owners: VmOwners; regions: VmRegion[]; classes: number[] | null; path: string; paths?: string[]; q?: QueryAst; answer: Pick<VmSeries, 'scans' | 'bytes' | 'objects' | 'cl_objects' | 'live' | 'folder_objects'> }

const envs = new Map<string, Env>()
const env = (gen: string) => envs.get(gen)!
/** `g2`'s second scan (the per-scan fixture `v2-lens`). */
const G2_S2 = '2026-09-30T0008'

beforeAll(async () => {
  ;(globalThis as unknown as { caches: unknown }).caches = { default: { match: async () => undefined, put: async () => {} } }
  for (const gen of ['g2', 'g11']) {
    const { db, raw } = await sqliteD1()
    withLedger(raw)
    raw.exec(sql(LEDGER[gen]))
    envs.set(gen, { DB: db, ROOT_LABEL: 'all buckets', PATH_STORE: 'intervals', INTERVAL_STORE_GEN: gen, INDEX_R2: fixtureR2('iv') } as Env)
  }
})

/** A case's scope as the index reader takes it. */
function scopeOf(c: Pick<Case, 'scope'>): { lens?: { key: string }; owner?: OwnerScope; classes?: ClassScope } {
  const [who, cl] = c.scope.split('+')
  const out: { lens?: { key: string }; owner?: OwnerScope; classes?: ClassScope } = {}
  const letters = { s: '1', n: '2', c: '3', a: '4' } as Record<string, string> as Record<string, ClassId>
  for (const part of [who, cl].filter(Boolean)) {
    if (part.startsWith('lens:')) out.lens = { key: part.slice(5) }
    else if (part === 'owned' || part === 'unowned') out.owner = part
    else if (part.startsWith('not:')) out.owner = { not: part.slice(4).split(',') }
    else if (part.startsWith('cl:')) out.classes = new Set([...part.slice(3)].map(x => letters[x]))
  }
  return out
}

/** A drawn node's fields: `[path, bytes, objects, owners (largest first, then by name), class_bytes]`. */
type Drawn = [string, number, number, [string, number][], Record<string, number>]

const ownersOf = (n: ViewNode | VmNode) => [...(n.owners ?? [])].sort((x, y) => y[1] - x[1] || (x[0] < y[0] ? -1 : 1))

/** A tree's drawn nodes by path (the folder's first) and each `(other)` by its parent's path. */
function drawn(t: ViewNode, path: string): { nodes: Map<string, Drawn>; others: Map<string, Drawn> } {
  const nodes = new Map<string, Drawn>([[path, [path, t.bytes, t.objects, ownersOf(t), t.class_bytes ?? {}]]])
  const others = new Map<string, Drawn>()
  const walk = (n: ViewNode, p: string) => {
    for (const c of n.children ?? []) {
      if (c.name === '(other)' && c.folded !== undefined) {
        others.set(p, [p, c.bytes, c.objects, ownersOf(c), c.class_bytes ?? {}])
        continue
      }
      const q = p ? `${p}/${c.name}` : c.name
      nodes.set(q, [q, c.bytes, c.objects, ownersOf(c), c.class_bytes ?? {}])
      walk(c, q)
    }
  }
  walk(t, path)
  return { nodes, others }
}

const full = (c: Case): VmAnswer => ({
  v: 1, tenant: 't1', pins: { gen: c.gen, manifest: '' }, scan: c.scan, path: c.path, ...c.answer,
  timing: { pass_ms: 0, merge_ms: 0, total_ms: 0, rows: 0, dirs: 0, shards: 1 },
})

describe('the ledger as owner regions', () => {
  it('folds newest-wins bands, releases and objects, and cuts a view\'s to its folder', async () => {
    const bands = effectiveBands(foldLatest((await loadLedger(env('g11'))).ownerRows).values())
    expect(bands).toEqual([
      { prefix: 'bk/a', owner: 'bob' }, { prefix: 'bk/a/x', owner: null }, { prefix: 'bk/b/k', owner: 'dave' }, { prefix: 'bk/c', owner: 'erin' },
      { prefix: 'bk/m/r', owner: 'carol' }, { prefix: 'zz', owner: 'alice' }, { prefix: 'zz/d', owner: 'alice' }, { prefix: 'zz/g', owner: null },
    ])
    expect(['', 'bk', 'bk/a', 'bk/a/x', 'bk/a/x/g1', 'zz', 'zz/d', 'nonesuch'].map(p => [p, viewRegions(bands, p)])).toEqual([
      ['', [{ prefix: 'bk/a', owner: 'bob' }, { prefix: 'bk/a/x', owner: null }, { prefix: 'bk/b/k', owner: 'dave' }, { prefix: 'bk/c', owner: 'erin' }, { prefix: 'bk/m/r', owner: 'carol' }, { prefix: 'zz', owner: 'alice' }, { prefix: 'zz/g', owner: null }]],
      ['bk', [{ prefix: 'bk/a', owner: 'bob' }, { prefix: 'bk/a/x', owner: null }, { prefix: 'bk/b/k', owner: 'dave' }, { prefix: 'bk/c', owner: 'erin' }, { prefix: 'bk/m/r', owner: 'carol' }]],
      ['bk/a', [{ prefix: 'bk/a', owner: 'bob' }, { prefix: 'bk/a/x', owner: null }]],
      // Under a release and nothing else: the rows' own slices, no region at all.
      ['bk/a/x', []],
      ['bk/a/x/g1', []],
      ['zz', [{ prefix: 'zz', owner: 'alice' }, { prefix: 'zz/g', owner: null }]],
      ['zz/d', [{ prefix: 'zz/d', owner: 'alice' }]],
      ['nonesuch', []],
    ])
    // A newer deeper assignment wins over an older ancestor; a newer ancestor over an older deeper one; ties by action.
    const row = (prefix: string, owner: string | null, ts: number, action_id: number) => ({ prefix, owner, ts, action_id })
    expect(effectiveBands([row('gs://b/', 'x', 5, 1), row('gs://b/c/', 'y', 6, 2), row('gs://b/d/', 'z', 4, 3), row('gs://b/e/', 'w', 5, 4)])).toEqual([
      { prefix: 'b', owner: 'x' }, { prefix: 'b/c', owner: 'y' }, { prefix: 'b/d', owner: 'x' }, { prefix: 'b/e', owner: 'w' },
    ])
  })

  it('scopes a request: a lens or a pool with the regions, a deployment without a ledger with none', async () => {
    expect(await vmOwnerScope(env('g11'), { path: 'bk/a', lens: 'bob' })).toEqual({ owners: { in: ['bob'] }, regions: [{ prefix: 'bk/a', owner: 'bob' }, { prefix: 'bk/a/x', owner: null }] })
    expect(await vmOwnerScope(env('g11'), { path: 'zz', owner: { not: ['alice'] } })).toEqual({ owners: { not_in: ['', 'alice'] }, regions: [{ prefix: 'zz', owner: 'alice' }, { prefix: 'zz/g', owner: null }] })
    expect(await vmOwnerScope(env('g11'), { path: 'bk/a/x', owner: 'unowned' })).toEqual({ owners: { in: [''] } })
    expect(await vmOwnerScope(env('g11'), { path: '' })).toBeUndefined()
    // No ledger tables (cw's D1): the scan's attribution alone.
    const { db } = await sqliteD1()
    expect(await vmOwnerScope({ DB: db } as Env, { path: '', owner: 'owned' })).toEqual({ owners: { not_in: [''] } })
    // `by=` under a lens: only that assigner's assignments (`user_emails` maps its address to the id); a pool ignores it.
    const { db: db2, raw } = await sqliteD1()
    withLedger(raw)
    raw.exec(`${sql([[1, 'gs://bk/a/', 'bob', 1]])}
      INSERT INTO actions (id, actor, ts, scan, pattern, set_owner, owner) VALUES (2, 'ann@x', 2, 's', 'gs://bk/c/', 1, 'bob');
      INSERT INTO owner_prefixes (action_id, prefix, owner, ts) VALUES (2, 'gs://bk/c/', 'bob', 2);
      CREATE TABLE IF NOT EXISTS user_emails (email TEXT PRIMARY KEY, user TEXT NOT NULL, who TEXT NOT NULL, ts INTEGER NOT NULL);
      INSERT INTO user_emails (email, user, who, ts) VALUES ('ann@x', 'ann', 'admin@x', 2);`)
    const e2 = { DB: db2 } as Env
    expect(await vmOwnerScope(e2, { path: 'bk', lens: 'bob', by: 'ann' })).toEqual({ owners: { in: ['bob'] }, regions: [{ prefix: 'bk/c', owner: 'bob' }] })
    expect(await vmOwnerScope(e2, { path: 'bk', owner: 'owned', by: 'ann' })).toEqual({ owners: { not_in: [''] }, regions: [{ prefix: 'bk/a', owner: 'bob' }, { prefix: 'bk/c', owner: 'bob' }] })
  })
})

describe.skipIf(!CLOUD_CLASSES)('owner scopes and breakdowns through VM mode are the index reader\'s', () => {
  it('vmd\'s answers (`fixtures/vm-owners/answers.json`): the regions the Worker sends, and every node both draw', async () => {
    const { cases } = await readJson<{ cases: Case[] }>('vm-owners/answers.json')
    const counts = { cases: 0, nodes: 0, others: 0, owners: 0, classBytes: 0, regions: 0, equal: 0 }
    const why: Record<string, number> = {}
    const unexplained: string[] = []
    for (const c of cases) {
      const sc = scopeOf(c)
      // What `vmd` was asked is what the Worker sends for the view.
      const scope = await vmOwnerScope(env(c.gen), { path: c.path, lens: sc.lens?.key, owner: sc.owner })
      expect([c.gen, c.path, c.scope, scope?.owners ?? null, scope?.regions ?? []]).toEqual([c.gen, c.path, c.scope, c.owners, c.regions])
      counts.regions += c.regions.length
      const [w, h, minArea] = CANVAS[c.answer.cell.share_log2!]!
      const body = subtreeBody(full(c), { date: c.scan, w, h, minArea, atten: 2, rootLabel: 'all buckets' })
      const idx = await buildView(env(c.gen), { date: c.scan, path: c.path, w, h, minArea, atten: 2, ...sc })
      const [got, want] = [drawn(body.tree, c.path), drawn(idx.tree, c.path)]
      const tag = `${c.gen} ${c.scan} ${c.path || '/'} ${c.scope} 2^-${c.answer.cell.share_log2}`
      // Why the index reader's node `p` differs (`a`: vmd's, `b`: its), each a rule of the index reader's own:
      const classify = (p: string, a: Drawn | undefined, b: Drawn | undefined): string => {
        // `g2`'s second scan (`v2-lens`): its `bk` row names no owner over objects that do, so the index reader's
        // folder and `bk` have none, and a lens, reading that user's rows, draws `bk/nest` with no `bk` above it.
        if (c.gen === 'g2' && c.scan === G2_S2 && (p === '' || p === 'bk' || p.startsWith('bk/nest') || p.startsWith('nest'))) return 'unsliced'
        const same = (i: number) => !!a && !!b && JSON.stringify(a[i]) === JSON.stringify(b[i])
        if (c.regions.length) {
          // Under a lens or a pool where the ledger moves bytes the index reader keeps the scan's attribution, scaled to
          // the node's bytes (`poolAgg`, `lensAgg`: owners and classes in proportion, fractional); vmd names the owner
          // each file is under by the ledger and sums its own classes. The sums agree.
          if (same(1) && same(2)) return 'ledger-mix'
          // With a class scope too, the index reader folds the bands' unscoped totals (`ownerAssignments`) into the
          // class-scoped sums (so its total, and the share every node is drawn against, is larger); vmd scopes every
          // file, and groups a node's slices by the owner the ledger names, so its class-scoped objects (each slice's
          // scaled and rounded) are grouped so too.
          if (c.classes) return 'ledger-classes'
          // A lens's unread ancestor of an assigned region: the index reader values it by the bands under it alone (a
          // lower bound: `lensAgg`, `mine` unread); vmd counts the user's own files there too.
          if (sc.lens && a && b && a[1] > b[1] && a[2] >= b[2]) return 'lens-unread'
        }
        return 'unexplained'
      }
      const differs = (kind: string, p: string, a: Drawn | undefined, b: Drawn | undefined) => {
        const k = classify(p, a, b)
        why[`${kind}:${k}`] = (why[`${kind}:${k}`] ?? 0) + 1
        if (k === 'unexplained') unexplained.push(`${tag} ${kind} ${p}: ${JSON.stringify(a)} vs ${JSON.stringify(b)}`)
      }
      counts.cases++
      for (const [p, g] of got.nodes) {
        const x = want.nodes.get(p)
        if (!x) { differs('vm-only', p, g, undefined); continue }
        counts.nodes++
        counts.owners += g[3].length
        counts.classBytes += Object.keys(g[4]).length
        if (JSON.stringify(g) === JSON.stringify(x)) counts.equal++
        else differs('node', p, g, x)
      }
      for (const [p, x] of want.nodes) if (!got.nodes.has(p)) differs('idx-only', p, undefined, x)
      for (const [p, g] of got.others) {
        const x = want.others.get(p)
        if (!x) continue
        counts.others++
        if (JSON.stringify(g.slice(1)) !== JSON.stringify(x.slice(1))) differs('other', p, g, x)
      }
    }
    expect(unexplained).toEqual([])
    // 314 views (846 regions asked), 1,727 nodes both draw (2,488 owners and 1,475 classes listed), 1,179 of them equal
    // field for field, and 39 `(other)`s both draw. Every other one classified: under the ledger, 487 nodes and 18
    // `(other)`s whose owners or classes the index reader scales and vmd sums (their bytes and objects equal), 42 nodes
    // and 3 `(other)`s with a class scope (and 4 nodes only vmd draws, under its smaller total), 3 lens values the index
    // reader bounds; and the fixtures' 38 unsliced. (`g2`'s `bk/m/twin`, an object its folder's row alone holds, is the
    // index reader's now that the pack carries it: specs/vm-mode.md §6.1.)
    expect({ counts, why }).toEqual({
      counts: { cases: 314, nodes: 1727, others: 39, owners: 2488, classBytes: 1475, regions: 846, equal: 1179 },
      why: {
        'node:ledger-mix': 487, 'other:ledger-mix': 18, 'node:ledger-classes': 42, 'other:ledger-classes': 3, 'vm-only:ledger-classes': 4,
        'node:lens-unread': 3, 'node:unsliced': 16, 'vm-only:unsliced': 12, 'idx-only:unsliced': 10,
      },
    })
  }, 300_000)

  it('a diff under a lens or a pool: the regions the Worker sends, its totals and every row both list', async () => {
    const { diffs } = await readJson<{ diffs: DiffCase[] }>('vm-owners/answers.json')
    const [w, h, minArea] = CANVAS[8]
    let rows = 0
    const why: Record<string, number> = {}
    const unexplained: string[] = []
    for (const c of diffs) {
      const sc = scopeOf(c)
      const scope = await vmOwnerScope(env(c.gen), { path: c.path, lens: sc.lens?.key, owner: sc.owner })
      expect([c.gen, c.path, c.scope, scope?.owners, scope?.regions ?? []]).toEqual([c.gen, c.path, c.scope, c.owners, c.regions])
      const a: VmAnswer = { v: 1, tenant: 't1', pins: { gen: c.gen, manifest: '' }, from: c.from, to: c.to, path: c.path, ...c.answer, timing: { pass_ms: 0, merge_ms: 0, total_ms: 0, rows: 0, dirs: 0, shards: 1 } }
      const vm = await vmDiffBody(a, { from: c.from, to: c.to, path: c.path, top: 10_000, summary: false })
      const idx = await buildDiff(env(c.gen), { from: c.from, to: c.to, path: c.path, w, h, minArea, atten: 2, top: 10_000, ...sc })
      const tag = `${c.gen} ${c.from}→${c.to} ${c.path || '/'} ${c.scope}`
      const side = (r: { bytes_before: number; bytes_after: number; objects_before: number; objects_after: number }) => [r.bytes_before, r.bytes_after, r.objects_before, r.objects_after]
      // The folder's totals, then each row both list (by path; `(other)`s are each side's own rest).
      const at = (p: string) => (c.path ? (p ? `${c.path}/${p}` : c.path) : p)
      const theirs = new Map(idx.rows.filter(r => !r.path.endsWith('(other)')).map(r => [r.path, r]))
      const pairs: [string, number[], number[]][] = [['', side(vm), side(idx)]]
      for (const r of vm.rows) {
        const x = theirs.get(r.path)
        if (x && !r.path.endsWith('(other)')) pairs.push([r.path, side(r), side(x)])
      }
      for (const [p, g, x] of pairs) {
        rows++
        if (JSON.stringify(g) === JSON.stringify(x)) continue
        // `g2`'s second scan, whose `bk` row names no owner over objects that do (a lens reads no row for it, a pool reads
        // it as unowned), as in the views.
        const k = c.gen === 'g2' && (c.from === G2_S2 || c.to === G2_S2) && (at(p) === '' || at(p) === 'bk') ? 'unsliced' : 'unexplained'
        why[k] = (why[k] ?? 0) + 1
        if (k === 'unexplained') unexplained.push(`${tag} ${p || '/'}: ${JSON.stringify(g)} vs ${JSON.stringify(x)}`)
      }
    }
    expect(unexplained).toEqual([])
    // 48 diffs (each pair of consecutive scans, the root and `bk`, every lens and pool): 205 totals and rows both list,
    // all equal (`g2`'s `bk/m/twin` too: the pack carries the object its folder's row holds, specs/vm-mode.md §6.1) but
    // 4 of `g2`'s unsliced second scan.
    expect([diffs.length, rows, why]).toEqual([48, 205, { unsliced: 4 }])
  }, 300_000)

  it('a class-scoped series\' points are the index reader\'s: a path\'s, and a filter\'s match roots\' summed', async () => {
    const { series } = await readJson<{ series: SeriesCase[] }>('vm-owners/answers.json')
    let points = 0
    for (const s of series) {
      const a = { v: 1, tenant: 't1', pins: { gen: s.gen, manifest: '' }, path: s.path, ...s.answer, timing: { pass_ms: 0, total_ms: 0, rows: 0, shards: 1 } } as VmSeries
      const got = seriesPoints(a, false).points
      const classes = new Set(s.classes.map(String)) as ClassScope
      const want = []
      // `api/series.ts`' point: one row per match root, a root absent from the scan adding nothing, none when none is in it.
      for (const date of s.answer.scans) {
        const parts = await Promise.all((s.paths ?? [s.path]).map(path => readRootAgg(env(s.gen), { date, path, classes })))
        if (parts.some(Boolean)) want.push({ date, b: parts.reduce((n, p) => n + (p?.b ?? 0), 0), o: parts.reduce((n, p) => n + (p?.o ?? 0), 0) })
      }
      expect([s.path, s.paths ?? null, s.classes, got]).toEqual([s.path, s.paths ?? null, s.classes, want])
      points += got.length
    }
    expect([series.length, series.filter(s => s.paths).length, points]).toEqual([44, 12, 108])
  }, 120_000)

  it('`/api/series` with `cl=`: a path\'s and a filter\'s match roots\' from vmd, the body the index reader\'s; a filter with no match roots refused as the index reader refuses it', async () => {
    const { series: cases } = await readJson<{ series: SeriesCase[] }>('vm-owners/answers.json')
    const PINS = { gen: 'g11', manifest: 'm.json' }
    const scans = cases[0].answer.scans
    const clOf = (cls: number[]) => classKey(new Set(cls.map(String)) as ClassScope)
    // The fake `vmd`: the pinned answer to the request's path, match roots and classes; it echoes `paths` as `vmd` does.
    const vmd = fakeVmd({
      status: () => ({ tenant: 't1', state: 'hot', current: { pins: PINS, scans: scans.length, newest: scans.at(-1)!, classes: [1, 2, 3, 4] } }),
      series: b => {
        const c = cases.find(c => c.path === b.path && JSON.stringify(c.paths ?? null) === JSON.stringify(b.paths ?? null) && JSON.stringify(c.classes) === JSON.stringify(b.classes))
        if (!c || b.q) return { status: 500, body: { error: 'test', message: `no pinned answer for ${JSON.stringify(b)}` } }
        return { status: 200, body: { v: 1, tenant: 't1', pins: PINS, path: b.path, ...(b.paths ? { paths: b.paths } : {}), ...c.answer, timing: { pass_ms: 1, total_ms: 1, rows: 0, shards: 1 } } }
      },
    })
    try {
      const kv = new Map<string, string>()
      const e = { ...env('g11'), ...VM_ENV, GCS_HMAC_KEY_ID: 'k', GCS_HMAC_SECRET: 's', STORE_BUCKET: 'my-data', SERVED_R2: '1', CACHE_KV: { get: async (k: string) => kv.get(k) ?? null, put: async (k: string, body: string) => { kv.set(k, body) } } as unknown as KVNamespace } as Env
      const ask = async (qs: string, vm: boolean) => {
        const r = await series({ request: new Request(`http://localhost/api/series?${qs}`, vm ? { headers: { cookie: 'disky_be=vm' } } : {}), env: e })
        return { status: r.status, ...beOfResponse(r), text: await r.text() }
      }
      let n = 0
      for (const c of cases) {
        const p = new URLSearchParams({ path: c.path, cl: clOf(c.classes) })
        if (c.paths) p.set('paths', c.paths.join(','))
        const [idx, vm] = [await ask(`${p}`, false), await ask(`${p}`, true)]
        expect([`${p}`, vm]).toEqual([`${p}`, { status: 200, be: 'vm', text: idx.text }])
        n++
      }
      // A filter's: its match roots in the scope (never its query, which `vmd` would sum by each scan's own matches), or,
      // with none, the index reader's refusal, saying why `vmd` wasn't asked.
      const before = vmd.series.length
      const roots = new URLSearchParams({ path: '', q: 'x', paths: 'bk/a,zz/d', cl: clOf([1]) })
      const [ri, rv] = [await ask(`${roots}`, false), await ask(`${roots}`, true)]
      expect([rv.status, rv.be, rv.text]).toEqual([200, 'vm', ri.text])
      expect(vmd.series.slice(before).map(s => [s.path, s.q ?? null, s.paths, s.classes])).toEqual([['', null, ['bk/a', 'zz/d'], [1]]])
      const bare = new URLSearchParams({ path: '', q: 'x', cl: clOf([1]) })
      const [bi, bv] = [await ask(`${bare}`, false), await ask(`${bare}`, true)]
      expect([bi.status, bv]).toEqual([400, { ...bi, be: 'idx-fallback', note: 'class scope under a name filter (cl= with q=): a filter\'s class-scoped series is its match roots\' (paths=), and none were sent' }])
      expect([n, vmd.series.length]).toEqual([44, 45])
    } finally {
      vmd.restore()
    }
  }, 120_000)

  it('`/api/series` under a lens or a pool: from vmd with the ledger\'s regions, every point the index reader\'s but where it scales the scan\'s attribution', async () => {
    const { owner_series: cases } = await readJson<{ owner_series: OwnerSeriesCase[] }>('vm-owners/answers.json')
    const canon = (v: unknown): string => JSON.stringify(v ?? null, (_, x) => (x && typeof x === 'object' && !Array.isArray(x) ? Object.fromEntries(Object.entries(x).sort(([a], [b]) => (a < b ? -1 : 1))) : x))
    const clOf = (cls: number[]) => classKey(new Set(cls.map(String)) as ClassScope)
    const counts = { cases: 0, points: 0, equal: 0, asked: 0 }
    const why: Record<string, number> = {}
    const unexplained: string[] = []
    for (const gen of ['g2', 'g11']) {
      const mine = cases.filter(c => c.gen === gen)
      const PINS = { gen, manifest: 'm.json' }
      const scans = mine[0].answer.scans
      resetVmd()
      // The fake `vmd`: the pinned answer to the request's path, match roots or query, owners, regions and classes,
      // echoing its scope as `vmd` does.
      const vmd = fakeVmd({
        status: () => ({ tenant: 't1', state: 'hot', current: { pins: PINS, scans: scans.length, newest: scans.at(-1)!, classes: [1, 2, 3, 4] } }),
        series: b => {
          const c = mine.find(c => c.path === b.path && canon(c.paths) === canon(b.paths) && canon(c.q) === canon(b.q) && canon(c.owners) === canon(b.owners)
            && canon(c.regions.length ? c.regions : null) === canon(b.owner_regions) && canon(c.classes) === canon(b.classes))
          if (!c) return { status: 500, body: { error: 'test', message: `no pinned answer for ${canon(b)}` } }
          return { status: 200, body: { v: 1, tenant: 't1', pins: PINS, path: b.path, owners: b.owners, ...(b.paths ? { paths: b.paths } : {}), ...(b.q ? { q: b.q } : {}), ...c.answer, timing: { pass_ms: 1, total_ms: 1, rows: 0, shards: 1 } } }
        },
      })
      try {
        const kv = new Map<string, string>()
        const e = { ...env(gen), ...VM_ENV, GCS_HMAC_KEY_ID: 'k', GCS_HMAC_SECRET: 's', STORE_BUCKET: 'my-data', SERVED_R2: '1', CACHE_KV: { get: async (k: string) => kv.get(k) ?? null, put: async (k: string, body: string) => { kv.set(k, body) } } as unknown as KVNamespace } as Env
        const ask = async (qs: string, vm: boolean) => {
          const r = await series({ request: new Request(`http://localhost/api/series?${qs}`, vm ? { headers: { cookie: 'disky_be=vm' } } : {}), env: e })
          return { status: r.status, ...beOfResponse(r), text: await r.text() }
        }
        type Body = { points: { date: string; bytes: number; objects: number }[] }
        // A name filter's (a pool's) is asked of `vmd` with its query; with no static name index here, the index reader
        // refuses it without match roots, so only the request and the points are checked.
        for (const c of mine) {
          const sc = scopeOf(c)
          const p = new URLSearchParams({ path: c.path })
          if (sc.lens) p.set('lens', `user:${sc.lens.key}`)
          if (sc.owner) p.set('o', typeof sc.owner === 'string' ? sc.owner : `!${sc.owner.not.join(',')}`)
          if (c.classes) p.set('cl', clOf(c.classes))
          if (c.paths) p.set('paths', c.paths.join(','))
          if (c.q) p.set('q', c.q.alts[0][0].kind === 'sub' ? c.q.alts[0][0].text + (c.q.neg.length ? ` -${(c.q.neg[0] as { text: string }).text}` : '') : '')
          const before = vmd.series.length
          const vm = await ask(`${p}`, true)
          expect([`${p}`, vm.status, vm.be, vm.note ?? null]).toEqual([`${p}`, 200, 'vm', null])
          const sent = vmd.series.slice(before)
          // A filter holding on its folder, on a deployment without a static name index: the index reader answers the
          // folder's plain series in the scope, and so does the Worker (the folder's pinned case), from the entry the
          // folder's own request kept (one key: nothing keys it by the query), so `vmd` isn't asked again.
          const asked = c.q && !sent[0]?.q ? mine.find(x => !x.q && !x.paths && x.path === c.path && x.scope === c.scope && canon(x.classes) === canon(c.classes))! : c
          if (asked === c) {
            expect([`${p}`, sent.length, canon(sent[0]?.owners), canon(sent[0]?.owner_regions)]).toEqual([`${p}`, 1, canon(c.owners), canon(c.regions.length ? c.regions : null)])
            counts.asked++
          } else {
            expect([`${p}`, sent.length]).toEqual([`${p}`, 0])
          }
          const got = (JSON.parse(vm.text) as Body).points
          const a = { v: 1, tenant: 't1', pins: PINS, path: asked.path, ...asked.answer, timing: { pass_ms: 0, total_ms: 0, rows: 0, shards: 1 } } as VmSeries
          expect([`${p}`, got.map(x => ({ date: x.date, b: x.bytes, o: x.objects }))]).toEqual([`${p}`, seriesPoints(a, false, !!asked.q, !!sc.lens).points])
          if (asked.q) continue
          const idx = await ask(`${p}`, false)
          expect([`${p}`, idx.status]).toEqual([`${p}`, 200])
          const want = (JSON.parse(idx.text) as Body).points
          // The rest of the body is the index reader's, points aside, and the scans whose point the index reader failed
          // to read (`failed`: a lens's covering assignment wanting the total of a path the scan doesn't hold, which its
          // fold, `owners.ts` `value`, throws on).
          const failed = new Set((JSON.parse(idx.text) as { failed?: string[] }).failed ?? [])
          expect([`${p}`, { ...JSON.parse(vm.text), points: null }]).toEqual([`${p}`, { ...JSON.parse(idx.text), points: null, failed: undefined }])
          counts.cases++
          const dates = [...new Set([...got, ...want].map(x => x.date))].sort()
          for (const d of dates) {
            const [g, x] = [got.find(y => y.date === d), want.find(y => y.date === d)]
            counts.points++
            if (JSON.stringify(g) === JSON.stringify(x)) { counts.equal++; continue }
            // `g2`'s second scan: its directory rows name no owner over objects that do, so the index reader's pools
            // there (the ledger's releases valued by those rows' attribution) and its lenses don't see the objects'.
            // With a class scope under the ledger, the index reader folds the bands' unscoped totals into class-scoped
            // sums (as in the views); `vmd` scopes every file.
            // And the index reader's floating point: a lens's bytes scaled to the node (`lensAgg`) off by less than a byte.
            const float = !!g && !!x && g.objects === x.objects && Math.abs(g.bytes - x.bytes) < 0.5 && Number.isInteger(g.bytes) && !Number.isInteger(x.bytes)
            const k = failed.has(d) && !x ? 'idx-failed' : float ? 'idx-float' : gen === 'g2' && d === G2_S2 ? 'unsliced' : c.classes && c.regions.length ? 'ledger-classes' : 'unexplained'
            why[k] = (why[k] ?? 0) + 1
            if (k === 'unexplained') unexplained.push(`${gen} ${p} ${d}: ${JSON.stringify(g)} vs ${JSON.stringify(x)}`)
          }
        }
        // A lens under a name filter with no match roots: the index reader refuses it, and `vmd` isn't asked.
        const before = vmd.series.length
        const bare = new URLSearchParams({ path: '', q: 'f', lens: 'user:alice' })
        const [bi, bv] = [await ask(`${bare}`, false), await ask(`${bare}`, true)]
        expect([bi.status, bv, vmd.series.length - before]).toEqual([400, { ...bi, be: 'idx-fallback', note: 'user lens under a name filter (lens= with q=): a filter\'s lens series is its match roots\' (paths=), and none were sent' }, 0])
      } finally {
        vmd.restore()
      }
    }
    expect(unexplained).toEqual([])
    // 142 pinned series, 139 asked of `vmd` (the 3 filters holding on `bk/flat` are its plain case's, kept), 133 against
    // the index reader (every path's and match roots' case, and those 3): of their 336 points, 316 equal, and the rest
    // the index reader's own: 15 class-scoped points under the ledger (`g11`'s pool), 4 a lens's floating-point residue,
    // 1 it failed to read.
    expect({ counts, why }).toEqual({ counts: { cases: 133, points: 336, equal: 316, asked: 139 }, why: { 'idx-failed': 1, 'idx-float': 4, 'ledger-classes': 15 } })
  }, 300_000)

  it('provenance hydrated over vmd\'s own owners (as `/api/subtree` does) is the index reader\'s wherever both name one top owner', async () => {
    const { cases } = await readJson<{ cases: Case[] }>('vm-owners/answers.json')
    // Each fixture's attribution sidecar (`attr.tsv`): `g2`'s as `vmSeries.test.ts`' (the bucket alice's, deeper prefixes
    // of bob's, carol's source left out); `g11`'s the bucket bob's, its owners' directories theirs, `erin` none.
    const ATTR: Record<string, string[]> = {
      g2: ['bk\talice\trule\tr1', 'bk/m/big/b\tbob\twandb-run\tent/p/1', 'bk/m/split\tbob\tmanual\t', 'bk/s\tcarol\t\t', 'bk/w\tbob\tmanual\t', 'bk/w/d0001\tbob\trule\tr2'],
      g11: ['bk\tbob\trule\tr1', 'bk/a\talice\twandb-run\tent/p/2', 'bk/a/x\tcarol\tmanual\t', 'bk/m\tdave\trule\tr3', 'zz\talice\trule\tr4', 'zz/d\tbob\tmanual\t'],
    }
    // The scans' sidecar indexes are memoized per isolate (`extras.ts`): the earlier tests read them absent.
    clearIsolate()
    const counts = { views: 0, owned: 0, nodes: 0, idx: 0, vm: 0, equal: 0 }
    const why: Record<string, number> = {}
    const unexplained: string[] = []
    /** A tree's drawn nodes by path: provenance, and the top owner as `hydrateProvenance` / `buildView` read it (the
     *  first listed holding a byte). */
    const tops = (t: ViewNode, path: string) => {
      const out = new Map<string, { pv: string | null; top: string | null; owners: [string, number][] }>()
      const walk = (n: ViewNode, p: string) => {
        const top = n.owners?.[0] && n.owners[0][1] > 0 ? n.owners[0][0] : null
        out.set(p, { pv: n.provenance ? JSON.stringify(n.provenance) : null, top, owners: n.owners ?? [] })
        for (const c of n.children ?? []) if (!(c.name === '(other)' && c.folded !== undefined)) walk(c, p ? `${p}/${c.name}` : c.name)
      }
      walk(t, path)
      return out
    }
    for (const c of cases) {
      const e = { ...env(c.gen), SERVED_R2: '1', INDEX_R2: withAttribution(fixtureR2('iv'), [c.scan], ATTR[c.gen]) } as Env
      const [w, h, minArea] = CANVAS[c.answer.cell.share_log2!]!
      const body = subtreeBody(full(c), { date: c.scan, w, h, minArea, atten: 2, rootLabel: 'all buckets' })
      // The route's hydration (`api/subtree.ts`): the scan's attribution over the view, read when a node carries owners.
      if (carriesOwners(body.tree)) {
        counts.owned++
        const ex = await extrasFor(asOfScans(e, [c.scan]), c.scan, c.path)
        if (!ex) throw new Error(`${c.gen} ${c.scan}: no attribution`)
        hydrateProvenance(body.tree, c.path, ex)
      }
      const idx = await buildView(e, { date: c.scan, path: c.path, w, h, minArea, atten: 2, ...scopeOf(c) })
      const [got, want] = [tops(body.tree, c.path), tops(idx.tree, c.path)]
      counts.views++
      for (const [p, g] of got) {
        const x = want.get(p)
        if (!x) continue
        counts.nodes++
        if (x.pv) counts.idx++
        if (g.pv) counts.vm++
        if (g.pv === x.pv) { counts.equal++; continue }
        // Where the provenance differs, the top owners do: the same owners with a tie the two order differently, or, under
        // the ledger's regions, owners that differ (the first test's `ledger-mix`: the index reader keeps the scan's
        // attribution scaled to the node, `vmd` names each file's owner by the ledger, so its top may be an owner the
        // attribution has no prefix for).
        const same = JSON.stringify([...g.owners].sort()) === JSON.stringify([...x.owners].sort())
        const k = g.top === x.top ? 'unexplained' : same ? 'tie' : c.regions.length ? 'ledger' : 'unexplained'
        const kind = c.scope.startsWith('lens:') ? 'lens' : c.scope.startsWith('cl:') ? 'class' : c.scope === 'plain' ? 'plain' : 'pool'
        why[`${k}:${kind}`] = (why[`${k}:${kind}`] ?? 0) + 1
        if (k === 'unexplained') unexplained.push(`${c.gen} ${c.scan} ${c.path || '/'} ${c.scope} ${p}: ${JSON.stringify(g)} vs ${JSON.stringify(x)}`)
      }
    }
    expect(unexplained).toEqual([])
    // 314 views, 300 with owners on some node; of the 1,727 nodes both draw, the index reader attributes 1,088 and the
    // hydration over `vmd`'s owners 1,037, and 1,535 are equal (every plain, class-scoped and lens view's node); the other
    // 192 are pools' nodes whose owners the ledger moves, each side's top its own rule's.
    expect({ counts, why }).toEqual({ counts: { views: 314, owned: 300, nodes: 1727, idx: 1088, vm: 1037, equal: 1535 }, why: { 'ledger:pool': 192 } })
  }, 300_000)
})
