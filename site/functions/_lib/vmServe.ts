/** VM mode beside today's indexes (specs/vm-pilot.md "Mechanisms" step 4): each session is pinned to `idx` (the
 * index reader) or `vm` (`vmd`, through `vmAdapter.ts`), and every map answer says which backend gave it.
 *
 * - **Config** (`Env`): `VMD_URL` + `VM_TENANT` + the secret `VM_KEY` turn it on; any unset, it is off (no `be` timing
 *   entry, so no badge; a `?be=vm` is ignored with a note). `VM_SHARE` (0–1): the share of new browser sessions pinned
 *   `vm` (unset: none; the default pin is `idx`).
 * - **The pin** (`pinOf`): `?be=vm|idx` on the request, else the `disky_be` cookie, else `idx`. The middleware writes
 *   the cookie (`pinCookie`): a `?be=` that differs from it re-pins; a page view with neither gets one, `vm` with
 *   probability `VM_SHARE`. The page carries a `vm` pin in its own URL and on its `/api/` requests (`src/backend.ts`).
 * - **What answered** (`stampBe`): `Server-Timing` `be;desc="vm"` / `"idx"` / `"idx-fallback"` (a `vm` session answered
 *   by `idx`), and `x-disky-be-note` saying why, when there is something to say. A union or group root says the
 *   composite of its members' (`beOf`).
 * - **The `vmd` client** (`vmReady`, `vmView`, `vmSeries`): signed both ways (§4.3 of specs/vm-mode.md); `/v1/status` cached per
 *   isolate (`VMD.statusTtlMs`, a failure `VMD.downTtlMs`), so a down box costs one timeout per isolate per window,
 *   not one per request; a `409 pins` (a new pack swapped in) retried once at the pins `vmd` holds. A pack holding no
 *   scan as new as a request's asks `vmd` for the tenant's pack sync (`vmSync`: `POST /v1/sync`, fire and forget, at
 *   most once a `VMD.syncEveryMs` per tenant per isolate), so the box pulls a fresh pack without waiting for its timer.
 * - **Caching** (`vmServe`): a `vm` answer is kept under the index reader's key plus `&be=vm` and the pack's pins
 *   (`vmKey`), so an `idx` session never reads one, and a new pack never serves an old pack's answer. */
import type { Env } from './auth.js'
import { cacheMatch, cacheStore, type serverTiming } from './edgeCache.js'
import type { HexRule } from './hexRuns.js'
import type { QueryAst } from './queryAst.js'
import { IsoMap } from './shared.js'
import { hexNote } from './staticFilter.js'
import { capDiffRows, type DiffRow } from './view.js'
import { checkResponse, deltaRows, diffBody, nameTotals, signRequest, type VmAnswer, vmDiffMatches, type VmNode, type VmOwners, type VmPins, type VmSeries, vmSeriesRequest, type VmViewOpts, vmRequest, vmThreshold } from './vmAdapter.js'
import type { VmRegion } from './vmRegions.js'

export type VmEnv = Pick<Env, 'VMD_URL' | 'VM_TENANT' | 'VM_KEY' | 'VM_SHARE'>
export type Backend = 'idx' | 'vm'
export type Answered = 'idx' | 'vm' | 'idx-fallback'

export const BE_PARAM = 'be'
export const BE_COOKIE = 'disky_be'
export const BE_NOTE = 'x-disky-be-note'
/** How long a pin lasts without a visit that re-pins it. */
const PIN_MAX_AGE = 30 * 86400
/** A `vm` answer's own body version (its key's `&vv=`): bumped when its shape changes, leaving idx keys alone. 5: the
 *  series (`/api/series` from `vmd`). 6: the Δ map (`dm=delta`) drawn by `vmd`'s delta rule, as the descent's rows. 7: the
 *  index reader's exact share and node bound (`exactShare`, `VMD.maxNodes`). 8: a name filter's (`q=`) match lists
 *  (`matches`, `matched`, `matchCount`, `excluded`) and marked roots. 9: a view's nodes carry `mtime` and `last_read`
 *  (`vmd`'s ages, pack format 2). 10: a series under a name filter (`q=`) or for its match roots (`paths=`), and a
 *  view's nodes' `provenance` (hydrated from the scan's attribution). 11: owner scopes with the live ledger's regions,
 *  a view's nodes' `owners` and `class_bytes` (so their `provenance` too), a class scope's objects as the index reader
 *  counts them, a class-scoped series. 12: a frontier folder whose children all folded drawn as a leaf (no lone
 *  `(other)`). 13: an owner-scoped series (a lens or a pool with the live ledger's regions), and the objects a store
 *  keeps only in its directories' rows (a pack built since counts them: every body over one may change). 14: a name
 *  filter's (`q=`) tree drawn inside each match root from the root's depth (`q_rebased`), as the index reader's. 15: a
 *  diff's tie in |Δ| at the cut kept shallowest first, then by path (`capDiffRows`), as `be=idx` keeps it. */
export const VM_RESPONSE_V = 15

