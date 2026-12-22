// Accepted issues' writes (specs/accepted-issues.md), for /scans' Accept… and End (admins):
//
//   POST   /api/scan-runs/accepted[?store=<key>] { phase, why, since?, ref? } → 201 Acceptance       admin
//     400 { error }: a bad field, a phase no run of the store has (`schedule` aside), or no `since` and none to default
//       to (the phase has no current streak of issues; for `schedule`, no scheduled scan run);
//     409 { error, accepted }: the phase already has an open acceptance (that one)
//   DELETE /api/scan-runs/accepted/<id>[?store=<key>] → 200 Acceptance (ended by hand: `ended` now, `ended_by` you) admin
//     400: a bad id; 404: no such acceptance of the store; 409 { error, accepted }: it has already ended
//   Either: 503 { error }: no D1, or the deployment hasn't the `accepted_issues` table (recipe `accepted-issues`).
//
// `since` (epoch s) defaults as the contract says (`defaultSince`: a step's current streak's oldest run's start; for
// `schedule`, the newest scheduled scan run's). Both read the store's runs first (`loadScanRuns`), which writes back any
// acceptance's own end (`withEnds`), so an acceptance that already ended on its own is never ended again by hand, nor
// blocks a new one. `by` / `ended_by`: the caller's address, else its grant's name. Each write is an activity event.
import type { D1Database } from '@cloudflare/workers-types'
import { type Ctx, type Identity, json, requireAdmin } from '../../../_lib/auth.js'
import { noteActivity } from '../../../_lib/activityHook.js'
import { type AcceptedRow, loadAcceptance, missingTable, toAcceptance } from '../../../_lib/acceptedIssues.js'
import { loadScanRuns } from '../../../_lib/scanRuns.js'
import { storeKey, withStore } from '../../../_lib/stores.js'
import { defaultSince, phaseOf, runEntries, SCHEDULE, utcDay } from '../../../../src/scanRunsModel.js'

type Env = { DB?: D1Database }
type Route = Ctx & { params?: { id?: string | string[] } }

const NO_STORE = { 'cache-control': 'no-store' }
const NOT_SET_UP = 'accepted issues are not set up on this deployment (no accepted_issues table: recipe accepted-issues)'

