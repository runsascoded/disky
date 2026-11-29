import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest'
import { onRequestGet as series } from '../api/series'
import type { Env } from './auth'
import { extrasFor } from './extras'
import { asOfScans, openIndex, readRows, type Row } from './index'
import { type Store, staticSummary, VM_NAMES_HEX, VM_PLAN } from './nameSummaryStatic'
import type { QueryAst } from './queryAst'
import { parseAst, plain } from './querySyntax'
import { termInPath } from './staticAnchors'
import { type HitSource, injectedStores } from './staticFilter'
import { type Hit, scanAt } from './staticNames'
import { sqliteD1 } from './testD1'
import { fixtureR2, readJson } from './testStore'
import { fakeVmd, type FakeVmd, VM_ENV } from './testVmd'
import { buildView, type ViewNode } from './view'
import { hydrateProvenance, type VmPins, type VmSeries } from './vmAdapter'
import { BeTrack, beOfResponse, resetVmd, VMD, type VmdStatus } from './vmServe'
import { VM_SOURCE } from '../../src/nameModel'

vi.mock('@rdub/file-tree/stores/s3', async () => ({ S3Store: (await import('./testStore')).S3Store }))

// VM mode's series under a name filter (`q=`), for a filter's match roots (`paths=`), and the name summary
// (`/api/name-summary`), against the index reader's, on the interval-store fixtures `g2` and `g7` (`fixtures/iv/`):
// `fixtures/vm-series/answers.json` holds `vmd`'s answers (written by `bench/full-scan/tests/series.rs`, which holds
// `vmd` to them over every shard layout and to a brute force over the store's objects), served by a fake `vmd`; the
// index reader answers the same requests on an indexed-only deployment (`FILTER_INDEXED_ONLY`, path terms on) whose
// static name index is a brute force over the same store (each literal's first hits on every scan, `vmFilter.test.ts`'s).
//
// The series: the route's body from each backend, byte for byte. The name summary: `staticSummary`'s body from each, its
// totals equal, its execution fields `vmd`'s own (`plan: 'vm-pass'`, `source_identity: vm-pack-v1`). And provenance: a
// view's nodes hydrated from the scan's attribution (`hydrateProvenance`) exactly as the index reader's (`buildView`),
// given the same owners.

const PINS: VmPins = { gen: 'gv', manifest: 'mv.json' }
const HOT: VmdStatus = { tenant: 't1', state: 'hot', current: { pins: PINS, scans: 3, newest: '2026-09-30T0009', classes: [1, 2, 3, 4] } }

type Answer = Pick<VmSeries, 'scans' | 'bytes' | 'objects' | 'roots' | 'folder_objects'>
type Case = { gen: string; path: string; q?: string; ast?: QueryAst; paths?: string[]; roots?: true; answer: Answer }

let db: D1Database
let kv: Map<string, string>
const parentOf = (p: string) => (p.includes('/') ? p.slice(0, p.lastIndexOf('/')) : '')
const plainEnv = (gen: string): Env => ({ DB: db, ROOT_LABEL: 'all buckets', PATH_STORE: 'intervals', INTERVAL_STORE_GEN: gen, INDEX_R2: fixtureR2('iv'), FILTER_INDEXED_ONLY: '1', SEARCH_PATH_TERMS: '1' }) as Env
/** Each scan's rows (`path` sort, every depth), by fixture. */
const rowsOf = new Map<string, Map<string, Row[]>>()
async function rows(gen: string): Promise<Map<string, Row[]>> {
  if (!rowsOf.has(gen)) {
    const scans = (await readJson<{ scans: { id: string }[] }>(`iv/interval-store/${gen}/scans.json`)).scans.map(s => s.id)
    const m = new Map<string, Row[]>()
    for (const d of scans) m.set(d, await readRows(await openIndex(plainEnv(gen), d, 'path'), 1, 64, '', '￿'))
    rowsOf.set(gen, m)
  }
  return rowsOf.get(gen)!
}

