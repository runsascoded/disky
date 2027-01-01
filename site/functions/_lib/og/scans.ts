/** `/scans`' link preview: the deployment's scan runs as its status card draws them, in the card's link-preview layout
 * (`@disk-tree/pages-kit/og/deployCard`'s `deployOgSvg`: the runs' durations stacked by step, the store's size, cost
 * and run time over 30 days), under every anonymous policy (`OG_ANONYMOUS`), `generic` included: sizes, counts,
 * durations and per-run cost, never a path, an owner or the bill. The primary store's page only. Its description is the newest scan
 * run's state and time, as `/scans/<id>`'s is. Here the page's cheap read (`scansHead`: two D1 point reads, no store
 * read) and what it stamps; `scansCard.ts` draws the image. */
import type { D1Database } from '@cloudflare/workers-types'
import { SCAN_KIND } from '@disk-tree/pages-kit/og/deployCard'
import { RENDER_VERSION, scanRunDesc, type ScanRunRow } from './policy.js'
import { RUNNING_TTL_S } from './run.js'

const { floor } = Math

/** Bump when the drawing changes: an unchanged version's URL is otherwise the same image for its whole cache life (a
 *  colo's, a browser's, and Slack's for a link already shared). `scansCard.test.ts` pins the drawing's hash beside it. */
export const SCANS_CARD_V = '2'

/** The store's scan runs as the page's preview reads them: how many, their newest write, and the newest run. */
export interface ScansHead {
  /** The card's version: the runs' count and newest write, and while the newest runs, the clock's `RUNNING_TTL_S` bucket
   *  (its bars grow with no write). */
  version: string
  newest: ScanRunRow
}

/** The scan runs the card draws (`cardRuns`: the scan job's own, no `nop`), of `store`. Null: none, no table, or no D1. */
export async function scansHead(env: { DB?: D1Database }, store: string, now: number): Promise<ScansHead | null> {
  if (!env.DB) return null
  const where = "WHERE store = ? AND kind = ? AND status != 'nop'"
  try {
    const [agg, top] = await env.DB.batch([
      env.DB.prepare(`SELECT COUNT(*) AS n, MAX(updated_ts) AS updated FROM scan_runs ${where}`).bind(store, SCAN_KIND),
      env.DB.prepare(`SELECT status, started_ts, finished_ts FROM scan_runs ${where} ORDER BY started_ts DESC LIMIT 1`).bind(store, SCAN_KIND),
    ])
    const { n, updated } = (agg.results as { n: number; updated: number | null }[])[0]
    const newest = (top.results as ScanRunRow[])[0]
    if (!n || !newest) return null
    return { version: `${n}.${updated}${newest.status === 'running' ? `.r${floor(now / RUNNING_TTL_S)}` : ''}`, newest }
  } catch (e) {
    console.log(`scans card: ${(e as Error).message}`)
    return null
  }
}

/** The card's URL at a version. */
export const scansImagePath = (version: string): string => `/og/scans.png?v=${encodeURIComponent(version)}&r=${RENDER_VERSION}&c=${SCANS_CARD_V}`

/** The page's description: the newest run's state and time. */
export const scansDesc = (head: ScansHead): string => `Newest scan run: ${scanRunDesc(head.newest)}`