/** Every knob of the `vmd` client (tests swap `fetch` and shrink the windows). */
export const VMD = {
  fetch: (r: Request): Promise<Response> => fetch(r),
  /** A `hot` status is trusted this long; a `loading` / `error` one, or an unreachable box, `downTtlMs`. */
  statusTtlMs: 30_000,
  downTtlMs: 10_000,
  statusTimeoutMs: 3_000,
  /** A stale pack's `POST /v1/sync` is sent at most this often per tenant from one isolate (`vmd` records one a minute). */
  syncEveryMs: 60_000,
  /** A view's fetch is given up after this; `vmd` itself is told `deadlineMs` (it answers `504`, never partial). */
  viewTimeoutMs: 8_000,
  deadlineMs: 6_000,
  /** The most nodes a view draws (`cell.max_nodes`): the index reader's own bound (`view.ts` `HARD_CAP`), so a view
   *  draws the same nodes from either backend. Past it, `vmd` draws under the share doubled the fewest times that fits.
   *  The cell rule is the index reader's exact share (`exactShare`), so nothing short of that bound trims a view: a
   *  4096 cap here drew `marin-na/iris` at 3,081 nodes where the index reader drew 4,637–41,824 (r2, 2026-11-29). */
  maxNodes: 50_000,
}

/** Whether the deployment serves VM mode: a box (`VMD_URL`), its key, and the primary's tenant. A secondary store's env
 *  (`STORE_KEY`) has VM mode on whenever the deployment does, its own tenant or not: one without (`storeEnv` clears the
 *  primary's) is then refused by `vmWhyNot`, said in the answer, rather than looking like VM mode off. */
export const vmOn = (env: VmEnv): boolean => !!(env.VMD_URL?.trim() && env.VM_KEY && (env.VM_TENANT?.trim() || (env as { STORE_KEY?: string }).STORE_KEY))

const asBackend = (v: string | null | undefined): Backend | null => (v === 'vm' || v === 'idx' ? v : null)

/** A cookie's value from the request's `Cookie` header, else null. */
export function cookieOf(request: Request, name: string): string | null {
  for (const part of (request.headers.get('cookie') ?? '').split(';')) {
    const i = part.indexOf('=')
    if (i > 0 && part.slice(0, i).trim() === name) return part.slice(i + 1).trim()
  }
  return null
}

export const VM_OFF_NOTE = 'VM mode is off on this deployment (no VMD_URL, VM_TENANT or VM_KEY): be=vm ignored'

/** The request's pin: `?be=`, else the cookie, else `idx`; always `idx` while VM mode is off (and a `?be=vm` noted). */
export function pinOf(request: Request, env: VmEnv): { pin: Backend; note?: string } {
  const asked = asBackend(new URL(request.url).searchParams.get(BE_PARAM))
  if (!vmOn(env)) return asked === 'vm' ? { pin: 'idx', note: VM_OFF_NOTE } : { pin: 'idx' }
  return { pin: asked ?? asBackend(cookieOf(request, BE_COOKIE)) ?? 'idx' }
}

/** `VM_SHARE` as a probability (unset, malformed or out of range: clamped, else 0). */
export function vmShare(env: VmEnv): number {
  const x = Number(env.VM_SHARE ?? '')
  return env.VM_SHARE?.trim() && Number.isFinite(x) ? Math.min(1, Math.max(0, x)) : 0
}

const cookie = (request: Request, value: string, maxAge: number): string =>
  `${BE_COOKIE}=${value}; Path=/; Max-Age=${maxAge}; SameSite=Lax${new URL(request.url).protocol === 'https:' ? '; Secure' : ''}`

/** The `Set-Cookie` the middleware adds to a response, or null: a `?be=` other than the cookie's re-pins (any
 *  response); a page view (`page`) without a pin gets one, `vm` with probability `VM_SHARE`; with VM mode off, a page
 *  view clears a leftover pin. Not `HttpOnly`: the page reads it (`src/backend.ts`), and it grants nothing. */
export function pinCookie(request: Request, env: VmEnv, page: boolean, rand: () => number = Math.random): string | null {
  const had = asBackend(cookieOf(request, BE_COOKIE))
  if (!vmOn(env)) return page && cookieOf(request, BE_COOKIE) !== null ? cookie(request, '', 0) : null
  const asked = asBackend(new URL(request.url).searchParams.get(BE_PARAM))
  if (asked) return asked === had ? null : cookie(request, asked, PIN_MAX_AGE)
  if (had || !page) return null
  return cookie(request, rand() < vmShare(env) ? 'vm' : 'idx', PIN_MAX_AGE)
}

/** What answered one request, decided as it runs: a `vm` session starts as `idx-fallback` (anything that answers
 *  before `vmd` is asked is the index reader's) and becomes `vm` only when `vmd` answered. */
