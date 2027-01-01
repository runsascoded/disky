import { beforeEach, describe, expect, it, vi } from 'vitest'
import { cardSvg, type CardData } from './card'
import { expDay, imagePath, ogKey } from './sign'
import { anonymousPage, pageOf, serveCard, siteOf, stampPage, type OgEnv } from './serve'
import { anonymousPolicy } from './policy'
import { fullTier, mint } from './tokens'
import { EPOCH } from './sign'
import { BUILD } from '../build'
import { sqliteD1 } from '../testD1'

// 2026-10-02T12:00Z: day 274.
const NOW = EPOCH + 274 * 86400 + 12 * 3600

const mocks = vi.hoisted(() => ({
  data: vi.fn(), scan: vi.fn(), head: vi.fn(), warm: vi.fn(), live: vi.fn(), tier: vi.fn(),
  stamp: vi.fn(), render: vi.fn(), match: vi.fn(), put: vi.fn(), diff: vi.fn(), pair: vi.fn(), series: vi.fn(),
}))
vi.mock('./vendor/resvg.wasm', () => ({ default: new Uint8Array() }))
vi.mock('./render', () => ({ ensureWasm: vi.fn(), FONT_FILES: [], svgToPng: mocks.render }))
vi.mock('./data', () => ({
  mapCard: mocks.data, resolveScan: mocks.scan,
  NoScanMatch: class NoScanMatch extends Error {},
}))
vi.mock('./pages', () => ({ assignmentsCard: mocks.data, stagedCard: mocks.data, userCard: mocks.data, usersCard: mocks.data }))
vi.mock('./diff', () => ({ diffCard: mocks.diff, resolveDiffScans: mocks.pair }))
vi.mock('./series', () => ({ seriesCard: mocks.series }))
vi.mock('../ledger', () => ({ ledgerHead: mocks.head }))
vi.mock('../identity', () => ({ canonId: (s: string) => s, loadRegistry: vi.fn().mockResolvedValue({}) }))
vi.mock('../../api/subtree', () => ({ warmSubtree: mocks.warm }))
vi.mock('../unfurl', () => ({ stampMeta: mocks.stamp }))
vi.mock('./tier', () => ({ credLive: mocks.live, pageTier: mocks.tier }))

const protectedData: CardData = {
  tier: 'full', site: 'CW storage', title: 'secret/path', subtitle: 'scan 2026-10-12T1201',
  total: '99 TiB · 123 objects', tiles: [{ name: 'secret', b: 99, color: '#4269d0' }],
}
/** A full series card: the chart (two scans), its span and latest size. */
const seriesData: CardData = {
  tier: 'full', site: 'CW storage', title: 'bucket · size over time', subtitle: '2026-10-10 → 2026-10-12 · 2 scans · +9 TiB',
  total: '99 TiB · 123 objects', tiles: [],
  chart: { total: [[Date.UTC(2026, 9, 10, 12, 1), 90 * 2 ** 40], [Date.UTC(2026, 9, 12, 12, 1), 99 * 2 ** 40]], fmtX: x => new Date(x).toISOString().slice(5, 10) },
}
const env = (extra: Partial<OgEnv> = {}): OgEnv => ({
  ROOT_LABEL: 'CW storage', SESSION_SECRET: 'test-only-secret',
  ASSETS: { fetch: async () => new Response('<html></html>', { headers: { 'content-type': 'text/html' } }) },
  ...extra,
})
const request = (path: string) => new Request(`https://cw.example${path}`)
const textNodes = (svg: string) => [...svg.matchAll(/<text\b[^>]*>(.*?)<\/text>/g)].map(m => m[1])

beforeEach(() => {
  vi.clearAllMocks()
  vi.stubGlobal('caches', { default: { match: mocks.match, put: mocks.put } })
  mocks.match.mockResolvedValue(undefined)
  mocks.put.mockResolvedValue(undefined)
  mocks.data.mockResolvedValue(protectedData)
  mocks.scan.mockResolvedValue('2026-10-12T1201')
  mocks.pair.mockResolvedValue({ from: '2026-10-10T1201', to: '2026-10-12T1201' })
  mocks.diff.mockResolvedValue(protectedData)
  mocks.series.mockResolvedValue(seriesData)
  mocks.head.mockResolvedValue(10)
  mocks.live.mockResolvedValue(false)
  mocks.tier.mockResolvedValue({ tier: 'anon', cred: null })
  mocks.stamp.mockImplementation((html: Response) => html)
  mocks.render.mockImplementation((svg: string) => new TextEncoder().encode(svg))
})

