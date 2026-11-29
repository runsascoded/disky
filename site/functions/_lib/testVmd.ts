/** A fake `vmd` for tests (specs/vm-mode.md §4): swapped in as `VMD.fetch`, it checks each request's tenant and
 * signature as `vmd` does, answers `GET /v1/status`, `POST /v1/view` and `POST /v1/series` from the test's callbacks,
 * and signs its replies (unless `unsigned`). Nothing outside `*.test.ts` imports this file. */
import { signRequest, signResponse, type VmPins } from './vmAdapter.js'
import { VMD, type VmdStatus } from './vmServe.js'

export const VM_ENV = { VMD_URL: 'https://vmd.test', VM_TENANT: 't1', VM_KEY: 'k' }

export interface FakeVmd {
  /** `<method> <path>` per authenticated request. */
  calls: string[]
  /** Each view request's body, parsed. */
  views: Record<string, unknown>[]
  /** Each series request's body, parsed. */
  series: Record<string, unknown>[]
  /** `VMD.fetch` as it was. */
  restore: () => void
}

export function fakeVmd(o: {
  status?: () => VmdStatus | Response
  view?: (body: Record<string, unknown>) => { status: number; body: unknown }
  series?: (body: Record<string, unknown>) => { status: number; body: unknown }
  unsigned?: boolean
  /** Each reply's `content-length`, as a gzipped reply's encoded length (unset: none). */
  wireBytes?: number
}): FakeVmd {
  const real = VMD.fetch
  const calls: string[] = []
  const views: Record<string, unknown>[] = []
  const series: Record<string, unknown>[] = []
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
    } else {
      return new Response(JSON.stringify({ error: 'not-found', message: path }), { status: 404 })
    }
    const text = JSON.stringify(out)
    return new Response(text, {
      status,
      headers: {
        ...(o.unsigned ? {} : { 'x-disky-sig': await signResponse(VM_ENV.VM_KEY, VM_ENV.VM_TENANT, ts, text) }),
        ...(o.wireBytes !== undefined ? { 'content-length': String(o.wireBytes) } : {}),
      },
    })
  }
  return { calls, views, series, restore: () => { VMD.fetch = real } }
}

/** `/v1/series` as `vmd` answers it (specs/vm-mode.md §4.5), over a store given as each scan's objects (path, bytes):
 *  per asked scan, the bytes and objects at or under the path, and with `roots` each top-level name holding an object
 *  at any asked scan; a scan it doesn't hold is a `400`, as `vmd`'s. */
export function seriesOver(objects: Record<string, readonly (readonly [string, number])[]>, pins: VmPins) {
  return (b: Record<string, unknown>): { status: number; body: unknown } => {
    const scans = b.scans as string[]
    const path = b.path as string
    const missing = scans.find(s => !(s in objects))
    if (missing) return { status: 400, body: { error: 'bad-request', message: `no scan ${missing}` } }
    const sums = (keep: (k: string) => boolean) => {
      const live = scans.map(s => objects[s].filter(([k]) => keep(k)))
      return { bytes: live.map(l => l.reduce((n, [, z]) => n + z, 0)), objects: live.map(l => l.length) }
    }
    const total = sums(k => path === '' || k === path || k.startsWith(`${path}/`))
    const top = [...new Set(scans.flatMap(s => objects[s].map(([k]) => k.split('/')[0])))].sort()
    const roots = b.roots ? { roots: top.map(name => ({ name, ...sums(k => k.split('/')[0] === name) })) } : {}
    return { status: 200, body: { v: 1, tenant: VM_ENV.VM_TENANT, pins, path, scans, ...total, ...roots, timing: { pass_ms: 1, total_ms: 1.5, rows: 0, shards: 1 } } }
  }
}
