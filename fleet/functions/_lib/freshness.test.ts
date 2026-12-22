/** How fresh a deployment is, exactly, for each shape its runs take (times in hours before `NOW`). */
import { describe, expect, it } from 'vitest'
import type { Acceptance, FleetDeployment, FleetRun } from './fleetTypes'
import { ageSpans, cronOf, cronWords, freshness, freshWords, usualAge, usualWords } from './freshness'
import { NOW } from './testFleet'

const H = 3600
type O = Partial<FleetRun> & { h?: number }
/** A run that started `ago` hours before `NOW` and took `h` (default 2). */
const run = (ago: number, { h = 2, ...o }: O = {}): FleetRun =>
  ({ run_id: `r${ago}`, scan: `s${ago}`, status: 'succeeded', trigger: 'schedule', started: NOW - ago * H, secs: h * H, cost_usd: 1, failed_at: null, open_issues: [], known_issues: [], ...o })
const ISSUES = { status: 'succeeded', open_issues: ['egress'] }
const KNOWN = { status: 'succeeded', known_issues: ['bucket-check'] }
const FAILED = { status: 'failed', failed_at: 'index' }
const RUNNING = { status: 'running', secs: null }

type Dep = Pick<FleetDeployment, 'runs' | 'last' | 'scheduled' | 'health'>
const dep = (runs: FleetRun[], o: Partial<Dep> = {}): Dep => ({
  runs,
  last: runs[0] ?? null,
  scheduled: runs.flatMap(r => (r.trigger === 'schedule' && r.started !== null ? [r.started] : [])),
  health: null,
  ...o,
})
/** Daily scheduled scans, the newest `first` hours ago. */
const daily = (first: number, n = 12, o?: O) => Array.from({ length: n }, (_, i) => run(first + 24 * i, o))
const hrs = (s: number | null) => (s === null ? null : s / H)

/** `[scan, its words, its usual age in words]` */
const read = (d: Dep) => { const f = freshness(d, NOW); return [f.scan, freshWords(f, 30), usualWords(f.usual)] }

describe('freshness', () => {
  it('is normal within the deployment\'s own gap + duration (+10%, up to the hour), late past it, stale past 36 h', () => {
    // a 24 h gap and 2 h scans: 26 h × 1.1 = 28.6, so 29 h
    expect([daily(8), daily(29), daily(29.1), daily(36), daily(36.1), daily(72)].map(rs => read(dep(rs)))).toEqual([
      ['s8', '8h old · normal', 'usually under 29h'],
      ['s29', '29h old · normal', 'usually under 29h'],
      ['s29.1', '29h old · late', 'usually under 29h'],
      ['s36', '36h old · late', 'usually under 29h'],
      ['s36.1', '36h old · stale', 'usually under 29h'],
      ['s72', '3d old · stale', 'usually under 29h'],
    ])
  })

  it('judges each by its own rhythm: 12 h is late for a scan every 6 h, normal for a daily one', () => {
    const sixHourly = Array.from({ length: 12 }, (_, i) => run(12 + 6 * i, { h: 1 }))
    expect([read(dep(sixHourly)), read(dep(daily(12)))]).toEqual([
      ['s12', '12h old · late', 'usually under 8h'],
      ['s12', '12h old · normal', 'usually under 29h'],
    ])
  })

  it('counts from the newest run that finished (with or without an issue open, or a known one), not one running or failed', () => {
    expect([
      read(dep([run(1, ISSUES), ...daily(25)])),
      read(dep([run(1, KNOWN), ...daily(25)])),
      read(dep([run(1, FAILED), ...daily(25)])),
      read(dep([run(1, RUNNING), ...daily(25)])),
      read(dep([run(1, { status: 'cancelled' }), ...daily(25)])),
    ]).toEqual([
      ['s1', '1h old · normal', 'usually under 29h'],
      ['s1', '1h old · normal', 'usually under 29h'],
      ['s25', '25h old · normal', 'usually under 29h'],
      ['s25', '25h old · normal', 'usually under 29h'],
      ['s25', '25h old · normal', 'usually under 29h'],
    ])
  })

  it('hand-started scans between two scheduled ones don\'t make the next scheduled one late', () => {
    const byHand = [9, 10, 11, 12, 13].map(a => run(a, { trigger: 'manual' }))
    expect(read(dep([...byHand, ...daily(20)]))).toEqual(['s9', '9h old · normal', 'usually under 29h'])
  })

  it('once the cron has stopped for 10 of its gaps, the finished runs\' own gaps say what\'s usual', () => {
    const byHand = Array.from({ length: 12 }, (_, i) => run(5 + 12 * i, { trigger: 'manual' }))
    const cron = (ago: number) => Array.from({ length: 11 }, (_, i) => NOW - (ago + 6 * i) * H)
    expect([60, 61].map(ago => hrs(usualAge(dep(byHand, { scheduled: cron(ago) }), NOW)))).toEqual([9, 16])
  })

  it('with too few runs to say what\'s usual, gives the age alone, and still calls 36 h stale', () => {
    expect([read(dep(daily(8, 3))), read(dep(daily(40, 3))), read(dep(daily(8, 4)))]).toEqual([
      ['s8', '8h old', null],
      ['s40', '40h old · stale', null],
      ['s8', '8h old · normal', 'usually under 29h'],
    ])
  })

  it('with no finished run read: `/health`\'s newest scan, unless that\'s one of the unfinished runs\'; none is stale; nothing read is unknown', () => {
    const health = (newest_scan: string | null, h: number | null) => ({ newest_scan, newest_scan_age: h === null ? null : h * H, gaps: 0 })
    expect([
      read(dep([run(1, FAILED)], { health: health('old', 50) })),
      read(dep([run(1, FAILED)], { health: health('s1', 1) })),
      read(dep([run(1, FAILED)])),
      read(dep([], { health: health('s', 5) })),
      read(dep([])),
    ]).toEqual([
      ['old', '2d old · stale', null],
      [null, 'no finished scan in 30d', null],
      [null, 'no finished scan in 30d', null],
      ['s', '5h old', null],
      [null, null, null],
    ])
  })
})

