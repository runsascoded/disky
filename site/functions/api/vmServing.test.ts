import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest'
import type { Env } from '../_lib/auth'
import { sqliteD1 } from '../_lib/testD1'
import { type D1Variant, fixtureR2, readJson, seedGeneration } from '../_lib/testStore'
import { A as UA, C as UC, unionDeployment, Z as UZ } from '../_lib/testUnion'
import { deltaAnswer, fakeVmd, type FakeVmd, seriesOver, type Sides, sidesAt, VM_ENV } from '../_lib/testVmd'
import { subtreeBody, type VmAnswer, type VmPins } from '../_lib/vmAdapter'
import { beOfResponse, resetVmd, VM_OFF_NOTE, vmDiffBody, VMD, VMD_NO_FILTER, VMD_NO_OWNER_SERIES, VMD_NO_REBASE, type VmdStatus, vmMeta } from '../_lib/vmServe'
import { onRequestGet as diff } from './diff'
import { onRequestGet as series } from './series'
import { onRequestGet as subtree } from './subtree'

vi.mock('@rdub/file-tree/stores/s3', async () => ({ S3Store: (await import('../_lib/testStore')).S3Store }))

// VM mode beside the indexes (specs/vm-pilot.md step 4) through the routes, over `fixtures/v2-diff/`'s two scans of
// bucket `bk` and a fake `vmd` (`testVmd.ts`): a session pinned `vm` is answered by `vmd` and says so; an `idx` one by
// the index reader, never from a `vm` answer's cache entry; a `vm` session `vmd` can't answer falls back, saying why.
// A series from `vmd` is the index reader's body, byte for byte.

const A = '2026-09-28T0001'
const B = '2026-09-29T0001'
const PINS: VmPins = { gen: 'g9', manifest: 'm9.json' }
const FILES = (scan: string) => ({ path: { parquet: `v2-diff/${scan}/path-index.parquet`, groups: `v2-diff/${scan}/path-index.groups.json` }, bysize: { parquet: `v2-diff/${scan}/path-index-bysize.parquet`, groups: `v2-diff/${scan}/path-index-bysize.groups.json` } })

let base: Env
let kv: Map<string, string>

beforeAll(async () => {
  ;(globalThis as unknown as { caches: unknown }).caches = { default: { match: async () => undefined, put: async () => {} } }
  const { db, raw } = await sqliteD1()
  for (const [scan, date] of [['a', A], ['b', B]]) seedGeneration(raw, { date, gen: `g${scan}`, dir: `cw-l2/${date}/index/g${scan}`, variants: await readJson<Record<string, D1Variant>>(`v2-diff/${scan}/d1.json`), files: FILES(scan) })
  base = { DB: db, ROOT_LABEL: 'root', GCS_HMAC_KEY_ID: 'k', GCS_HMAC_SECRET: 's', STORE_BUCKET: 'my-data' } as Env
})

const HOT: VmdStatus = { tenant: 't1', state: 'hot', current: { pins: PINS, scans: 2, newest: B, classes: [1, 2, 3, 4] } }
const VIEW: VmAnswer = {
  v: 1, tenant: 't1', pins: PINS, scan: A, path: '', cell: { share: [12, 983_040], atten_log2: 1 },
  total: { bytes: 2048, objects: 9 }, nodes: 2,
  tree: { name: '', kind: 'dir', bytes: 2048, objects: 9, children: [{ name: 'bk', kind: 'dir', bytes: 2048, objects: 9, children: [{ name: 'keep', kind: 'dir', bytes: 2048, objects: 9 }] }] },
  timing: { pass_ms: 3, merge_ms: 0, brk_ms: 0.2, total_ms: 3.2, rows: 9, dirs: 4, shards: 1 },
}
const DIFF: VmAnswer = {
  v: 1, tenant: 't1', pins: PINS, from: A, to: B, path: 'bk', cell: { share: [12, 983_040], atten_log2: 1 },
  total: { bytes: 300, objects: 3, bytes_to: 100, objects_to: 1 }, nodes: 2,
  tree: { name: 'bk', kind: 'dir', bytes: 300, objects: 3, bytes_to: 100, objects_to: 1, children: [{ name: 'del', kind: 'dir', bytes: 200, objects: 2, bytes_to: 0, objects_to: 0 }, { name: 'keep', kind: 'dir', bytes: 100, objects: 1, bytes_to: 100, objects_to: 1 }] },
  timing: { pass_ms: 4, merge_ms: 0, total_ms: 4.4, rows: 4, dirs: 2, shards: 1 },
}