/** Per scan, the paths that are an object and a folder at once, and the object's own bytes and objects: a `dir` row's
 *  less its children's rows' (a folder's rows are its objects' sums otherwise). */
async function twinsAt(gen: string): Promise<Map<string, Map<string, [number, number]>>> {
  const out = new Map<string, Map<string, [number, number]>>()
  for (const [d, rs] of await rows(gen)) {
    const kids = new Map<string, [number, number]>()
    for (const r of rs) {
      const k = kids.get(parentOf(r.path)) ?? [0, 0]
      kids.set(parentOf(r.path), [k[0] + r.size, k[1] + r.n_files])
    }
    const own = new Map<string, [number, number]>()
    for (const r of rs) {
      if (r.kind !== 'dir') continue
      const k = kids.get(r.path) ?? [0, 0]
      if (r.size > k[0] || r.n_files > k[1]) own.set(r.path, [r.size - k[0], r.n_files - k[1]])
    }
    out.set(d, own)
  }
  return out
}

/** `gen`'s env with VM mode on and a static name index of its own: each literal's first hits (its name holds the key,
 *  its parent's path doesn't) under a path, every version of every row of every scan, from the store's own rows. */
async function envOf(gen: string): Promise<Env> {
  const env = { ...plainEnv(gen), ...VM_ENV, GCS_HMAC_KEY_ID: 'k', GCS_HMAC_SECRET: 's', STORE_BUCKET: 'my-data', SERVED_R2: '1', CACHE_KV: { get: async (k: string) => kv.get(k) ?? null, put: async (k: string, body: string) => { kv.set(k, body) } } as unknown as KVNamespace } as Env
  const byScan = await rows(gen)
  const source: HitSource = {
    async hits(key, under) {
      if (termInPath(key, under)) return null
      const hits: Hit[] = []
      for (const [d, rs] of byScan) {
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
  injectedStores.set(env, { source, scans: async () => [...byScan.keys()], gen: `brute-${gen}` })
  return env
}

/** A value's JSON with every object's keys sorted (Rust's and the Worker's `QueryAst`s order them differently). */
const canon = (v: unknown): string => JSON.stringify(v, (_, x) => (x && typeof x === 'object' && !Array.isArray(x) ? Object.fromEntries(Object.entries(x).sort(([a], [b]) => (a < b ? -1 : 1))) : x))

/** The fake `vmd`'s `/v1/series`: the pinned answer to the request (its fixture `current`'s case with the same path, query,
 *  match roots and `roots`), at the asked scans. */
let current = ''
function pinned(cases: Case[]) {
  return (b: Record<string, unknown>): { status: number; body: unknown } => {
    const c = cases.find(c => c.gen === current && c.path === b.path && canon(c.ast ?? null) === canon(b.q ?? null) && canon(c.paths ?? null) === canon(b.paths ?? null) && !!c.roots === !!b.roots)
    if (!c) return { status: 500, body: { error: 'test', message: `no pinned answer for ${canon(b)}` } }
    const scans = b.scans as string[]
    const at = scans.map(s => c.answer.scans.indexOf(s))
    const missing = scans.find((_, i) => at[i] < 0)
    if (missing) return { status: 400, body: { error: 'bad-request', message: `no scan ${missing}` } }
    const pick = (v: number[]) => at.map(i => v[i])
    const roots = c.answer.roots?.map(r => ({ name: r.name, bytes: pick(r.bytes), objects: pick(r.objects) })).filter(r => r.objects.some(n => n > 0))
    return {
      status: 200,
      body: {
        v: 1, tenant: 't1', pins: PINS, path: b.path, ...(b.q ? { q: b.q } : {}), ...(b.paths ? { paths: b.paths } : {}), scans, bytes: pick(c.answer.bytes), objects: pick(c.answer.objects),
        ...(roots ? { roots } : {}), ...(c.answer.folder_objects ? { folder_objects: pick(c.answer.folder_objects) } : {}),
        timing: { pass_ms: 1, total_ms: 1, rows: 0, shards: 1 },
      },
    }
  }
}

const REAL = VMD.fetch
let vmd: FakeVmd
let cases: Case[]
beforeAll(async () => {
  ;(globalThis as unknown as { caches: unknown }).caches = { default: { match: async () => undefined, put: async () => {} } }
  db = (await sqliteD1()).db
  cases = (await readJson<{ cases: Case[] }>('vm-series/answers.json')).cases
})
beforeEach(() => {
  resetVmd()
  kv = new Map()
  vmd = fakeVmd({ status: () => HOT, series: pinned(cases) })
})
afterEach(() => { VMD.fetch = REAL })

describe('a filtered series through VM mode is the index reader\'s', () => {
  it('the pinned cases\' queries are the Worker\'s (`plain`, an indexed-only deployment\'s syntax)', () => {
    const qs = [...new Map(cases.filter(c => c.q).map(c => [c.q!, c.ast!])).entries()]
    expect(qs.map(([q]) => [q, parseAst(q, plain)])).toEqual(qs)
    expect([qs.length, cases.length]).toEqual([26, 100])
  })

  it('`q=` and `paths=`: the route\'s body from vmd, byte for byte the index reader\'s', async () => {
    const url = (c: Case) => {
      const p = new URLSearchParams({ path: c.path })
      if (c.q) p.set('q', c.q)
      if (c.paths) p.set('paths', c.paths.join(','))
      return `http://localhost/api/series?${p}`
    }
    const text = async (r: Response) => ({ status: r.status, ...beOfResponse(r), text: await r.text() })
    type Body = { points: { date: string; bytes: number; objects: number }[] }
    const bad: unknown[] = []
    const n = { plain: 0, filtered: 0, paths: 0, folder: 0, zeros: 0, gaps: 0, twin: 0 }
    for (const c of cases.filter(c => !c.roots)) {
      current = c.gen
      const env = await envOf(c.gen)
      const idx = await text(await series({ request: new Request(url(c)), env }))
      const vm = await text(await series({ request: new Request(url(c), { headers: { cookie: 'disky_be=vm' } }), env }))
      const ok = idx.status === 200 && vm.status === 200 && vm.be === 'vm'
      if (ok && vm.text !== idx.text) {
        // `twin`: a path that is an object and a folder at one scan (g2's `bk/m/twin`): the interval store keeps one
        // `dir` row holding both, with no object row for the object's own version, so the pack (built from object rows)
        // lacks it. Each point then differs by exactly the twins' own bytes and objects under the case's folders.
        const [bi, bv] = [JSON.parse(idx.text) as Body, JSON.parse(vm.text) as Body]
        const tw = await twinsAt(c.gen)
        const folders = c.paths ?? [c.path]
        const dates = [...new Set([...bi.points, ...bv.points].map(p => p.date))]
        // How many of the case's folders hold a path (match roots are summed per root).
        const within = (p: string) => folders.filter(f => f === '' || p === f || p.startsWith(`${f}/`)).length
        const explained = !c.q && dates.every(d => {
          const [x, y] = [bi.points.find(p => p.date === d), bv.points.find(p => p.date === d)]
          const want = [...(tw.get(d) ?? [])].reduce((s, [p, [b, o]]) => [s[0] + b * within(p), s[1] + o * within(p)], [0, 0])
          return (x?.bytes ?? 0) - (y?.bytes ?? 0) === want[0] && (x?.objects ?? 0) - (y?.objects ?? 0) === want[1]
        })
        if (explained) { n.twin++; continue }
      }
      if (!ok || vm.text !== idx.text) {
        bad.push([c.gen, c.path, c.q ?? c.paths, idx.status, vm.status, vm.be, vm.note, idx.text.slice(0, 300), vm.text.slice(0, 300)])
        continue
      }
      // What the cases cover: a filter's series (a point at every scan, 0 where nothing it holds on is live), one
      // holding on its folder (no point where the folder is absent), match roots summed, a folder's plain series.
      const b = JSON.parse(vm.text) as Body
      n[c.q ? 'filtered' : c.paths ? 'paths' : 'plain']++
      if (c.answer.folder_objects) n.folder++
      if (c.q && b.points.some(p => p.objects === 0)) n.zeros++
      if (b.points.length < c.answer.scans.length) n.gaps++
    }
    expect([bad, n]).toEqual([[], { plain: 4, filtered: 71, paths: 6, folder: 4, zeros: 63, gaps: 9, twin: 5 }])
    // `vmd` was asked each case once (the index reader's answer never reads a `vm` entry), with the query the route
    // keys its answer by: none where it holds on the folder and has no negative, the folder's plain series, so the one
    // such case (`tmp` at `bk/tmp`) is the `vm` entry its folder's plain case kept, and `vmd` isn't asked again.
    expect([vmd.series.length, vmd.series.filter(s => !s.q && !s.paths).length]).toEqual([85, 7])
  }, 300_000)
})

/** `staticSummary`'s store over a fixture's rows: each literal's first hits per bucket, by brute force (the suffix
 *  postings' answer for a literal of three or more characters, the catalog's cells for a shorter one). */
async function bruteStore(gen: string, buckets: string[]): Promise<Store> {
  const byScan = await rows(gen)
  const scans = [...byScan.keys()]
  const firstHits = (key: string, d: string): Record<string, [bigint, bigint]> => {
    const out: Record<string, [bigint, bigint]> = {}
    for (const r of byScan.get(d)!) {
      const name = r.path.split('/').pop()!.toLowerCase()
      if (r.depth < 1 || !name.includes(key) || parentOf(r.path).toLowerCase().includes(key)) continue
      const b = r.path.split('/')[0]
      const t = out[b] ?? [0n, 0n]
      out[b] = [t[0] + BigInt(r.size), t[1] + BigInt(r.n_files)]
    }
    return out
  }
  const io = { shard: null, groups: 0, bytes: 0, rows_read: 0, rows_matching: 0, index: 'none' as const, ms: {} }
  return {
    names: {
      extent: async () => ({ rows: 1 }),
      answer: async (key, dates) => ({ io, answer: { rows_read: 0, rows_matching: 0, answers: Object.fromEntries(dates.map(d => [d, firstHits(key, d)])) } }),
    },
    catalog: {
      info: async () => ({ gen: 'brute', bytes: 0, cells_rows: 0, row_groups: 0, membership: { max_rows: 1_000_000 } }),
      lookup: async q => ({
        io: { groups: 0, bytes: 0, rows_read: 0, index: 'isolate' as const },
        member: { q, rows: -1, cells: scans.flatMap(d => buckets.map(bucket => { const [b, o] = firstHits(q, d)[bucket] ?? [0n, 0n]; return { bucket, vf: BigInt(scanAt(d) / 1000), b, o } })) },
      }),
    },
    scans: async () => scans,
    clock: async () => Date.now(),
  }
}

describe('the name summary through VM mode is the index reader\'s', () => {
  /** A body without who answered it: the execution fields of each side (a diff's `before` / `after` too). */
  const totals = (b: Record<string, unknown>): unknown => {
    const strip = (x: Record<string, unknown>) => Object.fromEntries(Object.entries(x).filter(([k]) => !['target', 'plan', 'source', 'source_identity', 'validation'].includes(k)))
    return 'before' in b ? { ...b, before: strip(b.before as Record<string, unknown>), after: strip(b.after as Record<string, unknown>) } : strip(b)
  }
  const exec = (b: Record<string, unknown>) => {
    const side = ('after' in b ? b.after : b) as Record<string, unknown>
    return [side.target, side.plan, side.source, side.source_identity]
  }

  it('each literal at every scan and between consecutive scans: vmd\'s totals the static index\'s, by bucket', async () => {
    const bad: unknown[] = []
    let dated = 0, diffs = 0, nonzero = 0
    for (const c of cases.filter(c => c.roots)) {
      current = c.gen
      const byScan = await rows(c.gen)
      const scans = [...byScan.keys()]
      const buckets = [...new Set([...byScan.values()].flatMap(rs => rs.filter(r => r.depth === 1).map(r => r.path)))].sort()
      const env = { ...VM_ENV, STATIC_GEN: `brute-${c.gen}`, STORE_BUCKETS: buckets.join(','), STORE: 'r2' }
      const s = await bruteStore(c.gen, buckets)
      const asks = [...scans.map(date => ({ date })), ...scans.slice(1).map((date, i) => ({ from: scans[i], date }))]
      for (const a of asks) {
        const params = new URLSearchParams({ ...a, name: c.q! })
        const idx = await staticSummary(env, params, s)
        const be = new BeTrack(new Request('http://localhost/api/name-summary', { headers: { cookie: 'disky_be=vm' } }), env)
        const vm = await staticSummary(env, params, s, { be })
        const [bi, bv] = [await idx.json() as Record<string, unknown>, await vm.json() as Record<string, unknown>]
        const got = [vm.status, be.answered, vm.headers.get('x-query-engine'), exec(bv)]
        const want = [200, 'vm', 'name-summary-vm', ['vm_pack', VM_PLAN, VM_SOURCE, { kind: 'vm-pack-v1', gen: PINS.gen, manifest: PINS.manifest }]]
        if (idx.status !== 200 || JSON.stringify(got) !== JSON.stringify(want) || canon(totals(bv)) !== canon(totals(bi))) {
          bad.push([c.gen, c.q, a, idx.status, got, canon(totals(bi)).slice(0, 300), canon(totals(bv)).slice(0, 300)])
          continue
        }
        if ('from' in a) diffs++
        else dated++
        if (((('after' in bv ? bv.after : bv) as { root: { o: number } }).root.o) > 0) nonzero++
      }
    }
    expect([bad, dated, diffs, nonzero]).toEqual([[], 42, 28, 32])
  }, 300_000)

  it('a literal the hex-run rule changes, or vmd unable to answer: the static index\'s, saying why', async () => {
    current = 'g7'
    const byScan = await rows('g7')
    const buckets = [...new Set([...byScan.values()].flatMap(rs => rs.filter(r => r.depth === 1).map(r => r.path)))].sort()
    const env = { ...VM_ENV, STATIC_GEN: 'brute-g7', STORE_BUCKETS: buckets.join(','), STORE: 'r2' }
    const s = await bruteStore('g7', buckets)
    const ask = async (name: string, store: Store) => {
      const be = new BeTrack(new Request('http://localhost/api/name-summary', { headers: { cookie: 'disky_be=vm' } }), env)
      const r = await staticSummary(env, new URLSearchParams({ date: '2026-09-30T0008', name }), store, { be })
      return [r.status, r.headers.get('x-query-engine'), be.answered, be.note ?? null]
    }
    // `cafe`, hex throughout, under a rule: the index's answer (with its note), never vmd's.
    expect(await ask('cafe', { ...s, hexRuns: async () => ({ min: 16, tail: 8 }) })).toEqual([200, 'name-summary-static', 'idx-fallback', VM_NAMES_HEX])
    VMD.fetch = async () => { throw new Error('connect refused') }
    expect(await ask('ckpt', s)).toEqual([200, 'name-summary-static', 'idx-fallback', 'vmd unreachable: connect refused'])
  })
})

describe('provenance on a VM view\'s nodes is the index reader\'s', () => {
  const enc = (t: string) => new TextEncoder().encode(t)
  /** A scan's attribution sidecar (`attr.tsv`, one block, by key) beside its listing: the bucket's (inherited by every
   *  node `alice` tops), deeper prefixes of `bob` (a node `bob` tops below one inherits it; a tie `alice` tops skips it),
   *  and a source the sidecar leaves out (`carol`'s, read as `unknown`). */
  const ATTR = ['bk\talice\trule\tr1', 'bk/m/big/b\tbob\twandb-run\tent/p/1', 'bk/m/split\tbob\tmanual\t', 'bk/s\tcarol\t\t', 'bk/w\tbob\tmanual\t', 'bk/w/d0001\tbob\trule\tr2']
  const withAttr = (base: R2Bucket, dates: string[]): R2Bucket => {
    const body = ATTR.map(l => `${l}\n`).join('')
    const files = new Map<string, Uint8Array>()
    for (const d of dates) {
      files.set(`listing/${d}/attr.tsv`, enc(body))
      files.set(`listing/${d}/attr.tsv.idx.json`, enc(JSON.stringify({ v: 1, n: ATTR.length, size: enc(body).byteLength, keys: ['bk'], offsets: [0] })))
    }
    const b = base as unknown as { get: (k: string, o?: { range?: { offset: number; length: number } }) => Promise<unknown>; head: (k: string) => Promise<unknown>; list: (o: unknown) => Promise<unknown> }
    return {
      get: async (k: string, o?: { range?: { offset: number; length: number } }) => {
        const all = files.get(k)
        if (!all) return b.get(k, o)
        const { offset = 0, length = all.byteLength - offset } = o?.range ?? {}
        const part = all.slice(offset, offset + length)
        return { size: all.byteLength, arrayBuffer: async () => part.buffer.slice(part.byteOffset, part.byteOffset + part.byteLength), json: async () => JSON.parse(new TextDecoder().decode(part)) }
      },
      head: async (k: string) => (files.has(k) ? { key: k } : b.head(k)),
      list: (o: unknown) => b.list(o),
    } as unknown as R2Bucket
  }
  const strip = (n: ViewNode): ViewNode => {
    const { provenance: _, ...rest } = n
    return { ...rest, ...(n.children ? { children: n.children.map(strip) } : {}) }
  }
  const count = (n: ViewNode, f: (n: ViewNode) => boolean): number => (f(n) ? 1 : 0) + (n.children ?? []).reduce((s, c) => s + count(c, f), 0)

  it('each node\'s top owner\'s deepest attributing prefix, hydrated from the scan\'s attribution as the index reader reads it', async () => {
    const dates = ['2026-09-30T0007', '2026-09-30T0009']
    const env = { ...plainEnv('g2'), SERVED_R2: '1', INDEX_R2: withAttr(fixtureR2('iv'), dates) } as Env
    const bad: unknown[] = []
    let views = 0, nodes = 0, owned = 0, attributed = 0, ties = 0
    for (const date of dates) {
      for (const path of ['', 'bk', 'bk/m', 'bk/m/split', 'bk/s', 'bk/w']) {
        for (const w of [64, 256]) {
          const v = await buildView(env, { date, path, w, h: w, minArea: 16, atten: 2 })
          const ex = await extrasFor(asOfScans(env, [date]), date, path)
          if (!ex) { bad.push([date, path, 'no extras']); continue }
          const tree = strip(v.tree)
          hydrateProvenance(tree, path, ex)
          if (canon(tree) !== canon(v.tree)) bad.push([date, path, w])
          views++
          nodes += count(v.tree, () => true)
          owned += count(v.tree, n => !!n.owners?.length)
          attributed += count(v.tree, n => !!n.provenance)
          ties += count(v.tree, n => (n.owners?.length ?? 0) > 1 && n.owners![0][1] === n.owners![1][1])
        }
      }
    }
    // Every view's provenance the index reader's; most nodes carry owners, many inherit a prefix, some top owners tie
    // (the first listed is the index reader's top: its owners sort stably).
    expect([bad, views, nodes, owned, attributed, ties]).toEqual([[], 24, 4588, 4574, 4556, 4436])
  }, 300_000)
})
