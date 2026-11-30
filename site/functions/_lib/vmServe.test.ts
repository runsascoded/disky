import { afterEach, beforeEach, describe, expect, it } from 'vitest'
import { fakeVmd, VM_ENV as ON } from './testVmd'
import type { VmAnswer, VmPins, VmSeries } from './vmAdapter'
import {
  beOf, beOfResponse, BeTrack, pinCookie, pinOf, resetVmd, stampBe, stampKind, VM_OFF_NOTE, VM_RESPONSE_V, vmDiffBody, VMD, VMD_NO_BREAKDOWN, VMD_NO_CLASS_SERIES, VMD_NO_FILTER, VMD_NO_OWNER_SERIES, VMD_NO_REBASE, VMD_NO_SHARE, type VmdStatus,
  vmKey, vmReady, vmSeries, vmSeriesWhyNot, vmShare, vmView, vmWhyNot,
} from './vmServe'

const req = (qs = '', cookie?: string, proto = 'https') => new Request(`${proto}://site.test/api/subtree${qs}`, cookie ? { headers: { cookie } } : {})

describe('the pin', () => {
  it('is `?be=`, else the cookie, else `idx`; always `idx` while VM mode is off', () => {
    expect([
      pinOf(req(), ON),
      pinOf(req('?be=vm'), ON),
      pinOf(req('', 'a=1; disky_be=vm'), ON),
      pinOf(req('?be=idx', 'disky_be=vm'), ON),
      pinOf(req('?be=x', 'disky_be=y'), ON),
      pinOf(req('?be=vm'), {}),
      pinOf(req('', 'disky_be=vm'), { VMD_URL: 'https://vmd.test', VM_TENANT: 't1' }),
    ]).toEqual([
      { pin: 'idx' },
      { pin: 'vm' },
      { pin: 'vm' },
      { pin: 'idx' },
      { pin: 'idx' },
      { pin: 'idx', note: VM_OFF_NOTE },
      { pin: 'idx' },
    ])
  })

  it('`VM_SHARE`: a probability, clamped; anything else none', () => {
    expect(['0.25', '2', '-1', 'x', '', undefined].map(VM_SHARE => vmShare({ ...ON, VM_SHARE }))).toEqual([0.25, 1, 0, 0, 0, 0])
  })

  it('the cookie: a `?be=` re-pins, a page view without a pin gets one by `VM_SHARE`, off clears a leftover', () => {
    const share = { ...ON, VM_SHARE: '0.25' }
    expect([
      pinCookie(req('?be=vm'), ON, false),
      pinCookie(req('?be=vm', 'disky_be=vm'), ON, true),
      pinCookie(req('?be=idx', 'disky_be=vm'), ON, false),
      pinCookie(req(), share, true, () => 0.1),
      pinCookie(req(), share, true, () => 0.5),
      pinCookie(req(), share, false, () => 0.1),
      pinCookie(req('', 'disky_be=idx'), share, true, () => 0.1),
      pinCookie(req('', '', 'http'), ON, true, () => 0),
      pinCookie(req('', 'disky_be=vm'), {}, true),
      pinCookie(req('', 'disky_be=vm'), {}, false),
      pinCookie(req('?be=vm'), {}, true),
    ]).toEqual([
      'disky_be=vm; Path=/; Max-Age=2592000; SameSite=Lax; Secure',
      null,
      'disky_be=idx; Path=/; Max-Age=2592000; SameSite=Lax; Secure',
      'disky_be=vm; Path=/; Max-Age=2592000; SameSite=Lax; Secure',
      'disky_be=idx; Path=/; Max-Age=2592000; SameSite=Lax; Secure',
      null,
      null,
      'disky_be=idx; Path=/; Max-Age=2592000; SameSite=Lax',
      'disky_be=; Path=/; Max-Age=0; SameSite=Lax; Secure',
      null,
      null,
    ])
  })
})

