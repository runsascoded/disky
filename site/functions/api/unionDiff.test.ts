import { beforeAll, describe, expect, it, vi } from 'vitest'
import type { Env } from '../_lib/auth'

import { A, B, C, unionDeployment, Z } from '../_lib/testUnion'
import { onRequestGet as diff, unionDiffRows } from './diff'
import { onRequestGet as subtree } from './subtree'

vi.mock('@rdub/file-tree/stores/s3', async () => ({ S3Store: (await import('../_lib/testStore')).S3Store }))

// `/api/diff` on a union view (specs/federated-scans.md, "Diffs and over-time"): both cutoffs resolve
// independently, each store diffs its own before/after scans; a store that didn't rescan contributes zero, a
// store with no scan by a cutoff is unknown — left out, never added or deleted. The deployment
// (`_lib/testUnion.ts`): the primary scans at Z, A, C; meta at A, B.

type Row = { path: string; depth: number; kind: string; status: string; bytes_before: number; bytes_after: number; objects_before: number; objects_after: number; store?: string }
type Body = { prev: string; curr: string; rows: Row[]; bytes_before: number; bytes_after: number; objects_before: number; objects_after: number; threshold: number; union?: { view: string; sources: unknown[] } }

describe('D1', () => {
  let deployment: (views?: Record<string, unknown>) => Env

  beforeAll(async () => {
    ;(globalThis as unknown as { caches: unknown }).caches = { default: { match: async () => undefined, put: async () => {} } }
    deployment = await unionDeployment()
  })

  const get = async (qs: string, views?: Record<string, unknown>) => {
    const r = await diff({ request: new Request(`http://localhost/api/diff?w=1280&h=768&${qs}`), env: deployment(views) })
    return { status: r.status, text: await r.text() }
  }
  const body = async (qs: string, views?: Record<string, unknown>) => {
    const r = await get(qs, views)
    expect([r.status, r.status === 200 ? '' : r.text]).toEqual([200, ''])
    return JSON.parse(r.text) as Body
  }
  const roots = (b: Body) => b.rows.filter(r => r.depth === 1).map(r => [r.path, r.store ?? null, r.status])
  const totals = (bs: Body[]) => ({
    bytes_before: bs.reduce((n, b) => n + b.bytes_before, 0), bytes_after: bs.reduce((n, b) => n + b.bytes_after, 0),
    objects_before: bs.reduce((n, b) => n + b.objects_before, 0), objects_after: bs.reduce((n, b) => n + b.objects_after, 0),
  })
  /** A member's depth-1 names tagged with its store, as the union lists them; the members' `(other)`s are one row. */
  const tagged = (b: Body, store: string) => roots(b).filter(([n]) => n !== '(other)').map(([n, , s]) => [n, store, s])
  const others = (bs: Body[]) => {
    const o = bs.flatMap(b => b.rows.filter(r => r.depth === 1 && r.path === '(other)'))
    if (!o.length) return []
    const sum = (k: 'bytes_before' | 'bytes_after' | 'objects_before' | 'objects_after') => o.reduce((n, r) => n + r[k], 0)
    return [['(other)', null, sum('bytes_before') === sum('bytes_after') && sum('objects_before') === sum('objects_after') ? 'unchanged' : 'changed']]
  }
  const pick = (b: Body) => ({ bytes_before: b.bytes_before, bytes_after: b.bytes_after, objects_before: b.objects_before, objects_after: b.objects_after })
  /** Meta's root total at a scan, as its own subtree says. */
  const meta = async (date: string) => {
    const r = await subtree({ request: new Request(`http://localhost/api/subtree?date=${date}&path=&store=meta`), env: deployment() })
    const t = ((await r.json()) as { tree: { bytes: number; objects: number } }).tree
    return { b: t.bytes, o: t.objects }
  }

  it('without a main view, the diff is the primary’s alone, as before', async () => {
    expect((await get(`from=${A}&to=${C}&path=`, { all: { union: ['primary', 'meta'] } })).text).toBe((await get(`from=${A}&to=${C}&path=`, {})).text)
  })

  it('Server-Timing leads with the union\'s own time (`union`) and its parts, then its members\' (root: each changed member\'s own entries, `<store>.<name>`) or the drilled member\'s', async () => {
    const names = async (qs: string) => {
      const r = await diff({ request: new Request(`http://localhost/api/diff?w=1280&h=768&${qs}`), env: deployment() })
      expect(r.status).toBe(200)
      return (r.headers.get('server-timing') ?? '').split(', ').map(x => x.split(';')[0])
    }
    const root = await names(`from=${A}&to=${C}&path=`)
    // both members changed between A and C: each one's entries follow, under its name, and each ends in its `total`
    const rest = root.slice(7)
    expect({
      head: root.slice(0, 7),
      stores: [...new Set(rest.map(n => n.split('.')[0]))].sort(),
      totals: rest.filter(n => n.endsWith('.total')).sort(),
    }).toEqual({
      head: ['union', 'union-ctxs', 'union-gate', 'union-obs', 'union-cutoff', 'union-roots', 'members'],
      stores: ['meta', 'primary'],
      totals: ['meta.total', 'primary.total'],
    })
    const drill = await names(`from=${A}&to=${C}&path=${(await body(`from=${A}&to=${C}&path=`)).rows.find(r => r.depth === 1 && r.store === 'primary')!.path}`)
    expect([drill.slice(0, 6), drill.length > 6]).toEqual([['union', 'union-ctxs', 'union-gate', 'union-obs', 'union-cutoff', 'union-member'], true])
  })

  it('a member\'s observations are read once per isolate within `OBSERVATIONS_TTL`, not on every request', async () => {
    const env = deployment()
    const sql: string[] = []
    const db = new Proxy(env.DB as object, { get: (t, k) => k === 'prepare' ? (q: string) => { sql.push(q); return (t as { prepare: (q: string) => unknown }).prepare(q) } : (t as Record<string | symbol, unknown>)[k] })
    const counted = { ...env, DB: db } as unknown as Env
    const scansRead = () => sql.filter(q => q.includes('SELECT DISTINCT date FROM index_schema')).length
    const ask = async () => expect((await diff({ request: new Request(`http://localhost/api/diff?w=1280&h=768&from=${A}&to=${C}&path=`), env: counted })).status).toBe(200)
    await ask()
    const first = scansRead()
    await ask()
    expect([first, scansRead()]).toEqual([2, 2])
  })

  it('another isolate in the colo reads the observations from the colo\'s copy, not D1', async () => {
    const g = globalThis as unknown as { caches: unknown }
    const before = g.caches
    const store = new Map<string, Response>()
    g.caches = { default: { match: async (r: Request) => store.get(r.url)?.clone(), put: async (r: Request, res: Response) => { store.set(r.url, res) } } }
    try {
      const env = deployment()
      const sql: string[] = []
      // Each env is its own D1 binding object (a fresh isolate's view of the same database).
      const counted = () => ({ ...env, DB: new Proxy(env.DB as object, { get: (t, k) => k === 'prepare' ? (q: string) => { sql.push(q); return (t as { prepare: (q: string) => unknown }).prepare(q) } : (t as Record<string | symbol, unknown>)[k] }) }) as unknown as Env
      const scansRead = () => sql.filter(q => q.includes('SELECT DISTINCT date FROM index_schema')).length
      const ask = async (e: Env) => expect((await diff({ request: new Request(`http://localhost/api/diff?w=1280&h=768&from=${A}&to=${C}&path=`), env: e })).status).toBe(200)
      await ask(counted())
      const first = scansRead()
      await ask(counted())
      expect([first, scansRead()]).toEqual([2, 2])
    } finally {
      g.caches = before
    }
  })

  it('both stores rescanned: each diffs its own scans; rows tagged, totals summed, one threshold', async () => {
    const [u, p, m] = await Promise.all([body(`from=${A}&to=${C}&path=`), body(`from=${A}&to=${C}&path=&store=primary`), body(`from=${A}&to=${B}&path=&store=meta`)])
    expect([u.prev, u.curr, u.union, roots(u), pick(u), u.threshold]).toEqual([
      A, C,
      { view: 'all', sources: [{ store: 'primary', from: A, to: C, change: 'changed' }, { store: 'meta', from: A, to: B, change: 'changed' }] },
      [...tagged(p, 'primary'), ...tagged(m, 'meta'), ...others([p, m])],
      totals([p, m]),
      Math.round(Math.max(p.bytes_before + m.bytes_before, p.bytes_after + m.bytes_after) * 12 / (1280 * 768)),
    ])
    // The primary's `bk` changed at C, and its 30-byte `zz` went under the floor (the root's `(other)`, the members'
    // summed into one untagged row); meta's content didn't move: no rows.
    expect([roots(u), roots(m)]).toEqual([[['bk', 'primary', 'changed'], ['(other)', null, 'changed']], []])
  })

  it('a store that didn’t rescan contributes zero: no rows, its root total on both sides', async () => {
    // B → C: the primary A → C; meta's latest is B at both cutoffs.
    const [u, p, mb] = await Promise.all([body(`from=${B}&to=${C}&path=`), body(`from=${A}&to=${C}&path=&store=primary`), meta(B)])
    expect([u.union, roots(u), pick(u)]).toEqual([
      { view: 'all', sources: [{ store: 'primary', from: A, to: C, change: 'changed' }, { store: 'meta', from: B, to: B, change: 'unchanged' }] },
      [...tagged(p, 'primary'), ...others([p])],
      { bytes_before: p.bytes_before + mb.b, bytes_after: p.bytes_after + mb.b, objects_before: p.objects_before + mb.o, objects_after: p.objects_after + mb.o },
    ])
  })

  it('a store with no scan by a cutoff is unknown: absent from rows and totals, named — never added', async () => {
    // Z → A: meta's first scan is A.
    const [u, p] = await Promise.all([body(`from=${Z}&to=${A}&path=`), body(`from=${Z}&to=${A}&path=&store=primary`)])
    expect([u.union, roots(u), pick(u)]).toEqual([
      { view: 'all', sources: [{ store: 'primary', from: Z, to: A, change: 'changed' }, { store: 'meta', from: null, to: A, change: 'unknown' }] },
      roots(p).map(([n, , s]) => [n, 'primary', s]),
      pick(p),
    ])
    expect(await get(`from=${Z}&to=${A}&path=mb`)).toEqual({
      status: 409,
      text: JSON.stringify({ error: `store 'meta' has no scan by ${Z}: its change is unknown`, union: u.union }) + '\n',
    })
  })

  it('below the root: the owning store’s own diff of its own scans', async () => {
    expect((await get(`from=${A}&to=${C}&path=mb`)).text).toBe((await get(`from=${A}&to=${B}&path=mb&store=meta`)).text)
    expect((await get(`from=${Z}&to=${C}&path=bk`)).text).toBe((await get(`from=${Z}&to=${C}&path=bk&store=primary`)).text)
    // B → C under `mb`: meta didn't rescan — its one scan against itself: equal totals, nothing moved.
    const same = await body(`from=${B}&to=${C}&path=mb`)
    const mb = await meta(B)
    expect([same.prev, same.curr, pick(same), same.rows]).toEqual([B, B, { bytes_before: mb.b, bytes_after: mb.b, objects_before: mb.o, objects_after: mb.o }, []])
    expect(await get(`from=${A}&to=${C}&path=nope`)).toEqual({ status: 404, text: 'path not found in either scan' })
  })

  it('`from_at=`/`to_at=`: each side an instant, each store at its own newest scan by then', async () => {
    // from: just after A (both at A); to: between B and C (primary A, meta B): only meta changed.
    const [i, d] = await Promise.all([body('from_at=20261001T1200Z&to_at=2026-10-02T12:00Z&path='), body(`from=${A}&to=${B}&path=`)])
    expect(i).toEqual(d)
    expect(i.union).toEqual({ view: 'all', sources: [{ store: 'primary', from: A, to: A, change: 'unchanged' }, { store: 'meta', from: A, to: B, change: 'changed' }] })
    // Mixed: a scan id on one side, an instant on the other; a drill delegates to the path's store.
    expect(await body(`from=${A}&to_at=20261003T1200Z&path=`)).toEqual(await body(`from=${A}&to=${C}&path=`))
    expect((await get('from_at=20261001T1200Z&to_at=20261002T1200Z&path=mb')).text).toBe((await get(`from=${A}&to=${B}&path=mb&store=meta`)).text)
  })

  it('cutoffs out of order, unindexed, or a scoped root are refused', async () => {
    expect([await get(`from=${C}&to=${A}&path=`), await get(`from=${A}&to=2026-10-09T0001&path=`), await get(`from=${A}&to=${C}&path=&o=unowned`)]).toEqual([
      { status: 400, text: 'from must precede to' },
      { status: 404, text: '{"error":"no scan matches to=2026-10-09T0001"}\n' },
      { status: 400, text: 'a union view\'s root is unscoped (o: drill into one store)' },
    ])
  })
})

