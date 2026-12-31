/** The fleet document over stubbed deployments: what each is asked (with its own token), and what the document says,
 *  whole, including each way a deployment can fail to answer. */
import { runOutcome as kitRunOutcome } from '@disk-tree/pages-kit/og/runOutcome'
import { describe, expect, it } from 'vitest'
import { cardRuns } from './deployCard'
import type { Env } from './env'
import {
  ERROR_MAX, type FleetDoc, fleetMeta, fleetRun, NO_QUOTAS, oneLine, openAcceptances, parseFleet, type QuotaPool, readFleet, runsOf, type RunWire,
  scheduledStarts, shownBy,
} from './fleet'
import { runOutcome } from './runOutcome'
import { NOW, Page, type Seen, Status, stubFetch } from './testFleet'

const t = (iso: string) => Date.parse(iso) / 1000
const H = 3600

const env = (extra: Partial<Env> = {}): Env => ({
  ASSETS: { fetch: async () => new Response(null, { status: 404 }) },
  FLEET_JSON: JSON.stringify([
    { name: 'a', url: 'https://a.test', token: 'FLEET_TOKEN_A', color: '#111111' },
    { name: 'b', url: 'https://b.test', token: 'FLEET_TOKEN_B', color: '#222222' },
    { name: 'c', url: 'https://c.test/', token: 'FLEET_TOKEN_C', color: '#333333' },
  ]),
  FLEET_TOKEN_A: 'tok-a',
  FLEET_TOKEN_C: 'tok-c',
  ...extra,
})

const runWire = (run_id: string, scan: string, kind: string, status: string, started: number, secs: number, cost: number | null, failed_at: string | null, issues: object[], trigger?: string, run: object = {}, spans: object[] = []) =>
  ({ run: { run_id, scan, kind, status, started_ts: started, store: 'x', parent: null, ...(trigger ? { trigger } : {}), ...run }, secs, cost_usd: cost, failed_at, phase_issues: issues, spans, downstream: 0 })
const span = (phase: string, start: number, end: number, status = 'done', note: string | null = null) => ({ phase, start, end, status, note, lane: 0 })
const THREAD = 'https://slack.test/archives/C0ADMIN/p1762498800000100'
const TIB = 2 ** 40
const POOL: QuotaPool = {
  id: 'zone:08a', name: '08a', icon: null, buckets: ['hero', 'rho'], classes: [], used: 299 * TIB,
  quota: { bytes: 500 * TIB, name: '500 TiB', short: '500Ti' }, next: null, growth_per_day: 7 * TIB, runway_days: 28.7, runway_span: '1d',
}
const QUOTAS = { version: 1, scan: '2026-11-07', at: '2026-11-07T00:00:00Z', unit: { name: 'TiB', bytes: TIB, short: 'Ti' }, pools: [POOL], configured: true, age: 7 * H }