export class BeTrack {
  readonly on: boolean
  readonly pin: Backend
  answered: Answered
  note?: string
  constructor(request: Request, env: VmEnv) {
    const p = pinOf(request, env)
    this.on = vmOn(env)
    this.pin = p.pin
    this.answered = p.pin === 'vm' ? 'idx-fallback' : 'idx'
    this.note = p.note
  }
  /** `vmd` answered; `note` what its answer leaves out. */
  vm(note?: string): void {
    this.answered = 'vm'
    this.note = note
  }
  /** A `vm` session's request the index reader answers, and why. */
  fallback(why: string): void {
    if (this.pin !== 'vm') return
    this.answered = 'idx-fallback'
    this.note = why
  }
  /** Outside VM mode altogether (a store `vmd` holds no tenant for): `idx`, and why, whatever the pin. */
  outside(why: string): void {
    if (this.pin !== 'vm') return
    this.answered = 'idx'
    this.note = why
  }
}

/** A note as a header value: ASCII, one line, at most 300 characters. */
const headerSafe = (s: string): string => s.replace(/[^\x20-\x7e]/g, '?').slice(0, 300)

const BE_RE = /(?:^|,)\s*be;desc="([^"]*)"/

/** Which backend a response says answered it (its `Server-Timing` `be`), and its note. */
export function beOfResponse(res: Response): { be?: Answered; note?: string } {
  const m = BE_RE.exec(res.headers.get('server-timing') ?? '')
  const note = res.headers.get(BE_NOTE) ?? undefined
  return { ...(m ? { be: m[1] as Answered } : {}), ...(note ? { note } : {}) }
}

/** `res` saying what answered it (`t`): the `be` timing entry while VM mode is on, the note whenever there is one.
 *  A copy when its headers are immutable. */
export function stampBe(res: Response, t: { on: boolean; answered: Answered; note?: string }): Response {
  if (!t.on && !t.note) return res
  const set = (r: Response) => {
    if (t.on) {
      // One `be` entry: a member's (copied through a composite) is replaced, never doubled.
      const rest = (r.headers.get('server-timing') ?? '').split(/,\s*/).filter(e => e && !/^be;/.test(e))
      r.headers.set('server-timing', [...rest, `be;desc="${t.answered}"`].join(', '))
    }
    if (t.note) r.headers.set(BE_NOTE, headerSafe(t.note))
    else r.headers.delete(BE_NOTE)
  }
  try {
    set(res)
    return res
  } catch {
    const copy = new Response(res.body, res)
    set(copy)
    return copy
  }
}

/** A composite answer's backend from its parts' (a union's or a group's member reads): any part that fell back makes
 *  it `idx-fallback`; else any `vm` part makes it `vm`; else `idx`. Notes: each distinct one, `; `-joined. */
export function beOf(request: Request, env: VmEnv, reads: readonly Response[]): { on: boolean; answered: Answered; note?: string } {
  const own = new BeTrack(request, env)
  const parts = reads.map(beOfResponse)
  const bes = parts.map(p => p.be)
  const answered: Answered = bes.includes('idx-fallback') ? 'idx-fallback' : bes.includes('vm') ? 'vm' : bes.length ? 'idx' : own.answered
  const notes = [...new Set([own.note, ...parts.map(p => p.note)].filter((n): n is string => !!n))]
  return { on: own.on, answered, ...(notes.length ? { note: notes.join('; ') } : {}) }
}

/** Why a request kind isn't sent to `vmd` yet (null: it is), and whether that is a fallback or outside VM mode (a store
 *  with no tenant). Each names the spec section that says what `vmd`'s answer lacks. A name filter (`q=`, its parsed
 *  `QueryAst` and the deployment's hex-run rule as `hexQuery` compiled it) goes to `vmd` when it is in `vmd`'s language
 *  (substrings, anchored or not, `/` terms, AND / OR / NOT: specs/vm-mode.md §4.4) and the hex-run rule changes none of
 *  its matches; what the index reader refuses outright (`rejectQuery`, `rejectScope`) is refused before either. An
 *  owner scope (`lens`, `o`, `by`) goes with the live ledger's regions under the view (`vmRegions.ts`, §2.1). */
export function vmWhyNot(o: { primary: boolean; store?: string; tenant?: string; query?: { ast?: QueryAst; hexRuns?: HexRule | null }; owner?: unknown; lens?: unknown; by?: string; restricted?: boolean }): { why: string; outside?: true } | null {
  // A secondary store is `vmd`'s only under a tenant of its own (`STORES_JSON` vars `VM_TENANT`; `storeEnv` clears the
  // primary's): its own pack, never the primary's.
  if (!o.primary && !o.tenant?.trim()) return { why: `store '${o.store}' has no vmd tenant`, outside: true }
  if (o.restricted) return { why: 'path-restricted link: never sent to vmd' }
  if (o.query) {
    const ast = o.query.ast
    if (!ast || [...ast.alts.flat(), ...ast.neg].some(m => m.kind !== 'sub')) return { why: 'name filter (q=): a glob or regex isn\'t in vmd\'s search language (specs/vm-mode.md 4.4)' }
    if (hexNote(o.query.hexRuns ?? null, ast).hexRuns) return { why: 'name filter (q=): the hex-run rule changes this term\'s matches, and vmd doesn\'t apply it (specs/vm-mode.md 4.4)' }
  }
  return null
}