const REAL = VMD.fetch
let vmd: FakeVmd
beforeEach(() => {
  resetVmd()
  kv = new Map()
  vmd = fakeVmd({ status: () => HOT, view: b => ({ status: 200, body: b.scan ? VIEW : DIFF }) })
})
afterEach(() => { VMD.fetch = REAL })

const envOf = (vm: boolean): Env => ({
  ...base,
  CACHE_KV: { get: async (k: string) => kv.get(k) ?? null, put: async (k: string, body: string) => { kv.set(k, body) } } as unknown as KVNamespace,
  ...(vm ? VM_ENV : {}),
})
const get = (route: typeof subtree, qs: string, o: { vm?: boolean; cookie?: string; waitUntil?: (p: Promise<unknown>) => void } = {}) =>
  route({ request: new Request(`http://localhost/api/x?${qs}`, o.cookie ? { headers: { cookie: o.cookie } } : {}), env: envOf(o.vm ?? true), ...(o.waitUntil ? { waitUntil: o.waitUntil } : {}) })
const read = async (r: Response) => ({ status: r.status, ...beOfResponse(r), body: await r.json() as Record<string, unknown> })

const MAP = `date=${A}&path=&w=1280&h=768`
const MAP_VM = { ...subtreeBody(VIEW, { date: A, w: 1280, h: 768, minArea: 12, atten: 2, rootLabel: 'root' }), vm: vmMeta(VIEW) }

describe('/api/subtree', () => {
  it('a `vm` session is answered by vmd; an `idx` one by the index reader, never from the `vm` entry', async () => {
    const plain = await read(await get(subtree, MAP, { vm: false }))
    expect([plain.status, plain.be, plain.note]).toEqual([200, undefined, undefined])
    const idx = await read(await get(subtree, MAP))
    expect(idx).toEqual({ ...plain, be: 'idx' })
    expect(vmd.calls).toEqual([])

    expect(await read(await get(subtree, MAP, { cookie: 'disky_be=vm' }))).toEqual({ status: 200, be: 'vm', body: MAP_VM })
    expect(vmd.views).toEqual([{ pins: PINS, scan: A, path: '', cell: { share: [12, 983_040], atten_log2: 1, max_nodes: VMD.maxNodes }, deadline_ms: VMD.deadlineMs, ages: true, breakdown: true }])

    // Each session again, both answers now in the cache: the `idx` session still gets the index reader's, and the `vm`
    // one `vmd`'s from its own entry (no second view).
    expect(await read(await get(subtree, MAP))).toEqual({ ...plain, be: 'idx' })
    expect(await read(await get(subtree, `${MAP}&be=vm`))).toEqual({ status: 200, be: 'vm', body: MAP_VM })
    expect(vmd.calls).toEqual(['GET /v1/status', 'POST /v1/view'])
  })

  it('`Server-Timing` carries the bytes vmd\'s reply took on the wire, when it says', async () => {
    const bytes = (r: Response) => (r.headers.get('server-timing') ?? '').split(/,\s*/).filter(e => e.startsWith('vmd-bytes;'))
    vmd = fakeVmd({ status: () => HOT, view: () => ({ status: 200, body: VIEW }), wireBytes: 5120 })
    expect(bytes(await get(subtree, MAP, { cookie: 'disky_be=vm' }))).toEqual(['vmd-bytes;dur=5120'])
    resetVmd()
    kv.clear()
    // A large reply the tunnel re-chunked: no `content-length`, `vmd`'s `x-disky-bytes`.
    vmd = fakeVmd({ status: () => HOT, view: () => ({ status: 200, body: VIEW }), sentBytes: 40960 })
    expect(bytes(await get(subtree, MAP, { cookie: 'disky_be=vm' }))).toEqual(['vmd-bytes;dur=40960'])
    resetVmd()
    kv.clear()
    vmd = fakeVmd({ status: () => HOT, view: () => ({ status: 200, body: VIEW }) })
    expect(bytes(await get(subtree, MAP, { cookie: 'disky_be=vm' }))).toEqual([])
  })

  it('a `vm` session vmd can\'t answer falls back, saying why', async () => {
    const plain = await read(await get(subtree, MAP, { vm: false }))
    VMD.fetch = async () => { throw new Error('connect refused') }
    expect(await read(await get(subtree, MAP, { cookie: 'disky_be=vm' }))).toEqual({ ...plain, be: 'idx-fallback', note: 'vmd unreachable: connect refused' })
    resetVmd()
    vmd = fakeVmd({ status: () => ({ ...HOT, current: { ...HOT.current!, newest: '2026-09-01T0000' } }) })
    const later: Promise<unknown>[] = []
    expect(await read(await get(subtree, MAP, { cookie: 'disky_be=vm', waitUntil: p => { later.push(p) } }))).toEqual({ ...plain, be: 'idx-fallback', note: `scan ${A} is newer than vmd's pack (newest 2026-09-01T0000)` })
    // A pack older than the scan asked also asks vmd for the tenant's pack sync, in the background.
    await Promise.all(later)
    expect([vmd.calls, vmd.syncs]).toEqual([['GET /v1/status', 'POST /v1/sync'], [{ scan: A }]])
  })

  it('VM mode off: `?be=vm` is ignored with a note, and no backend is named', async () => {
    const plain = await read(await get(subtree, MAP, { vm: false }))
    expect(await read(await get(subtree, `${MAP}&be=vm`, { vm: false }))).toEqual({ ...plain, note: VM_OFF_NOTE })
    expect(vmd.calls).toEqual([])
  })
})

