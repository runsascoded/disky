/** A fake `vmd` for tests (specs/vm-mode.md §4): swapped in as `VMD.fetch`, it checks each request's tenant and
 * signature as `vmd` does, answers `GET /v1/status`, `POST /v1/view` and `POST /v1/series` from the test's callbacks,
 * `POST /v1/sync` from its callback or as `vmd` records one (`202`, triggered), and signs its replies (unless
 * `unsigned`); and `vmd`'s Δ map over a store's rows (`deltaAnswer`), the reference its parity tests use. Nothing
 * outside `*.test.ts` imports this file. */
import type { Env } from './auth.js'
import { parentOf } from './descend.js'
import { openIndex, readRows } from './index.js'
import type { QueryAst } from './queryAst.js'
import { signRequest, signResponse, type VmAnswer, type VmNode, type VmPins, type VmViewRequest } from './vmAdapter.js'
import { VMD, type VmdStatus } from './vmServe.js'

export const VM_ENV = { VMD_URL: 'https://vmd.test', VM_TENANT: 't1', VM_KEY: 'k' }

export interface FakeVmd {
  /** `<method> <path>` per authenticated request. */
  calls: string[]
  /** Each view request's body, parsed. */
  views: Record<string, unknown>[]
  /** Each series request's body, parsed. */
  series: Record<string, unknown>[]
  /** Each sync request's body, parsed. */
  syncs: Record<string, unknown>[]
  /** `VMD.fetch` as it was. */
  restore: () => void
}

export function fakeVmd(o: {
  status?: () => VmdStatus | Response
  view?: (body: Record<string, unknown>) => { status: number; body: unknown }
  series?: (body: Record<string, unknown>) => { status: number; body: unknown }
  /** `POST /v1/sync`'s answer (unset: `202`, triggered). */
  sync?: (body: Record<string, unknown>) => { status: number; body: unknown }
  unsigned?: boolean
  /** Each reply's `content-length`, as a gzipped reply's encoded length (unset: none). */
  wireBytes?: number
  /** Each reply's `x-disky-bytes`, the length `vmd` says it sent (unset: none). */
  sentBytes?: number
}): FakeVmd {
  const real = VMD.fetch
  const calls: string[] = []
  const views: Record<string, unknown>[] = []
  const series: Record<string, unknown>[] = []
  const syncs: Record<string, unknown>[] = []
  VMD.fetch = async (r: Request) => {
    const path = new URL(r.url).pathname
    const body = await r.text()
    const ts = r.headers.get('x-disky-ts') ?? ''
    const want = await signRequest(VM_ENV.VM_KEY, VM_ENV.VM_TENANT, r.method, path, body, Number(ts))
    if (r.headers.get('x-disky-tenant') !== VM_ENV.VM_TENANT || want['x-disky-sig'] !== r.headers.get('x-disky-sig')) {
      return new Response('{"error":"bad-signature","message":"signature mismatch"}', { status: 401 })
    }
    calls.push(`${r.method} ${path}`)
    let status = 200
    let out: unknown
    if (path === '/v1/status' && o.status) {
      const s = o.status()
      if (s instanceof Response) return s
      out = s
    } else if (path === '/v1/view' && o.view) {
      const parsed = JSON.parse(body) as Record<string, unknown>
      views.push(parsed)
      ;({ status, body: out } = o.view(parsed))
    } else if (path === '/v1/series' && o.series) {
      const parsed = JSON.parse(body) as Record<string, unknown>
      series.push(parsed)
      ;({ status, body: out } = o.series(parsed))
    } else if (path === '/v1/sync') {
      const parsed = JSON.parse(body) as Record<string, unknown>
      syncs.push(parsed)
      ;({ status, body: out } = o.sync ? o.sync(parsed) : { status: 202, body: { tenant: VM_ENV.VM_TENANT, triggered: true, at: Number(ts) } })
    } else {
      return new Response(JSON.stringify({ error: 'not-found', message: path }), { status: 404 })
    }
    const text = JSON.stringify(out)
    return new Response(text, {
      status,
      headers: {
        ...(o.unsigned ? {} : { 'x-disky-sig': await signResponse(VM_ENV.VM_KEY, VM_ENV.VM_TENANT, ts, text) }),
        ...(o.wireBytes !== undefined ? { 'content-length': String(o.wireBytes) } : {}),
        ...(o.sentBytes !== undefined ? { 'x-disky-bytes': String(o.sentBytes) } : {}),
      },
    })
  }
  return { calls, views, series, syncs, restore: () => { VMD.fetch = real } }
}