/** Why a series isn't sent to `vmd` (null: it is): `vmWhyNot`'s reasons (a name filter outside `vmd`'s language, or one
 *  the hex-run rule changes: `hexNote`), and the scopes under a name filter the response is keyed by (`filtered`) that
 *  the index reader sums over the filter's match roots (`paths`) alone and refuses without them: a class scope (a
 *  filter's class-scoped series is its match roots', `readRootAgg` per root) and a user lens (the static name index
 *  holds no lens). A name filter (`q=`) in the language, a filter's match roots (`paths=`), a class scope (`cl=`) and an
 *  owner scope (`lens=`, `o=`: with the live ledger's regions, `vmRegions.ts`; a pool under a name filter too) it sums
 *  (specs/vm-mode.md §4.5). */
export function vmSeriesWhyNot(o: Parameters<typeof vmWhyNot>[0] & { classes?: unknown; filtered?: boolean; paths?: boolean }): { why: string; outside?: true } | null {
  const not = vmWhyNot(o)
  if (not) return not
  if (o.classes && o.filtered && !o.paths) return { why: 'class scope under a name filter (cl= with q=): a filter\'s class-scoped series is its match roots\' (paths=), and none were sent' }
  if (o.lens && o.filtered && !o.paths) return { why: 'user lens under a name filter (lens= with q=): a filter\'s lens series is its match roots\' (paths=), and none were sent' }
  return null
}

/** The notes the middleware gives answers no route stamped (a request kind `vmd` doesn't serve at all, or an answer
 *  that left its route before the backend choice). `/api/name-summary` stamps every answer itself. */
export const KIND_NOTES: Record<string, string> = {
  '/api/subtree': 'answered by the index reader before the backend choice',
  '/api/diff': 'answered by the index reader before the backend choice',
  '/api/series': 'answered by the index reader before the backend choice',
}

/** The middleware's stamp on a map answer no route stamped (`KIND_NOTES`' paths): `idx`, or a `vm` session's fallback
 *  with the kind's note. Other paths pass through. */
export function stampKind(res: Response, request: Request, env: VmEnv): Response {
  const note = KIND_NOTES[new URL(request.url).pathname]
  if (note === undefined || beOfResponse(res).be) return res
  const t = new BeTrack(request, env)
  t.fallback(note)
  return stampBe(res, t)
}

// --- the `vmd` client --------------------------------------------------------------------------------------------

/** `GET /v1/status`'s body for one tenant (specs/vm-mode.md §4.1). */
export interface VmdStatus {
  tenant: string
  state: 'hot' | 'loading' | 'error'
  current?: { pins: VmPins; scans: number; newest?: string | null; classes?: number[] } | null
  error?: string | null
}

type Known = { at: number; ttl: number; status?: VmdStatus; down?: string }
const known = new IsoMap<string, Known>('vmd-status')
const knownKey = (env: VmEnv): string => `${env.VMD_URL}|${env.VM_TENANT}`

/** Each tenant's last `POST /v1/sync` from this isolate (`vmSync`). */
const synced = new IsoMap<string, number>('vmd-sync')

/** Tests: forget every cached status, and every sync asked for. */
export const resetVmd = (): void => {
  known.clear()
  synced.clear()
}

const errText = (text: string): string => {
  try {
    const j = JSON.parse(text) as { error?: string; message?: string }
    return [j.error, j.message].filter(Boolean).join(': ') || text.slice(0, 120)
  } catch {
    return text.slice(0, 120)
  }
}

/** The bytes a reply took on the wire: what `vmd` says it sent (`x-disky-bytes`, specs/vm-mode.md §4.2: the tunnel
 *  re-chunks a large reply and drops its `content-length`), else its `content-length` (the Worker's fetch decodes a
 *  gzipped body but keeps the encoded length), when it has either. */
const wireBytes = (res: Response): number | undefined => {
  for (const h of ['x-disky-bytes', 'content-length']) {
    const n = res.headers.get(h)
    if (n !== null && /^\d+$/.test(n)) return Number(n)
  }
  return undefined
}

/** One signed call: its status, body, whether the reply's signature is the tenant key's, and its bytes on the wire. */
async function call(env: VmEnv, method: 'GET' | 'POST', path: string, body: string, timeoutMs: number): Promise<{ status: number; text: string; signed: boolean; bytes?: number }> {
  // Read before the first `await`: a call nobody awaits (`vmSync`) goes where `VMD.fetch` pointed when it was made.
  const fetchVmd = VMD.fetch
  const key = env.VM_KEY!
  const tenant = env.VM_TENANT!.trim()
  const h = await signRequest(key, tenant, method, path, body)
  const res = await fetchVmd(new Request(`${env.VMD_URL!.trim().replace(/\/+$/, '')}${path}`, {
    method,
    headers: { ...h, ...(method === 'POST' ? { 'content-type': 'application/json' } : {}) },
    ...(method === 'POST' ? { body } : {}),
    signal: AbortSignal.timeout(timeoutMs),
  }))
  const text = await res.text()
  const bytes = wireBytes(res)
  return { status: res.status, text, signed: await checkResponse(key, tenant, h['x-disky-ts'], text, res.headers.get('x-disky-sig')), ...(bytes !== undefined ? { bytes } : {}) }
}

