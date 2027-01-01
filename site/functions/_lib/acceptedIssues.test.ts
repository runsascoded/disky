// specs/accepted-issues.md: the store's acceptances over the D1 schema (FKs on): how `/api/scan-runs` grades and lists
// them, their ends on their own (derived, written back, outliving the run that ended them), and the admin writes.
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { onRequestGet as getRoute } from '../api/scan-runs/[[path]]'
import { onRequestDelete as delRoute, onRequestPost as postRoute } from '../api/scan-runs/accepted/[[id]]'
import { loadScanRuns, type ScanRunDetail, type ScanRunsList, withoutStarters } from './scanRuns'
import { type Sqlite, sqliteD1 } from './testD1'
import type { Acceptance } from '../../src/scanRunsModel'

const T = (iso: string) => Date.parse(iso) / 1000
/** A D1 holding the schema, the acceptances' table included. */
const d1 = () => sqliteD1()
/** A deployment that hasn't applied the recipe: the schema without the table. */
const bare = async () => { const r = await sqliteD1(); r.raw.exec('DROP TABLE accepted_issues'); return r }
const NOW = T('2026-12-22T12:00:00Z')
const ADMIN = 'admin@example.com'

const insRun = (raw: Sqlite, id: string, iso: string, o: { status?: string; trigger?: string; kind?: string } = {}) =>
  raw.prepare(`INSERT INTO scan_runs (run_id, scan, kind, status, started_ts, finished_ts, source, updated_ts, store, trigger)
    VALUES (?, ?, ?, ?, ?, ?, 'job', 0, 'primary', ?)`).run(id, iso.slice(0, 16), o.kind ?? 'scan', o.status ?? 'succeeded', T(iso), T(iso) + 7200, o.trigger ?? 'schedule')
const insPhase = (raw: Sqlite, run: string, phase: string, seq: number, iso: string, status: 'done' | 'failed', note: string | null = status === 'failed' ? 'failed (exit 1)' : null) =>
  raw.prepare(`INSERT INTO scan_run_phases (run_id, phase, seq, started_ts, finished_ts, status, note) VALUES (?, ?, ?, ?, ?, ?, ?)`)
    .run(run, phase, seq, T(iso) + 3600, T(iso) + 3660, status, note)
const insAccepted = (raw: Sqlite, phase: string, since: number, o: { ended?: number; ended_run?: string; ended_by?: string; store?: string } = {}) =>
  raw.prepare(`INSERT INTO accepted_issues (store, phase, since_ts, why, ref, accepted_by, created_ts, ended_ts, ended_run, ended_by)
    VALUES (?, ?, ?, 'known', NULL, ?, ?, ?, ?, ?)`).run(o.store ?? 'primary', phase, since, ADMIN, since, o.ended ?? null, o.ended_run ?? null, o.ended_by ?? null)

const D09 = '2026-12-09T07:00:00Z', D12 = '2026-12-12T07:00:00Z', M18 = '2026-12-18T13:22:00Z', D18 = '2026-12-18T14:39:00Z'
const D20 = '2026-12-20T07:00:00Z', D21 = '2026-12-21T07:00:00Z'

/** cw's shape: `lifecycle` worked on 12-09 and has failed since 12-12; `soft-delete` has failed since 12-09; the probe failed
 * on 12-12 and has passed only with requests skipped since; 12-18 13:22Z's manual run failed at `import`, before the rest. */
function seed(raw: Sqlite): void {
  insRun(raw, 'd09', D09)
  insPhase(raw, 'd09', 'lifecycle', 0, D09, 'done'); insPhase(raw, 'd09', 'soft-delete', 1, D09, 'failed'); insPhase(raw, 'd09', 'probe', 2, D09, 'done', '12 passed, 0 skipped, 0 failed')
  insRun(raw, 'd12', D12)
  insPhase(raw, 'd12', 'lifecycle', 0, D12, 'failed'); insPhase(raw, 'd12', 'soft-delete', 1, D12, 'failed'); insPhase(raw, 'd12', 'probe', 2, D12, 'failed', 'failed (exit 1), 10 passed, 0 skipped, 2 failed')
  insRun(raw, 'm18', M18, { status: 'failed', trigger: 'manual' })
  insPhase(raw, 'm18', 'list', 0, M18, 'done'); insPhase(raw, 'm18', 'import', 1, M18, 'failed')
  insRun(raw, 'd18', D18, { trigger: 'manual' })
  insPhase(raw, 'd18', 'lifecycle', 0, D18, 'failed'); insPhase(raw, 'd18', 'soft-delete', 1, D18, 'failed'); insPhase(raw, 'd18', 'probe', 2, D18, 'done', '10 passed, 2 skipped (search), 0 failed')
}

const env = (db: unknown, more: object = {}) => ({ DB: db, DEV_EMAIL: ADMIN, ...more })