describe('what answered', () => {
  const said = (r: Response) => [r.headers.get('server-timing'), r.headers.get('x-disky-be-note')]

  it('a `vm` session starts as a fallback; `vmd` answering makes it `vm`; a store outside VM mode is `idx`', () => {
    const t = (cookie: string | undefined, f: (b: BeTrack) => void) => { const b = new BeTrack(req('', cookie), ON); f(b); return [b.answered, b.note] }
    expect([
      t(undefined, () => {}),
      t(undefined, b => b.fallback('why')),
      t('disky_be=vm', () => {}),
      t('disky_be=vm', b => b.fallback('why')),
      t('disky_be=vm', b => b.vm('lacks x')),
      t('disky_be=vm', b => b.outside('no tenant')),
      t(undefined, b => b.outside('no tenant')),
    ]).toEqual([
      ['idx', undefined],
      ['idx', undefined],
      ['idx-fallback', undefined],
      ['idx-fallback', 'why'],
      ['vm', 'lacks x'],
      ['idx', 'no tenant'],
      ['idx', undefined],
    ])
  })

  it('stamps one `be` timing entry and the note, ASCII; nothing while off but a note', () => {
    const r = stampBe(new Response('{}', { headers: { 'server-timing': 'auth;dur=3, be;desc="idx", total;dur=9' } }), { on: true, answered: 'vm', note: 'nodes — no mtime' })
    expect(said(r)).toEqual(['auth;dur=3, total;dur=9, be;desc="vm"', 'nodes ? no mtime'])
    expect(beOfResponse(r)).toEqual({ be: 'vm', note: 'nodes ? no mtime' })
    expect(said(stampBe(new Response('{}'), { on: false, answered: 'idx' }))).toEqual([null, null])
    expect(said(stampBe(new Response('{}'), { on: false, answered: 'idx', note: VM_OFF_NOTE }))).toEqual([null, VM_OFF_NOTE])
    // An immutable response is copied.
    const frozen = Response.redirect('https://site.test/x', 302)
    expect(said(stampBe(frozen, { on: true, answered: 'idx' }))).toEqual(['be;desc="idx"', null])
  })

  it('a composite: any fallback wins, else any `vm`; distinct notes joined', () => {
    const part = (answered: 'vm' | 'idx' | 'idx-fallback', note?: string) => stampBe(new Response('{}'), { on: true, answered, note })
    const vmReq = req('', 'disky_be=vm')
    expect([
      beOf(vmReq, ON, [part('vm', 'n1'), part('idx', 'store meta has no vmd tenant')]),
      beOf(vmReq, ON, [part('vm', 'n1'), part('idx-fallback', 'vmd 503: loading'), part('vm', 'n1')]),
      beOf(req(), ON, [part('idx'), part('idx')]),
      beOf(vmReq, ON, []),
      beOf(req('?be=vm'), {}, [new Response('{}')]),
    ]).toEqual([
      { on: true, answered: 'vm', note: 'n1; store meta has no vmd tenant' },
      { on: true, answered: 'idx-fallback', note: 'n1; vmd 503: loading' },
      { on: true, answered: 'idx' },
      { on: true, answered: 'idx-fallback' },
      { on: false, answered: 'idx', note: VM_OFF_NOTE },
    ])
  })

  it('which request kinds `vmd` takes', () => {
    const hex = { min: 16, tail: 8 }
    const q = (text: string, kind: 'sub' | 'regex' = 'sub') => ({ alts: [[kind === 'sub' ? { kind, text } : { kind, source: text }]], neg: [{ kind: 'sub' as const, text: 'tmp' }] })
    expect([
      vmWhyNot({ primary: true }),
      vmWhyNot({ primary: false, store: 'meta' }),
      // A secondary store under a tenant of its own (`STORES_JSON` vars `VM_TENANT`).
      vmWhyNot({ primary: false, store: 'meta', tenant: 'oa-r2-meta' }),
      vmWhyNot({ primary: true, restricted: true }),
      // A name filter in `vmd`'s language: under a hex-run rule too, where it changes none of its matches.
      vmWhyNot({ primary: true, query: { ast: q('ckpt') } }),
      vmWhyNot({ primary: true, query: { ast: q('ckpt'), hexRuns: hex } }),
      vmWhyNot({ primary: true, query: { ast: q('cafe1234'), hexRuns: hex } }),
      vmWhyNot({ primary: true, query: { ast: q('^c.*t$', 'regex') } }),
      vmWhyNot({ primary: true, query: {} }),
      // An owner scope: with the live ledger's regions (`vmRegions.ts`).
      vmWhyNot({ primary: true, owner: 'owned' }),
      vmWhyNot({ primary: true, lens: 'u1', by: 'u1' }),
      vmWhyNot({ primary: true, restricted: true, owner: 'owned' }),
    ]).toEqual([
      null,
      { why: 'store \'meta\' has no vmd tenant', outside: true },
      null,
      { why: 'path-restricted link: never sent to vmd' },
      null,
      null,
      { why: 'name filter (q=): the hex-run rule changes this term\'s matches, and vmd doesn\'t apply it (specs/vm-mode.md 4.4)' },
      { why: 'name filter (q=): a glob or regex isn\'t in vmd\'s search language (specs/vm-mode.md 4.4)' },
      { why: 'name filter (q=): a glob or regex isn\'t in vmd\'s search language (specs/vm-mode.md 4.4)' },
      null,
      null,
      { why: 'path-restricted link: never sent to vmd' },
    ])
  })

  it('which series `vmd` takes: a path\'s, under a name filter in its language, a filter\'s match roots, a class or owner scope alone or over match roots, a pool under a name filter; not a class scope or a lens over a filter with no match roots', () => {
    const hex = { min: 16, tail: 8 }
    const q = (text: string) => ({ alts: [[{ kind: 'sub' as const, text }]], neg: [] })
    const cl = new Set(['1'])
    expect([
      vmSeriesWhyNot({ primary: true }),
      vmSeriesWhyNot({ primary: false, store: 'meta', classes: cl }),
      vmSeriesWhyNot({ primary: true, query: { ast: q('ckpt') }, filtered: true }),
      vmSeriesWhyNot({ primary: true, query: { ast: q('cafe1234'), hexRuns: hex }, filtered: true }),
      vmSeriesWhyNot({ primary: true, query: { ast: { alts: [[{ kind: 'regex', source: 'x' }]], neg: [] } } }),
      vmSeriesWhyNot({ primary: true, paths: true }),
      vmSeriesWhyNot({ primary: true, classes: cl }),
      vmSeriesWhyNot({ primary: true, classes: cl, paths: true }),
      // A class scope over a filter: its match roots' (`paths=`, as the index reader sums them), or none to sum.
      vmSeriesWhyNot({ primary: true, query: { ast: q('ckpt') }, filtered: true, classes: cl, paths: true }),
      vmSeriesWhyNot({ primary: true, query: { ast: q('ckpt') }, filtered: true, classes: cl }),
      // The query holding on the view root itself (nothing keyed by it): the folder's plain class-scoped series.
      vmSeriesWhyNot({ primary: true, query: { ast: q('ckpt') }, classes: cl }),
      // Owner scopes: a lens or a pool, alone, in a class scope, over match roots; a pool under a name filter (the static
      // name index holds the owners' slices), a lens only over its match roots.
      vmSeriesWhyNot({ primary: true, owner: 'owned' }),
      vmSeriesWhyNot({ primary: true, lens: 'u1', classes: cl }),
      vmSeriesWhyNot({ primary: true, lens: 'u1', query: { ast: q('ckpt') }, filtered: true, paths: true }),
      vmSeriesWhyNot({ primary: true, owner: 'unowned', query: { ast: q('ckpt') }, filtered: true }),
      vmSeriesWhyNot({ primary: true, lens: 'u1', query: { ast: q('ckpt') }, filtered: true }),
    ]).toEqual([
      null,
      { why: 'store \'meta\' has no vmd tenant', outside: true },
      null,
      { why: 'name filter (q=): the hex-run rule changes this term\'s matches, and vmd doesn\'t apply it (specs/vm-mode.md 4.4)' },
      { why: 'name filter (q=): a glob or regex isn\'t in vmd\'s search language (specs/vm-mode.md 4.4)' },
      null,
      null,
      null,
      null,
      { why: 'class scope under a name filter (cl= with q=): a filter\'s class-scoped series is its match roots\' (paths=), and none were sent' },
      null,
      null,
      null,
      null,
      null,
      { why: 'user lens under a name filter (lens= with q=): a filter\'s lens series is its match roots\' (paths=), and none were sent' },
    ])
  })

  it('the middleware stamps the map answers no route did', () => {
    const at = (path: string, cookie?: string) => new Request(`https://site.test${path}`, cookie ? { headers: { cookie } } : {})
    const s = (r: Response) => [r.headers.get('server-timing'), r.headers.get('x-disky-be-note')]
    expect([
      s(stampKind(new Response('{}'), at('/api/series?x=1', 'disky_be=vm'), ON)),
      s(stampKind(new Response('{}'), at('/api/name-summary', 'disky_be=vm'), ON)),
      s(stampKind(new Response('{}'), at('/api/series'), ON)),
      s(stampKind(new Response('{}', { headers: { 'server-timing': 'be;desc="vm"' } }), at('/api/subtree', 'disky_be=vm'), ON)),
      s(stampKind(new Response('{}'), at('/api/largest', 'disky_be=vm'), ON)),
      s(stampKind(new Response('{}'), at('/api/series', 'disky_be=vm'), {})),
    ]).toEqual([
      ['be;desc="idx-fallback"', 'answered by the index reader before the backend choice'],
      // The name summary stamps its own answers (`api/name-summary.ts`): none left for the middleware.
      [null, null],
      ['be;desc="idx"', null],
      ['be;desc="vm"', null],
      [null, null],
      [null, null],
    ])
  })
})