/** The colo's copy of a hot status (the Cache API, shared by the colo's isolates), under the site's own origin: a cold
 *  isolate reads it in a few ms instead of a round trip to `vmd` (370–400 ms through the tunnel on dev.hf.oa.dev,
 *  2026-11-28, before every view, cached or not, since the view's cache key is the status's pins). Only a hot, signed
 *  status is kept, for `statusTtlMs`; a `409 pins` still corrects pins that went stale meanwhile. */
const coloKey = (env: VmEnv, origin: string): string =>
  `${origin.replace(/\/+$/, '')}/__vmd-status?u=${encodeURIComponent(knownKey(env))}`
const colo = (): Cache | undefined => (typeof caches === 'undefined' ? undefined : (caches as unknown as { default?: Cache }).default)

/** The tenant's status, cached per isolate and, with `origin` (the site's), per colo. */
export async function vmdStatus(env: VmEnv, now: number = Date.now(), origin?: string): Promise<{ status: VmdStatus } | { why: string }> {
  const k = knownKey(env)
  const c = known.get(k)
  if (c && now - c.at < c.ttl) return c.status ? { status: c.status } : { why: c.down! }
  const down = (why: string) => {
    known.set(k, { at: now, ttl: VMD.downTtlMs, down: why })
    return { why }
  }
  const cache = origin ? colo() : undefined
  if (cache) {
    const hit = await cache.match(coloKey(env, origin!)).catch(() => undefined)
    if (hit) {
      const status = (await hit.json()) as VmdStatus
      known.set(k, { at: now, ttl: VMD.statusTtlMs, status })
      return { status }
    }
  }
  try {
    const r = await call(env, 'GET', '/v1/status', '', VMD.statusTimeoutMs)
    if (r.status !== 200) return down(`vmd status ${r.status}: ${errText(r.text)}`)
    if (!r.signed) return down('vmd status: the reply\'s signature isn\'t the tenant key\'s')
    const status = JSON.parse(r.text) as VmdStatus
    known.set(k, { at: now, ttl: status.state === 'hot' ? VMD.statusTtlMs : VMD.downTtlMs, status })
    if (cache && status.state === 'hot') {
      const headers = { 'content-type': 'application/json', 'cache-control': `public, max-age=${Math.round(VMD.statusTtlMs / 1000)}` }
      await cache.put(coloKey(env, origin!), new Response(r.text, { headers })).catch(() => undefined)
    }
    return { status }
  } catch (e) {
    return down(`vmd unreachable: ${(e as Error).message ?? e}`)
  }
}

/** The pins to ask `vmd` at, when it can answer `scans` now: hot, with a pack holding them. A pack holding no scan as
 *  new as one asked also asks `vmd` for the tenant's pack sync (`vmSync`, through `waitUntil` when given); no other
 *  reason does. */
export async function vmReady(env: VmEnv, scans: readonly string[], origin?: string, waitUntil?: (p: Promise<unknown>) => void): Promise<{ pins: VmPins } | { why: string }> {
  const now = Date.now()
  const s = await vmdStatus(env, now, origin)
  if ('why' in s) return s
  const { state, current, error } = s.status
  if (state === 'loading' && !current) return { why: 'vmd is loading the tenant\'s pack' }
  if (!current) return { why: `vmd has no pack for the tenant${error ? `: ${error}` : ''}` }
  const newer = current.newest ? scans.filter(x => x > current.newest!) : []
  if (newer.length) {
    vmSync(env, newer.reduce((a, b) => (b > a ? b : a)), now, waitUntil)
    return { why: `scan ${newer[0]} is newer than vmd's pack (newest ${current.newest})` }
  }
  return { pins: current.pins }
}

/** Ask `vmd` for the tenant's pack sync now (`POST /v1/sync {scan}`, `scan` the newest asked; specs/vm-pilot.md "The
 *  box"): `vmd` records it and the box's pack sync pulls that tenant's pack at once, instead of within its 10-minute
 *  timer. At most once a `VMD.syncEveryMs` per tenant from this isolate (`vmd` records at most one a minute itself).
 *  Fire and forget: kept alive by `waitUntil` when the caller has it, else unawaited; every failure is swallowed (a
 *  `vmd` that predates the route answers `404`, and nothing changes). */
function vmSync(env: VmEnv, scan: string, now: number, waitUntil?: (p: Promise<unknown>) => void): void {
  const k = knownKey(env)
  const last = synced.get(k)
  if (last !== undefined && now - last < VMD.syncEveryMs) return
  synced.set(k, now)
  const p = call(env, 'POST', '/v1/sync', JSON.stringify({ scan }), VMD.statusTimeoutMs).then(() => undefined, () => undefined)
  waitUntil?.(p)
}