const list = async (db: unknown): Promise<ScanRunsList> =>
  (await (await getRoute({ request: new Request('http://localhost/api/scan-runs'), env: env(db), params: {} } as never)).json()) as ScanRunsList
const detail = async (db: unknown, id: string): Promise<ScanRunDetail> =>
  (await (await getRoute({ request: new Request(`http://localhost/api/scan-runs/${id}`), env: env(db), params: { path: [id] } } as never)).json()) as ScanRunDetail

/** A write's answer: an acceptance, or why not (with the acceptance in the way, on a 409). */
type Answer = Partial<Acceptance> & { error?: string; accepted?: Acceptance | null }

/** A write as the localhost dev admin (`ADMIN`): its status, body, and the activity it noted. */
async function write(route: typeof postRoute, method: 'POST' | 'DELETE', path: string, db: unknown, body?: unknown): Promise<{ status: number; body: Answer; activity: unknown }> {
  const data: Record<string, unknown> = {}
  const request = new Request(`http://localhost${path}`, { method, ...(body !== undefined ? { headers: { 'content-type': 'application/json' }, body: JSON.stringify(body) } : {}) })
  const r = await route({ request, env: env(db), params: { id: path.split('/').slice(4) }, data } as never)
  return { status: r.status, body: (await r.json()) as Answer, activity: data.activity ?? null }
}
const post = (db: unknown, body: unknown) => write(postRoute, 'POST', '/api/scan-runs/accepted', db, body)
const del = (db: unknown, id: string) => write(delRoute, 'DELETE', `/api/scan-runs/accepted/${id}`, db)

/** Each run's issues as `[run, [phase, accepted id | null]…]`, newest run first. */
const graded = (l: ScanRunsList) => l.runs.map(s => [s.run.run_id, s.phase_issues.map(i => [i.phase, i.accepted?.id ?? null])])
const ends = (raw: Sqlite) => raw.prepare('SELECT id, phase, ended_ts, ended_run, ended_by FROM accepted_issues ORDER BY id').all().map(r => ({ ...r }))

beforeEach(() => { vi.spyOn(Date, 'now').mockReturnValue(NOW * 1000) })
afterEach(() => { vi.restoreAllMocks() })