const PINS: VmPins = { gen: 'g1', manifest: 'm1.json' }
const NEW: VmPins = { gen: 'g1', manifest: 'm2.json' }

const hot = (pins = PINS, newest = '2026-11-02T0000'): VmdStatus => ({ tenant: 't1', state: 'hot', current: { pins, scans: 2, newest, classes: [1, 2, 3, 4] } })
const answer = (pins: VmPins): VmAnswer => ({
  v: 1, tenant: 't1', pins, scan: '2026-11-01T0000', path: '', cell: { share: [16, 16_384], atten_log2: 1 },
  total: { bytes: 10, objects: 1 }, nodes: 1, tree: { name: '', kind: 'dir', bytes: 10, objects: 1, children: [{ name: 'b', kind: 'dir', bytes: 10, objects: 1 }] },
  timing: { pass_ms: 1, merge_ms: 0, brk_ms: 0.1, total_ms: 1.4, rows: 1, dirs: 1, shards: 1 },
})
const VIEW = { date: '2026-11-01T0000', path: '', w: 128, h: 128, minArea: 16 }

describe('the vmd client', () => {
  const real = VMD.fetch
  const syncEveryMs = VMD.syncEveryMs
  beforeEach(() => resetVmd())
  afterEach(() => {
    VMD.fetch = real
    VMD.syncEveryMs = syncEveryMs
  })

  it('reads the status once per window; a loading box, a newer scan or a down box is a reason', async () => {
    const { calls } = fakeVmd({ status: () => hot() })
    const later: Promise<unknown>[] = []
    expect([await vmReady(ON, ['2026-11-01T0000']), await vmReady(ON, ['2026-11-01T0000', '2026-11-03T0000'], undefined, p => { later.push(p) })]).toEqual([
      { pins: PINS },
      { why: 'scan 2026-11-03T0000 is newer than vmd\'s pack (newest 2026-11-02T0000)' },
    ])
    await Promise.all(later)
    // One status read; the newer scan's pack sync (below).
    expect(calls).toEqual(['GET /v1/status', 'POST /v1/sync'])
    resetVmd()
    fakeVmd({ status: () => ({ tenant: 't1', state: 'loading', current: null }) })
    expect(await vmReady(ON, [])).toEqual({ why: 'vmd is loading the tenant\'s pack' })
    resetVmd()
    fakeVmd({ status: () => ({ tenant: 't1', state: 'error', current: null, error: 'no pack' }) })
    expect(await vmReady(ON, [])).toEqual({ why: 'vmd has no pack for the tenant: no pack' })
    resetVmd()
    let n = 0
    VMD.fetch = async () => { n++; throw new Error('connect refused') }
    expect([await vmReady(ON, []), await vmReady(ON, [])]).toEqual([{ why: 'vmd unreachable: connect refused' }, { why: 'vmd unreachable: connect refused' }])
    expect(n).toEqual(1)
    resetVmd()
    fakeVmd({ status: () => hot(), unsigned: true })
    expect(await vmReady(ON, [])).toEqual({ why: 'vmd status: the reply\'s signature isn\'t the tenant key\'s' })
  })

  it('a pack holding no scan as new as one asked asks vmd for its pack sync, once a window per isolate; no other reason does', async () => {
    const later: Promise<unknown>[] = []
    // `vmReady` with the background work it handed `waitUntil` settled.
    const ready = async (scans: string[]) => {
      const r = await vmReady(ON, scans, undefined, p => { later.push(p) })
      await Promise.all(later.splice(0))
      return r
    }
    let status: VmdStatus | Response = hot()
    let sync = { status: 202, body: { tenant: 't1', triggered: true, at: 1 } as unknown }
    const { calls, syncs } = fakeVmd({ status: () => status, sync: () => sync })
    const stale = (scan: string) => ({ why: `scan ${scan} is newer than vmd's pack (newest 2026-11-02T0000)` })
    // A current pack asks nothing; a stale one once, naming the newest scan asked; again within the window, nothing.
    expect([
      await ready(['2026-11-01T0000', '2026-11-02T0000']),
      await ready(['2026-11-01T0000', '2026-11-03T0000', '2026-11-04T0000']),
      await ready(['2026-11-03T0000']),
    ]).toEqual([{ pins: PINS }, stale('2026-11-03T0000'), stale('2026-11-03T0000')])
    expect([calls.splice(0), syncs.splice(0)]).toEqual([['GET /v1/status', 'POST /v1/sync'], [{ scan: '2026-11-04T0000' }]])
    // Past the window, asked again; a `vmd` that predates the route (`404`) changes nothing.
    VMD.syncEveryMs = 0
    sync = { status: 404, body: { error: 'not-found', message: '/v1/sync' } }
    expect(await ready(['2026-11-03T0000'])).toEqual(stale('2026-11-03T0000'))
    expect([calls.splice(0), syncs.splice(0)]).toEqual([['POST /v1/sync'], [{ scan: '2026-11-03T0000' }]])
    // Without `waitUntil`, sent all the same (unawaited).
    let arrived: (b: Record<string, unknown>) => void = () => {}
    const sent = new Promise<Record<string, unknown>>(resolve => { arrived = resolve })
    fakeVmd({ status: () => status, sync: b => { arrived(b); return { status: 202, body: {} } } })
    expect(await vmReady(ON, ['2026-11-03T0000'])).toEqual(stale('2026-11-03T0000'))
    expect(await sent).toEqual({ scan: '2026-11-03T0000' })
    // Every other reason asks nothing, outside any window: a loading box, no pack for the tenant, a status error.
    const { calls: asked, syncs: none } = fakeVmd({ status: () => status })
    const whys = []
    for (const s of [{ tenant: 't1', state: 'loading', current: null }, { tenant: 't1', state: 'error', current: null, error: 'no pack' }, new Response('{"error":"down"}', { status: 502 })] as (VmdStatus | Response)[]) {
      resetVmd()
      status = s
      whys.push(await ready(['2026-11-03T0000']))
    }
    expect(whys).toEqual([{ why: 'vmd is loading the tenant\'s pack' }, { why: 'vmd has no pack for the tenant: no pack' }, { why: 'vmd status 502: down' }])
    expect([asked, none]).toEqual([['GET /v1/status', 'GET /v1/status', 'GET /v1/status'], []])
  })

  it('a cold isolate reads a hot status from the colo, not vmd; a down or loading one is never kept there', async () => {
    const store = new Map<string, string>()
    const g = globalThis as unknown as { caches?: unknown }
    const before = g.caches
    g.caches = { default: {
      match: async (k: string) => (store.has(k) ? new Response(store.get(k)) : undefined),
      put: async (k: string, r: Response) => { store.set(k, await r.text()) },
    } }
    try {
      const { calls } = fakeVmd({ status: () => hot() })
      expect(await vmReady(ON, [], 'https://dev.example.org')).toEqual({ pins: PINS })
      resetVmd() // another isolate in the colo
      expect(await vmReady(ON, [], 'https://dev.example.org')).toEqual({ pins: PINS })
      expect([calls, store.size]).toEqual([['GET /v1/status'], 1])
      store.clear()
      resetVmd()
      fakeVmd({ status: () => ({ tenant: 't1', state: 'loading', current: null }) })
      expect([await vmReady(ON, [], 'https://dev.example.org'), store.size]).toEqual([{ why: 'vmd is loading the tenant\'s pack' }, 0])
    } finally {
      g.caches = before
    }
  })

  it('asks a view at the status\'s pins; a `409 pins` once more at the pins vmd holds', async () => {
    const { calls, views } = fakeVmd({
      status: () => hot(),
      view: b => {
        return (b.pins as VmPins).manifest === NEW.manifest ? { status: 200, body: answer(NEW) } : { status: 409, body: { error: 'pins', message: 'the loaded pack\'s pins differ', have: NEW } }
      },
    })
    const ready = await vmReady(ON, [VIEW.date])
    expect(ready).toEqual({ pins: PINS })
    expect(await vmView(ON, VIEW, PINS)).toEqual({ answer: answer(NEW) })
    expect(views.map(v => v.pins)).toEqual([PINS, NEW])
    // The status's pins follow.
    expect(await vmReady(ON, [VIEW.date])).toEqual({ pins: NEW })
    expect(calls).toEqual(['GET /v1/status', 'POST /v1/view', 'POST /v1/view'])
  })

  it('a view past its timeout falls back alone; a box that refuses connections is down for the window', async () => {
    let fail: Error = Object.assign(new Error('The operation was aborted due to timeout'), { name: 'TimeoutError' })
    const { calls } = fakeVmd({ status: () => hot(), view: () => { throw fail } })
    expect(await vmReady(ON, [VIEW.date])).toEqual({ pins: PINS })
    expect(await vmView(ON, VIEW, PINS)).toEqual({ why: `vmd took more than ${VMD.viewTimeoutMs / 1000} s: answered by the index reader` })
    // Still up: the next request asks vmd again, no status re-read.
    expect(await vmReady(ON, [VIEW.date])).toEqual({ pins: PINS })
    fail = new Error('connect refused')
    expect(await vmView(ON, VIEW, PINS)).toEqual({ why: 'vmd unreachable: connect refused' })
    expect(await vmReady(ON, [VIEW.date])).toEqual({ why: 'vmd unreachable: connect refused' })
    expect(calls).toEqual(['GET /v1/status', 'POST /v1/view', 'POST /v1/view'])
  })

  it('an answer that drops the exact share (a vmd built before it) is a reason, never drawn', async () => {
    const { views: bodies } = fakeVmd({ view: () => ({ status: 200, body: { ...answer(PINS), cell: { share_log2: 4, atten_log2: 1 } } }) })
    expect(await vmView(ON, VIEW, PINS)).toEqual({ why: VMD_NO_SHARE })
    expect(bodies.map(b => (b as { cell: unknown }).cell)).toEqual([{ share: [16, 16_384], atten_log2: 1, max_nodes: VMD.maxNodes }])
  })

  it('an answer without breakdowns (a vmd built before them and owner regions) is a reason for a view or a scoped diff', async () => {
    const old = { ...answer(PINS).timing }
    delete old.brk_ms
    const { views: bodies } = fakeVmd({ view: () => ({ status: 200, body: { ...answer(PINS), timing: old } }) })
    const scoped = { ...VIEW, owners: { not_in: [''] }, regions: [{ prefix: 'b', owner: 'ann' }] }
    expect([
      await vmView(ON, VIEW, PINS),
      await vmView(ON, scoped, PINS),
      await vmView(ON, { ...scoped, date: undefined, from: 'a', to: 'b' }, PINS),
      // A plain diff asks for neither: the old vmd's answer stands.
      'answer' in await vmView(ON, { ...VIEW, date: undefined, from: 'a', to: 'b' }, PINS),
    ]).toEqual([{ why: VMD_NO_BREAKDOWN }, { why: VMD_NO_BREAKDOWN }, { why: VMD_NO_BREAKDOWN }, true])
    expect(bodies.map(b => [b.breakdown, b.owner_regions])).toEqual([[true, undefined], [true, [{ prefix: 'b', owner: 'ann' }]], [undefined, [{ prefix: 'b', owner: 'ann' }]], [undefined, undefined]])
  })

  it('a name filter\'s answer without `q_rebased` (a vmd built before the rebased rule) is a reason for a view or a diff', async () => {
    const q = { alts: [[{ kind: 'sub' as const, text: 'b' }]], neg: [] }
    let marked = false
    const { views: bodies } = fakeVmd({ view: () => ({ status: 200, body: { ...answer(PINS), ...(marked ? { q_rebased: true } : {}) } }) })
    const diff = { ...VIEW, date: undefined, from: 'a', to: 'b' }
    const before = [await vmView(ON, { ...VIEW, query: q }, PINS), await vmView(ON, { ...diff, query: q }, PINS), 'answer' in await vmView(ON, VIEW, PINS)]
    marked = true
    const after = [await vmView(ON, { ...VIEW, query: q }, PINS), await vmView(ON, { ...diff, query: q }, PINS)]
    // Unfiltered, the old vmd's answer stands; marked, a filtered one is drawn.
    expect([before, after]).toEqual([
      [{ why: VMD_NO_REBASE }, { why: VMD_NO_REBASE }, true],
      [{ answer: { ...answer(PINS), q_rebased: true } }, { answer: { ...answer(PINS), q_rebased: true } }],
    ])
    expect(bodies.map(b => b.q)).toEqual([q, q, undefined, q, q])
  })

  it('an error, a loading pack or an unsigned answer is a reason; the request names the cell rule', async () => {
    let reply: { status: number; body: unknown } = { status: 400, body: { error: 'bad-request', message: 'class 5: this store\'s classes are 1, 2, 3, 4' } }
    const { views: bodies } = fakeVmd({ view: () => reply })
    expect(await vmView(ON, { ...VIEW, classes: new Set(['5']) }, PINS)).toEqual({ why: 'vmd 400: bad-request: class 5: this store\'s classes are 1, 2, 3, 4' })
    expect(bodies).toEqual([{ pins: PINS, scan: VIEW.date, path: '', classes: [5], cell: { share: [16, 16_384], atten_log2: 1, max_nodes: VMD.maxNodes }, deadline_ms: VMD.deadlineMs, ages: true, breakdown: true }])
    reply = { status: 503, body: { error: 'loading', message: 'a new pack is loading' } }
    expect(await vmView(ON, VIEW, PINS)).toEqual({ why: 'vmd 503: loading: a new pack is loading' })
    expect(await vmView(ON, { ...VIEW, atten: 3 }, PINS)).toEqual({ why: 'atten 3: VM mode takes a power of 2' })
    fakeVmd({ view: () => ({ status: 200, body: answer(PINS) }), unsigned: true })
    expect(await vmView(ON, VIEW, PINS)).toEqual({ why: 'vmd: the reply\'s signature isn\'t the tenant key\'s' })
  })

  it('a view\'s bytes on the wire are what vmd says it sent (`x-disky-bytes`), else its reply\'s `content-length`', async () => {
    const got = []
    // A `content-length` alone; re-chunked by the tunnel (no `content-length`), `vmd`'s own count; both; neither.
    for (const o of [{ wireBytes: 1234 }, { sentBytes: 5678 }, { wireBytes: 1234, sentBytes: 5678 }, {}]) {
      fakeVmd({ view: () => ({ status: 200, body: answer(PINS) }), ...o })
      got.push(await vmView(ON, VIEW, PINS))
    }
    expect(got).toEqual([{ answer: answer(PINS), bytes: 1234 }, { answer: answer(PINS), bytes: 5678 }, { answer: answer(PINS), bytes: 5678 }, { answer: answer(PINS) }])
  })

  it('asks a series at the pins (a `409 pins` once more at vmd\'s); an answer naming other scans is a reason', async () => {
    const series = (pins: VmPins, scans: string[]): VmSeries => ({
      v: 1, tenant: 't1', pins, path: 'bk', scans, bytes: scans.map(() => 10), objects: scans.map(() => 1), timing: { pass_ms: 1, total_ms: 1.2, rows: 2, shards: 1 },
    })
    let scans = ['2026-11-01T0000', '2026-11-02T0000']
    const { calls, series: asked } = fakeVmd({
      status: () => hot(),
      series: b => ((b.pins as VmPins).manifest === NEW.manifest ? { status: 200, body: series(NEW, scans) } : { status: 409, body: { error: 'pins', message: 'the loaded pack\'s pins differ', have: NEW } }),
    })
    const o = { path: 'bk/', scans: ['2026-11-01T0000', '2026-11-02T0000'] }
    expect(await vmSeries(ON, o, PINS)).toEqual({ answer: series(NEW, o.scans) })
    expect(asked).toEqual([
      { pins: PINS, path: 'bk', scans: o.scans, deadline_ms: VMD.deadlineMs },
      { pins: NEW, path: 'bk', scans: o.scans, deadline_ms: VMD.deadlineMs },
    ])
    expect(await vmSeries(ON, { path: '', scans: o.scans, roots: true }, NEW)).toEqual({ answer: series(NEW, o.scans) })
    expect(asked[2]).toEqual({ pins: NEW, path: '', scans: o.scans, roots: true, deadline_ms: VMD.deadlineMs })
    scans = ['2026-11-01T0000']
    expect(await vmSeries(ON, o, NEW)).toEqual({ why: 'vmd\'s series names other scans than asked' })
    expect(calls).toEqual(['POST /v1/series', 'POST /v1/series', 'POST /v1/series', 'POST /v1/series'])
  })

  it('a class-scoped series asks its classes; an answer without their counts (a vmd built before them) is a reason', async () => {
    const scans = ['2026-11-01T0000', '2026-11-02T0000']
    const plain: VmSeries = { v: 1, tenant: 't1', pins: PINS, path: 'bk', scans, bytes: [10, 10], objects: [1, 1], timing: { pass_ms: 1, total_ms: 1.2, rows: 2, shards: 1 } }
    const scoped: VmSeries = { ...plain, cl_objects: [1, 0], live: [2, 1] }
    let reply = scoped
    const { series: asked } = fakeVmd({ series: () => ({ status: 200, body: reply }) })
    const o = { path: 'bk', scans, classes: new Set(['3', '2']) }
    expect(await vmSeries(ON, o, PINS)).toEqual({ answer: scoped })
    reply = plain
    expect(await vmSeries(ON, o, PINS)).toEqual({ why: VMD_NO_CLASS_SERIES })
    expect(asked).toEqual([0, 1].map(() => ({ pins: PINS, path: 'bk', scans, classes: [2, 3], deadline_ms: VMD.deadlineMs })))
    // Over a filter's match roots: each guard on its own, as a box may know one field and not the other. A `vmd` with
    // class-scoped series but not filtered ones sums the path in the scope and echoes no `paths`; one with filtered
    // series but not class-scoped ones echoes them with no class counts.
    const roots = { ...o, path: '', paths: ['bk/a', 'bk/b'] }
    reply = { ...scoped, path: '' }
    expect(await vmSeries(ON, roots, PINS)).toEqual({ why: VMD_NO_FILTER })
    reply = { ...plain, path: '', paths: roots.paths }
    expect(await vmSeries(ON, roots, PINS)).toEqual({ why: VMD_NO_CLASS_SERIES })
    reply = { ...scoped, path: '', paths: roots.paths }
    expect(await vmSeries(ON, roots, PINS)).toEqual({ answer: reply })
    expect(asked.slice(2)).toEqual([0, 1, 2].map(() => ({ pins: PINS, path: '', scans, paths: ['bk/a', 'bk/b'], classes: [2, 3], deadline_ms: VMD.deadlineMs })))
  })

  it('an owner-scoped series asks its owners and the ledger\'s regions; an answer echoing no owners (a vmd built before them) is a reason', async () => {
    const scans = ['2026-11-01T0000', '2026-11-02T0000']
    const plain: VmSeries = { v: 1, tenant: 't1', pins: PINS, path: 'bk', scans, bytes: [10, 10], objects: [1, 1], timing: { pass_ms: 1, total_ms: 1.2, rows: 2, shards: 1 } }
    const scoped: VmSeries = { ...plain, owners: { not_in: [''] }, live: [2, 1] }
    let reply = scoped
    const { series: asked } = fakeVmd({ series: () => ({ status: 200, body: reply }) })
    const regions = [{ prefix: 'bk/a', owner: 'bob' }, { prefix: 'bk/a/x', owner: null }]
    const o = { path: 'bk', scans, owners: { not_in: [''] }, regions }
    expect(await vmSeries(ON, o, PINS)).toEqual({ answer: scoped })
    reply = plain
    expect(await vmSeries(ON, o, PINS)).toEqual({ why: VMD_NO_OWNER_SERIES })
    // No regions (no ledger, or nothing assigned): the owners alone.
    reply = scoped
    expect(await vmSeries(ON, { ...o, regions: [] }, PINS)).toEqual({ answer: scoped })
    expect(asked).toEqual([
      { pins: PINS, path: 'bk', scans, owners: { not_in: [''] }, owner_regions: regions, deadline_ms: VMD.deadlineMs },
      { pins: PINS, path: 'bk', scans, owners: { not_in: [''] }, owner_regions: regions, deadline_ms: VMD.deadlineMs },
      { pins: PINS, path: 'bk', scans, owners: { not_in: [''] }, deadline_ms: VMD.deadlineMs },
    ])
  })

  it('a member read asks under the composite\'s floor', async () => {
    const { views: bodies } = fakeVmd({ view: () => ({ status: 200, body: answer(PINS) }) })
    await vmView(ON, { ...VIEW, floorBytes: 1000.5 }, PINS)
    expect(bodies).toEqual([{ pins: PINS, scan: VIEW.date, path: '', cell: { atten_log2: 1, floor_bytes: 1001, depth: 11, max_nodes: VMD.maxNodes }, deadline_ms: VMD.deadlineMs, ages: true, breakdown: true }])
  })
})