describe('/api/diff', () => {
  const D = `from=${A}&to=${B}&path=bk&w=1280&h=768&dm=max`

  it('a `vm` session\'s diff and its summary come from vmd', async () => {
    expect(await read(await get(diff, D, { cookie: 'disky_be=vm' }))).toEqual({ status: 200, be: 'vm', body: await vmDiffBody(DIFF, { from: A, to: B, path: 'bk', top: 500, summary: false }) })
    expect(await read(await get(diff, `${D}&summary=1`, { cookie: 'disky_be=vm' }))).toEqual({ status: 200, be: 'vm', body: await vmDiffBody(DIFF, { from: A, to: B, path: 'bk', top: 500, summary: true }) })
    expect(vmd.views).toEqual([
      { pins: PINS, from: A, to: B, path: 'bk', cell: { share: [12, 983_040], atten_log2: 1, max_nodes: VMD.maxNodes }, deadline_ms: VMD.deadlineMs },
      { pins: PINS, from: A, to: B, path: 'bk', cell: { share: [12, 983_040], atten_log2: 1, depth: 1, max_nodes: VMD.maxNodes }, deadline_ms: VMD.deadlineMs },
    ])
  })

  it('an `idx` session\'s diff is the index reader\'s', async () => {
    const plain = await read(await get(diff, D, { vm: false }))
    expect([plain.status, (plain.body.rows as unknown[]).length > 0]).toEqual([200, true])
    await get(diff, D, { cookie: 'disky_be=vm' })
    expect(await read(await get(diff, D))).toEqual({ ...plain, be: 'idx' })
  })
})