/** One view from `vmd` at `pins` (and its reply's bytes on the wire, when it says). */
export async function vmView(env: VmEnv, o: Omit<VmViewOpts, 'pins'>, pins: VmPins): Promise<{ answer: VmAnswer; bytes?: number } | { why: string }> {
  let req
  try {
    req = vmRequest({ ...o, pins, maxNodes: VMD.maxNodes, deadlineMs: VMD.deadlineMs })
  } catch (e) {
    return { why: (e as Error).message }
  }
  const r = await vmPost<VmAnswer>(env, '/v1/view', req)
  // A `vmd` built before the exact share ignores it and draws by no share at all: its answer echoes a cell without one.
  if ('answer' in r && req.cell.share && !r.answer.cell.share) return { why: VMD_NO_SHARE }
  // One built before breakdowns and owner regions ignores both: a scoped answer without the ledger, nodes without owners.
  if ('answer' in r && (req.breakdown || req.owner_regions) && r.answer.timing.brk_ms === undefined) return { why: VMD_NO_BREAKDOWN }
  // One built before the rebased rule draws a name filter's match roots' insides from the folder's depth: deep roots as
  // leaves. Its filtered answer (a view's or a diff's) carries no `q_rebased`.
  if ('answer' in r && req.q && !r.answer.q_rebased) return { why: VMD_NO_REBASE }
  return r
}

/** Why a view goes to the index reader when `vmd` answered without the exact share it was sent (a box not yet rebuilt). */
export const VMD_NO_SHARE = 'vmd predates the exact cell share (its answer names none): the box needs the current vmd'
/** …without breakdowns or owner regions (its timing has no `brk_ms`): it ignored `breakdown` and `owner_regions`. */
export const VMD_NO_BREAKDOWN = 'vmd predates breakdowns and owner regions (its answer has no brk_ms): the box needs the current vmd'
/** …a name filter's view or diff not drawn by the rebased rule (no `q_rebased`): inside a deep match root it draws less. */
export const VMD_NO_REBASE = 'vmd predates the rebased cell rule under a name filter (its answer has no q_rebased): the box needs the current vmd'
/** …a class-scoped series without its counts (no `cl_objects`): it ignored `classes`. */
export const VMD_NO_CLASS_SERIES = 'vmd predates class-scoped series (its answer has no cl_objects): the box needs the current vmd'
/** …an owner-scoped series that doesn't echo its owners: it ignored `owners` and `owner_regions`, summing every owner's. */
export const VMD_NO_OWNER_SERIES = 'vmd predates owner-scoped series (its answer echoes no owners): the box needs the current vmd'

/** A path's series from `vmd` at `pins` (`roots`: each top-level child's too; `query`: only what a name filter holds on;
 *  `paths`: a filter's match roots, summed; `classes`: in a class scope, alone or over `paths`; `owners` with the
 *  ledger's `regions`: in an owner scope, over a path, `paths` or a `query`), at `scans`; an answer naming other scans is
 *  a reason, never points at the wrong scans. */
export async function vmSeries(env: VmEnv, o: { path: string; scans: readonly string[]; roots?: boolean; query?: QueryAst; paths?: readonly string[]; classes?: ReadonlySet<string>; owners?: VmOwners; regions?: readonly VmRegion[] }, pins: VmPins): Promise<{ answer: VmSeries; bytes?: number } | { why: string }> {
  const req = vmSeriesRequest({ ...o, pins, deadlineMs: VMD.deadlineMs })
  const r = await vmPost<VmSeries>(env, '/v1/series', req)
  if ('answer' in r && r.answer.scans.join() !== o.scans.join()) return { why: 'vmd\'s series names other scans than asked' }
  // A `vmd` built before filtered series ignores `q` / `paths` and sums the path whole: its answer echoes neither. One
  // built before class-scoped series ignores `classes` (each guard on its own: a box may have either and not the other).
  if ('answer' in r && ((req.q !== undefined) !== (r.answer.q !== undefined) || (req.paths !== undefined) !== (r.answer.paths !== undefined))) return { why: VMD_NO_FILTER }
  if ('answer' in r && o.classes && !(r.answer.cl_objects && r.answer.live)) return { why: VMD_NO_CLASS_SERIES }
  if ('answer' in r && req.owners && !(r.answer.owners && r.answer.live)) return { why: VMD_NO_OWNER_SERIES }
  return r
}

/** Why a filtered series goes to the index reader when `vmd` answered without echoing its scope (a box not yet rebuilt). */
export const VMD_NO_FILTER = 'vmd predates filtered series (its answer echoes no q or paths): the box needs the current vmd'

/** A name summary's bucket totals at `days` from `vmd` (its literal's series at the root by bucket, specs/vm-mode.md
 *  §4.5), and the pack that answered; `{ why }` when `vmd` can't answer now. */