describe('loading', () => {
  it('covers the runs started from `since` on, the first inclusive; a family\'s covers its members; an ended one up to its end', async () => {
    const { db, raw } = await d1()
    seed(raw)
    insAccepted(raw, 'lifecycle', T(D12))
    insAccepted(raw, 'soft-delete', T(D09) + 1)
    insAccepted(raw, 'list', T(D09), { ended: T(D18), ended_by: ADMIN })
    insPhase(raw, 'd18', 'list b1', 3, D18, 'failed')
    insPhase(raw, 'd12', 'list b1', 3, D12, 'failed')
    const l = await list(db)
    expect(graded(l)).toEqual([
      ['d18', [['lifecycle', 1], ['soft-delete', 2], ['list b1', null]]],
      ['m18', [['import', null]]],
      ['d12', [['lifecycle', 1], ['soft-delete', 2], ['probe', null], ['list b1', 3]]],
      ['d09', [['soft-delete', null]]],
    ])
    // Newest first (each `created` here is its `since`).
    expect(l.accepted.map(a => [a.id, a.phase, a.ended])).toEqual([[1, 'lifecycle', null], [2, 'soft-delete', null], [3, 'list', T(D18)]])
    const d = await detail(db, 'd12')
    expect(d.phase_issues.map(i => [i.phase, i.accepted ?? null])).toEqual([
      ['lifecycle', { id: 1, since: T(D12), why: 'known', ref: null, by: ADMIN }],
      ['soft-delete', { id: 2, since: T(D09) + 1, why: 'known', ref: null, by: ADMIN }],
      ['probe', null],
      ['list b1', { id: 3, since: T(D09), why: 'known', ref: null, by: ADMIN }],
    ])
  })

  it('a step\'s acceptance ends at the first run whose step worked (a check\'s: passed in full), written back; the end outlives that run', async () => {
    const { db, raw } = await d1()
    seed(raw)
    insAccepted(raw, 'lifecycle', T(D12))
    insAccepted(raw, 'probe', T(D12))
    insRun(raw, 'd20', D20)
    insPhase(raw, 'd20', 'lifecycle', 0, D20, 'done'); insPhase(raw, 'd20', 'probe', 1, D20, 'done', '11 passed, 1 skipped (search), 0 failed')
    const first = await list(db)
    expect(first.accepted.map(a => [a.id, a.ended, a.ended_run])).toEqual([[2, null, null], [1, T(D20), 'd20']])
    expect(ends(raw)).toEqual([
      { id: 1, phase: 'lifecycle', ended_ts: T(D20), ended_run: 'd20', ended_by: null },
      { id: 2, phase: 'probe', ended_ts: null, ended_run: null, ended_by: null },
    ])
    insRun(raw, 'd21', D21)
    insPhase(raw, 'd21', 'probe', 0, D21, 'done', '12 passed, 0 skipped, 0 failed')
    await list(db)
    raw.exec("DELETE FROM scan_run_phases WHERE run_id IN ('d20', 'd21'); DELETE FROM scan_runs WHERE run_id IN ('d20', 'd21')")
    const after = await list(db)
    expect(after.accepted.map(a => [a.id, a.phase, a.ended, a.ended_run])).toEqual([[2, 'probe', T(D21), 'd21'], [1, 'lifecycle', T(D20), 'd20']])
    expect(graded(after)).toEqual([
      ['d18', [['lifecycle', 1], ['soft-delete', null]]],
      ['m18', [['import', null]]],
      ['d12', [['lifecycle', 1], ['soft-delete', null], ['probe', 2]]],
      ['d09', [['soft-delete', null]]],
    ])
  })

  it('a schedule acceptance ends at the first scheduled scan run strictly after `since`; a manual run doesn\'t end it', async () => {
    const { db, raw } = await d1()
    seed(raw)
    insAccepted(raw, 'schedule', T(D12))
    insAccepted(raw, 'schedule', T(D20), { store: 'other' })
    expect((await list(db)).accepted.map(a => [a.phase, a.ended])).toEqual([['schedule', null]])
    insRun(raw, 'd20', D20, { status: 'failed' })
    expect((await list(db)).accepted.map(a => [a.phase, a.ended, a.ended_run])).toEqual([['schedule', T(D20), 'd20']])
    const { raw: raw2, db: db2 } = await d1()
    seed(raw2)
    insRun(raw2, 'd20', D20)
    insAccepted(raw2, 'schedule', T(D20))
    expect((await list(db2)).accepted.map(a => [a.phase, a.ended])).toEqual([['schedule', null]])
  })

  it('a D1 without the table reads as no acceptances: the runs grade as before', async () => {
    const { db, raw } = await bare()
    seed(raw)
    const l = await list(db)
    expect([l.accepted, graded(l)]).toEqual([[], [
      ['d18', [['lifecycle', null], ['soft-delete', null]]],
      ['m18', [['import', null]]],
      ['d12', [['lifecycle', null], ['soft-delete', null], ['probe', null]]],
      ['d09', [['soft-delete', null]]],
    ]])
    expect((await loadScanRuns(db, 'primary'))!.accepted).toEqual([])
  })

  it('a public viewer gets no one who accepted or ended one', () => {
    const a: Acceptance = { id: 1, phase: 'lifecycle', since: 10, why: 'known', ref: null, by: ADMIN, created: 10, ended: 20, ended_run: null, ended_by: ADMIN }
    const rows = { runs: [], phases: [], outputs: [], accepted: [a] }
    expect([withoutStarters(rows, { via: 'public' })!.accepted, withoutStarters(rows, { via: 'session' })!.accepted]).toEqual([[{ ...a, by: null, ended_by: null }], [a]])
  })
})