describe('a name filter (`q=`)', () => {
  const KEEP = { alts: [[{ kind: 'sub', text: 'keep' }]], neg: [] }
  const FVIEW: VmAnswer = {
    ...VIEW, tree: { name: '', kind: 'dir', bytes: 2048, objects: 9, children: [{ name: 'bk', kind: 'dir', bytes: 2048, objects: 9, children: [{ name: 'keep', kind: 'dir', bytes: 2048, objects: 9, matched: true }] }] },
    matched: [{ path: 'bk/keep', bytes: 2048, objects: 9 }], match_count: { count: 1, bytes: 2048, objects: 9 }, excluded: [], q_rebased: true,
  }
  const FDIFF: VmAnswer = { ...DIFF, matched: [{ path: 'bk/keep', bytes: 100, objects: 1, bytes_to: 100, objects_to: 1, on: 3 }], match_count: { count: 1, bytes: 100, objects: 1 }, q_rebased: true }

  it('a `vm` session\'s filtered map and diff come from vmd: the query sent as its `QueryAst`, the bodies with the index reader\'s match fields', async () => {
    vmd = fakeVmd({ status: () => HOT, view: b => ({ status: 200, body: b.scan ? FVIEW : FDIFF }) })
    const map = await read(await get(subtree, `${MAP}&q=keep`, { cookie: 'disky_be=vm' }))
    const d = await read(await get(diff, `from=${A}&to=${B}&path=bk&w=1280&h=768&q=keep`, { cookie: 'disky_be=vm' }))
    expect([vmd.views.map(v => v.q), map.status, map.be, map.body.q, map.body.matches, map.body.matched, map.body.matchCount, d.status, d.be, d.body.q, d.body.matched, d.body.matchCount]).toEqual([
      [KEEP, KEEP], 200, 'vm', 'keep', ['bk/keep'], [{ path: 'bk/keep', bytes: 2048, objects: 9 }], { count: 1, bytes: 2048, objects: 9 },
      200, 'vm', 'keep', [{ path: 'bk/keep', bytes: 100, objects: 1 }], { count: 1, bytes: 100, objects: 1 },
    ])
  })

  it('a vmd that predates the rebased rule (no `q_rebased`) leaves a filtered map and diff to the index reader, saying why', async () => {
    const old = (a: VmAnswer): VmAnswer => ({ ...a, q_rebased: undefined })
    vmd = fakeVmd({ status: () => HOT, view: b => ({ status: 200, body: old(b.scan ? FVIEW : FDIFF) }) })
    const [mapQs, diffQs] = [`${MAP}&q=keep`, `from=${A}&to=${B}&path=bk&w=1280&h=768&q=keep`]
    const [map, d] = [await read(await get(subtree, mapQs, { vm: false })), await read(await get(diff, diffQs, { vm: false }))]
    expect([await read(await get(subtree, mapQs, { cookie: 'disky_be=vm' })), await read(await get(diff, diffQs, { cookie: 'disky_be=vm' }))])
      .toEqual([{ ...map, be: 'idx-fallback', note: VMD_NO_REBASE }, { ...d, be: 'idx-fallback', note: VMD_NO_REBASE }])
    expect(vmd.calls).toEqual(['GET /v1/status', 'POST /v1/view', 'POST /v1/view'])
  })

  it('a query outside vmd\'s language (a regex) is the index reader\'s, saying why', async () => {
    const plain = await read(await get(subtree, `${MAP}&q=${encodeURIComponent('/ke+p/')}`, { vm: false }))
    expect(await read(await get(subtree, `${MAP}&q=${encodeURIComponent('/ke+p/')}`, { cookie: 'disky_be=vm' })))
      .toEqual({ ...plain, be: 'idx-fallback', note: 'name filter (q=): a glob or regex isn\'t in vmd\'s search language (specs/vm-mode.md 4.4)' })
    expect(vmd.views).toEqual([])
  })
})