export async function vmNameTotals(env: VmEnv, key: string, days: readonly string[], origin?: string, waitUntil?: (p: Promise<unknown>) => void): Promise<{ totals: Record<string, Record<string, [bigint, bigint]>>; pins: VmPins; tenant: string; ms: number } | { why: string }> {
  const ready = await vmReady(env, days, origin, waitUntil)
  if ('why' in ready) return ready
  const r = await vmSeries(env, { path: '', scans: days, roots: true, query: { alts: [[{ kind: 'sub', text: key }]], neg: [] } }, ready.pins)
  if ('why' in r) return r
  return { totals: nameTotals(r.answer), pins: r.answer.pins, tenant: r.answer.tenant, ms: r.answer.timing.total_ms }
}

/** One signed `POST` of a request at its pins; a `409 pins` (another pack swapped in since the status was read) is
 *  asked once more at the pins `vmd` holds, which then replace the cached status's. */
/** Whether a fetch failed at its own deadline (`AbortSignal.timeout`): `TimeoutError`, or an abort that says so. */
const isTimeout = (e: unknown): boolean => {
  const err = e as { name?: string; message?: string }
  return err?.name === 'TimeoutError' || (err?.name === 'AbortError' && /timeout|timed out/i.test(err.message ?? ''))
}

async function vmPost<A>(env: VmEnv, path: '/v1/view' | '/v1/series', req0: { pins: VmPins }): Promise<{ answer: A; bytes?: number } | { why: string }> {
  let req = req0
  for (let attempt = 0; ; attempt++) {
    let r
    try {
      r = await call(env, 'POST', path, JSON.stringify(req), VMD.viewTimeoutMs)
    } catch (e) {
      // A view past its timeout is this request's, not the box's: it alone falls back (a search matching millions of
      // roots took every VM request of the isolate down with it for `downTtlMs`, 2026-11-29). Anything else is the box.
      if (isTimeout(e)) return { why: `vmd took more than ${VMD.viewTimeoutMs / 1000} s: answered by the index reader` }
      known.set(knownKey(env), { at: Date.now(), ttl: VMD.downTtlMs, down: `vmd unreachable: ${(e as Error).message ?? e}` })
      return { why: `vmd unreachable: ${(e as Error).message ?? e}` }
    }
    if (r.status === 409 && r.signed && attempt === 0) {
      const have = (JSON.parse(r.text) as { have?: VmPins | null }).have
      if (!have) return { why: 'vmd: the loaded pack\'s pins differ, and it names none' }
      const c = known.get(knownKey(env))
      if (c?.status?.current) known.set(knownKey(env), { ...c, status: { ...c.status, current: { ...c.status.current, pins: have } } })
      req = { ...req, pins: have }
      continue
    }
    if (r.status !== 200) {
      // `loading` is a state the status should say next time: forget it.
      if (r.status === 503) known.delete(knownKey(env))
      return { why: `vmd ${r.status}: ${errText(r.text)}` }
    }
    if (!r.signed) return { why: 'vmd: the reply\'s signature isn\'t the tenant key\'s' }
    return { answer: JSON.parse(r.text) as A, ...(r.bytes !== undefined ? { bytes: r.bytes } : {}) }
  }
}

/** A `vm` answer's cache key: the index reader's for the same request, plus the backend, the pack's pins and the `vm`
 *  body's version, so neither backend's answer is ever served for the other's. */
export const vmKey = (idxKey: Request, pins: VmPins): Request =>
  new Request(`${idxKey.url}&be=vm&vv=${VM_RESPONSE_V}&vp=${encodeURIComponent(`${pins.gen}/${pins.manifest}`)}`)

/** What a `vm` body says of the answer behind it (beside the route's own fields): `capped` when it was drawn under a
 *  tighter rule than the view's, to stay within `VMD.maxNodes` (its `threshold` is that rule's). */
export const vmMeta = (a: VmAnswer) => ({ tenant: a.tenant, pins: a.pins, ms: Math.round(a.timing.total_ms), ...(a.capped ? { capped: true as const } : {}) })

/** A diff's answer with each side whose total holds no byte emptied (its objects too), and the nodes left with nothing
 *  on either side dropped. */
function emptySides(a: VmAnswer): VmAnswer {
  const [za, zb] = [!a.total.bytes, !a.total.bytes_to]
  if (!za && !zb) return a
  const z = (n: VmNode): VmNode => {
    const m: VmNode = { ...n, ...(za ? { bytes: 0, objects: 0 } : {}), ...(zb ? { bytes_to: 0, objects_to: 0 } : {}) }
    const kids = n.children?.map(z).filter(c => c.bytes || c.objects || c.bytes_to || c.objects_to)
    if (kids?.length) m.children = kids
    else delete m.children
    return m
  }
  return { ...a, total: { ...a.total, ...(za ? { bytes: 0, objects: 0 } : {}), ...(zb ? { bytes_to: 0, objects_to: 0 } : {}) }, tree: z(a.tree) }
}