describe('restricted anonymous OG responses', () => {
  it('diff HTML pins both scans and describes the comparison; the image validates the original view', async () => {
    mocks.tier.mockResolvedValue({ tier: 'full', day: expDay(Math.floor(Date.now() / 1000), 7), cred: { t: 'DiffTokAAA' } })
    mocks.live.mockResolvedValue(true)
    const url = new URL('https://cw.example/bucket?section=diff&d=-7d&og=DiffTokAAA')
    await stampPage(env({ OG_CARDS: '1' }), url, new Response('shell'))
    const meta = mocks.stamp.mock.calls[0][1]
    const image = new URL(meta.image)
    expect([meta.title, meta.desc, image.pathname, image.searchParams.get('s'), image.searchParams.get('b')])
      .toEqual(['secret/path', 'scan 2026-10-12T1201 · 99 TiB · 123 objects', '/og/diff.png', '2026-10-12T1201', '2026-10-10T1201'])
    await serveCard({ request: new Request(image), env: env({ OG_CARDS: '1' }) })
    expect(mocks.live.mock.calls.map(call => [call[1], call[2], call[3]])).toEqual([
      ['diff', { d: '-7d', path: 'bucket' }, { t: 'DiffTokAAA' }],
    ])
    expect(mocks.diff.mock.calls.map(call => [call[3], call[4], call[5]])).toEqual([
      [{ path: 'bucket', d: '2610121201-2610101201' }, 'full', true],
      [{ path: 'bucket', d: '2610121201-2610101201' }, 'full', undefined],
    ])
    expect(mocks.pair.mock.calls.length).toBe(1)
  })

  it('a revoked warmed diff downgrades before any comparison reads', async () => {
    const key = await ogKey('test-only-secret')
    const path = await imagePath(key, 'diff', { path: 'secret', d: '-7d', s: '2026-10-12T1201', b: '2026-10-10T1201', t: 'DiffTokAAA' }, 'full', expDay(Math.floor(Date.now() / 1000), 7))
    const response = await serveCard({ request: request(path), env: env() })
    expect([textNodes(await response.text()), mocks.pair.mock.calls, mocks.diff.mock.calls])
      .toEqual([['CW storage', 'Private storage dashboard', '', 'Sign in to explore storage', ''], [], []])
  })
  it.each([
    '/og/map.png?path=secret/path&f=private&d=missing',
    '/og/diff.png?path=secret&d=missing&sig=bad',
    '/og/series.png?path=secret&d=missing&sig=bad',
    '/og/series.png?path=secret/path&f=private',
    '/og/map.png?path=nonexistent&sig=bad',
  ])('returns the same generic card without protected reads: %s', async path => {
    const waitUntil = vi.fn()
    const response = await serveCard({ request: request(path), env: env(), waitUntil })
    expect({ status: response.status, tier: response.headers.get('x-og-tier'), cache: response.headers.get('cache-control') })
      .toEqual({ status: 200, tier: 'anon', cache: 'no-store' })
    expect(textNodes(await response.text())).toEqual(['CW storage', 'Private storage dashboard', '', 'Sign in to explore storage', ''])
    expect([mocks.data.mock.calls, mocks.scan.mock.calls, mocks.head.mock.calls, mocks.warm.mock.calls, waitUntil.mock.calls, mocks.diff.mock.calls, mocks.pair.mock.calls, mocks.series.mock.calls]).toEqual([[], [], [], [], [], [], [], []])
  })

  it('`/staged`, anonymous: names the page, with no data read and no `q`, in its own cached card', async () => {
    const response = await serveCard({ request: request('/og/staged.png?q=private&policy=generic&r=8'), env: env() })
    expect([textNodes(await response.text()), response.headers.get('cache-control'), mocks.match.mock.calls.map(call => call[0].url), mocks.data.mock.calls, mocks.head.mock.calls]).toEqual([
      ['CW storage', 'Staged for deletion', '', 'Sign in to review', ''],
      'public, max-age=86400',
      [`https://cw.example/og/staged.png?policy=generic&r=8&bld=${BUILD.sha}`],
      [], [],
    ])
    await stampPage(env({ OG_CARDS: '1' }), new URL('https://cw.example/staged?q=private'), new Response('shell'))
    expect(mocks.stamp.mock.calls[0][1]).toEqual({
      title: 'Staged for deletion · CW storage', desc: 'Prefixes staged for deletion, for review. Sign in to see them.',
      image: 'https://cw.example/og/staged.png?policy=generic&r=8', imageType: 'image/png', page: 'https://cw.example/staged',
    })
  })

  it('the size-over-time section: a full card pins the scan and describes the span; the image re-checks the original view and draws the chart', async () => {
    mocks.tier.mockResolvedValue({ tier: 'full', day: expDay(Math.floor(Date.now() / 1000), 7), cred: { t: 'SerTokAAA' } })
    mocks.live.mockResolvedValue(true)
    const url = new URL('https://cw.example/bucket?section=over-time&o=alan&c=age&og=SerTokAAA')
    await stampPage(env({ OG_CARDS: '1' }), url, new Response('shell'))
    const meta = mocks.stamp.mock.calls[0][1]
    const image = new URL(meta.image)
    const { sig, ...params } = Object.fromEntries(image.searchParams)
    expect([meta.title, meta.desc, image.pathname, params, sig.length]).toEqual([
      'bucket · size over time', '2026-10-10 → 2026-10-12 · 2 scans · +9 TiB · 99 TiB · 123 objects', '/og/series.png',
      { o: 'alan', path: 'bucket', policy: 'generic', r: '8', s: '2026-10-12T1201', t: 'SerTokAAA' }, 12,
    ])
    expect(mocks.tier.mock.calls.map(call => [call[1], call[2]])).toEqual([['series', { path: 'bucket', o: 'alan' }]])
    const response = await serveCard({ request: new Request(image), env: env({ OG_CARDS: '1' }) })
    expect([response.status, response.headers.get('x-og-tier'), response.headers.get('cache-control')]).toEqual([200, 'full', 'private, no-store'])
    expect(textNodes(await response.text())).toEqual([
      'CW storage', 'bucket · size over time', '2026-10-10 → 2026-10-12 · 2 scans · +9 TiB',
      '0', '20.0 TiB', '40.0 TiB', '60.0 TiB', '80.0 TiB', '100 TiB',
      '10-10', '10-12', '99.0 TiB', '99 TiB · 123 objects',
    ])
    expect([
      mocks.live.mock.calls.map(call => [call[1], call[2], call[3]]),
      mocks.series.mock.calls.map(call => [call[1], call[2], call[3], call[4], call[5]]),
    ]).toEqual([
      [['series', { o: 'alan', path: 'bucket' }, { t: 'SerTokAAA' }]],
      [
        [{ name: 'CW storage', scheme: 'gs://' }, 'bucket · size over time · owner: alan', { path: 'bucket', o: 'alan', d: '2026-10-12T1201' }, 'full', 'https://cw.example'],
        [{ name: 'CW storage', scheme: 'gs://' }, 'bucket · size over time · owner: alan', { o: 'alan', path: 'bucket', d: '2026-10-12T1201' }, 'full', 'https://cw.example'],
      ],
    ])
    expect([mocks.data.mock.calls, mocks.diff.mock.calls]).toEqual([[], []])
  })

  it('the size-over-time section, anonymous: generic page meta and the generic card, with no series read', async () => {
    await stampPage(env({ OG_CARDS: '1' }), new URL('https://cw.example/secret/path?section=over-time'), new Response('shell'))
    expect(mocks.stamp.mock.calls.map(call => call[1])).toEqual([{
      title: 'secret/path · size over time · CW storage', desc: 'Private storage dashboard. Sign in to explore storage.',
      image: 'https://cw.example/og/map.png?policy=generic&r=8', imageType: 'image/png', page: 'https://cw.example/secret/path',
    }])
    const assets = vi.fn(async (_request: Request) => new Response('safe shell'))
    const shell = await anonymousPage(env({ ASSETS: { fetch: assets } }), new URL('https://cw.example/secret/path?section=over-time'))
    expect([await shell!.text(), mocks.series.mock.calls, mocks.scan.mock.calls]).toEqual(['safe shell', [], []])
  })

  it('a token minted on the size-over-time section is for the series view only, not the map\'s or the diff\'s', async () => {
    const { db } = await sqliteD1()
    const dep = env({ OG_CARDS: '1' })
    const m = (await mint(db, u => pageOf(dep, u)?.pv ?? null, new URL('https://cw.example/bucket?d=261012&section=over-time&c=age'), 'ann@example.org', NOW, 30, 'TokSerAAAA'))!
    expect([
      m.url,
      await fullTier(db, 'series', { path: 'bucket', d: '261012' }, 'TokSerAAAA', NOW),
      await fullTier(db, 'map', { path: 'bucket', d: '261012', c: 'age' }, 'TokSerAAAA', NOW),
      await fullTier(db, 'diff', { path: 'bucket', d: '261012', c: 'age' }, 'TokSerAAAA', NOW),
    ]).toEqual(['https://cw.example/bucket?d=261012&c=age&v=time&og=TokSerAAAA', { day: 304 }, null, null])
  })

  // The map and diff URLs below are what the code before the series card stamped for these pages (run against it):
  // the card adds a kind, so `RENDER_VERSION` stays and no existing card URL (or its colo cache key) moves.
  it('map and diff card URLs are byte-identical to before the series card (same `r`, same params, same signature)', async () => {
    const deployment = env({ OG_CARDS: '1' })
    mocks.tier.mockResolvedValue({ tier: 'full', day: 300, cred: { t: 'TokenAAAAA' } })
    for (const p of ['/bucket?d=261012&c=age&og=TokenAAAAA', '/bucket?section=diff&d=261012-261010&c=age&og=TokenAAAAA', '/bucket?section=over-time&og=TokenAAAAA']) {
      await stampPage(deployment, new URL(`https://cw.example${p}`), new Response('shell'))
    }
    expect(mocks.stamp.mock.calls.map(call => call[1].image)).toEqual([
      'https://cw.example/og/map.png?c=age&d=261012&path=bucket&policy=generic&r=8&s=2026-10-12T1201&t=TokenAAAAA&sig=E0rPWnwSLRnC',
      'https://cw.example/og/diff.png?b=2026-10-10T1201&c=age&d=261012-261010&path=bucket&policy=generic&r=8&s=2026-10-12T1201&t=TokenAAAAA&sig=E02VHMZVEN71',
      'https://cw.example/og/series.png?path=bucket&policy=generic&r=8&s=2026-10-12T1201&t=TokenAAAAA&sig=E047V3xKlgoS',
    ])
  })

  it('a revoked, previously cached detailed card downgrades before accessing its cache', async () => {
    const k = await ogKey('test-only-secret')
    const path = await imagePath(k, 'map', { path: 'secret', t: 'TokenAAAAA' }, 'full', expDay(Math.floor(Date.now() / 1000), 7))
    mocks.match.mockImplementation(async (key: Request) => key.url.endsWith('tier=full&h=10') ? new Response('old protected card') : undefined)
    const response = await serveCard({ request: request(path), env: env() })
    expect(textNodes(await response.text())).toEqual(['CW storage', 'Private storage dashboard', '', 'Sign in to explore storage', ''])
    expect([mocks.live.mock.calls.length, mocks.data.mock.calls, mocks.head.mock.calls]).toEqual([1, [], []])
    expect(mocks.match.mock.calls.map(call => call[0].url)).toEqual([`https://cw.example/og/map.png?policy=generic&r=8&bld=${BUILD.sha}`])
  })

  it('valid explicit shares remain detailed and private', async () => {
    mocks.live.mockResolvedValue(true)
    const k = await ogKey('test-only-secret')
    const path = await imagePath(k, 'map', { path: 'secret', t: 'TokenAAAAA' }, 'full', expDay(Math.floor(Date.now() / 1000), 7))
    const response = await serveCard({ request: request(path), env: env() })
    expect([response.status, response.headers.get('x-og-tier'), response.headers.get('cache-control')]).toEqual([200, 'full', 'private, no-store'])
    expect(textNodes(await response.text())).toEqual(textNodes(cardSvg(protectedData)))
    expect(mocks.data.mock.calls.map(call => [call[1], call[2], call[3], call[4]])).toEqual([
      [{ name: 'CW storage', scheme: 'gs://' }, 'secret', { path: 'secret', d: '2026-10-12T1201' }, 'full'],
    ])
  })

  it('anonymous HTML is generic even when dynamic metadata is disabled', async () => {
    await stampPage(env(), new URL('https://cw.example/secret/path?f=private'), new Response('shell'))
    expect(mocks.stamp.mock.calls.map(call => call[1])).toEqual([{
      title: 'secret/path · CW storage', desc: 'Private storage dashboard. Sign in to explore storage.',
      image: 'https://cw.example/og/map.png?policy=generic&r=8', imageType: 'image/png', page: 'https://cw.example/secret/path',
    }])
    expect([mocks.data.mock.calls, mocks.scan.mock.calls, mocks.head.mock.calls]).toEqual([[], [], []])
  })

  it('latest-scan detailed image URLs change across scans while the shared view stays unchanged', async () => {
    mocks.tier.mockResolvedValue({ tier: 'full', day: expDay(Math.floor(Date.now() / 1000), 7), cred: { t: 'TokenAAAAA' } })
    const url = new URL('https://cw.example/secret?og=TokenAAAAA')
    await stampPage(env({ OG_CARDS: '1' }), url, new Response('shell'))
    mocks.scan.mockResolvedValue('2026-10-13T1201')
    await stampPage(env({ OG_CARDS: '1' }), url, new Response('shell'))
    expect(mocks.stamp.mock.calls.map(call => {
      const image = new URL(call[1].image)
      return [image.searchParams.get('path'), image.searchParams.get('s'), image.searchParams.get('policy'), image.searchParams.get('r')]
    })).toEqual([
      ['secret', '2026-10-12T1201', 'generic', '8'],
      ['secret', '2026-10-13T1201', 'generic', '8'],
    ])
  })

  it('a versioned detailed image renders its pinned scan and validates the original credential view', async () => {
    mocks.live.mockResolvedValue(true)
    const k = await ogKey('test-only-secret')
    const path = await imagePath(k, 'map', { path: 'secret', t: 'TokenAAAAA', s: '2026-10-11T1201', r: '2', policy: 'generic' }, 'full', expDay(Math.floor(Date.now() / 1000), 7))
    await serveCard({ request: request(path), env: env() })
    expect([
      mocks.live.mock.calls.map(call => [call[1], call[2], call[3]]),
      mocks.data.mock.calls.map(call => call[3]),
      mocks.scan.mock.calls,
    ]).toEqual([
      [['map', { path: 'secret' }, { t: 'TokenAAAAA' }]],
      [{ path: 'secret', d: '2026-10-11T1201' }],
      [],
    ])
  })

  it('anonymous route interception reads only the static shell, not page-specific data', async () => {
    const assets = vi.fn(async (_request: Request) => new Response('safe shell'))
    const response = await anonymousPage(env({ ASSETS: { fetch: assets } }), new URL('https://cw.example/staged?q=secret'))
    expect([await response!.text(), response!.headers.get('cache-control'), assets.mock.calls.map(call => call[0].url)])
      .toEqual(['safe shell', 'private, no-store', ['https://cw.example/']])
    expect([mocks.data.mock.calls, mocks.scan.mock.calls, mocks.head.mock.calls]).toEqual([[], [], []])
  })

  it('a valid explicit share bypasses anonymous route interception', async () => {
    mocks.tier.mockResolvedValue({ tier: 'full', cred: { t: 'TokenAAAAA' } })
    const assets = vi.fn()
    expect(await anonymousPage(env({ ASSETS: { fetch: assets } }), new URL('https://cw.example/staged?og=TokenAAAAA'))).toBeNull()
    expect(assets.mock.calls).toEqual([])
  })

  it('expired signatures cannot reach detailed caches or protected reads', async () => {
    const k = await ogKey('test-only-secret')
    const path = await imagePath(k, 'map', { path: 'secret', t: 'TokenAAAAA' }, 'full', expDay(Math.floor(Date.now() / 1000), -2))
    const response = await serveCard({ request: request(path), env: env() })
    expect([response.headers.get('x-og-tier'), textNodes(await response.text()), mocks.live.mock.calls, mocks.data.mock.calls])
      .toEqual(['anon', ['CW storage', 'Private storage dashboard', '', 'Sign in to explore storage', ''], [], []])
  })

  it('explicit shape policy retains approved anonymous totals, with scan-versioned cache keys', async () => {
    mocks.data.mockResolvedValue({ ...protectedData, tier: 'anon' })
    const response = await serveCard({ request: request('/og/map.png'), env: env({ OG_ANONYMOUS: 'shape' }) })
    expect([response.headers.get('x-og-tier'), response.headers.get('cache-control'), textNodes(await response.text())])
      .toEqual(['anon', 'public, max-age=0, must-revalidate', ['CW storage', 'secret/path', 'scan 2026-10-12T1201', '99 TiB · 123 objects']])
    expect(mocks.match.mock.calls.map(call => call[0].url)).toEqual([
      `https://cw.example/og/map.png?policy=shape&r=8&s=2026-10-12T1201&tier=anon&h=0&bld=${BUILD.sha}`,
    ])
  })

  it('policy changes cannot reuse a warmed shape card', async () => {
    mocks.match.mockImplementation(async (key: Request) => new URL(key.url).searchParams.get('policy') === 'shape' ? new Response('old totals') : undefined)
    const response = await serveCard({ request: request('/og/map.png?policy=shape&r=2'), env: env({ OG_ANONYMOUS: 'generic' }) })
    expect([textNodes(await response.text()), mocks.match.mock.calls.map(call => call[0].url)]).toEqual([
      ['CW storage', 'Private storage dashboard', '', 'Sign in to explore storage', ''],
      [`https://cw.example/og/map.png?policy=generic&r=8&bld=${BUILD.sha}`],
    ])
  })

  it('missing and unknown policy values fail closed; public deployments keep public cards', () => {
    expect([{}, { OG_ANONYMOUS: 'invalid' }, { OG_ANONYMOUS: 'shape' }, { OG_ANONYMOUS: 'full' }, { AUTH_MODE: 'public' }, { AUTH_MODE: 'public', OG_ANONYMOUS: 'invalid' }].map(anonymousPolicy))
      .toEqual(['generic', 'generic', 'shape', 'full', 'shape', 'generic'])
  })

  it('a card whose view read failed is drawn but never cached (no colo put, `no-store`), so the next fetch retries', async () => {
    mocks.data.mockResolvedValue({ ...protectedData, tiles: [], total: '', empty: 'view unavailable', failed: true })
    const response = await serveCard({ request: request('/og/map.png?s=2026-10-12T1201'), env: env({ OG_ANONYMOUS: 'full' }) })
    expect([response.status, response.headers.get('cache-control'), mocks.put.mock.calls.length, textNodes(await response.text())])
      .toEqual([200, 'no-store', 0, ['CW storage', 'secret/path', 'scan 2026-10-12T1201', 'view unavailable', '']])
  })

  it('reads the primary through its path store: an unpinned interval store at `CURRENT.json`\'s generation', async () => {
    const r2 = { get: vi.fn(async (key: string) => (key === 'interval-store/CURRENT.json' ? { json: async () => ({ gen: 'g7' }) } : null)) }
    const e = env({ OG_ANONYMOUS: 'full', PATH_STORE: 'intervals', INDEX_R2: r2 } as unknown as Partial<OgEnv>)
    await serveCard({ request: request('/og/map.png'), env: e })
    const read = mocks.data.mock.calls[0][0] as OgEnv
    expect([read.PATH_STORE, read.INTERVAL_STORE_GEN, r2.get.mock.calls.map(c => c[0])]).toEqual(['intervals', 'g7', ['interval-store/CURRENT.json']])
  })

  it('full policy: an anonymous fetch draws the full card (labelled), cached apart from the other policies', async () => {
    const response = await serveCard({ request: request('/og/map.png'), env: env({ OG_ANONYMOUS: 'full' }) })
    expect([response.headers.get('x-og-tier'), mocks.data.mock.calls.map(call => call[4]), textNodes(await response.text())])
      .toEqual(['anon', ['full'], ['CW storage', 'secret/path', 'scan 2026-10-12T1201', 'secret 99 B', '99 TiB · 123 objects']])
    const key = `https://cw.example/og/map.png?policy=full&r=8&s=2026-10-12T1201&tier=anon&h=0&bld=${BUILD.sha}`
    expect(mocks.match.mock.calls.map(call => call[0].url)).toEqual([key])
    // the colo keeps it a year under that key (scan, version, ledger head, build); the client a day at most
    expect([mocks.put.mock.calls.map(call => [call[0].url, call[1].headers.get('cache-control')]), response.headers.get('cache-control')])
      .toEqual([[[key, 'public, max-age=31536000']], 'public, max-age=0, must-revalidate'])
  })

  it('full policy: an anonymous page preview carries the view\'s scan and totals', async () => {
    await stampPage(env({ OG_CARDS: '1', OG_ANONYMOUS: 'full' }), new URL('https://cw.example/marin-us-east-02a/marin'), new Response('shell'))
    const meta = mocks.stamp.mock.calls[0][1]
    expect([meta.title, meta.desc, new URL(meta.image).searchParams.get('policy'), mocks.data.mock.calls.map(call => [call[3], call[4]])]).toEqual([
      'marin-us-east-02a/marin', 'scan 2026-10-12T1201 · 99 TiB · 123 objects', 'full',
      [[{ path: 'marin-us-east-02a/marin', d: '2026-10-12T1201' }, 'full']],
    ])
  })

  it('configured preview defaults match the deployment’s frontend color default', () => {
    expect([undefined, 'w', 'tree', 'invalid'].map(c => siteOf(env({ OG_DEFAULT_COLOR: c }))))
      .toEqual([
        { name: 'CW storage', scheme: 'gs://' },
        { name: 'CW storage', scheme: 'gs://', defaultColor: 'date' },
        { name: 'CW storage', scheme: 'gs://', defaultColor: 'tree' },
        { name: 'CW storage', scheme: 'gs://' },
      ])
  })

  it('HTML image URLs and render caches retain distinct selected color modes', async () => {
    const deployment = env({ OG_CARDS: '1', OG_ANONYMOUS: 'shape' })
    for (const c of ['t', 'u']) {
      await stampPage(deployment, new URL(`https://cw.example/?c=${c}`), new Response('shell'))
      const image = mocks.stamp.mock.calls.at(-1)![1].image
      await serveCard({ request: new Request(image), env: deployment })
    }
    expect(mocks.stamp.mock.calls.map(call => {
      const params = new URL(call[1].image).searchParams
      return [params.get('c'), params.get('r'), params.get('s')]
    })).toEqual([['t', '8', '2026-10-12T1201'], ['u', '8', '2026-10-12T1201']])
    expect(mocks.data.mock.calls.map(call => call[3])).toEqual([
      { c: 't', d: '2026-10-12T1201' }, { c: 'u', d: '2026-10-12T1201' },
    ])
    expect(mocks.match.mock.calls.map(call => new URL(call[0].url).searchParams.get('c'))).toEqual(['t', 'u'])
  })

  it('public anonymous previews do not require a session-signing secret', async () => {
    const response = await stampPage(env({ AUTH_MODE: 'public', OG_CARDS: '1', SESSION_SECRET: undefined }), new URL('https://public.example/?c=t'), new Response('shell'))
    expect([response.headers.get('cache-control'), mocks.stamp.mock.calls.map(call => {
      const image = new URL(call[1].image)
      return [image.origin, image.pathname, Object.fromEntries(image.searchParams)]
    })]).toEqual(['private, no-store', [['https://public.example', '/og/map.png', { c: 't', policy: 'shape', r: '8', s: '2026-10-12T1201' }]]])
  })
})