describe('the cron', () => {
  const every = (gap: number, ago: number, n = 11) => ({ scheduled: Array.from({ length: n }, (_, i) => NOW - (ago + gap * i) * H) })
  const words = (d: Pick<FleetDeployment, 'scheduled'>) => { const c = cronOf(d, NOW); return [c && hrs(NOW - c.last), c && hrs(c.gap), cronWords(c, NOW)] }
  it('is overdue once its last start is past its own gap (+10%, up to the hour); says the time within a day, else the date', () => {
    expect([every(24, 8), every(24, 27), every(24, 28), every(6, 7), every(6, 8), every(6, 56), every(24, 90, 3), {}, { scheduled: [] }].map(words)).toEqual([
      [8, 24, null],
      [27, 24, null],
      [28, 24, 'no scheduled run since 11-06'],
      [7, 6, null],
      [8, 6, 'no scheduled run since 11-07 06:00'],
      [56, 6, 'no scheduled run since 11-05'],
      // two gaps don't make a schedule
      [90, null, null],
      [null, null, null],
      [null, null, null],
    ])
  })

  it('a pause accepted (an open `schedule` acceptance, specs/accepted-issues.md) is known: said as such, the acceptance kept for its why; a step\'s acceptance, or one not yet begun, isn\'t the cron\'s', () => {
    const acc = (phase: string, since: number): Acceptance => ({ id: 7, phase, since, why: 'paused until a key per run lands', ref: 'specs/cw-key-per-run.md', by: 'ada' })
    const paused = acc('schedule', NOW - 90 * H)
    const at = (accepted: Acceptance[], cron = every(24, 90)) => { const c = cronOf({ ...cron, accepted }, NOW); return [c?.known ?? null, cronWords(c, NOW)] }
    expect([
      at([paused]),
      at([acc('bucket-check', NOW - 90 * H)]),
      at([acc('schedule', NOW + H)]),
      at([]),
      // accepted but not overdue: nothing to say
      at([paused], every(24, 8)),
      // overdue within a day: the time, as for any pause
      at([paused], every(6, 8)),
    ]).toEqual([
      [paused, 'schedule paused since 11-03 (known)'],
      [null, 'no scheduled run since 11-03'],
      [null, 'no scheduled run since 11-03'],
      [null, 'no scheduled run since 11-03'],
      [paused, null],
      [paused, 'schedule paused since 11-07 06:00 (known)'],
    ])
  })
})

describe('ageSpans', () => {
  /** `[scan, from, to, its age at each end, when it passed its usual]`, in hours (before `NOW`, the ages aside). */
  const spans = (d: Dep) => ageSpans(d, NOW).map(s =>
    [s.run.scan, hrs(NOW - s.t0), hrs(NOW - s.t1), hrs(s.t0 - s.run.started), hrs(s.t1 - s.run.started), s.late === null ? null : hrs(NOW - s.late)])
  it('a sawtooth: each finished scan reigns until the next finishes, from its own duration up; a failed or running one resets nothing', () => {
    expect(spans(dep([run(1, RUNNING), run(8), run(20, { ...FAILED, trigger: 'manual' }), run(32), run(56), run(80, { h: 3 })]))).toEqual([
      ['s80', 77, 54, 3, 26, null],
      ['s56', 54, 30, 2, 26, null],
      ['s32', 30, 6, 2, 26, null],
      ['s8', 6, 0, 2, 8, null],
    ])
  })

  it('marks where an age passed what was usual then', () => {
    // daily, then nothing for 48 h, then one 4 h ago: by 2 h ago (it finishing) the one before it was 50 h old
    expect(spans(dep([run(4), ...daily(52)])).slice(-2)).toEqual([
      ['s52', 50, 2, 2, 50, 23],
      ['s4', 2, 0, 2, 4, null],
    ])
  })

  it('a run that finishes after a newer one already has resets nothing', () => {
    expect(spans(dep([run(10, { h: 1 }), run(12, { h: 6 }), run(30)]))).toEqual([
      ['s30', 28, 9, 2, 21, null],
      ['s10', 9, 0, 1, 10, null],
    ])
  })

  it('its last span is `freshness`\'', () => {
    const d = dep(daily(31))
    const last = ageSpans(d, NOW).pop()!
    const f = freshness(d, NOW)
    expect([last.run, last.t1 - last.run.started, last.usual, hrs(NOW - last.late!)]).toEqual([f.run, f.age, f.usual, 2])
  })
})