describe('unionDiffRows', () => {
  const view = { key: 'all', members: ['primary', 'meta'], main: true, sources: {} }
  const row = (path: string, depth: number, a: number, b: number, s = a === b ? 'unchanged' : 'changed') =>
    ({ path, depth, kind: 'dir' as const, status: s as 'changed', bytes_before: a, bytes_after: b, objects_before: 1, objects_after: 1 })
  it('tags depth-1 rows, keeps deeper ones, sums the `(other)` folds (restating their status)', () => {
    expect(unionDiffRows(view, [
      { store: 'primary', rows: [row('a', 1, 5, 9), row('a/x', 2, 5, 9), row('(other)', 1, 2, 3)] },
      { store: 'meta', rows: [row('m', 1, 4, 4), row('(other)', 1, 3, 2)] },
    ])).toEqual([
      { ...row('a', 1, 5, 9), store: 'primary' },
      row('a/x', 2, 5, 9),
      { ...row('m', 1, 4, 4), store: 'meta' },
      { ...row('(other)', 1, 5, 5), objects_before: 2, objects_after: 2, status: 'unchanged' },
    ])
  })
  it('with members\' totals, `(other)` is each one\'s totals less its drawn depth-1 rows: a member that drew nothing still adds up', () => {
    const got = unionDiffRows(view, [
      { store: 'primary', rows: [row('a', 1, 5, 9), row('a/x', 2, 5, 9), row('(other)', 1, 2, 1)], total: { bytes_before: 7, bytes_after: 10, objects_before: 2, objects_after: 2 } },
      { store: 'meta', rows: [], total: { bytes_before: 40, bytes_after: 65, objects_before: 3, objects_after: 5 } },
    ])
    expect(got).toEqual([
      { ...row('a', 1, 5, 9), store: 'primary' },
      row('a/x', 2, 5, 9),
      { path: '(other)', depth: 1, kind: 'dir', status: 'changed', bytes_before: 2 + 40, bytes_after: 1 + 65, objects_before: 1 + 3, objects_after: 1 + 5 },
    ])
    const d1 = got.filter(r => r.depth === 1)
    expect([d1.reduce((n, r) => n + r.bytes_after - r.bytes_before, 0), d1.reduce((n, r) => n + r.objects_after - r.objects_before, 0)]).toEqual([(10 + 65) - (7 + 40), (2 + 5) - (2 + 3)])
  })
  it('refuses a depth-1 name two stores draw', () => {
    expect(() => unionDiffRows(view, [{ store: 'primary', rows: [row('a', 1, 1, 1)] }, { store: 'meta', rows: [row('a', 1, 1, 1)] }])).toThrow("union view 'all': root 'a' is in stores primary, meta")
  })
})