describe('a page\'s anonymous preview, from the URL alone', () => {
  const SIGN_IN = 'Private storage dashboard. Sign in to explore storage.'
  const preview = async (path: string, extra: Partial<OgEnv> = {}) => {
    mocks.stamp.mockClear()
    await stampPage(env({ OG_CARDS: '1', ...extra }), new URL(`https://cw.example${path}`), new Response('shell'))
    const meta = mocks.stamp.mock.calls[0]?.[1] as { title: string; desc: string; image: string } | undefined
    return meta ? { title: meta.title, desc: meta.desc, image: meta.image.replace('https://cw.example', '') } : null
  }
  const img = (kind: string) => `/og/${kind}.png?policy=generic&r=8`
  /** One at a time: `preview` reads the one stamp mock. */
  const inOrder = async <T, R>(xs: T[], f: (x: T) => Promise<R>): Promise<R[]> => {
    const out: R[] = []
    for (const x of xs) out.push(await f(x))
    return out
  }

  it.each([
    ['/', 'CW storage', SIGN_IN, 'map'],
    ['/?d=2026-11-01', 'CW storage', SIGN_IN, 'map'],
    ['/marin-a', 'marin-a · CW storage', SIGN_IN, 'map'],
    ['/marin-a/checkpoints', 'marin-a/checkpoints · CW storage', SIGN_IN, 'map'],
    ['/marin-a/run%20one?d=261101', 'marin-a/run one · CW storage', SIGN_IN, 'map'],
    ['/marin-a?f=private&o=alice&c=age', 'marin-a · CW storage', SIGN_IN, 'map'],
    ['/marin-a?section=diff&d=261101-261001', 'marin-a · changes · CW storage', SIGN_IN, 'map'],
    ['/?section=over-time', 'size over time · CW storage', SIGN_IN, 'map'],
    ['/nonexistent-page', 'nonexistent-page · CW storage', SIGN_IN, 'map'],
    ['/staged?q=private', 'Staged for deletion · CW storage', 'Prefixes staged for deletion, for review. Sign in to see them.', 'staged'],
    ['/users?d=261101', 'Users · CW storage', 'Who owns what across the scanned buckets. Sign in to see it.', 'users'],
    ['/user/alan-turing', 'alan-turing · CW storage', 'One user’s storage: what they own, and what was assigned to them. Sign in to see it.', 'user'],
    ['/assignments', 'Assignments · CW storage', 'Who assigned what to whom. Sign in to see it.', 'assignments'],
    ['/scans', 'Scan runs · CW storage', 'What each scan job did: status, phases and timing.', 'scans'],
    ['/scans/', 'Scan runs · CW storage', 'What each scan job did: status, phases and timing.', 'scans'],
    ['/scans/2026-11-03T1622', 'Scan 2026-11-03T1622 · CW storage', 'One scan job: status, phases and timing.', 'scan'],
    ['/scans/2026-10-15T1515-p1%2F20261019T003432Z', 'Scan 2026-10-15T1515-p1/20261019T003432Z · CW storage', 'One scan job: status, phases and timing.', 'scan'],
    ['/scans/%3Cscript%3E', 'Scan run · CW storage', 'One scan job: status, phases and timing.', 'scan'],
    ['/dups', 'Duplicates · CW storage', 'Candidates for the same data held in more than one place.', 'dups'],
    ['/names', 'Name search · CW storage', 'Find paths by name across the scanned buckets.', 'names'],
    ['/hot', 'Name search · CW storage', 'Find paths by name across the scanned buckets.', 'names'],
    ['/health', 'Health · CW storage', 'Whether the scans and indexes behind this site are current.', 'health'],
    ['/files/', 'Object · CW storage', 'A link to one object in storage.', 'files'],
    ['/files/private/key', 'Object · CW storage', 'A link to one object in storage.', 'files'],
    ['/admin', 'Admin · CW storage', 'Site administration.', 'admin'],
    ['/admin/usage', 'Admin · CW storage', 'Site administration.', 'admin'],
    ['/privacy', 'Privacy · CW storage', 'What this site collects, what it doesn’t, and how to have it removed.', 'privacy'],
    ['/signin', 'Sign in · CW storage', 'Sign in to explore storage.', 'signin'],
    ['/sweep', 'Staged for deletion · CW storage', 'Prefixes staged for deletion, for review. Sign in to see them.', 'staged'],
    ['/mark', 'CW storage', SIGN_IN, 'map'],
    ['/marks', 'CW storage', SIGN_IN, 'map'],
  ])('%s', async (path, title, desc, kind) => {
    expect(await preview(path)).toEqual({ title, desc, image: img(kind) })
    expect([mocks.data.mock.calls, mocks.scan.mock.calls, mocks.head.mock.calls, mocks.series.mock.calls, mocks.diff.mock.calls]).toEqual([[], [], [], [], []])
  })

  it('a page no route names, and a page whose own Function stamps it, keep what they have', async () => {
    expect(await inOrder(['/runs/plan/stamp', '/runs', '/privacy/x', '/users/og', '/user/alice/og', '/api/x', '/about'], p => preview(p))).toEqual([null, null, null, null, null, null, null])
  })

  it('a long URL path is cut to its tail; its mount is left out; a secondary store\'s pages name that store', async () => {
    const STORES_JSON = JSON.stringify({ meta: { path: '/meta', vars: { ROOT_LABEL: 'CW — meta' } } })
    expect((await preview(`/${'a'.repeat(90)}/${'b'.repeat(20)}`))?.title).toBe(`…${'a'.repeat(79)}/${'b'.repeat(20)} · CW storage`)
    expect((await preview('/models/m', { STORE_ROOT: 'open-athena' }))?.title).toBe('models/m · CW storage')
    expect((await preview('/', { STORE_ROOT: 'open-athena' }))?.title).toBe('CW storage')
    expect((await preview('/meta/snapshots', { STORES_JSON } as Partial<OgEnv>))?.title).toBe('snapshots · CW — meta')
    expect((await preview('/meta/scans', { STORES_JSON } as Partial<OgEnv>))?.title).toBe('Scan runs · CW — meta')
    expect((await preview('/meta/files/x', { STORES_JSON } as Partial<OgEnv>))?.title).toBe('Object · CW — meta')
    expect(await preview('/meta/dups', { STORES_JSON } as Partial<OgEnv>)).toEqual({ title: 'dups · CW — meta', desc: SIGN_IN, image: img('map') })
  })

  it('every policy names an app page; only `generic`\'s retired routes say what their target says', async () => {
    const table = await inOrder(['shape', 'full'].flatMap(p => ['/scans', '/signin', '/sweep', '/mark'].map(path => [p, path])), async ([p, path]) => [p, path, (await preview(path, { OG_ANONYMOUS: p } as Partial<OgEnv>))?.title ?? null])
    expect(table).toEqual([
      ['shape', '/scans', 'Scan runs · CW storage'], ['shape', '/signin', 'Sign in · CW storage'], ['shape', '/sweep', null], ['shape', '/mark', null],
      ['full', '/scans', 'Scan runs · CW storage'], ['full', '/signin', 'Sign in · CW storage'], ['full', '/sweep', null], ['full', '/mark', null],
    ])
  })

  describe('a scan run\'s state, from its row by id', () => {
    const scanEnv = async () => {
      const { db } = await sqliteD1()
      const add = (id: string, store: string, status: string, started: number | null, finished: number | null) =>
        db.prepare("INSERT INTO scan_runs (run_id, store, scan, kind, status, started_ts, finished_ts, source, updated_ts) VALUES (?, ?, 'scan-private', 'scan', ?, ?, ?, 'job', 1)").bind(id, store, status, started, finished).run()
      await add('ok', 'primary', 'succeeded', 1793000000, 1793003600)
      await add('live', 'primary', 'running', 1793000000, null)
      await add('bad', 'primary', 'failed', 1793000000, 1793003600)
      await add('none', 'primary', 'nop', null, null)
      await add('metas', 'meta', 'succeeded', 1793000000, 1793003600)
      return { DB: db } as Partial<OgEnv>
    }
    it('state and time only, in the store the page is of', async () => {
      const e = { ...await scanEnv(), STORES_JSON: JSON.stringify({ meta: { path: '/meta', vars: { ROOT_LABEL: 'CW — meta' } } }) } as Partial<OgEnv>
      const out = await inOrder(['/scans/ok', '/scans/live', '/scans/bad', '/scans/none', '/scans/missing', '/scans/metas', '/meta/scans/metas', '/meta/scans/ok'], async p => {
        const m = await preview(p, e)
        return [m?.title, m?.desc]
      })
      expect(out).toEqual([
        ['Scan ok · CW storage', 'Succeeded · finished 2026-10-26 08:33 UTC'],
        ['Scan live · CW storage', 'Running · started 2026-10-26 07:33 UTC'],
        ['Scan bad · CW storage', 'Failed · finished 2026-10-26 08:33 UTC'],
        ['Scan none · CW storage', 'No-op'],
        ['Scan missing · CW storage', 'One scan job: status, phases and timing.'],
        ['Scan metas · CW storage', 'One scan job: status, phases and timing.'],
        ['Scan metas · CW — meta', 'Succeeded · finished 2026-10-26 08:33 UTC'],
        ['Scan ok · CW — meta', 'One scan job: status, phases and timing.'],
      ])
    })
    it('an id not shaped like one is never looked up; no table is the fixed description', async () => {
      const prepare = vi.fn(() => { throw new Error('no such table: scan_runs') })
      const e = { DB: { prepare } } as unknown as Partial<OgEnv>
      expect((await preview('/scans/x%27%20OR%201', e))?.title).toBe('Scan run · CW storage')
      expect(prepare.mock.calls).toEqual([])
      expect(await preview('/scans/ok', e)).toEqual({ title: 'Scan ok · CW storage', desc: 'One scan job: status, phases and timing.', image: img('scan') })
      expect(prepare.mock.calls.length).toBe(1)
    })
  })

  describe('`/scans`: the runs, under every anonymous policy', () => {
    const runsEnv = async (extra: Partial<OgEnv> = {}, running = false) => {
      const { db } = await sqliteD1()
      const add = (id: string, store: string, kind: string, status: string, started: number, finished: number | null) =>
        db.prepare("INSERT INTO scan_runs (run_id, store, scan, kind, status, started_ts, finished_ts, source, updated_ts) VALUES (?, ?, 'scan-private', ?, ?, ?, ?, 'job', ?)")
          .bind(id, store, kind, status, started, finished, finished ?? started).run()
      await add('a', 'primary', 'scan', 'succeeded', 1793000000, 1793003600)
      await add('b', 'primary', 'scan', running ? 'running' : 'failed', 1793010000, running ? null : 1793013600)
      // none of these is drawn: a no-op, another kind of run, another store's
      await add('n', 'primary', 'scan', 'nop', 1793020000, 1793020001)
      await add('m', 'primary', 'merge', 'succeeded', 1793030000, 1793030060)
      await add('x', 'meta', 'scan', 'succeeded', 1793040000, 1793040060)
      return { DB: db, ...extra } as Partial<OgEnv>
    }
    it('its newest scan run\'s state, and the card at the runs\' version, `generic` included; another store\'s page keeps the named card', async () => {
      const STORES_JSON = JSON.stringify({ meta: { path: '/meta', vars: { ROOT_LABEL: 'CW — meta' } } })
      const out = await inOrder([['full', '/scans'], ['shape', '/scans'], ['generic', '/scans'], ['full', '/meta/scans']], async ([p, path]) =>
        preview(path, await runsEnv({ OG_ANONYMOUS: p, STORES_JSON } as Partial<OgEnv>)))
      const named = { desc: 'What each scan job did: status, phases and timing.', image: img('scans') }
      expect(out).toEqual([
        { title: 'Scan runs · CW storage', desc: 'Newest scan run: Failed · finished 2026-10-26 11:20 UTC', image: '/og/scans.png?v=2.1793013600&r=8&c=2' },
        { title: 'Scan runs · CW storage', desc: 'Newest scan run: Failed · finished 2026-10-26 11:20 UTC', image: '/og/scans.png?v=2.1793013600&r=8&c=2' },
        { title: 'Scan runs · CW storage', desc: 'Newest scan run: Failed · finished 2026-10-26 11:20 UTC', image: '/og/scans.png?v=2.1793013600&r=8&c=2' },
        { title: 'Scan runs · CW — meta', ...named },
      ])
    })
    it('while the newest runs, its version rolls every 5 minutes; no runs, no table or no D1 is the named card', async () => {
      const now = vi.spyOn(Date, 'now').mockReturnValue(1793010000 * 1000 + 299_000)
      try {
        const e = await runsEnv({ OG_ANONYMOUS: 'full' } as Partial<OgEnv>, true)
        const running = await preview('/scans', e)
        now.mockReturnValue(1793010000 * 1000 + 301_000)
        const later = await preview('/scans', e)
        expect([running?.desc, running?.image, later?.image]).toEqual([
          'Newest scan run: Running · started 2026-10-26 10:20 UTC', '/og/scans.png?v=2.1793010000.r5976700&r=8&c=2', '/og/scans.png?v=2.1793010000.r5976701&r=8&c=2',
        ])
      } finally {
        now.mockRestore()
      }
      const { db } = await sqliteD1()
      const missing = { prepare: vi.fn(), batch: vi.fn().mockRejectedValue(new Error('no such table: scan_runs')) }
      const out = await inOrder([{ DB: db }, { DB: missing }, {}], async e => (await preview('/scans', { OG_ANONYMOUS: 'full', ...e } as unknown as Partial<OgEnv>))?.image)
      expect(out).toEqual([img('scans'), img('scans'), img('scans')])
    })
  })

  it.each([
    ['/og/users.png', 'Users', 'Sign in to see who owns what'],
    ['/og/user.png?id=private', 'User', 'Sign in to see their storage'],
    ['/og/assignments.png', 'Assignments', 'Sign in to see assignments'],
    ['/og/users.png?d=missing&sig=bad', 'Users', 'Sign in to see who owns what'],
    ['/og/scans.png', 'Scan runs', 'What each scan job did: status, phases and timing.'],
    ['/og/scan.png?id=private', 'Scan run', 'One scan job: status, phases and timing.'],
    ['/og/dups.png', 'Duplicates', 'Candidates for the same data held in more than one place.'],
    ['/og/names.png', 'Name search', 'Find paths by name across the scanned buckets.'],
    ['/og/health.png', 'Health', 'Whether the scans and indexes behind this site are current.'],
    ['/og/files.png', 'Object', 'A link to one object in storage.'],
    ['/og/admin.png', 'Admin', 'Site administration.'],
    ['/og/privacy.png', 'Privacy', 'What this site collects, what it doesn’t, and how to have it removed.'],
    ['/og/signin.png', 'Sign in', 'Sign in to explore storage.'],
  ])('the card %s names its page, with no data read', async (path, title, line) => {
    const response = await serveCard({ request: request(path), env: env() })
    expect([response.status, response.headers.get('x-og-tier'), textNodes((await response.text()).replaceAll('&#8217;', '’'))]).toEqual([200, 'anon', ['CW storage', title, '', line, '']])
    expect([mocks.data.mock.calls, mocks.scan.mock.calls, mocks.head.mock.calls, mocks.warm.mock.calls]).toEqual([[], [], [], []])
  })

  it('an app page\'s card is that same generic card under every policy; a card kind\'s stays its policy\'s; no other name is a card', async () => {
    const at = async (path: string, policy: string) => {
      const r = await serveCard({ request: request(path), env: env({ OG_ANONYMOUS: policy } as Partial<OgEnv>) })
      return [r.status, r.headers.get('x-og-policy'), r.headers.get('cache-control')]
    }
    expect(await at('/og/scans.png?policy=generic&r=8', 'shape')).toEqual([200, 'generic', 'public, max-age=86400'])
    expect(await at('/og/scans.png?policy=generic&r=8', 'full')).toEqual([200, 'generic', 'public, max-age=86400'])
    expect(await at('/og/hot.png', 'generic')).toEqual([404, null, null])
    expect(await at('/og/constructor.png', 'generic')).toEqual([404, null, null])
    await at('/og/users.png?policy=shape&r=8', 'shape')
    expect(mocks.data.mock.calls.length).toBe(1)
  })
})