/** `/api/diff`'s body from a diff's answer: `diffBody`'s rows cut to `top` as the index reader's are (`capDiffRows`:
 *  the expanded skeleton, the largest changes, each expanded row's `(other)`), none for `summary=1`. A Δ map's
 *  (`cell.measure: delta`) rows are the descent's (`deltaRows`: its rounds, its stop at `top` changed leaves, the
 *  expansions it skipped; `depth` the request's cap), cut the same way. A `vm` answer reads no point lookups
 *  (`lookups: 0`): `vmd`'s tree is exact on both sides. A name filter's (`query`: `q=` and its `QueryAst`): its match
 *  roots on either side, as the index reader lists them (`vmDiffMatches`). */
export async function vmDiffBody(a0: VmAnswer, o: { from: string; to: string; path: string; top: number; summary: boolean; depth?: number; query?: { q: string; ast: QueryAst } }) {
  // A filtered side whose matches hold no byte is no side to the index reader (its read is empty, its objects uncounted);
  // neither: an empty diff.
  const a = o.query ? emptySides(a0) : a0
  const d = diffBody(a)
  const empty = !!o.query && !d.bytes_before && !d.bytes_after
  const delta = a.cell.measure === 'delta' && !o.summary ? await deltaRows(a, o) : null
  const { rows, cut }: { rows: DiffRow[]; cut: boolean } = o.summary || empty ? { rows: [], cut: false } : capDiffRows(delta?.rows ?? d.rows, o.top, d)
  return {
    prev: o.from,
    curr: o.to,
    path: o.path,
    ...(o.query ? { q: o.query.q, ...vmDiffMatches(a, o.query.ast) } : {}),
    rows,
    bytes_before: d.bytes_before,
    bytes_after: d.bytes_after,
    objects_before: d.objects_before,
    objects_after: d.objects_after,
    expansions: delta?.expansions ?? rows.filter(r => r.expanded).length,
    truncated: cut || !!delta?.skipped,
    ...(delta?.skipped ? { expansions_skipped: delta.skipped } : {}),
    threshold: empty ? 0 : Math.round(vmThreshold(a)),
    tier: 'vm',
    lookups: 0,
    lookups_capped: false,
    vm: vmMeta(a),
  }
}

/** A view answered by `vmd`: its colo / KV entry when the pack's pins have one, else `vmd`'s answer as `body` shapes it,
 *  kept under the pins it came back with. `scope`: an owner scope's selection and ledger regions (`vmRegions.ts`
 *  `vmOwnerScope`), resolved only when `vmd` is asked (the cache key already carries the ledger's head). `{ why }`:
 *  `vmd` can't answer it now; the route falls back. */
export const vmServe = (
  ctx: { env: Env; waitUntil?: (p: Promise<unknown>) => void },
  st: ReturnType<typeof serverTiming>,
  o: { scans: string[]; view: Omit<VmViewOpts, 'pins'>; idxKey: Request; body: (a: VmAnswer) => unknown | Promise<unknown>; scope?: () => Promise<Pick<VmViewOpts, 'owners' | 'regions'> | undefined> },
): Promise<Response | { why: string }> =>
  vmServeWith(ctx, st, { scans: o.scans, idxKey: o.idxKey, ask: async pins => vmView(ctx.env, { ...o.view, ...(o.scope ? await st.time('vm-scope', o.scope()) : {}) }, pins), body: o.body })

/** `vmServe` for any `vmd` call (`ask`, at the status's pins: a view, a series): the `vm` entry under `idxKey` and the
 *  pins when there is one, else `ask`'s answer as `body` shapes it (awaited), kept under the pins it came back with. */
export async function vmServeWith<A extends { pins: VmPins; timing: { pass_ms: number; total_ms: number } }>(
  ctx: { env: Env; waitUntil?: (p: Promise<unknown>) => void },
  st: ReturnType<typeof serverTiming>,
  o: { scans: readonly string[]; idxKey: Request; ask: (pins: VmPins) => Promise<{ answer: A; bytes?: number } | { why: string }>; body: (a: A) => unknown },
): Promise<Response | { why: string }> {
  const ready = await st.time('vm-status', vmReady(ctx.env, o.scans, new URL(o.idxKey.url).origin, ctx.waitUntil?.bind(ctx)))
  if ('why' in ready) return ready
  const key = vmKey(o.idxKey, ready.pins)
  const hit = await st.time('match', cacheMatch(ctx.env, key))
  if (hit) return hit
  st.mark('fixed')
  const v = await st.time('vmd', o.ask(ready.pins))
  if ('why' in v) return v
  st.trace('vmd-pass', v.answer.timing.pass_ms)
  st.trace('vmd-total', v.answer.timing.total_ms)
  // Bytes, not ms: `trace` writes any number as the entry's `dur`.
  if (v.bytes !== undefined) st.trace('vmd-bytes', v.bytes)
  return cacheStore(ctx.env, vmKey(o.idxKey, v.answer.pins), JSON.stringify(await o.body(v.answer)), { 'server-timing': st.header() }, ctx.waitUntil?.bind(ctx), true)
}