describe('/api/diff, the Δ map (`dm=delta`) where the index reader answers it by descent', () => {
  // The interval store's `g2` (the descent's fixture), `DIFF_DESCENT` on: a `vm` session's Δ map is `vmd`'s (the fake
  // draws it by the rule's reference, `deltaAnswer`), never the index reader's.
  const [F, T] = ['2026-09-30T0008', '2026-09-30T0009']
  const IV_PINS: VmPins = { gen: 'g2', manifest: 'm.json' }
  let iv: Env
  let sides: [Sides, Sides]
  beforeAll(async () => {
    iv = { ...base, PATH_STORE: 'intervals', INTERVAL_STORE_GEN: 'g2', INDEX_R2: fixtureR2('iv'), DIFF_DESCENT: '1' } as Env
    sides = [await sidesAt(iv, F), await sidesAt(iv, T)]
  })
  const at = (qs: string, cookie?: string, env?: Env) =>
    diff({ request: new Request(`http://localhost/api/diff?${qs}`, cookie ? { headers: { cookie } } : {}), env: { ...(env ?? iv), CACHE_KV: envOf(true).CACHE_KV, ...VM_ENV } })
  const Q = `from=${F}&to=${T}&path=bk&w=128&h=128&minArea=16`
  // 128 · 128 / 16 = 2^10: the share is the descent's floor exactly.
  const CELL = { share: [16, 16_384] as [number, number], atten_log2: 1, max_nodes: VMD.maxNodes, measure: 'delta' as const }

  it('a `vm` session\'s Δ map and its first paint are vmd\'s delta rule, drawn as the descent\'s rows', async () => {
    vmd = fakeVmd({ status: () => ({ ...HOT, current: { ...HOT.current!, pins: IV_PINS, newest: T } }), view: b => ({ status: 200, body: deltaAnswer(...sides, b as Parameters<typeof deltaAnswer>[2]) }) })
    const want = async (depth?: number) =>
      vmDiffBody(deltaAnswer(...sides, { pins: IV_PINS, from: F, to: T, path: 'bk', cell: { ...CELL, ...(depth ? { depth } : {}) } }), { from: F, to: T, path: 'bk', top: 500, summary: false, ...(depth ? { depth } : {}) })
    expect(await read(await at(`${Q}&dm=delta`, 'disky_be=vm'))).toEqual({ status: 200, be: 'vm', body: await want() })
    expect(await read(await at(`${Q}&dm=delta&depth=1`, 'disky_be=vm'))).toEqual({ status: 200, be: 'vm', body: await want(1) })
    expect(vmd.views).toEqual([
      { pins: IV_PINS, from: F, to: T, path: 'bk', cell: CELL, deadline_ms: VMD.deadlineMs },
      { pins: IV_PINS, from: F, to: T, path: 'bk', cell: { ...CELL, depth: 1 }, deadline_ms: VMD.deadlineMs },
    ])
  })

  it('a plain diff (`dm=max`), or a Δ map the index reader draws by its walk (`DIFF_DESCENT` off), asks vmd\'s plain rule', async () => {
    vmd = fakeVmd({ status: () => ({ ...HOT, current: { ...HOT.current!, pins: IV_PINS, newest: T } }), view: () => ({ status: 503, body: { error: 'loading', message: 'test' } }) })
    await at(`${Q}&dm=max`, 'disky_be=vm')
    await at(`${Q}&dm=delta`, 'disky_be=vm', { ...iv, DIFF_DESCENT: undefined } as unknown as Env)
    const plain = { pins: IV_PINS, from: F, to: T, path: 'bk', cell: { share: [16, 16_384], atten_log2: 1, max_nodes: VMD.maxNodes }, deadline_ms: VMD.deadlineMs }
    expect(vmd.views).toEqual([plain, plain])
  })
})

describe('a union root', () => {
  it('its primary member is answered by vmd under the union\'s one floor, the store without a tenant by the index reader', async () => {
    const env = { ...(await unionDeployment())(), CACHE_KV: envOf(true).CACHE_KV }
    const at = (cookie?: string, vm = true) => subtree({ request: new Request(`http://localhost/api/subtree?date=${UA}&path=&w=1280&h=768`, cookie ? { headers: { cookie } } : {}), env: vm ? { ...env, ...VM_ENV } : env })
    vmd = fakeVmd({ status: () => ({ ...HOT, current: { ...HOT.current!, newest: UC } }), view: () => ({ status: 200, body: { ...VIEW, scan: UA } }) })
    const plain = await read(await at(undefined, false))
    expect(plain.status).toEqual(200)
    const total = (plain.body.tree as { bytes: number }).bytes
    const r = await read(await at('disky_be=vm'))
    expect([r.status, r.be, r.note]).toEqual([200, 'vm', 'store \'meta\' has no vmd tenant'])
    expect(vmd.views).toEqual([{ pins: PINS, scan: UA, path: '', cell: { atten_log2: 1, floor_bytes: Math.ceil(total * 12 / (1280 * 768)), depth: 18, max_nodes: VMD.maxNodes }, deadline_ms: VMD.deadlineMs, ages: true, breakdown: true }])
  })
})

