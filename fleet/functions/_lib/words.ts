/** What the fleet says about a scan run, in the same words wherever it says it: the Slack post's line (`slack.ts`) and
 *  the page (its newest-run column, strip, charts and tables, `src/`). DOM-free. */
import type { Acceptance, FleetRun } from './fleetTypes.js'
import { runOutcome } from './runOutcome.js'

/** A day as the fleet writes one: `12-07` (UTC). */
export const day = (t: number): string => new Date(t * 1000).toISOString().slice(5, 10)

/** A run's known issues in a few words: `3 known since 12-09` (the earliest gap's start among them), `3 known` when their
 *  acceptances aren't at hand. */
export function knownWords(r: Pick<FleetRun, 'known_issues' | 'known'>): string {
  const since = r.known?.length ? Math.min(...r.known.map(a => a.since)) : null
  return `${r.known_issues.length} known${since === null ? '' : ` since ${day(since)}`}`
}

/** Acceptances that say the same (one gap's start, why, ref and who: several phases accepted at once for one cause) as
 *  one line each, their phases joined, in the order first seen. */
export function acceptedGroups(rows: readonly Acceptance[]): { phases: string[]; a: Acceptance }[] {
  const groups = new Map<string, { phases: string[]; a: Acceptance }>()
  for (const a of rows) {
    const k = JSON.stringify([a.since, a.why, a.ref, a.by])
    const g = groups.get(k)
    if (g) { if (!g.phases.includes(a.phase)) g.phases.push(a.phase) } else groups.set(k, { phases: [a.phase], a })
  }
  return [...groups.values()]
}

/** What became of a run: `finished`, `finished · 3 open: non-live, access-jobs, egress` (its scan is on the map; those
 *  steps' issues are still open), `finished · 3 known since 12-09` (its only issues are accepted ones,
 *  specs/accepted-issues.md; one with open ones too reads them, then `· 3 known`), `failed at index` (`failed after
 *  probe`, when it died between steps), `cancelled`, `running`. */
export function runWords(r: Pick<FleetRun, 'status' | 'failed_at' | 'open_issues' | 'known_issues' | 'known'>): string {
  const o = runOutcome(r)
  switch (o) {
    case 'ok': return 'finished'
    case 'known': return `finished · ${knownWords(r)}`
    case 'issues': return `finished · ${r.open_issues.length} open: ${r.open_issues.join(', ')}${r.known_issues.length ? ` · ${r.known_issues.length} known` : ''}`
    case 'failed': return !r.failed_at ? 'failed' : r.failed_at.startsWith('after ') ? `failed ${r.failed_at}` : `failed at ${r.failed_at}`
    default: return o
  }
}

/** What started a run: `scheduled`, `started by hand`, with its starter's own emoji where one is known (`started by hand
 *  by :ada:`); null when its deployment doesn't record triggers. */
export function triggerWords(r: Pick<FleetRun, 'trigger' | 'trigger_emoji'>): string | null {
  if (r.trigger === null) return null
  if (r.trigger === 'schedule') return 'scheduled'
  return r.trigger_emoji ? `started by hand by ${r.trigger_emoji}` : 'started by hand'
}

/** Seconds as a short age: `40m`, `9h`, `3d`. */
export const fmtAge = (s: number): string => (s < 3600 ? `${Math.round(s / 60)}m` : s < 2 * 86400 ? `${Math.round(s / 3600)}h` : `${Math.round(s / 86400)}d`)