/** Whether a `sub` matcher holds on a path (`vmd`'s search, specs/vm-mode.md §4.4): its lowercase text anywhere in the
 *  lowercase path (a `/` in it spanning segments), or anchored to a segment's start / end; a `^` or `$` in its text is
 *  the character. The root (`''`) has no segment. */
export const matcherHolds = (m: QueryAst['alts'][number][number], path: string): boolean => {
  if (m.kind !== 'sub' || !path) return false
  return `/${path.toLowerCase()}/`.includes(`${m.start ? '/' : ''}${m.text.toLowerCase()}${m.end ? '/' : ''}`)
}

/** A `QueryAst` on a path: its positive part (`(OR of AND-groups)`) and the whole query (`… AND NOT (any negative)`). */
export const queryOn = (q: QueryAst, path: string): { pos: boolean; all: boolean } => {
  const pos = q.alts.some(g => g.every(m => matcherHolds(m, path)))
  return { pos, all: pos && !q.neg.some(m => matcherHolds(m, path)) }
}

/** `/v1/series` as `vmd` answers it (specs/vm-mode.md §4.5), over a store given as each scan's objects (path, bytes):
 *  per asked scan, the bytes and objects at or under the path (under `q`, those it holds on; for `paths`, under each,
 *  summed), and with `roots` each top-level name holding one at any asked scan; where `q` holds on the path itself, the
 *  folder's objects (`folder_objects`). A scan it doesn't hold is a `400`, as `vmd`'s. */
export function seriesOver(objects: Record<string, readonly (readonly [string, number])[]>, pins: VmPins) {
  return (b: Record<string, unknown>): { status: number; body: unknown } => {
    const scans = b.scans as string[]
    const path = b.path as string
    const q = b.q as QueryAst | undefined
    const paths = b.paths as string[] | undefined
    const missing = scans.find(s => !(s in objects))
    if (missing) return { status: 400, body: { error: 'bad-request', message: `no scan ${missing}` } }
    const under = (k: string, p: string) => p === '' || k === p || k.startsWith(`${p}/`)
    const sums = (keep: (k: string) => boolean, folders: readonly string[] = [path]) => {
      const live = scans.map(s => folders.flatMap(f => objects[s].filter(([k]) => under(k, f) && keep(k))))
      return { bytes: live.map(l => l.reduce((n, [, z]) => n + z, 0)), objects: live.map(l => l.length) }
    }
    const holds = (k: string) => !q || queryOn(q, k).all
    const total = paths ? sums(() => true, paths) : sums(holds)
    const top = [...new Set(scans.flatMap(s => objects[s].map(([k]) => k.split('/')[0])))].sort()
    const roots = b.roots ? { roots: top.map(name => ({ name, ...sums(holds, [name]) })).filter(r => r.objects.some(n => n > 0)) } : {}
    const folder = q && Object.values(queryOn(q, path)).every(Boolean) ? { folder_objects: sums(() => true).objects } : {}
    const scope = { ...(q ? { q } : {}), ...(paths ? { paths } : {}) }
    return { status: 200, body: { v: 1, tenant: VM_ENV.VM_TENANT, pins, path, ...scope, scans, ...total, ...roots, ...folder, timing: { pass_ms: 1, total_ms: 1.5, rows: 0, shards: 1 } } }
  }
}

/** A path's bytes, objects and kind at one scan. */
export type Sides = Map<string, { b: number; o: number; kind: 'file' | 'dir' }>

const ancestors = (p: string): string[] => p.split('/').slice(0, -1).map((_, i, s) => s.slice(0, i + 1).join('/'))

/** Every path's sides at `date` in `env`'s `path` sort as `vmd`'s pass sums them: from its object rows and the objects
 *  its directories' rows hold at their own paths (specs/vm-mode.md §6.1: where the scan holds an object row, a
 *  directory row's bytes less its children's rows', if at least 0, and its `n_files` less theirs, an object row's 1, if 1
 *  to 64), each counted at its path and every directory above it (a directory is one when an object is under it). */
