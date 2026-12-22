/**
 * How fresh a deployment's data is, judged by its own rhythm (no deployment's schedule is configured here): the age of
 * its newest finished scan, the age that scan usually reaches before the next one replaces it, and whether its cron has
 * stopped. The page's freshness column and scan-age chart (`src/`) and the Slack post's stale note share these rules.
 * DOM-free.
 *
 * A scan's age counts from its start, as a deployment's `/health` counts it: the data is as of then. So the age of the
 * newest finished scan is a sawtooth: it grows a second a second, and drops to the scan's own duration when one finishes.
 */
import { type Acceptance, type FleetDeployment, type FleetRun, SCHEDULE } from './fleetTypes.js'
import { runOutcome } from './runOutcome.js'
import { day, fmtAge } from './words.js'

const H = 3600
const DAY = 24 * H

/** A newest finished scan older than this is stale, whatever its deployment's rhythm. */
export const STALE = 36 * H
/** How many of the newest gaps between a deployment's starts, and of its newest finished runs' durations, say what is
 *  usual for it: enough that one late or extra scan doesn't move the median, few enough that a changed schedule is the
 *  new usual within `RHYTHM / 2 + 1` runs. */
export const RHYTHM = 10
/** Fewer gaps than this say nothing. */
const MIN_GAPS = 3
/** How far past the median still counts as usual, before rounding up to the hour. */
const MARGIN = 1.1

const median = (xs: readonly number[]): number => {
  const s = [...xs].sort((a, b) => a - b)
  const m = s.length >> 1
  return s.length % 2 ? s[m] : (s[m - 1] + s[m]) / 2
}

/** `s` with its margin, up to the whole hour it is shown as (`usually under 29h`), so the words and the rule agree. */
const bound = (s: number): number => Math.ceil((s * MARGIN) / H - 1e-9) * H

/** The median gap between the newest `RHYTHM + 1` of `starts` (newest first), or null with fewer than `MIN_GAPS`. */
function usualGap(starts: readonly number[]): number | null {
  const gaps = starts.slice(0, RHYTHM + 1).flatMap((t, i, ts) => (i ? [ts[i - 1] - t] : []))
  return gaps.length < MIN_GAPS ? null : median(gaps)
}

/** A run that finished a scan (with or without a step issue still open, or a known one), with its start and duration. */
export type FinishedRun = FleetRun & { started: number; secs: number }
const isFinished = (r: FleetRun): r is FinishedRun => {
  const o = runOutcome(r)
  return (o === 'ok' || o === 'issues' || o === 'known') && r.started !== null && r.secs !== null
}

type Runs = Pick<FleetDeployment, 'runs' | 'last' | 'scheduled'>
const runsOf = (d: Runs): FleetRun[] => (d.runs.length ? d.runs : d.last ? [d.last] : [])

/** The finished runs, newest start first. */
export const finishedRuns = (d: Runs): FinishedRun[] => runsOf(d).filter(isFinished).sort((a, b) => b.started - a.started)

/** The oldest a deployment's newest finished scan usually gets, as of `at`: the gap between its starts plus a scan's
 *  duration (the next scan replaces it only once it finishes), each the median of the newest `RHYTHM`, with a margin.
 *  The gap is the schedule's while that runs (a start within the last `RHYTHM` gaps), so hand-started scans between two
 *  scheduled ones don't make the next scheduled one late; else the finished runs' own. Null when there are too few to
 *  say. */
export function usualAge(d: Runs, at: number): number | null {
  const done = finishedRuns(d).filter(r => r.started + r.secs <= at)
  const starts = (d.scheduled ?? []).filter(t => t <= at)
  const bySchedule = usualGap(starts)
  const gap = bySchedule !== null && at - starts[0] <= RHYTHM * bySchedule ? bySchedule : usualGap(done.map(r => r.started))
  return gap === null || !done.length ? null : bound(gap + median(done.slice(0, RHYTHM).map(r => r.secs)))
}

/** `normal`: within its usual age; `late`: past it; `stale`: past `STALE`, or nothing finished in the runs read;
 *  `unknown`: too few runs to say what's usual (or none could be read). */
export type FreshState = 'normal' | 'late' | 'stale' | 'unknown'

export interface Freshness {
  /** The newest finished scan, and its run when the document holds it. */
  scan: string | null
  run: FinishedRun | null
  /** Seconds since it started. */
  age: number | null
  /** `usualAge` now. */
  usual: number | null
  state: FreshState
}