describe('POST /api/scan-runs/accepted', () => {
  it('accepts a phase since its current streak\'s start by default (201), noting it; a second open one of the phase is a 409', async () => {
    const { db, raw } = await d1()
    seed(raw)
    const ok = await post(db, { phase: 'lifecycle', why: 'CAIOS refuses the lifecycle read.', ref: 'specs/cw-key-per-run.md' })
    const row = { id: 1, phase: 'lifecycle', since: T(D12), why: 'CAIOS refuses the lifecycle read.', ref: 'specs/cw-key-per-run.md', by: ADMIN, created: NOW, ended: null, ended_run: null, ended_by: null }
    expect(ok).toEqual({ status: 201, body: row, activity: [
      { kind: 'admin', line: 'accepted `lifecycle` issues as known since 2026-12-12: CAIOS refuses the lifecycle read.', table: 'accepted_issues', pk: 1, action: 'insert' },
    ] })
    const soft = await post(db, { phase: 'soft-delete', why: 'no versioning', since: T(D09) - 3600, ref: 'https://example.com/issue/1' })
    expect([soft.status, soft.body.since, soft.body.ref]).toEqual([201, T(D09) - 3600, 'https://example.com/issue/1'])
    const again = await post(db, { phase: 'lifecycle', why: 'again' })
    expect(again).toEqual({ status: 409, body: { error: 'lifecycle already has an open acceptance (#1, since 2026-12-12)', accepted: row }, activity: null })
    const l = await list(db)
    expect([l.runs[0].run.run_id, l.runs[0].phase_issues.map(i => i.accepted?.id ?? null), l.accepted.map(a => a.id)]).toEqual(['d18', [1, 2], [2, 1]])
  })

  it('refuses a bad field, a phase no run has, and a phase with nothing to date it from', async () => {
    const { db, raw } = await d1()
    seed(raw)
    const bodies: unknown[] = [
      null, { why: 'x' }, { phase: 'lifecycle' }, { phase: 'lifecycle', why: '  ' }, { phase: 'life cycle!', why: 'x' },
      { phase: 'lifecycle', why: 'x', since: NOW + 60 }, { phase: 'lifecycle', why: 'x', since: '2026-12-12' },
      { phase: 'lifecycle', why: 'x', ref: 'javascript:alert(1)' }, { phase: 'lifecycle', why: 'x', ref: 'a b' },
      { phase: 'index', why: 'x' }, { phase: 'list', why: 'x' },
    ]
    const out = []
    for (const b of bodies) out.push(await post(db, b))
    expect(out.map(o => [o.status, o.body.error])).toEqual([
      [400, 'a JSON body { phase, why, since?, ref? } is required'],
      [400, "phase: a step's phase name (or family), or schedule"],
      [400, 'why: required'],
      [400, 'why: required'],
      [400, "phase: a step's phase name (or family), or schedule"],
      [400, 'since: not in the future'],
      [400, 'since: epoch seconds'],
      [400, 'ref: a spec path or an http(s) URL'],
      [400, 'ref: a spec path or an http(s) URL'],
      [400, 'no run of this store has a phase index (or a family of that name)'],
      [400, 'no current streak of list issues to date it from: give since'],
    ])
    expect(ends(raw)).toEqual([])
  })

  it('a schedule acceptance defaults to the newest scheduled scan run\'s start', async () => {
    const { db, raw } = await d1()
    seed(raw)
    const r = await post(db, { phase: 'schedule', why: 'cron paused while the key rotates' })
    expect([r.status, r.body.since, r.body.ended]).toEqual([201, T(D12), null])
  })

  it('answers 503 without the table', async () => {
    const { db, raw } = await bare()
    seed(raw)
    const msg = 'accepted issues are not set up on this deployment (no accepted_issues table: recipe accepted-issues)'
    expect([await post(db, { phase: 'lifecycle', why: 'x' }), await del(db, '1')]).toEqual([
      { status: 503, body: { error: msg }, activity: null }, { status: 503, body: { error: msg }, activity: null },
    ])
  })
})

describe('DELETE /api/scan-runs/accepted/<id>', () => {
  it('ends an open acceptance now, by its caller (200, noted); an ended one is a 409, another store\'s or none a 404, a bad id a 400', async () => {
    const { db, raw } = await d1()
    seed(raw)
    insAccepted(raw, 'lifecycle', T(D12))
    insAccepted(raw, 'soft-delete', T(D09), { store: 'other' })
    const ok = await del(db, '1')
    const row = { id: 1, phase: 'lifecycle', since: T(D12), why: 'known', ref: null, by: ADMIN, created: T(D12), ended: NOW, ended_run: null, ended_by: ADMIN }
    expect(ok).toEqual({ status: 200, body: row, activity: [
      { kind: 'admin', line: 'ended the acceptance of `lifecycle` issues (since 2026-12-12)', table: 'accepted_issues', pk: 1, action: 'update' },
    ] })
    expect([await del(db, '1'), await del(db, '2'), await del(db, '9'), await del(db, 'x'), await del(db, '')]).toEqual([
      { status: 409, body: { error: 'acceptance #1 has already ended', accepted: row }, activity: null },
      { status: 404, body: { error: 'no acceptance #2' }, activity: null },
      { status: 404, body: { error: 'no acceptance #9' }, activity: null },
      { status: 400, body: { error: 'DELETE /api/scan-runs/accepted/<id>: a numeric id' }, activity: null },
      { status: 400, body: { error: 'DELETE /api/scan-runs/accepted/<id>: a numeric id' }, activity: null },
    ])
    // Ended, it no longer covers a run that starts after it: the phase can be accepted again.
    const again = await post(db, { phase: 'lifecycle', why: 'still known', since: T(D18) })
    expect([again.status, again.body.id]).toEqual([201, 3])
  })

  it('an acceptance that already ended on its own is a 409, its own end kept', async () => {
    const { db, raw } = await d1()
    seed(raw)
    insAccepted(raw, 'lifecycle', T(D12))
    insRun(raw, 'd20', D20)
    insPhase(raw, 'd20', 'lifecycle', 0, D20, 'done')
    const r = await del(db, '1')
    expect([r.status, r.body.error, r.body.accepted?.ended, r.body.accepted?.ended_run, r.body.accepted?.ended_by]).toEqual([409, 'acceptance #1 has already ended', T(D20), 'd20', null])
  })
})