describe('caching and bodies', () => {
  it('a `vm` key is the index reader\'s plus the backend and the pins', () => {
    expect(vmKey(new Request('https://subtree.cache/v14/d/?w=1&head=0'), PINS).url).toEqual(`https://subtree.cache/v14/d/?w=1&head=0&be=vm&vv=${VM_RESPONSE_V}&vp=g1%2Fm1.json`)
  })

  it('a diff body: rows cut as the index reader\'s, none for a summary', async () => {
    const a: VmAnswer = {
      v: 1, tenant: 't1', pins: PINS, from: 'a', to: 'b', path: 'bk', cell: { share_log2: 4, atten_log2: 1 },
      total: { bytes: 300, objects: 3, bytes_to: 200, objects_to: 3 }, nodes: 3,
      tree: {
        name: 'bk', kind: 'dir', bytes: 300, objects: 3, bytes_to: 200, objects_to: 3,
        children: [
          { name: 'd', kind: 'dir', bytes: 200, objects: 2, bytes_to: 100, objects_to: 2, children: [{ name: 'x', kind: 'file', bytes: 200, objects: 1, bytes_to: 0, objects_to: 0 }, { name: '(other)', kind: 'dir', bytes: 0, objects: 1, bytes_to: 100, objects_to: 2, folded: 1 }] },
          { name: 'same', kind: 'file', bytes: 100, objects: 1, bytes_to: 100, objects_to: 1 },
        ],
      },
      timing: { pass_ms: 2, merge_ms: 0, total_ms: 2.6, rows: 3, dirs: 1, shards: 1 },
    }
    const row = (path: string, depth: number, kind: 'file' | 'dir', status: string, bb: number, ba: number, ob: number, oa: number, expanded = false) =>
      ({ path, depth, kind, status, bytes_before: bb, bytes_after: ba, objects_before: ob, objects_after: oa, ...(expanded ? { expanded: true } : {}) })
    const totals = { bytes_before: 300, bytes_after: 200, objects_before: 3, objects_after: 3 }
    const meta = { tier: 'vm', lookups: 0, lookups_capped: false, vm: { tenant: 't1', pins: PINS, ms: 3 } }
    expect(await vmDiffBody(a, { from: 'a', to: 'b', path: 'bk', top: 500, summary: false })).toEqual({
      prev: 'a', curr: 'b', path: 'bk',
      rows: [row('d', 1, 'dir', 'changed', 200, 100, 2, 2, true), row('d/x', 2, 'file', 'removed', 200, 0, 1, 0), row('d/(other)', 2, 'dir', 'added', 0, 100, 1, 2)],
      ...totals, expansions: 1, truncated: false, threshold: 19, ...meta,
    })
    expect(await vmDiffBody(a, { from: 'a', to: 'b', path: 'bk', top: 500, summary: true })).toEqual({
      prev: 'a', curr: 'b', path: 'bk', rows: [], ...totals, expansions: 0, truncated: false, threshold: 19, ...meta,
    })
    // Capped (`VMD.maxNodes`): the threshold is the tighter rule's (300 B / 2^3), and the body says so.
    const capped: VmAnswer = { ...a, cell: { share_log2: 3, atten_log2: 1, depth: 5, max_nodes: VMD.maxNodes }, capped: true }
    expect(await vmDiffBody(capped, { from: 'a', to: 'b', path: 'bk', top: 500, summary: true })).toEqual({
      prev: 'a', curr: 'b', path: 'bk', rows: [], ...totals, expansions: 0, truncated: false, threshold: 38, ...meta, vm: { ...meta.vm, capped: true },
    })
  })

  it('a Δ map\'s body: the descent\'s rows, its stop at `top`, and its floor', async () => {
    const a = DELTA
    const totals = { bytes_before: 1000, bytes_after: 1300, objects_before: 10, objects_after: 12 }
    const meta = { tier: 'vm', lookups: 0, lookups_capped: false, vm: { tenant: 't1', pins: PINS, ms: 3 } }
    const o = { from: 'a', to: 'b', path: 'bk', summary: false }
    // `g` and `g/a` open; `s` (|Δ| 100 under 2 · 500 / 2^3) doesn't; `u`, `g/b` and `g/a`'s `(other)` are unchanged
    // filler. The floor is `G` = |Δ g| + |Δ s| = 500 over 2^3.
    expect(await vmDiffBody(a, { ...o, top: 500 })).toEqual({
      prev: 'a', curr: 'b', path: 'bk',
      rows: [
        drow('g', 1, 'dir', 'changed', 400, 800, 4, 7, true), drow('g/a', 2, 'dir', 'changed', 100, 400, 2, 4, true),
        drow('g/a/x', 3, 'dir', 'added', 0, 300, 0, 2), drow('s', 1, 'dir', 'changed', 500, 400, 5, 4), drow('g/(other)', 2, 'dir', 'added', 0, 100, 0, 1),
      ],
      ...totals, expansions: 3, truncated: false, threshold: 63, ...meta,
    })
    // One changed leaf (`s`) fills `top` = 1 after the first round: `g` is left on the frontier, drawn as a leaf, and
    // counted as skipped.
    expect(await vmDiffBody(a, { ...o, top: 1 })).toEqual({
      prev: 'a', curr: 'b', path: 'bk',
      rows: [drow('g', 1, 'dir', 'changed', 400, 800, 4, 7), drow('(other)', 1, 'dir', 'changed', 500, 400, 5, 4)],
      ...totals, expansions: 1, truncated: true, expansions_skipped: 1, threshold: 63, ...meta,
    })
    // A depth cap: `g` stays a leaf, not skipped.
    expect(await vmDiffBody(a, { ...o, top: 500, depth: 1 })).toEqual({
      prev: 'a', curr: 'b', path: 'bk',
      rows: [drow('g', 1, 'dir', 'changed', 400, 800, 4, 7), drow('s', 1, 'dir', 'changed', 500, 400, 5, 4)],
      ...totals, expansions: 1, truncated: false, threshold: 63, ...meta,
    })
  })
})