const ANSWERS = {
  'https://a.test/api/health': { now: NOW, freshness: { newest_scan: '2026-11-07', newest_scan_age: 7 * H, stores: [] }, gaps: { path: 1, search: 2 }, scans: [] },
  'https://a.test/api/scan-runs?emoji=1': {
    configured: true,
    project: null,
    runs: [
      runWire('m1', '2026-11-07', 'compact', 'succeeded', NOW - H, 600, 0.02, null, []),
      runWire('n1', '2026-11-07', 'scan', 'nop', NOW - 2 * H, 0, 0, null, []),
      runWire('i1', '2026-11-07', 'access-ingest', 'succeeded', NOW - 3 * H, 30, 0, null, []),
      runWire('p1', '2026-11-07', 'reproc', 'succeeded', NOW - 4 * H, 900, 0.03, null, []),
      runWire('q1', '2026-11-07', 'phase-recovery', 'succeeded', NOW - 5 * H, 120, 0.01, null, []),
      runWire('r1', '2026-11-07', 'scan', 'succeeded', NOW - 7 * H, 7668, 0.5, null, [
        { phase: 'dups', outcome: 'failed', recovery: null, passing: null },
        { phase: 'probe', outcome: 'failed', recovery: { run_id: 'r0' }, passing: null },
        { phase: 'check', outcome: 'failed', recovery: null, passing: { run_id: 'r9' } },
      ], 'manual', { thread_url: THREAD, trigger_emoji: ':ryan:' }, [
        span('queue', 0, 300), span('list b1', 300, 4000), span('list b2', 350, 5000), span('dups', 5000, 7600, 'done', 'failed (exit 1)'),
      ]),
      runWire('r2', '2026-11-06', 'scan', 'failed', NOW - 31 * H, 3600, null, 'index', [], undefined, { error: 'boom <x>\n  `y`' }, [span('index', 100, 3600, 'failed')]),
      runWire('r3', '2026-10-18', 'scan', 'succeeded', NOW - 20 * 24 * H, 3000, 0.4, null, [], 'schedule', { thread_url: null, trigger_emoji: ':ryan:' }),
      runWire('r4', '2026-10-08', 'scan', 'succeeded', NOW - 30 * 24 * H - H, 3000, 0.4, null, [], 'schedule'),
    ],
  },
  'https://a.test/api/series?store=meta': {
    path: '',
    points: [
      { date: '2026-10-01', bytes: 1, objects: 1 },
      { date: '2026-10-31', bytes: 100, objects: 1 },
      { date: '2026-11-06', bytes: 200, objects: 1 },
      { date: '2026-11-06T1200', bytes: 250, objects: 1 },
      { date: '2026-11-07', bytes: 300, objects: 1 },
      { date: 'bogus', bytes: 9, objects: 1 },
    ],
  },
  'https://a.test/api/series': {
    path: '',
    points: [
      { date: '2026-10-01', bytes: 1, objects: 5 },
      { date: '2026-11-06', bytes: 1, objects: 10 },
      { date: '2026-11-06T1200', bytes: 1, objects: 12 },
      { date: '2026-11-07', bytes: 1, objects: 15 },
      { date: 'bogus', bytes: 1, objects: 99 },
    ],
  },
  'https://a.test/api/quotas': QUOTAS,
  // c's site predates `/api/quotas`: a 404, read as a deployment that writes no table
  'https://c.test/api/health': new Status(500),
  'https://c.test/api/scan-runs?emoji=1': { configured: false, runs: [] },
  'https://c.test/api/series?store=meta': null,
  'https://c.test/api/series': null,
}

