// Accepted issues (specs/accepted-issues.md): D1 `accepted_issues` (recipe `accepted-issues`), a store's known gaps, each
// one phase's since a date. `/api/scan-runs` grades the runs they cover (`PhaseIssue.accepted`, outcome `known`) and lists
// them; an open one ends on its own once its phase works again (`acceptanceEnd`), and the end is written back here, so it
// outlives the run that ended it. A D1 without the table reads as no acceptances anywhere; the writes refuse (503).
import type { D1Database } from '@cloudflare/workers-types'
import { type Acceptance, acceptanceEnd, runEntries, type ScanRun, type ScanRunPhase } from '../../src/scanRunsModel.js'

/** A row as D1 holds it. */
export interface AcceptedRow {
  id: number
  store: string
  phase: string
  since_ts: number
  why: string
  ref: string | null
  accepted_by: string
  created_ts: number
  ended_ts: number | null
  ended_run: string | null
  ended_by: string | null
}

/** A row as `/api/scan-runs` serves it. */
export const toAcceptance = (r: AcceptedRow): Acceptance => ({
  id: r.id, phase: r.phase, since: r.since_ts, why: r.why, ref: r.ref, by: r.accepted_by, created: r.created_ts,
  ended: r.ended_ts, ended_run: r.ended_run, ended_by: r.ended_by,
})

export const missingTable = (e: unknown): boolean => /no such table/i.test(String((e as Error)?.message ?? e))

/** The store's acceptances, newest first (by `created`, then id); null without the table. */
export async function loadAccepted(db: D1Database, store: string): Promise<Acceptance[] | null> {
  try {
    const { results } = await db.prepare('SELECT * FROM accepted_issues WHERE store = ? ORDER BY created_ts DESC, id DESC').bind(store).all<AcceptedRow>()
    return results.map(toAcceptance)
  } catch (e) {
    if (missingTable(e)) return null
    throw e
  }
}

/** One acceptance of the store by id, or null (none, or no table: the caller has checked it exists). */
export async function loadAcceptance(db: D1Database, store: string, id: number): Promise<Acceptance | null> {
  const r = await db.prepare('SELECT * FROM accepted_issues WHERE id = ? AND store = ?').bind(id, store).first<AcceptedRow>()
  return r ? toAcceptance(r) : null
}

/** `accepted` with each open one's own end (`acceptanceEnd`, over the store's runs) applied, each new end written back
 * (`… WHERE ended_ts IS NULL`: an end by hand or an earlier request's stands). A failed write is logged and the derived
 * end still served: the next read derives and writes it again. */
export async function withEnds(db: D1Database, accepted: readonly Acceptance[], runs: readonly ScanRun[], phases: readonly ScanRunPhase[]): Promise<Acceptance[]> {
  const open = accepted.filter(a => a.ended == null)
  if (!open.length) return [...accepted]
  const rows = runEntries(runs, phases)
  const ends = new Map(open.flatMap(a => {
    const end = acceptanceEnd(a, rows)
    return end ? [[a.id, end] as const] : []
  }))
  if (!ends.size) return [...accepted]
  try {
    await db.batch([...ends].map(([id, e]) =>
      db.prepare('UPDATE accepted_issues SET ended_ts = ?, ended_run = ? WHERE id = ? AND ended_ts IS NULL').bind(e.ended, e.ended_run, id)))
  } catch (e) {
    console.warn('accepted issues: writing ends failed', String((e as Error)?.message ?? e))
  }
  return accepted.map(a => {
    const e = a.ended == null ? ends.get(a.id) : undefined
    return e ? { ...a, ended: e.ended, ended_run: e.ended_run } : a
  })
}