describe('a secondary store\'s pages unfurl as that store (`STORES_JSON` `path`)', () => {
  const STORES_JSON = JSON.stringify({
    meta: { path: '/meta', vars: { ROOT_LABEL: 'CW — meta', STORE_SCHEME: 'r2://' } },
    nas: { path: '/nas', vars: { ROOT_LABEL: 'nas', STORE_SCHEME: 'file:///', STORE_ROOT: 'mnt/user' } },
    staff: { path: '/staff', scope: 'admin', vars: { ROOT_LABEL: 'staff only', OG_ANONYMOUS: 'generic' } },
    ops: { path: '/ops', scope: 'admin', vars: { ROOT_LABEL: 'ops' } },
    hidden: { vars: { ROOT_LABEL: 'no page path' } },
  })
  const deployment = (extra: Partial<OgEnv> = {}) => env({ OG_CARDS: '1', STORES_JSON, STORE_ROOT: 'cw-root', OG_DEFAULT_COLOR: 'user', ...extra } as Partial<OgEnv>)
  const storeOf = (e: unknown) => (e as { STORE_KEY?: string }).STORE_KEY ?? 'primary'
  const full = () => mocks.tier.mockResolvedValue({ tier: 'full', day: expDay(Math.floor(Date.now() / 1000), 7), cred: { t: 'TokMetaAAA' } })

  it('a full card\'s image is fetched while the page is stamped (the unfurler asks for it next); an anonymous one isn\'t', async () => {
    const fetched: string[] = []
    const spy = vi.spyOn(globalThis, 'fetch').mockImplementation(async (u: RequestInfo | URL) => { fetched.push(String(u)); return new Response('png') })
    const warmed: Promise<unknown>[] = []
    try {
      await stampPage(deployment(), new URL('https://cw.example/meta/x'), new Response('shell'), p => warmed.push(p))
      expect([warmed.length, fetched]).toEqual([0, []])
      full()
      mocks.live.mockResolvedValue(true)
      await stampPage(deployment(), new URL('https://cw.example/meta/snapshots?d=261012&og=TokMetaAAA'), new Response('shell'), p => warmed.push(p))
      await Promise.all(warmed)
      expect([warmed.length, fetched]).toEqual([1, [mocks.stamp.mock.calls.at(-1)![1].image]])
    } finally {
      spy.mockRestore()
    }
  })

  it('page meta: its title, its data, and an image view carrying `store`; the image renders it from that store', async () => {
    full()
    mocks.live.mockResolvedValue(true)
    await stampPage(deployment(), new URL('https://cw.example/meta/snapshots?d=261012&og=TokMetaAAA'), new Response('shell'))
    const meta = mocks.stamp.mock.calls[0][1]
    const image = new URL(meta.image)
    const { sig, ...params } = Object.fromEntries(image.searchParams)
    expect([meta.title, meta.desc, image.pathname, params, sig.length]).toEqual([
      'snapshots', 'scan 2026-10-12T1201 · 99 TiB · 123 objects', '/og/map.png',
      { d: '261012', path: 'snapshots', policy: 'generic', r: '8', s: '2026-10-12T1201', store: 'meta', t: 'TokMetaAAA' }, 12,
    ])
    expect([
      mocks.tier.mock.calls.map(call => [storeOf(call[0]), call[1], call[2]]),
      mocks.scan.mock.calls.map(call => [storeOf(call[0]), call[1]]),
      mocks.data.mock.calls.map(call => [storeOf(call[0]), call[1], call[2], call[3], call[4]]),
    ]).toEqual([
      [['meta', 'map', { store: 'meta', path: 'snapshots', d: '261012' }]],
      [['meta', '261012']],
      [['meta', { name: 'CW — meta', scheme: 'r2://' }, 'snapshots', { store: 'meta', path: 'snapshots', d: '2026-10-12T1201' }, 'full']],
    ])
    mocks.data.mockClear()
    const response = await serveCard({ request: new Request(image), env: deployment() })
    expect([response.status, response.headers.get('x-og-tier')]).toEqual([200, 'full'])
    expect([
      mocks.live.mock.calls.map(call => [storeOf(call[0]), call[1], call[2], call[3]]),
      mocks.data.mock.calls.map(call => [storeOf(call[0]), call[1], call[2], call[3], call[4]]),
    ]).toEqual([
      [['meta', 'map', { store: 'meta', path: 'snapshots', d: '261012' }, { t: 'TokMetaAAA' }]],
      [['meta', { name: 'CW — meta', scheme: 'r2://' }, 'snapshots', { store: 'meta', path: 'snapshots', d: '2026-10-12T1201' }, 'full']],
    ])
  })

  it('its root is titled by its label; its own mount leads its paths; diffs too', async () => {
    const shape = deployment({ OG_ANONYMOUS: 'shape' })
    for (const p of ['/meta', '/nas', '/nas/media/tv', '/meta/snapshots?section=diff&d=261012-261010']) await stampPage(shape, new URL(`https://cw.example${p}`), new Response('shell'))
    expect(mocks.stamp.mock.calls.map(call => {
      const image = new URL(call[1].image)
      return [call[1].title, image.pathname, Object.fromEntries(image.searchParams)]
    })).toEqual([
      ['CW — meta', '/og/map.png', { policy: 'shape', r: '8', s: '2026-10-12T1201', store: 'meta' }],
      ['nas', '/og/map.png', { path: 'mnt/user', policy: 'shape', r: '8', s: '2026-10-12T1201', store: 'nas' }],
      ['media/tv', '/og/map.png', { path: 'mnt/user/media/tv', policy: 'shape', r: '8', s: '2026-10-12T1201', store: 'nas' }],
      ['secret/path', '/og/diff.png', { b: '2026-10-10T1201', d: '261012-261010', path: 'snapshots', policy: 'shape', r: '8', s: '2026-10-12T1201', store: 'meta' }],
    ])
    expect(mocks.diff.mock.calls.map(call => [storeOf(call[0]), call[1], call[2]])).toEqual([['meta', { name: 'CW — meta', scheme: 'r2://' }, 'snapshots · changes']])
    expect(mocks.pair.mock.calls.map(call => [storeOf(call[0]), call[1]])).toEqual([['meta', '261012-261010']])
  })

  it('the primary\'s pages are as before: no `store`, its label, scheme and mount', async () => {
    const shape = deployment({ OG_ANONYMOUS: 'shape' })
    for (const p of ['/', '/marin/x', '/metadata']) await stampPage(shape, new URL(`https://cw.example${p}`), new Response('shell'))
    expect(mocks.stamp.mock.calls.map(call => [call[1].title, Object.fromEntries(new URL(call[1].image).searchParams)])).toEqual([
      ['CW storage', { path: 'cw-root', policy: 'shape', r: '8', s: '2026-10-12T1201' }],
      ['marin/x', { path: 'cw-root/marin/x', policy: 'shape', r: '8', s: '2026-10-12T1201' }],
      ['metadata', { path: 'cw-root/metadata', policy: 'shape', r: '8', s: '2026-10-12T1201' }],
    ])
    expect(mocks.scan.mock.calls.map(call => storeOf(call[0]))).toEqual(['primary', 'primary', 'primary'])
    // without a store there, `/meta` is still no card
    const html = new Response('shell')
    expect(await stampPage(env({ OG_CARDS: '1', OG_ANONYMOUS: 'shape' }), new URL('https://cw.example/meta/snapshots'), html)).toBe(html)
  })

  it('a store\'s anonymous cards follow the deployment\'s `OG_ANONYMOUS` whatever its `scope` (that gates its pages), unless its vars set one', () => {
    const policy = (e: Partial<OgEnv>, page: string) => anonymousPolicy(pageOf(deployment(e), new URL(`https://cw.example${page}`))!.env)
    expect([
      policy({ OG_ANONYMOUS: 'full' }, '/ops/x'), policy({}, '/ops/x'), policy({ OG_ANONYMOUS: 'shape' }, '/meta/x'),
      policy({ OG_ANONYMOUS: 'full' }, '/staff/x'), policy({ OG_ANONYMOUS: 'full' }, '/x'),
    ]).toEqual(['full', 'generic', 'shape', 'generic', 'full'])
  })

  it('a store setting its own `OG_ANONYMOUS = generic` is generic to anonymous fetches, whatever the deployment\'s policy', async () => {
    const open = deployment({ OG_ANONYMOUS: 'full' })
    await stampPage(open, new URL('https://cw.example/staff/secret'), new Response('shell'))
    expect(mocks.stamp.mock.calls.map(call => call[1])).toEqual([{
      title: 'secret · staff only', desc: 'Private storage dashboard. Sign in to explore storage.',
      image: 'https://cw.example/og/map.png?policy=generic&r=8', imageType: 'image/png', page: 'https://cw.example/staff/secret',
    }])
    const response = await serveCard({ request: request('/og/map.png?store=staff&path=secret&policy=full&r=8'), env: open })
    expect([response.headers.get('x-og-tier'), textNodes(await response.text())])
      .toEqual(['anon', ['CW storage', 'Private storage dashboard', '', 'Sign in to explore storage', '']])
    expect([mocks.data.mock.calls, mocks.scan.mock.calls]).toEqual([[], []])
    const assets = vi.fn(async (_request: Request) => new Response('safe shell'))
    const shell = await anonymousPage({ ...open, ASSETS: { fetch: assets } }, new URL('https://cw.example/staff/secret'))
    expect([await shell!.text(), await anonymousPage(open, new URL('https://cw.example/meta/x'))]).toEqual(['safe shell', null])
  })

  it('a share token minted on its page is for its view (`store` included), never the primary\'s same path', async () => {
    const { db } = await sqliteD1()
    const dep = deployment()
    const m = (await mint(db, u => pageOf(dep, u)?.pv ?? null, new URL('https://cw.example/meta/snapshots?d=261012#diff'), 'ann@example.org', NOW, 30, 'TokMetaAAA'))!
    expect([
      m.url,
      await fullTier(db, 'diff', { store: 'meta', path: 'snapshots', d: '261012' }, 'TokMetaAAA', NOW),
      await fullTier(db, 'diff', { path: 'cw-root/snapshots', d: '261012' }, 'TokMetaAAA', NOW),
      await fullTier(db, 'diff', { path: 'snapshots', d: '261012' }, 'TokMetaAAA', NOW),
    ]).toEqual(['https://cw.example/meta/snapshots?d=261012&v=diff&og=TokMetaAAA', { day: 304 }, null, null])
    expect([pageOf(dep, new URL('https://cw.example/staff/x'))?.env.STORE_SCOPE, pageOf(dep, new URL('https://cw.example/meta/x'))?.env.STORE_SCOPE]).toEqual(['admin', undefined])
  })

  it('an image naming no such store, or a store on a kind it has no page of, is not a card', async () => {
    const statuses: number[] = []
    for (const p of ['/og/map.png?store=nope', '/og/map.png?store=constructor', '/og/staged.png?store=meta', '/og/users.png?store=meta']) {
      statuses.push((await serveCard({ request: request(p), env: deployment({ OG_ANONYMOUS: 'shape' }) })).status)
    }
    expect([statuses, mocks.data.mock.calls, mocks.scan.mock.calls]).toEqual([[404, 404, 404, 404], [], []])
  })
})