export async function sidesAt(env: Env, date: string): Promise<Sides> {
  const h = await openIndex(env, date, 'path')
  const rows = await readRows(h, 1, 64, '', '￿')
  const out: Sides = new Map()
  const add = (p: string, b: number, o: number, kind: 'file' | 'dir') => {
    const s = out.get(p)
    out.set(p, { b: (s?.b ?? 0) + b, o: (s?.o ?? 0) + o, kind: s?.kind === 'dir' ? 'dir' : kind })
  }
  const kids = new Map<string, [number, number]>()
  for (const r of rows) {
    if (r.depth < 2) continue
    const k = kids.get(parentOf(r.path)) ?? [0, 0]
    kids.set(parentOf(r.path), [k[0] + Math.max(0, r.size), k[1] + (r.kind === 'dir' ? Math.max(0, r.n_files) : 1)])
  }
  const objects = rows.some(r => r.kind === 'file')
  for (const r of rows) {
    let [b, o] = [r.size, 1]
    if (r.kind === 'dir') {
      const k = kids.get(r.path) ?? [0, 0]
      ;[b, o] = [Math.max(0, r.size) - k[0], Math.max(0, r.n_files) - k[1]]
      if (!objects || b < 0 || o < 1 || o > 64) continue
    }
    add(r.path, b, o, r.kind)
    for (const q of ancestors(r.path)) add(q, b, o, 'dir')
  }
  return out
}

/** A path's ages at one scan, as `vmd`'s pass answers them (specs/vm-mode.md §7.2): `m` the newest `mtime` of the
 *  object rows at or under it (0: none), `a` its own row's `last_read` (null: never read). */
export type Ages = Map<string, { m: number; a: number | null }>

/** Every path's ages at `date` in `env`'s `path` sort, from its rows alone: each object's `mtime` maxed into its path
 *  and every directory above it (the root `''` too), each row's `last_read` its path's own; the root's read day its
 *  depth-1 rows' max (as the index reader's root merges them). */
export async function agesAt(env: Env, date: string): Promise<Ages> {
  const h = await openIndex(env, date, 'path')
  const out: Ages = new Map()
  const at = (p: string) => {
    let x = out.get(p)
    if (!x) out.set(p, (x = { m: 0, a: null }))
    return x
  }
  const max = (x: number | null, y: number | null) => (y == null ? x : x == null ? y : Math.max(x, y))
  for (const r of await readRows(h, 1, 64, '', '￿')) {
    at(r.path).a = max(at(r.path).a, r.last_read)
    if (r.depth === 1) at('').a = max(at('').a, r.last_read)
    if (r.kind !== 'file' || !r.mtime) continue
    for (const q of ['', ...ancestors(r.path), r.path]) at(q).m = Math.max(at(q).m, r.mtime)
  }
  return out
}

/** `vmd`'s answer to a `measure: delta` view (specs/vm-mode.md §2.3, `merge.rs`) over two scans' sides (`A`: `from`'s,
 *  `B`: `to`'s), for tests: the folder's children drawn against its |Δ bytes|, deeper nodes against the map's total
 *  `G`, only under a node that opens (changed, its |Δ| clearing its children's level; the folder when it changed), in
 *  exact integer arithmetic; `(other)` under each node that opens, above the window's deepest level. No cap: past
 *  `max_nodes` it throws (the fixtures it runs on stay under it). */
