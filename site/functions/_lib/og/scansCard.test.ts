/** `/og/scans.png` (`scansCard.ts`): the runs drawn under every anonymous policy, keyed by the runs' version; with no runs, the named card. */
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { BUILD } from '../build'
import { sqliteD1 } from '../testD1'
import { SCANS_CARD_V } from './scans'
import type { OgEnv } from './serve'
import { serveScansCard } from './scansCard'

const mocks = vi.hoisted(() => ({ data: vi.fn(), render: vi.fn(), match: vi.fn(), put: vi.fn() }))
vi.mock('./vendor/resvg.wasm', () => ({ default: new Uint8Array() }))
vi.mock('./render', () => ({ ensureWasm: vi.fn(), FONT_FILES: [], svgToPng: mocks.render }))
vi.mock('./deployData', () => ({ deployData: mocks.data }))
vi.mock('../index', async orig => ({ ...(await orig<object>()), withPathStore: async (ctx: unknown) => ctx }))

const DAY = 86400
/** 2026-10-26 12:00 UTC. */
const NOW = 1793016000

const env = async (extra: Partial<OgEnv> = {}): Promise<OgEnv> => {
  const { db } = await sqliteD1()
  await db.prepare("INSERT INTO scan_runs (run_id, store, scan, kind, status, started_ts, finished_ts, source, updated_ts) VALUES ('a', 'primary', 's', 'scan', 'succeeded', ?, ?, 'job', ?)")
    .bind(NOW - DAY, NOW - DAY + 3600, NOW - DAY + 3600).run()
  return {
    ROOT_LABEL: 'CW storage', SESSION_SECRET: 'test-only-secret', OG_ANONYMOUS: 'full', DB: db,
    ASSETS: { fetch: async () => new Response(new Uint8Array()) },
    ...extra,
  } as unknown as OgEnv
}
const get = (e: OgEnv, path: string) => serveScansCard({ request: new Request(`https://cw.example${path}`), env: e })
const textNodes = async (r: Response) => [...(await r.text()).matchAll(/<text\b[^>]*>(.*?)<\/text>/g)].map(m => m[1])

beforeEach(() => {
  vi.clearAllMocks()
  vi.stubGlobal('caches', { default: { match: mocks.match, put: mocks.put } })
  vi.spyOn(Date, 'now').mockReturnValue(NOW * 1000)
  mocks.match.mockResolvedValue(undefined)
  mocks.put.mockResolvedValue(undefined)
  mocks.render.mockImplementation((svg: string) => new TextEncoder().encode(svg))
  mocks.data.mockResolvedValue({
    name: 'cw',
    runs: [{ scan: 's', status: 'succeeded', trigger: 'schedule', started: NOW - DAY, secs: 3600, cost_usd: 2, open_issues: [], families: [['', 600], ['list', 2940], ['probe', 60]], bad: [] }],
    points: [{ t: NOW - DAY, bytes: 2e12, objects: 1000 }],
  })
})

describe('`/scans`\' card', () => {
  it('the runs in the link-preview layout, under the site\'s name, cached by the runs\' version (not the URL\'s)', async () => {
    const r = await get(await env(), '/og/scans.png?v=made-up')
    expect([r.status, r.headers.get('x-og-tier'), r.headers.get('cache-control')]).toEqual([200, 'anon', 'public, max-age=300'])
    expect(await textNodes(r)).toEqual([
      'CW storage', 'last 1 scan runs', '2026-10-26 12:00 UTC',
      'list 49m', 'other steps 60s', 'overhead 10m', 'times: newest run',
      '15m', '30m', '45m', '1h',
      'data', '2 TB', 'objects', '1K', '$/run', '$2.00', 'run time', '60m',
    ])
    const key = `https://cw.example/og/scans.png?v=1.${NOW - DAY + 3600}&r=8&c=2&bld=${BUILD.sha}`
    expect([mocks.match.mock.calls.map(c => c[0].url), mocks.put.mock.calls.map(c => c[0].url)]).toEqual([[key], [key]])
  })

  it('a change to the drawing comes with a new card version: the fixture\'s drawing, hashed, pinned beside `SCANS_CARD_V`', async () => {
    const r = await get(await env(), '/og/scans.png')
    const digest = new Uint8Array(await crypto.subtle.digest('SHA-256', await r.arrayBuffer()))
    const sha = [...digest].map(b => b.toString(16).padStart(2, '0')).join('').slice(0, 16)
    expect([SCANS_CARD_V, sha]).toEqual(['2', '41be86c4781b5fd1'])
  })

  it('a cached render is served without reading the runs again', async () => {
    mocks.match.mockResolvedValue(new Response('cached', { headers: { 'cache-control': 'public, max-age=31536000' } }))
    const r = await get(await env(), '/og/scans.png?v=1')
    expect([await r.text(), r.headers.get('cache-control'), mocks.data.mock.calls.length]).toEqual(['cached', 'public, max-age=300', 0])
  })

  it('every anonymous policy draws the runs, `generic` (no `OG_ANONYMOUS`) included', async () => {
    const out = await Promise.all([undefined, 'shape', 'full'].map(async p => {
      const r = await get(await env({ OG_ANONYMOUS: p }), '/og/scans.png?v=1')
      return [p ?? 'generic', r.status, r.headers.get('x-og-tier'), (await textNodes(r)).slice(0, 3)]
    }))
    const drawn = [200, 'anon', ['CW storage', 'last 1 scan runs', '2026-10-26 12:00 UTC']]
    expect(out).toEqual([['generic', ...drawn], ['shape', ...drawn], ['full', ...drawn]])
  })

  it('no runs is the page\'s named card, with no runs read', async () => {
    const { db } = await sqliteD1()
    const r = await get(await env({ DB: db } as Partial<OgEnv>), '/og/scans.png?v=1')
    expect([r.status, r.headers.get('x-og-policy'), (await textNodes(r)).slice(0, 2)]).toEqual([200, 'generic', ['CW storage', 'Scan runs']])
    expect(mocks.data.mock.calls).toEqual([])
  })
})