/** A deployment's newest finished scan and how its age compares. From its runs; with no finished run among them, from its
 *  `/health`, whose newest scan is the newest it knows of at all, so one that only names a run still going (or failed) is
 *  no finished scan. */
export function freshness(d: Runs & Pick<FleetDeployment, 'health'>, now: number): Freshness {
  const run = finishedRuns(d)[0] ?? null
  const h = run || runsOf(d).some(r => r.scan === d.health?.newest_scan) ? null : d.health
  const scan = run?.scan ?? h?.newest_scan ?? null
  const age = run ? now - run.started : h?.newest_scan_age ?? null
  const usual = usualAge(d, now)
  const state = age === null ? (runsOf(d).length ? 'stale' : 'unknown')
    : age > STALE ? 'stale'
    : usual === null ? 'unknown'
    : age > usual ? 'late' : 'normal'
  return { scan, run, age, usual, state }
}

/** A `freshness` in words: `8h old · normal`, `31h old · late`, `3d old · stale`, `8h old` when nothing says what's
 *  usual, `no finished scan in 30d`; null when nothing is known. `days`: how far back the runs read reach. */
export function freshWords(f: Freshness, days: number): string | null {
  if (f.age === null) return f.state === 'stale' ? `no finished scan in ${days}d` : null
  return f.state === 'unknown' ? `${fmtAge(f.age)} old` : `${fmtAge(f.age)} old · ${f.state}`
}

/** What's usual for it: `usually under 29h`; null when there are too few runs to say. */
export const usualWords = (usual: number | null): string | null => (usual === null ? null : `usually under ${fmtAge(usual)}`)

/** A deployment's cron: when it last started a scan (a no-op run counts: it ran), its usual gap, whether the next start
 *  is overdue by that gap (and its margin), and the open acceptance of its pause (`SCHEDULE`, specs/accepted-issues.md),
 *  if any: a pause known and accepted, not news. */
export interface Cron { last: number; gap: number | null; overdue: boolean; known: Acceptance | null }

/** Null for a deployment with no scheduled run on record. */
export function cronOf(d: Pick<FleetDeployment, 'scheduled' | 'accepted'>, now: number): Cron | null {
  const starts = d.scheduled ?? []
  if (!starts.length) return null
  const gap = usualGap(starts)
  const known = (d.accepted ?? []).find(a => a.phase === SCHEDULE && a.since <= now) ?? null
  return { last: starts[0], gap, overdue: gap !== null && now - starts[0] > bound(gap), known }
}

/** `12-07`, or `12-09 06:00` within a day of `now` (UTC). */
const since = (t: number, now: number): string => (now - t < DAY ? new Date(t * 1000).toISOString().slice(5, 16).replace('T', ' ') : day(t))

/** An overdue cron in words (`no scheduled run since 12-07`; its pause accepted, `schedule paused since 12-07 (known)`);
 *  null when it isn't. */
export const cronWords = (c: Cron | null, now: number): string | null =>
  (!c?.overdue ? null : c.known ? `schedule paused since ${since(c.last, now)} (known)` : `no scheduled run since ${since(c.last, now)}`)

/** A stretch of the scan-age line: `run` was the newest finished scan from `t0` (it finished) to `t1` (a newer one
 *  finished, or now), its age at `t` being `t - run.started`. */
export interface AgeSpan {
  run: FinishedRun
  t0: number
  t1: number
  /** `usualAge` as of `t1` (so the last span's is `freshness`'). */
  usual: number | null
  /** When its age passed `usual`, if it did before `t1`. */
  late: number | null
}

/** The age of a deployment's newest finished scan over the runs read, oldest first, through `now`. A run that finishes
 *  after a newer one already has resets nothing. */
export function ageSpans(d: Runs, now: number): AgeSpan[] {
  const end = (r: FinishedRun) => r.started + r.secs
  const resets: FinishedRun[] = []
  for (const r of finishedRuns(d).filter(x => end(x) <= now).sort((a, b) => end(a) - end(b))) {
    if (!resets.length || r.started > resets[resets.length - 1].started) resets.push(r)
  }
  return resets.map((run, i) => {
    const t0 = end(run)
    const t1 = i + 1 < resets.length ? end(resets[i + 1]) : now
    const usual = usualAge(d, t1)
    const passed = usual === null ? null : Math.max(t0, run.started + usual)
    return { run, t0, t1, usual, late: passed !== null && passed < t1 ? passed : null }
  })
}