const drow = (path: string, depth: number, kind: 'file' | 'dir', status: string, bb: number, ba: number, ob: number, oa: number, expanded = false) =>
  ({ path, depth, kind, status, bytes_before: bb, bytes_after: ba, objects_before: ob, objects_after: oa, ...(expanded ? { expanded: true } : {}) })

/** A Δ map of `bk` as `vmd` draws it (share 2^-3, halving): |Δ bk| = 300 draws its children of at least 300 / 8 B (`g`,
 *  `s`, `u`); `G` = 500 the levels below (125 B at depth 2, 250 at 3), under a child that opens (changed, |Δ| at least
 *  its children's level: `g` 400 ≥ 125, `g/a` 300 ≥ 250; not `s`, 100). `vmd`'s own answer for this view of the
 *  generation in `bench/full-scan/tests/delta.rs` (`hand_made`). */
const DELTA: VmAnswer = {
  v: 1, tenant: 't1', pins: PINS, from: 'a', to: 'b', path: 'bk', cell: { share_log2: 3, atten_log2: 1, max_nodes: 4096, measure: 'delta' },
  total: { bytes: 1000, objects: 10, bytes_to: 1300, objects_to: 12 }, delta_total: 500, nodes: 6,
  tree: {
    name: 'bk', kind: 'dir', bytes: 1000, objects: 10, bytes_to: 1300, objects_to: 12, open: true,
    children: [
      {
        name: 'g', kind: 'dir', bytes: 400, objects: 4, bytes_to: 800, objects_to: 7, open: true,
        children: [
          {
            name: 'a', kind: 'dir', bytes: 100, objects: 2, bytes_to: 400, objects_to: 4, open: true,
            children: [
              { name: 'x', kind: 'dir', bytes: 0, objects: 0, bytes_to: 300, objects_to: 2 },
              { name: '(other)', kind: 'dir', bytes: 100, objects: 2, bytes_to: 100, objects_to: 2, folded: 1 },
            ],
          },
          { name: 'b', kind: 'dir', bytes: 300, objects: 2, bytes_to: 300, objects_to: 2 },
          { name: '(other)', kind: 'dir', bytes: 0, objects: 0, bytes_to: 100, objects_to: 1, folded: 1 },
        ],
      },
      { name: 's', kind: 'dir', bytes: 500, objects: 5, bytes_to: 400, objects_to: 4 },
      { name: 'u', kind: 'dir', bytes: 100, objects: 1, bytes_to: 100, objects_to: 1 },
    ],
  },
  timing: { pass_ms: 2, merge_ms: 0, total_ms: 2.6, rows: 9, dirs: 5, shards: 1 },
}
