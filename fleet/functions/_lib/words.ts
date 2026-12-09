/** What the fleet says about a scan run, in the same words wherever it says it: the Slack post's line (`slack.ts`) and
 *  the page (its newest-run column, strip, charts and tables, `src/`). DOM-free. */
import type { FleetRun } from './fleetTypes.js'
import { runOutcome } from './runOutcome.js'

/** What became of a run: `finished`, `finished · 3 open: non-live, access-jobs, egress` (its scan is on the map; those
 *  steps' issues are still open), `failed at index` (`failed after probe`, when it died between steps), `cancelled`,
 *  `running`. */
export function runWords(r: Pick<FleetRun, 'status' | 'failed_at' | 'open_issues'>): string {
  const o = runOutcome(r)
  switch (o) {
    case 'ok': return 'finished'
    case 'issues': return `finished · ${r.open_issues.length} open: ${r.open_issues.join(', ')}`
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