/** A phase: a step's (`index`, `bucket-check`, `list my-bucket`), a family (`list`), or `schedule`. */
const PHASE_RE = /^[A-Za-z0-9][\w.:@+/-]*(?: [\w.:@+/-]+)*$/
/** A ref that isn't a URL: a spec path (`specs/cw-key-per-run.md`, `specs/x.md#limits`). */
const PATH_RE = /^[\w.@+/-]+(?:#[\w.-]+)?$/
export const MAX_PHASE = 128, MAX_WHY = 1000, MAX_REF = 500

export interface AcceptBody { phase: string; why: string; since: number | null; ref: string | null }

/** A POST body's fields, checked; else why not. `since` null: the default's. */
export function parseAccept(body: unknown, now: number): AcceptBody | string {
  if (!body || typeof body !== 'object') return 'a JSON body { phase, why, since?, ref? } is required'
  const b = body as Record<string, unknown>
  const phase = typeof b.phase === 'string' ? b.phase.trim() : ''
  if (!phase || phase.length > MAX_PHASE || !PHASE_RE.test(phase)) return `phase: a step's phase name (or family), or ${SCHEDULE}`
  const why = typeof b.why === 'string' ? b.why.trim() : ''
  if (!why) return 'why: required'
  if (why.length > MAX_WHY) return `why: at most ${MAX_WHY} characters`
  let since: number | null = null
  if (b.since != null) {
    if (typeof b.since !== 'number' || !Number.isInteger(b.since) || b.since <= 0) return 'since: epoch seconds'
    if (b.since > now) return 'since: not in the future'
    since = b.since
  }
  let ref: string | null = null
  if (b.ref != null && b.ref !== '') {
    if (typeof b.ref !== 'string') return 'ref: a spec path or an http(s) URL'
    ref = b.ref.trim()
    if (ref.length > MAX_REF) return `ref: at most ${MAX_REF} characters`
    if (!(/^https?:\/\//i.test(ref) ? isHttpUrl(ref) : PATH_RE.test(ref))) return 'ref: a spec path or an http(s) URL'
  }
  return { phase, why, since, ref }
}

const isHttpUrl = (s: string): boolean => {
  try {
    return ['http:', 'https:'].includes(new URL(s).protocol)
  } catch {
    return false
  }
}

/** Who did it, as the row records it: the caller's address, else its grant's name (else id). */
const whoOf = (id: Identity): string => id.email ?? id.name ?? (id.grantId ? `grant:${id.grantId}` : 'grant')

/** The store's `accepted_issues` exist (else the writes answer 503). */
async function tableReady(db: D1Database): Promise<boolean> {
  try {
    await db.prepare('SELECT 1 FROM accepted_issues LIMIT 1').first()
    return true
  } catch (e) {
    if (missingTable(e)) return false
    throw e
  }
}

/** The route's store-bound context, its admin, and its D1 with the table; else the answer. */
async function admitted(ctx0: Route): Promise<{ ctx: Route; id: Identity; db: D1Database } | Response> {
  const ctx = withStore(ctx0)
  if (ctx instanceof Response) return ctx
  const id = await requireAdmin(ctx)
  if (id instanceof Response) return id
  const db = (ctx.env as unknown as Env).DB
  if (!db) return json({ error: 'no D1 bound' }, 503, NO_STORE)
  if (!(await tableReady(db))) return json({ error: NOT_SET_UP }, 503, NO_STORE)
  return { ctx, id, db }
}

const idParam = (ctx: Route): string => {
  const p = ctx.params?.id
  return (Array.isArray(p) ? p.join('/') : p) ?? ''
}

export const onRequestPost = async (ctx0: Route): Promise<Response> => {
  const ok = await admitted(ctx0)
  if (ok instanceof Response) return ok
  const { ctx, id, db } = ok
  if (idParam(ctx)) return json({ error: 'POST /api/scan-runs/accepted takes no id' }, 404, NO_STORE)
  const now = Math.floor(Date.now() / 1000)
  const body = parseAccept(await ctx.request.json().catch(() => null), now)
  if (typeof body === 'string') return json({ error: body }, 400, NO_STORE)
  const store = storeKey(ctx.env)
  const rows = await loadScanRuns(db, store)
  if (!rows) return json({ error: 'scan runs are not set up on this deployment (no scan_runs table)' }, 503, NO_STORE)
  if (body.phase !== SCHEDULE && !rows.phases.some(p => phaseOf(body.phase, p.phase))) {
    return json({ error: `no run of this store has a phase ${body.phase} (or a family of that name)` }, 400, NO_STORE)
  }
  const since = body.since ?? defaultSince(body.phase, runEntries(rows.runs, rows.phases))
  if (since == null) {
    return json({ error: body.phase === SCHEDULE ? 'no scheduled scan run to date it from: give since'
      : `no current streak of ${body.phase} issues to date it from: give since` }, 400, NO_STORE)
  }
  const by = whoOf(id)
  // One statement, so two admins accepting the same phase at once insert one row.
  const row = await db.prepare(`INSERT INTO accepted_issues (store, phase, since_ts, why, ref, accepted_by, created_ts)
      SELECT ?1, ?2, ?3, ?4, ?5, ?6, ?7 WHERE NOT EXISTS (SELECT 1 FROM accepted_issues WHERE store = ?1 AND phase = ?2 AND ended_ts IS NULL)
      RETURNING *`).bind(store, body.phase, since, body.why, body.ref, by, now).first<AcceptedRow>()
  if (!row) {
    const open = (rows.accepted ?? []).find(a => a.phase === body.phase && a.ended == null)
      ?? await db.prepare('SELECT * FROM accepted_issues WHERE store = ? AND phase = ? AND ended_ts IS NULL').bind(store, body.phase).first<AcceptedRow>().then(r => r && toAcceptance(r))
    return json({ error: `${body.phase} already has an open acceptance${open ? ` (#${open.id}, since ${utcDay(open.since)})` : ''}`, accepted: open ?? null }, 409, NO_STORE)
  }
  noteActivity(ctx, { kind: 'admin', line: `accepted \`${body.phase}\` issues as known since ${utcDay(since)}: ${body.why}`, table: 'accepted_issues', pk: row.id, action: 'insert' })
  return json(toAcceptance(row), 201, NO_STORE)
}

export const onRequestDelete = async (ctx0: Route): Promise<Response> => {
  const ok = await admitted(ctx0)
  if (ok instanceof Response) return ok
  const { ctx, id, db } = ok
  const raw = idParam(ctx)
  if (!/^[1-9]\d{0,15}$/.test(raw)) return json({ error: 'DELETE /api/scan-runs/accepted/<id>: a numeric id' }, 400, NO_STORE)
  const n = Number(raw), store = storeKey(ctx.env)
  // The store's runs first: an acceptance that ended on its own is written back (and so refused below).
  await loadScanRuns(db, store)
  const now = Math.floor(Date.now() / 1000)
  const row = await db.prepare('UPDATE accepted_issues SET ended_ts = ?, ended_by = ? WHERE id = ? AND store = ? AND ended_ts IS NULL RETURNING *')
    .bind(now, whoOf(id), n, store).first<AcceptedRow>()
  if (!row) {
    const was = await loadAcceptance(db, store, n)
    return was ? json({ error: `acceptance #${n} has already ended`, accepted: was }, 409, NO_STORE) : json({ error: `no acceptance #${n}` }, 404, NO_STORE)
  }
  noteActivity(ctx, { kind: 'admin', line: `ended the acceptance of \`${row.phase}\` issues (since ${utcDay(row.since_ts)})`, table: 'accepted_issues', pk: row.id, action: 'update' })
  return json(toAcceptance(row), 200, NO_STORE)
}