describe('/api/fleet\'s document over stubbed deployments', () => {
  it('asks each deployment for its health, scan runs, /meta and primary series and quotas with its own token; one without a token is not asked', async () => {
    const seen: Seen[] = []
    await readFleet(env(), NOW, stubFetch(ANSWERS, seen))
    expect(seen).toEqual([
      { url: 'https://a.test/api/health', authorization: 'Bearer tok-a' },
      { url: 'https://a.test/api/scan-runs?emoji=1', authorization: 'Bearer tok-a' },
      { url: 'https://a.test/api/series?store=meta', authorization: 'Bearer tok-a' },
      { url: 'https://a.test/api/series', authorization: 'Bearer tok-a' },
      { url: 'https://a.test/api/quotas', authorization: 'Bearer tok-a' },
      { url: 'https://c.test/api/health', authorization: 'Bearer tok-c' },
      { url: 'https://c.test/api/scan-runs?emoji=1', authorization: 'Bearer tok-c' },
      { url: 'https://c.test/api/series?store=meta', authorization: 'Bearer tok-c' },
      { url: 'https://c.test/api/series', authorization: 'Bearer tok-c' },
      { url: 'https://c.test/api/quotas', authorization: 'Bearer tok-c' },
    ])
  })

  it('folds the answers: maintenance and no-op runs skipped, runs over the last 30 days, each day\'s scan cost since last month began, open issues only, each run\'s thread as its site says it (none from a site that predates it), a failed run\'s error on one line, each run\'s seconds per step family (from its phases, when listed), /meta now / 1 d / 7 d and the newest scan per day; each failure named', async () => {
    // r1's clock: queue 0–300, list 300–5000 (two buckets, one family), dups 5000–7600 (failed), no step 7600–7668
    const r1 = {
      run_id: 'r1', scan: '2026-11-07', status: 'succeeded', trigger: 'manual' as const, started: NOW - 7 * H, secs: 7668, cost_usd: 0.5, failed_at: null, open_issues: ['dups'], known_issues: [], thread_url: THREAD, trigger_emoji: ':ryan:',
      families: [['queue', 300], ['list', 4700], ['dups', 2600], ['', 68]] as [string, number][], bad: [['dups', 'failed']] as [string, 'failed'][],
    }
    const r2 = {
      run_id: 'r2', scan: '2026-11-06', status: 'failed', trigger: null, started: NOW - 31 * H, secs: 3600, cost_usd: null, failed_at: 'index', open_issues: [], known_issues: [], error: "boom ‹x› 'y'",
      families: [['', 100], ['index', 3500]] as [string, number][], bad: [['index', 'failed']] as [string, 'failed'][],
    }
    const r3 = { run_id: 'r3', scan: '2026-10-18', status: 'succeeded', trigger: 'schedule' as const, started: NOW - 20 * 24 * H, secs: 3000, cost_usd: 0.4, failed_at: null, open_issues: [], known_issues: [], thread_url: null }
    const noToken = 'no token (FLEET_TOKEN_B unset)'
    const expected: FleetDoc = {
      now: NOW,
      days: 30,
      deployments: [
        {
          name: 'a', url: 'https://a.test', color: '#111111',
          health: { newest_scan: '2026-11-07', newest_scan_age: 7 * H, gaps: 3 },
          last: r1,
          runs: [r1, r2, r3],
          meta: {
            now: 300, d1: 250, d7: 100,
            daily: [
              { scan: '2026-10-31', t: t('2026-10-31T00:00Z'), bytes: 100 },
              { scan: '2026-11-06T1200', t: t('2026-11-06T12:00Z'), bytes: 250 },
              { scan: '2026-11-07', t: t('2026-11-07T00:00Z'), bytes: 300 },
            ],
          },
          objects: [
            { scan: '2026-11-06T1200', t: t('2026-11-06T12:00Z'), objects: 12, bytes: 1 },
            { scan: '2026-11-07', t: t('2026-11-07T00:00Z'), objects: 15, bytes: 1 },
          ],
          // the newest 11 whatever their age, so r4 (past 30 days) is here too
          scheduled: [NOW - 20 * 24 * H, NOW - 30 * 24 * H - H],
          // from Oct 1 (the month before NOW's), reaching past `runs`' 30 days (r4); unpriced (r2) and no-op runs left out
          cost_daily: [
            { t: t('2026-10-08T00:00Z'), usd: 0.4 },
            { t: t('2026-10-18T00:00Z'), usd: 0.4 },
            { t: t('2026-11-07T00:00Z'), usd: 0.5 },
          ],
          quotas: { configured: true, scan: '2026-11-07', t: t('2026-11-07T00:00Z'), unit: { name: 'TiB', bytes: TIB, short: 'Ti' }, pools: [POOL] },
          // its site predates acceptances (no top-level `accepted`): none
          accepted: [],
          errors: {},
        },
        { name: 'b', url: 'https://b.test', color: '#222222', health: null, last: null, runs: [], meta: null, objects: null, quotas: null, errors: { health: noToken, runs: noToken, meta: noToken, objects: noToken, quotas: noToken } },
        { name: 'c', url: 'https://c.test', color: '#333333', health: null, last: null, runs: [], meta: null, objects: null, quotas: NO_QUOTAS, errors: { health: 'HTTP 500', runs: 'scan runs are not set up', meta: 'HTTP 403', objects: 'HTTP 403' } },
      ],
    }
    expect(await readFleet(env(), NOW, stubFetch(ANSWERS))).toEqual(expected)
  })

  it('the cron\'s starts: scheduled scan runs, no-ops included (it ran), newest first; the last 30 days\', and at least the newest 11', () => {
    const at = (h: number, o: { kind?: string; status?: string; trigger?: string } = {}) =>
      runWire(`h${h}`, '2026-11-07', o.kind ?? 'scan', o.status ?? 'succeeded', NOW - h * H, 60, null, null, [], o.trigger ?? 'schedule') as unknown as RunWire
    const since = NOW - 30 * 24 * H
    const ages = (runs: RunWire[]) => scheduledStarts(runs, since).map(t => (NOW - t) / H)
    expect([
      ages([at(5, { trigger: 'manual' }), at(20), at(8, { status: 'nop' }), at(14, { status: 'failed' }), at(2, { kind: 'compact' })]),
      // every 100 h: 8 within the 30 days, 3 more to make 11
      ages(Array.from({ length: 14 }, (_, i) => at(100 * i))),
      // every 24 h: the 31 within them
      ages(Array.from({ length: 40 }, (_, i) => at(24 * i))).length,
    ]).toEqual([
      [8, 14, 20],
      [0, 100, 200, 300, 400, 500, 600, 700, 800, 900, 1000],
      31,
    ])
  })

  it('quotas: a site that answers none written, or no quotas, or predates the route (a 404, or its page: a Pages site\'s fallback), says so; one that fails names it', async () => {
    const quotasOf = async (answer: unknown) => {
      const d = (await readFleet(env(), NOW, stubFetch({ ...ANSWERS, 'https://a.test/api/quotas': answer }))).deployments[0]
      return [d.quotas, d.errors.quotas ?? null]
    }
    expect([
      await quotasOf({ version: 1, scan: null, pools: [], configured: false }),
      await quotasOf({ ...QUOTAS, pools: [] }),
      await quotasOf(new Status(404)),
      await quotasOf(new Page()),
      await quotasOf(new Status(503)),
      await quotasOf(null),
    ]).toEqual([
      [NO_QUOTAS, null],
      [{ configured: true, scan: '2026-11-07', t: t('2026-11-07T00:00Z'), unit: { name: 'TiB', bytes: TIB, short: 'Ti' }, pools: [] }, null],
      [NO_QUOTAS, null],
      [NO_QUOTAS, null],
      [null, 'HTTP 503'],
      [null, 'HTTP 403'],
    ])
  })

  it('any other route a site answers with its page is named as a route it doesn\'t have, not as a JSON parse error', async () => {
    const d = (await readFleet(env(), NOW, stubFetch({ ...ANSWERS, 'https://a.test/api/health': new Page(), 'https://a.test/api/series?store=meta': new Page() }))).deployments[0]
    expect([d.health, d.meta, d.errors.health, d.errors.meta]).toEqual([null, null, 'no such route (the site answered with its page)', 'no such route (the site answered with its page)'])
  })

  it('keeps the newest `FLEET_RUNS` runs', async () => {
    const doc = await readFleet(env({ FLEET_RUNS: '1' }), NOW, stubFetch(ANSWERS))
    expect(doc.deployments[0].runs.map(r => r.run_id)).toEqual(['r1'])
    expect([runsOf(env()), runsOf(env({ FLEET_RUNS: '0' })), runsOf(env({ FLEET_RUNS: 'x' })), runsOf(env({ FLEET_RUNS: '30' }))]).toEqual([200, 200, 200, 30])
  })

  it('splits only the newest 30 runs by step family (what the card draws)', async () => {
    const many = Array.from({ length: 32 }, (_, i) => runWire(`s${i}`, '2026-11-07', 'scan', 'succeeded', NOW - (i + 1) * H, 100, null, null, [], 'schedule', {}, [span('list b', 0, 100)]))
    const doc = await readFleet(env(), NOW, stubFetch({ ...ANSWERS, 'https://a.test/api/scan-runs?emoji=1': { configured: true, runs: many } }))
    expect(doc.deployments[0].runs.map(r => [r.run_id, r.families ?? null])).toEqual(
      many.map((_, i) => [`s${i}`, i < 30 ? [['list', 100]] : null]),
    )
  })

  it('accepted issues (specs/accepted-issues.md): an issue an acceptance covers is known, not open, its acceptance kept (who as shown); resolved, it is neither; the open acceptances kept for the deployment, newest first', async () => {
    const SINCE = NOW - 13 * 24 * H
    const PHASE: Record<number, string> = { 2: 'bucket-check', 3: 'lifecycle', 4: 'soft-delete' }
    // who accepted each: an address, or a grant's name (lifecycle's)
    const BY: Record<number, string> = { 2: 'ada@example.com', 3: 'deploy-bot', 4: 'ada@example.com' }
    const covered = (id: number) => ({ id, since: SINCE, why: 'the stopgap key can\'t list buckets', ref: 'specs/cw-key-per-run.md', by: BY[id] })
    const issue = (phase: string, o: object = {}) => ({ phase, outcome: 'failed', recovery: null, passing: null, ...o })
    const runs = [
      runWire('k1', '2026-11-07', 'scan', 'succeeded', NOW - 7 * H, 600, 0.5, null, [
        issue('bucket-check', { accepted: covered(2) }), issue('lifecycle', { accepted: covered(3) }), issue('dups'),
        // recovered or passing since: resolved, neither open nor known
        issue('soft-delete', { accepted: covered(4), recovery: { run_id: 'k0' } }), issue('probe', { accepted: null, passing: { run_id: 'k0' } }),
      ], 'schedule'),
      runWire('k2', '2026-11-06', 'scan', 'succeeded', NOW - 31 * H, 600, 0.5, null, [issue('bucket-check', { accepted: covered(2) })], 'schedule'),
    ]
    const accepted = [
      { id: 5, phase: 'schedule', since: SINCE - 2 * 24 * H, why: 'paused until a key per run lands', ref: null, by: 'ada@example.com', created: NOW - H, ended: null, ended_run: null, ended_by: null },
      ...[4, 3, 2].map(id => ({ ...covered(id), phase: PHASE[id], created: NOW - 2 * H, ended: null, ended_run: null, ended_by: null })),
      { id: 1, phase: 'probe', since: SINCE, why: 'a flaky probe', ref: null, by: null, created: SINCE, ended: NOW - 50 * H, ended_run: 'r0', ended_by: null },
    ]
    const doc = await readFleet(env(), NOW, stubFetch({ ...ANSWERS, 'https://a.test/api/scan-runs?emoji=1': { configured: true, runs, accepted } }))
    const a = doc.deployments[0]
    const shown = (id: number) => ({ id, phase: PHASE[id], since: SINCE, why: 'the stopgap key can\'t list buckets', ref: 'specs/cw-key-per-run.md', by: id === 3 ? 'deploy-bot' : 'ada' })
    expect([a.runs.map(r => [r.run_id, r.open_issues, r.known_issues, r.known ?? null, runOutcome(r)]), a.accepted]).toEqual([
      [
        ['k1', ['dups'], ['bucket-check', 'lifecycle'], [shown(2), shown(3)], 'issues'],
        ['k2', [], ['bucket-check'], [shown(2)], 'known'],
      ],
      [
        { id: 5, phase: 'schedule', since: SINCE - 2 * 24 * H, why: 'paused until a key per run lands', ref: null, by: 'ada' },
        shown(4), shown(3), shown(2),
      ],
    ])
  })

  it('a deployment whose site predates acceptances: every unresolved issue open, none known, no acceptances', async () => {
    const issue = { phase: 'bucket-check', outcome: 'failed', recovery: null, passing: null }
    const doc = await readFleet(env(), NOW, stubFetch({
      ...ANSWERS, 'https://a.test/api/scan-runs?emoji=1': { configured: true, runs: [runWire('o1', '2026-11-07', 'scan', 'succeeded', NOW - H, 60, null, null, [issue], 'schedule')] },
    }))
    const a = doc.deployments[0]
    expect([a.runs.map(r => [r.open_issues, r.known_issues, r.known ?? null, runOutcome(r)]), a.accepted]).toEqual([[[['bucket-check'], [], null, 'issues']], []])
  })

  it('who, as shown: an address\'s local part, a grant\'s name; the open acceptances alone', () => {
    const row = (id: number, by: string | null, ended: number | null) => ({ id, phase: 'x', since: 1, why: 'w', ref: null, by, ended })
    expect([
      [shownBy('ada@example.com'), shownBy('deploy-bot'), shownBy(null), shownBy(undefined), shownBy('')],
      openAcceptances([row(3, 'ada@example.com', null), row(2, null, 5), row(1, 'deploy-bot', null)]).map(a => [a.id, a.by]),
    ]).toEqual([
      ['ada', 'deploy-bot', null, null, null],
      [[3, 'ada'], [1, 'deploy-bot']],
    ])
  })

  it('runOutcome is pages-kit\'s, and the fleet document and the deployment card (pages-kit `cardRuns`) read a run\'s open and known issues alike', () => {
    const ok = { id: 1, since: NOW - 24 * H, why: 'w', ref: null, by: null }
    const issue = (phase: string, o: object = {}) => ({ phase, outcome: 'failed', recovery: null, passing: null, ...o })
    const wires = [
      [], [issue('a')], [issue('a', { accepted: ok })], [issue('a', { accepted: ok }), issue('b')], [issue('a', { accepted: ok, recovery: { run_id: 'x' } })],
      [issue('a', { accepted: null })],
    ].flatMap((issues, i) => ['succeeded', 'failed', 'cancelled', 'running'].map(status =>
      runWire(`p${i}${status}`, '2026-11-07', 'scan', status, NOW - (i + 1) * H, 60, null, status === 'failed' ? 'index' : null, issues, 'schedule') as unknown as RunWire))
    const fleet = wires.map(w => fleetRun(w)).map(r => [r.open_issues, r.known_issues, runOutcome(r)])
    const card = cardRuns(wires, NOW).map(r => [r.open_issues, r.known_issues ?? [], kitRunOutcome(r)])
    expect([runOutcome === kitRunOutcome, card]).toEqual([true, fleet])
    expect(fleet.filter((_, i) => i % 4 === 0)).toEqual([
      [[], [], 'ok'], [['a'], [], 'issues'], [[], ['a'], 'known'], [['b'], ['a'], 'issues'], [[], [], 'ok'], [['a'], [], 'issues'],
    ])
  })

  it('an error on one line: whitespace collapsed, Slack markup made inert, clipped', () => {
    const long = 'x'.repeat(ERROR_MAX + 5)
    expect([oneLine(' a\n\tb  <c> `d` & e '), oneLine(long)]).toEqual(["a b ‹c› 'd' & e", `${'x'.repeat(ERROR_MAX - 1)}…`])
  })

  it('a meta store with no points has no sizes', () => {
    expect(fleetMeta([], NOW)).toEqual({ now: null, d1: null, d7: null, daily: [] })
  })

  it('a deployment whose site predates the descriptive names (`b`) reads as one that serves `bytes`', () => {
    const day = '2026-11-07'
    const [old, now] = [fleetMeta([{ date: day, b: 300 }], NOW), fleetMeta([{ date: day, bytes: 300 }], NOW)]
    expect([old.now, old]).toEqual([300, now])
  })
})

describe('FLEET_JSON', () => {
  it('parses a list of deployments, trimming a URL\'s trailing slash', () => {
    expect(parseFleet('[{"name":"gcs","url":"https://gcs.oa.dev/","token":"FLEET_TOKEN_GCS","color":"#EA4335"}]'))
      .toEqual([{ name: 'gcs', url: 'https://gcs.oa.dev', token: 'FLEET_TOKEN_GCS', color: '#EA4335' }])
    expect(parseFleet(undefined)).toEqual([])
  })
  it('refuses anything else, saying what', () => {
    const errors = ['{}', '[{"name":"a","url":"u","token":"T"}]', '[{"name":"a","url":"u","token":"T","color":"c"},{"name":"a","url":"v","token":"U","color":"d"}]'].map(raw => {
      try { parseFleet(raw); return null } catch (e) { return (e as Error).message }
    })
    expect(errors).toEqual(['FLEET_JSON: not a list', 'FLEET_JSON[0]: no color', 'FLEET_JSON: duplicate names'])
  })
})