describe('/api/series', () => {
  const MiB = 1 << 20
  // The fixture's objects (`fixtures/gen.py` `DIFF_ROWS`): what `vmd`'s pack would hold of the two scans.
  const OBJECTS: Record<string, [string, number][]> = {
    [A]: [['del/x/p/1', 256], ['del/x/p/2', 256], ['del/x/q/1', 256], ['del/y', 128], ['shrink/a', 100], ['shrink/b', 100], ['keep/k', 300], ['deep/d1/big', 400], ['deep/d1/stay', 200], ['tiny/t', 1]].map(([k, m]) => [`bk/${k}`, (m as number) * MiB]),
    [B]: [['shrink/a', 8], ['keep/k', 300], ['deep/d1/stay', 200], ['new1', 64], ['tiny/t', 1]].map(([k, m]) => [`bk/${k}`, (m as number) * MiB]),
  }
  const text = async (r: Response) => ({ status: r.status, ...beOfResponse(r), text: await r.text() })
  const asked = (path: string, roots = false) => ({ pins: PINS, path, scans: [A, B], ...(roots ? { roots: true } : {}), deadline_ms: VMD.deadlineMs })
  beforeEach(() => {
    vmd = fakeVmd({ status: () => HOT, series: seriesOver(OBJECTS, PINS) })
  })

  it('a `vm` session\'s series is vmd\'s, its body the index reader\'s byte for byte', async () => {
    const cases: [string, boolean][] = [['bk', false], ['bk/del', false], ['bk/shrink/a', false], ['bk/deep/d1', false], ['bk/nope', false], ['', false], ['', true]]
    for (const [path, roots] of cases) {
      const qs = `path=${encodeURIComponent(path)}${roots ? '&split=roots' : ''}`
      const idx = await text(await get(series, qs, { vm: false }))
      expect([qs, idx.status, idx.be, idx.note]).toEqual([qs, 200, undefined, undefined])
      expect([qs, await text(await get(series, qs, { cookie: 'disky_be=vm' }))]).toEqual([qs, { status: 200, be: 'vm', text: idx.text }])
    }
    expect(vmd.series).toEqual(cases.map(([path, roots]) => asked(path, roots)))
    // What the cases read, spelled out: `bk/del` is gone at B (no point there), the roots' one bucket.
    const body = async (qs: string) => JSON.parse((await text(await get(series, qs, { cookie: 'disky_be=vm' }))).text) as unknown
    expect(await body('path=bk%2Fdel')).toEqual({ path: 'bk/del', points: [{ date: A, bytes: 896 * MiB, objects: 4 }] })
    expect(await body('path=&split=roots')).toEqual({
      path: '',
      points: [{ date: A, bytes: 1997 * MiB, objects: 10 }, { date: B, bytes: 573 * MiB, objects: 5 }],
      roots: [{ path: 'bk', points: [{ date: A, bytes: 1997 * MiB, objects: 10 }, { date: B, bytes: 573 * MiB, objects: 5 }] }],
    })
  })

  it('kept under the pack\'s pins: the next `vm` read is the cache\'s, an `idx` session never reads it', async () => {
    const idx = await text(await get(series, 'path=bk', { vm: false }))
    expect(await text(await get(series, 'path=bk', { cookie: 'disky_be=vm' }))).toEqual({ status: 200, be: 'vm', text: idx.text })
    expect(await text(await get(series, 'path=bk&be=vm'))).toEqual({ status: 200, be: 'vm', text: idx.text })
    expect(await text(await get(series, 'path=bk'))).toEqual({ ...idx, be: 'idx' })
    expect(vmd.calls).toEqual(['GET /v1/status', 'POST /v1/series'])
  })

  it('a scope vmd\'s series doesn\'t take, a pack without the scans, or vmd down: the index reader\'s, saying why', async () => {
    const at = async (qs: string, note: string) => {
      const idx = await text(await get(series, qs, { vm: false }))
      expect([qs, await text(await get(series, qs, { cookie: 'disky_be=vm' }))]).toEqual([qs, { ...idx, be: 'idx-fallback', note }])
    }
    await at('path=bk&q=keep&lens=user:alice', 'user lens under a name filter (lens= with q=): a filter\'s lens series is its match roots\' (paths=), and none were sent')
    expect(vmd.calls).toEqual([])
    // An owner scope goes to `vmd`; one that predates owner-scoped series answers it unscoped, echoing no owners.
    await at('path=bk&o=owned', VMD_NO_OWNER_SERIES)
    expect([vmd.series.length, vmd.series[0].owners]).toEqual([1, { not_in: [''] }])
    vmd = fakeVmd({ status: () => HOT, series: seriesOver({ [B]: OBJECTS[B] }, PINS) })
    await at('path=bk/keep', `vmd 400: bad-request: no scan ${A}`)
    resetVmd()
    VMD.fetch = async () => { throw new Error('connect refused') }
    await at('path=bk/tiny', 'vmd unreachable: connect refused')
  })

  it('a name filter (`q=`) and a filter\'s match roots (`paths=`): vmd\'s, each scan\'s own matches', async () => {
    const KEEP = { alts: [[{ kind: 'sub', text: 'keep' }]], neg: [] }
    // Match roots alone, and a query with them (this deployment has no static name index: the index reader sums the
    // match roots the page sent, each scan; `vmd` sums the query's own matches, each scan): the same bodies.
    for (const qs of ['path=&paths=bk%2Fdel%2Cbk%2Fkeep', 'path=&q=keep&paths=bk%2Fkeep', 'path=bk&q=keep&paths=bk%2Fkeep']) {
      const idx = await text(await get(series, qs, { vm: false }))
      expect([qs, idx.status, await text(await get(series, qs, { cookie: 'disky_be=vm' }))]).toEqual([qs, 200, { status: 200, be: 'vm', text: idx.text }])
    }
    expect(vmd.series.map(s => [s.path, s.q ?? null, s.paths ?? null])).toEqual([['', null, ['bk/del', 'bk/keep']], ['', KEEP, null], ['bk', KEEP, null]])
    // Where they differ, `vmd` is the static index's answer: `bk/del` is gone at B, so the match roots the page sent sum
    // to no point there (a gap), where the query's own matches are none (a 0).
    const body = async (qs: string, vm: boolean) => JSON.parse((await text(await get(series, qs, vm ? { cookie: 'disky_be=vm' } : { vm: false }))).text) as { points: unknown[] }
    const del = 'path=&q=del&paths=bk%2Fdel'
    expect([(await body(del, false)).points, (await body(del, true)).points]).toEqual([
      [{ date: A, bytes: 896 * MiB, objects: 4 }],
      [{ date: A, bytes: 896 * MiB, objects: 4 }, { date: B, bytes: 0, objects: 0 }],
    ])
    // A query its folder's path holds, with no negative: the folder's plain series (no query sent).
    await get(series, 'path=bk%2Fkeep&q=keep', { cookie: 'disky_be=vm' })
    expect(vmd.series.at(-1)).toEqual(asked('bk/keep'))
    // A `vmd` that predates filtered series sums the path whole and echoes no scope: the index reader's, saying why.
    const whole = seriesOver(OBJECTS, PINS)
    vmd = fakeVmd({ status: () => HOT, series: b => whole({ ...b, q: undefined, paths: undefined }) })
    const qs = 'path=bk&q=del&paths=bk%2Fdel'
    const idx = await text(await get(series, qs, { vm: false }))
    expect(await text(await get(series, qs, { cookie: 'disky_be=vm' }))).toEqual({ ...idx, be: 'idx-fallback', note: VMD_NO_FILTER })
  })

  it('a union root: the primary\'s series from vmd, the store without a tenant\'s from the index reader', async () => {
    const env = { ...(await unionDeployment())(), CACHE_KV: envOf(true).CACHE_KV, ...VM_ENV }
    vmd = fakeVmd({ status: () => ({ ...HOT, current: { ...HOT.current!, newest: UC } }), series: seriesOver({ [UZ]: [], [UA]: [], [UC]: [] }, PINS) })
    const r = await text(await series({ request: new Request('http://localhost/api/series?path=', { headers: { cookie: 'disky_be=vm' } }), env }))
    expect([r.status, r.be, r.note]).toEqual([200, 'vm', 'store \'meta\' has no vmd tenant'])
    expect(vmd.series).toEqual([{ pins: PINS, path: '', scans: [UZ, UA, UC], deadline_ms: VMD.deadlineMs }])
  })
})