export function deltaAnswer(A: Sides, B: Sides, req: Pick<VmViewRequest, 'path' | 'cell'> & { from: string; to: string; pins?: VmPins }): VmAnswer {
  const { path, cell } = req
  const dp = path === '' ? 0 : path.split('/').length
  const kids = new Map<string, string[]>()
  for (const p of new Set([...A.keys(), ...B.keys()])) {
    if (p === path || !(path === '' || p.startsWith(`${path}/`))) continue
    const q = parentOf(p)
    const l = kids.get(q)
    if (l) l.push(p)
    else kids.set(q, [p])
  }
  const side = (m: Sides, p: string): [number, number] => {
    if (p === path && path === '') return (kids.get('') ?? []).reduce<[number, number]>((t, c) => [t[0] + (m.get(c)?.b ?? 0), t[1] + (m.get(c)?.o ?? 0)], [0, 0])
    const s = m.get(p)
    return [s?.b ?? 0, s?.o ?? 0]
  }
  const passes = (x: number, d: number, total: number): boolean => {
    const shift = BigInt(cell.atten_log2 * (d - dp - 1))
    if (cell.share_log2 !== undefined && BigInt(x) << BigInt(cell.share_log2) < BigInt(total) << shift) return false
    if (cell.share && BigInt(x) * BigInt(cell.share[1]) < (BigInt(total) * BigInt(cell.share[0])) << shift) return false
    if (cell.floor_bytes && BigInt(x) < BigInt(cell.floor_bytes) << shift) return false
    return true
  }
  const maxd = dp + (cell.depth ?? 64)
  const [ta, tb] = [side(A, path), side(B, path)]
  const dpDelta = Math.abs(tb[0] - ta[0])
  const rootOpen = ta[0] !== tb[0] || ta[1] !== tb[1]
  const nonzero = (p: string) => side(A, p).some(x => x) || side(B, p).some(x => x)
  const drawnFirst = (kids.get(path) ?? []).filter(c => nonzero(c) && passes(Math.max(side(A, c)[0], side(B, c)[0]), dp + 1, dpDelta))
  const g = rootOpen ? Math.max(dpDelta, drawnFirst.reduce((s, c) => s + Math.abs(side(B, c)[0] - side(A, c)[0]), 0)) : dpDelta
  let nodes = 0
  const node = (p: string, d: number): VmNode => {
    const [a, b] = [side(A, p), side(B, p)]
    const n: VmNode = { name: p === '' ? '' : p.slice(p.lastIndexOf('/') + 1), kind: d === dp ? 'dir' : (B.get(p) ?? A.get(p))!.kind, bytes: a[0], objects: a[1], bytes_to: b[0], objects_to: b[1] }
    const open = d === dp ? rootOpen : n.kind === 'dir' && (a[0] !== b[0] || a[1] !== b[1]) && passes(Math.abs(b[0] - a[0]), d + 1, g)
    if (!open) return n
    n.open = true
    if (d >= maxd) return n
    const all = (kids.get(p) ?? []).filter(nonzero)
    const drawn = all.filter(c => passes(Math.max(side(A, c)[0], side(B, c)[0]), d + 1, d + 1 === dp + 1 ? dpDelta : g))
    nodes += drawn.length
    const ch = drawn.map(c => node(c, d + 1))
    const big = (x: VmNode) => Math.max(x.bytes, x.bytes_to ?? 0)
    ch.sort((x, y) => big(y) - big(x) || (x.name < y.name ? -1 : x.name > y.name ? 1 : 0))
    const rest = ch.reduce((r, c) => [r[0] - c.bytes, r[1] - c.objects, r[2] - (c.bytes_to ?? 0), r[3] - (c.objects_to ?? 0)], [a[0], a[1], b[0], b[1]])
    if (rest.some(x => x)) ch.push({ name: '(other)', kind: 'dir', bytes: rest[0], objects: rest[1], bytes_to: rest[2], objects_to: rest[3], folded: all.length - drawn.length })
    n.children = ch
    return n
  }
  const tree = node(path, dp)
  if (cell.max_nodes !== undefined && nodes > cell.max_nodes) throw new Error(`deltaAnswer: ${nodes} nodes past max_nodes ${cell.max_nodes}: no cap here`)
  return {
    v: 1, tenant: VM_ENV.VM_TENANT, pins: req.pins ?? { gen: '', manifest: '' }, from: req.from, to: req.to, path, cell,
    total: { bytes: ta[0], objects: ta[1], bytes_to: tb[0], objects_to: tb[1] },
    ...(cell.share_log2 !== undefined || cell.share ? { delta_total: g } : {}),
    nodes, tree,
    timing: { pass_ms: 0, merge_ms: 0, total_ms: 0, rows: 0, dirs: 0, shards: 1 },
  }
}
