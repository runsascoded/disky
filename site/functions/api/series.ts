/** Bytes under a path per scan — the size-over-time chart, scoped like the
 * map (specs/done/view-serving.md §1 "series.json" → this).
 *
 *   GET /api/series?path=<P>[&lens=user:<id>|user:me][&o=owned|unowned][&chunk=<i>]
 *
 * `g=<name>` (specs/bucket-groups.md, `_lib/groups.ts`): at the root, the bucket group's members' series summed per
 * scan (`groupSeries`); below the root it is ignored.
 *
 * With `OWNER_HISTORY_BATCH=1`, a lens / owner / class scoped series is read `SERIES_CHUNK` scans a request (its cost
 * model is there): no `chunk` answers the newest window and `chunks: n`; `chunk=i` (0 ≤ i < n, oldest first) the rest.
 *
 * One point per scan the index knows: P's own row in that scan's coarsest
 * tier that holds it (or the floor-free tier), scoped per row like a view's
 * root. Nothing is precomputed per prefix and nothing is floored: a path
 * below every tier falls through to the floor-free tier. Scans predating the
 * index (or the scope's variant) have no per-prefix point — but for the
 * unscoped whole-bucket series (empty path, no lens / owner / class filter)
 * a scan's `meta.json` total is as good as an index row, so those scans are
 * filled in from the snapshot dir: the chart keeps any history that never
 * got (or lost) its tiers, rather than showing a gap.
 */
import { hiddenNotFound, isHidden, restrictedGroupRefused, restrictedScopeRefused, restrictedSearchRefused, restrictionAnyStore, restrictionFor, scopeReachesHidden } from '../_lib/restrict.js'
import { baseReadScope, baseScope, type Ctx, type Identity, identify, json, requireScope, requireViewer } from '../_lib/auth.js'
import { snapshotsPrefix, traceJoins } from '../_lib/shared.js'
import { ivRefusal, ivRetry, type Lens, pathGens, withPathStore, pathScans, servedStore, storeReady } from '../_lib/index.js'
import { hasLedger, ledgerHead } from '../_lib/ledger.js'
import { classKey, ownerKey, ownerOk, type OwnerScope, parseClasses, parseOwner, QueryError, queryParam } from '../_lib/scope.js'
import { hexNote, hexQuery, liveTotal, rollupTotal, staticCompound, staticFilterStore, staticLiteral, staticTag } from '../_lib/staticFilter.js'
import { type BoolAnswer, boolPlan, compound } from '../_lib/staticBool.js'
import { indexedOnly, pathTerms, reject, rejectBody, rejectQuery, rejectScope } from '../_lib/indexedOnly.js'
import { poolLensFor, readPathHistory, readRootAgg, readRootRows } from '../_lib/view.js'
import type { FoldedLens } from '../_lib/owners.js'
import { type Hit, scanAt } from '../_lib/staticNames.js'
import { type OverTime, overTimePoint, readOverTime, readOverTimeRoots } from '../_lib/overTime.js'
import { parsePaths } from '../_lib/filter.js'
import { SERIES_CHUNK, SERIES_MAX_PATHS } from '../_lib/seriesLimits.js'
import { metaRoots, type Pt, rootPoints, type RootRow, type SeriesPoint, type SeriesTrace, wirePoint, wireTraces } from '../_lib/series.js'
import { cutoffOf, latestCutoff, memberOf, memberRequest, membersAt, namesCutoff, openUnion, unionFor } from '../_lib/union.js'
import type { UnionView } from '../_lib/stores.js'
import { scanTimes } from '../_lib/scanTimes.js'
import { carryForward } from '../../src/federatedViews.js'
import { cacheEnvTag, cacheKeyFor, cacheMatch, cacheStore, serverTiming } from '../_lib/edgeCache.js'
import { isPrimary, LENS_PRIMARY_ONLY, storeKey, withStore } from '../_lib/stores.js'
import { lensParam, ME_UNRESOLVED, resolveLens } from '../_lib/me.js'
import { isScanId, scanInstant } from '../../src/scanSlug.js'
import { atRoot, groupBlock, groupOf, groupReachesHidden, memberRequestOf, memberTraces, requestedGroup, sumPoints } from '../_lib/groups.js'
import { seriesPoints } from '../_lib/vmAdapter.js'
import { BeTrack, beOf, stampBe, vmSeries, vmSeriesWhyNot, vmServeWith } from '../_lib/vmServe.js'
import { vmOwnerScope } from '../_lib/vmRegions.js'

// The default store's snapshot dirs (`snapshots/<date>/`; other stores live in
// a named subdir that `isScanId` keeps out), and the scan-id shape they're named by.

/** Scans present as snapshot dirs but absent from the index (oldest first). */
async function unindexedScans(env: Ctx['env'], indexed: Set<string>): Promise<string[]> {
  const store = servedStore(env, [snapshotsPrefix(env)])
  const out: string[] = []
  let cursor: string | undefined
  do {
    const page = await store.list(snapshotsPrefix(env), { cursor })
    for (const e of page.entries) {
      const d = e.key.slice(snapshotsPrefix(env).length).replace(/\/$/, '')
      if (e.isDir && isScanId(d) && !indexed.has(d)) out.push(d)
    }
    cursor = page.cursor
  } while (cursor)
  return out.sort()
}

type Meta = { total_bytes?: number; total_objects?: number; buckets?: Record<string, { total_bytes: number; total_objects: number }> }

async function readMeta(env: Ctx['env'], date: string): Promise<Meta | null> {
  try {
    const { bytes } = await servedStore(env, [snapshotsPrefix(env)]).get(`${snapshotsPrefix(env)}${date}/meta.json`)
    return JSON.parse(new TextDecoder().decode(bytes)) as Meta
  } catch (e) {
    console.log(`series /: no meta.json point for ${date}: ${(e as Error).message}`)
    return null
  }
}

/** A whole-bucket point from a scan's `meta.json` (no tiers needed). */
async function metaPoint(env: Ctx['env'], date: string): Promise<{ date: string; b: number; o: number } | null> {
  const m = await readMeta(env, date)
  return m && typeof m.total_bytes === 'number' ? { date, b: m.total_bytes, o: m.total_objects ?? 0 } : null
}

type SeriesCtx = Ctx & { waitUntil?: (p: Promise<unknown>) => void }

export const onRequestGet = async (ctx0: SeriesCtx): Promise<Response> => {
  // A union view (`STORES_JSON` `union`, `_lib/union.ts`): its members' series as one step function; a deployment
  // without one never leaves `seriesOf`.
  const u = unionFor(ctx0.request, ctx0.env)
  if (u instanceof Response) return u
  if (u) return unionSeries(ctx0, u)
  // A bucket group's root (`g=`, `_lib/groups.ts`); below the root `g` is ignored.
  const g = requestedGroup(ctx0.request)
  return g !== null && atRoot(ctx0.request) ? groupSeries(ctx0, g) : seriesOf(ctx0)
}

/** The params a union root's series refuses: one store's axes (as `/api/subtree`'s root does). */
const UNION_ROOT_UNSCOPED = ['lens', 'o', 'cl', 'q', 'paths', 'g'] as const

/** A member bucket's `/api/series` body, as a group root reads it. */
type MemberSeries = { points: SeriesPoint[]; roots?: SeriesTrace[]; failed?: string[]; unindexed?: string[]; chunks?: number; lens?: string; owner?: unknown; hexRuns?: unknown }

/**
 * `/api/series?g=<name>` at the root (specs/bucket-groups.md): the group's members summed per scan. `split=roots` (the
 * unscoped root's): the store root's per-bucket traces (`split=roots`, the rows the root already reads per bucket), the
 * members' kept and summed. `paths=` (a filter's match roots, every one under a member): those, as without `g`. Else
 * each member's own series (`path=<bucket>`, no `g`; its own cache keys, its scope axes and chunk), summed per scan
 * (`sumPoints`): a member without a point at a scan adds nothing. A path-restricted link is refused a group holding a
 * hidden dir; a store's `series_scope` reads only `store=` (`summaryGate`), so never a group.
 */
async function groupSeries(ctx0: SeriesCtx, name: string): Promise<Response> {
  const ctx1 = withStore(ctx0)
  if (ctx1 instanceof Response) return ctx1
  const ctx = await withPathStore(ctx1)
  if (!ctx.env.DB) return json({ error: 'index backend not configured (DB)' }, 503)
  if (!storeReady(ctx.env)) return json({ error: 'index reader not configured' }, 503)
  const id = await summaryGate(ctx)
  if (id instanceof Response) return id
  const group = groupOf(ctx.env, name)
  if (group instanceof Response) return group
  const restriction = restrictionFor(id, ctx.env)
  if (restriction && groupReachesHidden(group, restriction)) return restrictedGroupRefused()
  const sp = new URL(ctx.request.url).searchParams
  const gate = async () => id
  const bare = new URL(ctx.request.url)
  bare.searchParams.delete('g')
  const asRoot = { ...ctx, request: new Request(bare, ctx.request) }
  const paths = parsePaths(sp.getAll('paths'))
  if (paths.length) {
    if (paths.some(p => !group.buckets.includes(p.split('/')[0]))) return json({ error: `paths outside group '${group.name}'` }, 400)
    return seriesRead(asRoot, gate)
  }
  const headers = (reads: readonly Response[], failed: boolean) => ({
    'content-type': 'application/json; charset=utf-8',
    'cache-control': failed ? 'no-store' : reads.map(r => r.headers.get('cache-control')).find(c => c === 'no-store') ?? reads[0]?.headers.get('cache-control') ?? 'no-store',
  })
  if (sp.get('split') === 'roots') {
    const r = await seriesRead(asRoot, gate)
    if (!r.ok) return r
    const body = await r.json() as MemberSeries
    const roots = memberTraces(group, body.roots ?? [])
    return stampBe(new Response(JSON.stringify({
      path: '', points: sumPoints(roots.map(t => t.points)), roots,
      ...(body.failed?.length ? { failed: body.failed } : {}),
      group: groupBlock(group),
    }), { headers: headers([r], !!body.failed?.length) }), beOf(ctx.request, ctx.env, [r]))
  }
  const reads = await Promise.all(group.buckets.map(b => seriesRead({ ...ctx, request: memberRequestOf(ctx.request, b) }, gate)))
  const bodies: MemberSeries[] = []
  for (const r of reads) {
    if (r.status === 404) continue
    if (!r.ok) return r
    bodies.push(await r.json() as MemberSeries)
  }
  const union = (k: 'failed' | 'unindexed') => [...new Set(bodies.flatMap(b => b[k] ?? []))].sort()
  const failed = union('failed')
  const unindexed = union('unindexed')
  const chunks = bodies.reduce<number | undefined>((n, b) => (b.chunks === undefined ? n : Math.max(n ?? 0, b.chunks)), undefined)
  const lead = bodies[0]
  return stampBe(new Response(JSON.stringify({
    path: '',
    ...(chunks !== undefined ? { chunks } : {}),
    ...(lead?.hexRuns ? { hexRuns: lead.hexRuns } : {}),
    ...(unindexed.length ? { unindexed } : {}),
    ...(lead?.lens ? { lens: lead.lens } : {}),
    ...(lead?.owner ? { owner: lead.owner } : {}),
    points: sumPoints(bodies.map(b => b.points)),
    ...(failed.length ? { failed } : {}),
    group: groupBlock(group),
  }), { headers: headers(reads, failed.length > 0) }), beOf(ctx.request, ctx.env, reads))
}

/**
 * `/api/series` on a union view. The root: each member's own series (its scans, its points), concurrently, as
 * one step function over the union's events (`carryForward`): at each instant any member scanned, each member
 * contributes its latest point at or before it, and nothing before its first — a point some member doesn't
 * cover yet names it (`missing`), its total partial, never a zero. `split=roots`: every member's roots, each at
 * its member's carried point. Below the root: the path's member answers (its roots at the request's cutoff —
 * `date=`/`at=`/`d=`, as `/api/subtree` takes it — else at the latest).
 */
async function unionSeries(ctx0: SeriesCtx, view: UnionView): Promise<Response> {
  const url = new URL(ctx0.request.url)
  const path = (url.searchParams.get('path') ?? '').replace(/\/+$/, '')
  if (path.includes('..') || path.startsWith('/')) return json({ error: 'bad path' }, 400)
  const un = await openUnion(ctx0, view, true)
  if (un instanceof Response) return un
  if (path !== '') {
    // The path's member at the page's cutoff when it names one (`date=`/`at=`/`d=`), else at the latest.
    const c = namesCutoff(url.searchParams) ? await cutoffOf(un, url.searchParams) : latestCutoff(un)
    if (c instanceof Response) return c
    const m = c && await memberOf(membersAt(un, c), path)
    if (!m) return json({ error: 'path not found' }, 404)
    return seriesOf({ ...ctx0, request: memberRequest(ctx0.request, m.store) })
  }
  const scoped = UNION_ROOT_UNSCOPED.filter(k => url.searchParams.get(k))
  if (scoped.length) return json({ error: `a union view's root is unscoped (${scoped.join(', ')}: drill into one store)` }, 400)
  const reads = await Promise.all(view.members.map(s => seriesOf({ ...ctx0, request: memberRequest(ctx0.request, s) })))
  const bad = reads.find(r => !r.ok)
  if (bad) return bad
  const bodies = await Promise.all(reads.map(r => r.json() as Promise<{ points: SeriesPoint[]; roots?: SeriesTrace[]; failed?: string[] }>))
  const traces = await Promise.all(bodies.map(async (body, i) => {
    const env = un.ctxs[i].env
    const times = await scanTimes(env, body.points.map(p => p.date))
    const rows = new Map<string, RootRow[]>()
    for (const t of body.roots ?? []) for (const p of t.points) {
      const r = rows.get(p.date) ?? []
      r.push({ path: t.path, b: p.bytes, o: p.objects })
      rows.set(p.date, r)
    }
    return { source: view.members[i], points: body.points.map(p => ({ at: new Date(scanInstant(p.date, times)).toISOString(), value: { ...p, rows: rows.get(p.date) ?? [] } })) }
  }))
  const steps = carryForward(traces)
  const split = url.searchParams.get('split') === 'roots'
  const byDate = new Map<string, RootRow[]>()
  const points = steps.map(({ at, values }) => {
    // The step's scan id: the one a member observed at this instant (the first, in member order).
    const date = values.find((v, i) => v && traces[i].points.some(p => p.at === at && p.value === v))!.date
    const missing = view.members.filter((_, i) => !values[i])
    if (split) byDate.set(date, values.flatMap(v => v?.rows ?? []))
    return wirePoint({ date, b: values.reduce((n, v) => n + (v?.bytes ?? 0), 0), o: values.reduce((n, v) => n + (v?.objects ?? 0), 0), ...(missing.length ? { missing } : {}) })
  })
  const failed = bodies.flatMap(b => b.failed ?? []).sort()
  const body = JSON.stringify({
    path, points,
    ...(split ? { roots: wireTraces(rootPoints(byDate)) } : {}),
    ...(failed.length ? { failed } : {}),
    union: { view: view.key, sources: view.members.map((store, i) => ({ store, from: bodies[i].points[0]?.date ?? null })) },
  })
  return stampBe(new Response(body, { headers: {
    'content-type': 'application/json; charset=utf-8',
    'cache-control': failed.length ? 'no-store' : reads.map(r => r.headers.get('cache-control')).find(c => c === 'no-store') ?? reads[0]?.headers.get('cache-control') ?? 'no-store',
  } }), beOf(ctx0.request, ctx0.env, reads))
}

async function seriesOf(ctx0: SeriesCtx): Promise<Response> {
  // `store=<key>`: a secondary store's env overlay (none = the primary, as is).
  const ctx1 = withStore(ctx0)
  if (ctx1 instanceof Response) return ctx1
  return seriesRead(await withPathStore(ctx1), summaryGate)
}

/** The only params a store's `series_scope` reads with: the store's root, unscoped (`STORES_JSON` `series_scope`). */
const SUMMARY_PARAMS = new Set(['store'])

/** `requireViewer`, and where it refuses a store's extra `scope`: its `series_scope` admits the store's root-level
 * series alone. The caller must be a signed-in identity (a session or grant, never public or anonymous) holding the
 * deployment's viewer scope (or its read tier) and the series scope, with no path restriction on any store, asking
 * for nothing but `store=` (no `path`, `paths`, `lens`, `o`, `cl`, `q`, `split`, `chunk`, …). */
export async function summaryGate(ctx: SeriesCtx): Promise<Identity | Response> {
  const refused = await requireViewer(ctx)
  const scope = ctx.env.STORE_SERIES_SCOPE
  if (!(refused instanceof Response) || refused.status !== 403 || !scope) return refused
  if ([...new URL(ctx.request.url).searchParams.keys()].some(k => !SUMMARY_PARAMS.has(k))) return refused
  const id = await identify(ctx)
  const has = (sc: string) => !!id && (id.scopes.includes(sc) || id.scopes.includes('*'))
  return id && id.via !== 'public' && !restrictionAnyStore(id) && (has(baseScope(ctx.env)) || has(baseReadScope(ctx.env))) && has(scope) ? id : refused
}

/** The series for `ctx` as `seriesOf` overlays it (its store's env, `withPathStore`'s path store). `gate` answers
 * the caller: an identity (its path restriction, its `user:me`), or a refusal. The size-over-time card
 * (`og/series.ts`) passes none (`null`): its own credential (an `og=` token, a share grant) or the deployment's
 * anonymous policy admitted it, and without an identity nothing is restricted and `user:me` doesn't resolve. */
export async function seriesRead(ctx: SeriesCtx, gate: (ctx: SeriesCtx) => Promise<Identity | null | Response>): Promise<Response> {
  // Which backend answered (`_lib/vmServe.ts`, specs/vm-pilot.md step 4): a `vm` session's series from `vmd` where it
  // can answer, else the index reader's, saying why.
  const be = new BeTrack(ctx.request, ctx.env)
  return stampBe(await seriesAt(ctx, gate, be), be)
}

async function seriesAt(ctx: SeriesCtx, gate: (ctx: SeriesCtx) => Promise<Identity | null | Response>, be: BeTrack): Promise<Response> {
  const { env, request } = ctx
  if (!env.DB) return json({ error: 'index backend not configured (DB)' }, 503)
  if (!storeReady(env)) return json({ error: 'index reader not configured' }, 503)
  const st = serverTiming()
  traceJoins(ctx.env, st.trace)
  const gated = await st.time('auth', gate(ctx))
  if (gated instanceof Response) return gated
  const url = new URL(request.url)
  const path = (url.searchParams.get('path') ?? '').replace(/\/+$/, '')
  if (path.includes('..') || path.startsWith('/')) return json({ error: 'bad path' }, 400)
  // `paths=` (specs/filter-views.md §4): the filter's match roots — the point
  // is the sum of one root read per scan. Bounded like a view's region reads.
  const paths = parsePaths(url.searchParams.getAll('paths'))
  if (paths.some(p => p.includes('..') || p.startsWith('/'))) return json({ error: 'bad paths' }, 400)
  if (paths.length > SERIES_MAX_PATHS) return json({ error: `too many paths (max ${SERIES_MAX_PATHS})` }, 400)
  // A path-restricted link (`_lib/restrict.ts`): hidden paths are absent.
  const restriction = restrictionFor(gated, env)
  if (restriction && [path, ...paths].some(p => isHidden(p, restriction))) return hiddenNotFound()
  const lensRaw = url.searchParams.get('lens')
  const owner = parseOwner(url.searchParams.get('o'))
  const classes = parseClasses(url.searchParams.get('cl'))
  // An owner, class or lens scope at or above a hidden dir: `/api/subtree`'s refusal.
  if (restriction && (lensRaw || owner || classes) && [path, ...paths].some(p => scopeReachesHidden(p, restriction))) return restrictedScopeRefused()
  let lens: Lens | undefined
  if (lensRaw) {
    if (env.STORE_KEY) return json({ error: LENS_PRIMARY_ONLY }, 400)
    const m = /^user:(.+)$/.exec(lensRaw)
    if (!m) return json({ error: 'bad lens (want user:<id>)' }, 400)
    // `user:me` → the caller's id: the shared cache key and the body carry the id.
    const resolved = await resolveLens(env, gated, { key: m[1] })
    if (!resolved) return json({ error: ME_UNRESOLVED }, 400)
    lens = resolved
  }
  const lensTag = lensParam(lens)
  // `q=` (`qs=`): the map's filter. A single literal on a scan of the static name index's generation is
  // answered from it — Σ that scan's own match roots under `path` (`staticFilter.ts`); other scans and
  // other queries take `paths=`, the current scan's match roots, as before. A view root the query
  // matches is matched whole: its plain series.
  let qp: ReturnType<typeof queryParam>
  try {
    qp = queryParam(url.searchParams, env.QUERY_SYNTAX, indexedOnly(env))
  } catch (e) {
    // Indexed-only: a form it refuses is refused as such (`a b` is "one term", not "too short").
    const r = e instanceof QueryError && indexedOnly(env) ? rejectQuery(url.searchParams.get('q'), pathTerms(env)) : null
    if (r) return new Response(rejectBody(r), { status: 400, headers: { 'content-type': 'application/json' } })
    if (e instanceof QueryError) return json({ error: `bad query: ${e.message}` }, 400)
    throw e
  }
  // An indexed-only deployment: what the static index answers, no user lens or class scope (`_lib/indexedOnly.ts`).
  // A path-restricted link: a name filter's points sum every match, hidden ones too (`/api/subtree`'s refusal).
  if (restriction && qp.query) return restrictedSearchRefused()
  const strict = !!qp.query && indexedOnly(env)
  const refused = strict ? rejectQuery(url.searchParams.get('q'), pathTerms(env)) ?? rejectScope(!!(lens || classes)) : null
  if (refused) return new Response(rejectBody(refused), { status: 400, headers: { 'content-type': 'application/json' } })
  // The static index's hex-run rule: substrings match where they `occur` under it, static or not (`hexRuns.ts`).
  const hx = await hexQuery(env, qp.query)
  qp.query = hx.query
  const query = qp.query && !qp.query(path) ? qp.query : undefined
  if (qp.query && !query) paths.length = 0
  // A compound query (`a b`, `a|b`, `a -b`, `-b`; `staticBool.ts`): Σ each scan's match roots less its excluded
  // paths from the static answer — or, where the view root is the one match root (exclusions alone, an AND-group
  // its path holds), the root's own point less what it excludes.
  const bplan = qp.query && !lens && !classes ? boolPlan(qp.query.ast, pathTerms(env)) : null
  const sfs = (query || compound(bplan)) && !lens && !classes ? staticFilterStore(env) : null
  const skey = sfs && query ? staticLiteral(query.ast, pathTerms(env)) : null
  /** The query the response is keyed and answered by: a compound one the view root matches still subtracts its exclusions. */
  const keyed = query ?? (sfs && compound(bplan) && bplan.neg.length ? qp.query! : undefined)
  // `split=roots` (specs/done/root-geneses.md §1): the unscoped store root only —
  // one trace per depth-1 row (bucket) beside the total.
  const split = url.searchParams.get('split')
  if (split && split !== 'roots') return json({ error: 'bad split (want roots)' }, 400)
  if (split && (path || paths.length || lens || owner || classes || query)) return json({ error: 'split=roots is for the unscoped store root only' }, 400)

  // Every scan with a synced floor-free index, oldest first.
  const rows = await st.time('scans', pathScans(env, true))
  const scans = rows.results.map(r => r.date)
  // A scoped series a request at a time. Windows are aligned from the oldest scan, so a new scan changes only the newest.
  const chunked = env.OWNER_HISTORY_BATCH === '1' && !!(lens || owner || classes) && !split && !paths.length && !keyed
  const nChunks = Math.max(1, Math.ceil(scans.length / SERIES_CHUNK))
  const chunkRaw = chunked ? url.searchParams.get('chunk') : null
  const chunk = chunkRaw == null ? nChunks - 1 : /^\d+$/.test(chunkRaw) ? Number(chunkRaw) : -1
  if (chunk < 0 || chunk >= nChunks) return json({ error: `bad chunk (want 0..${nChunks - 1})` }, 400)
  const dates = chunked ? scans.slice(chunk * SERIES_CHUNK, (chunk + 1) * SERIES_CHUNK) : scans
  // A user lens or an owner pool applies the live assignments, so its key carries the ledger head.
  const head = (lens || owner) && await hasLedger(env) ? await ledgerHead(env) : 0
  // Unscoped whole-bucket series only: scans without tiers still have a total in meta.json.
  const extra = path === '' && !paths.length && !query && !lens && !owner && !classes ? await st.time('unindexed', unindexedScans(env, new Set(dates))) : []
  // Two-tier cache (colo + KV, `_lib/edgeCache.ts`), keyed by every input
  // including the scan list and the ledger head, so an entry is immutable and
  // a new scan is a new key. This used to `cache.put` a `private` response
  // straight into the Workers Cache API, which refuses those (413) — so every
  // chart load re-read one point per scan (≈8 rounds of D1 + range reads for
  // a 94-scan history, 5–20 s) while the diff beside it was a cache hit.
  const g = await st.time('gens', pathGens(env, dates))
  const cacheKey = cacheKeyFor('series', cacheEnvTag(env, request), `${encodeURIComponent(path)}?P=${encodeURIComponent(paths.join(','))}&l=${lensTag}&o=${owner ? ownerKey(owner) : ''}&cl=${classKey(classes)}&s=${split ?? ''}&qs=${keyed ? qp.syntax : ''}&q=${encodeURIComponent(keyed ? url.searchParams.get('q') ?? '' : '')}&st=${staticTag(env, keyed)}&d=${dates.join(',')}&x=${extra.join(',')}&head=${head}&g=${g}&ch=${!chunked ? '' : chunkRaw ?? `n${nChunks}`}`, storeKey(env))
  /** The body over the scans' points (and, `split`, each scan's depth-1 rows), whichever backend read them: the
   *  tier-less scans' (`extra`) filled in from their `meta.json`, every point in scan order. A single-bucket store's
   *  tier-less history belongs to its sole root: the earliest indexed scan having exactly one root says which. */
  const bodyOf = async (points: Pt[], rootsByDate: Map<string, RootRow[]>, unindexed: string[], failed: string[]) => {
    const first = [...rootsByDate.keys()].sort()[0]
    const soleRoot = first && rootsByDate.get(first)!.length === 1 ? rootsByDate.get(first)![0].path : null
    for (let i = 0; i < extra.length; i += 12) {
      const got = await Promise.all(extra.slice(i, i + 12).map(async d => {
        if (!split) return metaPoint(env, d)
        const m = await readMeta(env, d)
        if (!m || typeof m.total_bytes !== 'number') return null
        const roots = metaRoots(m, soleRoot)
        if (roots.length) rootsByDate.set(d, roots)
        return { date: d, b: m.total_bytes, o: m.total_objects ?? 0 }
      }))
      for (const g of got) if (g) points.push(g)
    }
    points.sort((a, b) => a.date.localeCompare(b.date))
    return { path, ...(chunked && chunkRaw == null ? { chunks: nChunks } : {}), ...(qp.query ? hexNote(hx.hexRuns, qp.query.ast) : {}), ...(unindexed.length ? { unindexed: unindexed.sort() } : {}), ...(paths.length ? { paths } : {}), ...(lens ? { lens: lensTag } : {}), ...(owner ? { owner } : {}), points: points.map(wirePoint), ...(split ? { roots: wireTraces(rootPoints(rootsByDate)) } : {}), ...(failed.length ? { failed: failed.sort() } : {}) }
  }

  // A `vm` session: `vmd` sums a path's series over its pack (the store root's per bucket, `split=roots`), under the name
  // filter the response is keyed by (`keyed`: each scan's own matches, as the static name index answers it) or for a
  // filter's match roots (`paths=`), in a class scope (`cl=`), an owner scope (`lens=`, `o=`: with the live ledger's
  // regions, as the index reader folds the ledger into every scan's point), both or none, kept under this key (which
  // carries the ledger's head) plus the backend and the pack's pins; a scope it doesn't take, or `vmd` unable to answer
  // (down, loading, a scan its pack lacks), falls through to the index reader, and the response says why.
  if (be.pin === 'vm') {
    const not = vmSeriesWhyNot({ primary: isPrimary(env), store: storeKey(env), tenant: env.VM_TENANT, restricted: !!restriction, query: qp.query, lens, owner, classes, filtered: !!keyed, paths: paths.length > 0 })
    if (not?.outside) be.outside(not.why)
    else if (not) be.fallback(not.why)
    else {
      // A class scope or a lens sums the filter's match roots (`paths=`) as the index reader does (it reads neither from
      // the static name index), never each scan's own matches.
      const byQuery = !!keyed && !classes && !lens
      const ask = { path, scans: dates, roots: !!split, ...(byQuery ? { query: keyed.ast } : paths.length ? { paths } : {}), ...(classes ? { classes } : {}) }
      // The ledger's regions: under the folder for a path's or a name filter's, everywhere for a filter's match roots.
      const scoped = async () => (lens || owner ? await vmOwnerScope(env, { path: byQuery || !paths.length ? path : '', lens: lens?.key, owner }) : undefined)
      const r = await vmServeWith(ctx, st, {
        scans: dates,
        idxKey: cacheKey,
        ask: async pins => {
          const os = await scoped()
          return vmSeries(env, { ...ask, ...(os ? { owners: os.owners, regions: os.regions } : {}) }, pins)
        },
        body: a => {
          const got = seriesPoints(a, !!split, byQuery, !!lens)
          return bodyOf(got.points, got.roots, [], [])
        },
      })
      if (r instanceof Response) {
        be.vm()
        return r
      }
      be.fallback(r.why)
    }
  }
  const hit = await st.time('cache', cacheMatch(env, cacheKey))
  if (hit) return hit

  // Fast path (specs/done/obs-axis-indexing.md Phase 1): a path's series (or a
  // filter's, one line per match root) reads the cross-scan over-time index —
  // ⌈scans/K⌉ pruned reads per root — instead of one point read per scan.
  // Read only on a cache miss (it used to precede the check: ~1.2 s per hit).
  // `point()` below takes any scan the groups cover from here (absent there =
  // absent, the groups are floor-free); only the unsealed tip falls through to
  // the per-scan read. Lens / owner / class scopes aren't in the index; `split`
  // reads every root's line (`readOverTimeRoots`). Any line unreadable → all per-scan.
  // The static filter's match roots under `path`, or its rollup there (a heavy literal under a heavy
  // directory: the per-child running totals give every scan's total). Null: not a static literal, declined,
  // or a rollup under an owner pool (rollups carry no owners).
  const found = skey ? await st.time('static', sfs!.source.hits(skey, path)) : null
  const shits = found?.rollup && owner ? null : found
  const bgot = sfs && !skey && keyed && compound(bplan) ? await st.time('static', staticCompound(sfs, bplan, path, [])) : null
  const sbool: BoolAnswer | null = bgot && 'answer' in bgot ? bgot.answer : null
  // The scans it is exact on: the drilldown's are its base generation's, less the dir-only ones (a v1 source
  // lists no files, so a name's total there reads ~0 — a gap, not a point).
  const sscans = shits || sbool ? new Set((shits ?? sbool)!.scans ?? await sfs!.scans()) : null
  if (sscans) for (const d of await sfs!.dirOnly?.() ?? []) sscans.delete(d)
  // An anchored term with no anchors build is `anchor-not-indexed`, indexed-only or not; else, indexed-only, no
  // answer is `scan-not-indexed` (never the client's roots read per scan).
  const unanchored = query && skey && !found && sfs!.source.why?.(skey) === 'anchor-not-indexed'
  // A heavy literal's rollup under an owner pool (rollups carry no owners): `owner-too-common`.
  const ownerless = !!(found?.rollup && owner)
  if (unanchored || (keyed && strict && !shits && !sbool)) return new Response(rejectBody(bgot && 'reject' in bgot ? bgot.reject : reject(unanchored ? 'anchor-not-indexed' : ownerless ? 'owner-too-common' : 'scan-not-indexed')), { status: 400, headers: { 'content-type': 'application/json' } })
  if (query && !shits && !sbool && !paths.length) return json({ error: 'a filtered series needs its match roots (paths=)' }, 400)
  /** The scans a static answer doesn't cover: gaps in the series, named (indexed-only or not). */
  const unindexed: string[] = []
  const indexable = !split && !lens && !owner && !classes && !shits && !(sbool && !sbool.whole)
  const lines = indexable ? await st.time('overtime', Promise.all((paths.length ? paths : [path]).map(p => readOverTime(env, p)))) : []
  const ot: OverTime[] | null = lines.length && lines.every(Boolean) ? lines as OverTime[] : null
  // `split=roots`: every root's line from the over-time groups (one read a group), the scans they cover answered there,
  // the unsealed tip per scan.
  const rootLines = split ? await st.time('overtime', readOverTimeRoots(env)) : null
  let ownerHistory: Awaited<ReturnType<typeof readPathHistory>> = null
  if (chunked && !classes && (owner && !lens || lens && !path)) {
    try {
      ownerHistory = await st.time('owner-history', ivRetry(() => readPathHistory(env, dates, path, { lens, owner })))
      st.trace('owner-history-points', ownerHistory?.size ?? 0, 'count')
    } catch (e) {
      const why = (e as Error).message
      st.trace('owner-history-fallback', 0, why)
      console.log(`owner history: canonical fallback: ${why}`)
    }
  }

  const points: { date: string; b: number; o: number }[] = []
  /** Scans whose point errored (not ones the path is absent from): named in the body, which isn't cached. */
  const failed: string[] = []
  // split=roots: each scan's depth-1 rows (the total is their sum), and for
  // tier-less scans whatever meta.json says about its roots.
  const rootsByDate = new Map<string, RootRow[]>()
  // One scan's point; a D1 hiccup ("internal error") gets one more try, and
  // anything else unreadable is a missing point, not a failed chart — logged,
  // since a silently absent point looks like a gap in the data.
  const point = async (date: string, tries = 2): Promise<{ date: string; b: number; o: number } | null> => {
    try {
      if (shits && sscans!.has(date)) {
        const t = shits.rollup ? rollupTotal(shits.rollup, date) : owner ? pooledTotal(shits.hits, date, owner, await poolLensFor(env, date, owner)) : liveTotal(shits.hits, date)
        return { date, b: t.b, o: t.o }
      }
      if (sbool && sscans!.has(date)) {
        if (sbool.none) return { date, b: 0, o: 0 }
        const pl = owner ? await poolLensFor(env, date, owner) : null
        const tot = (hits: Hit[]) => owner ? pooledTotal(hits, date, owner, pl) : liveTotal(hits, date)
        const r = tot(sbool.roots), e = tot(sbool.excl)
        if (!sbool.whole) return { date, b: r.b - e.b, o: r.o - e.o }
        const covered = ot ? overTimePoint(ot, date) : undefined
        const all = covered !== undefined ? covered : await ivRetry(() => readRootAgg(env, { date, path, lens, owner, classes }))
        return all ? { date, b: all.b - e.b, o: all.o - e.o } : null
      }
      // A scan the static answer doesn't cover: a gap, named — never the current scan's match roots read on
      // it (another scan's roots, or a rollup's few) nor a zero.
      if (shits || sbool) { unindexed.push(date); return null }
      if (ownerHistory?.has(date)) {
        const value = ownerHistory.get(date)
        return value ? { date, ...value } : null
      }
      const covered = ot ? overTimePoint(ot, date) : undefined
      if (covered !== undefined) return covered && { date, ...covered }
      if (split && rootLines && [...rootLines.values()].some(l => l.covered.has(date))) {
        const rows = [...rootLines].flatMap(([p, l]) => { const pt = l.points.get(date); return pt ? [{ path: p, ...pt }] : [] })
        if (!rows.length) return null
        rootsByDate.set(date, rows)
        return { date, b: rows.reduce((n, r) => n + r.b, 0), o: rows.reduce((n, r) => n + r.o, 0) }
      }
      if (split) {
        const rows = await ivRetry(() => readRootRows(env, date))
        if (!rows) return null
        rootsByDate.set(date, rows)
        return { date, b: rows.reduce((n, r) => n + r.b, 0), o: rows.reduce((n, r) => n + r.o, 0) }
      }
      if (paths.length) {
        // Σ over the match roots; a root absent from a scan contributes 0.
        const parts = await Promise.all(paths.map(p => ivRetry(() => readRootAgg(env, { date, path: p, lens, owner, classes }))))
        const b = parts.reduce((n, a) => n + (a?.b ?? 0), 0)
        const o = parts.reduce((n, a) => n + (a?.o ?? 0), 0)
        return parts.some(Boolean) ? { date, b, o } : null
      }
      const a = await ivRetry(() => readRootAgg(env, { date, path, lens, owner, classes }))
      return a ? { date, ...a } : null
    } catch (e) {
      // A scan a broken interval-store run cut out: the whole series is refused (503 + `Retry-After`), not drawn
      // without the point.
      if (ivRefusal(e)) throw e
      const msg = (e as Error).message
      if (tries > 1 && /internal error/i.test(msg)) return point(date, tries - 1)
      console.log(`series ${path || '/'} ${lensTag || owner || ''}: no point for ${date}: ${msg}`)
      failed.push(date)
      return null
    }
  }
  // Scans are independent reads (each a few D1 round trips and one range
  // GET); a dozen at a time keeps a 40-scan history to ~4 rounds.
  try {
    for (let i = 0; i < dates.length; i += 12) {
      const got = await st.time('points', Promise.all(dates.slice(i, i + 12).map(d => point(d))))
      for (const g of got) if (g) points.push(g)
    }
  } catch (e) {
    const r = ivRefusal(e)
    if (r) return r
    throw e
  }
  const body = JSON.stringify(await bodyOf(points, rootsByDate, unindexed, failed))
  // A series missing points to errors is served (gaps beat no chart) but never cached: the next request retries them.
  if (failed.length) return new Response(body, { headers: { 'content-type': 'application/json', 'cache-control': 'no-store', 'server-timing': st.header() } })
  return cacheStore(env, cacheKey, body, { 'server-timing': st.header() }, ctx.waitUntil?.bind(ctx))
}

/** An owner pool's bytes and objects over static hits on `date` — the filtered view's numbers (`view.ts` `poolAgg` per
 *  match root): per path (a root, or an excluded path: none nests in another) its live slices' total and in-pool part,
 *  folded through the ledger's assignments since the scan (`pl`; null: none, the in-pool slices alone). */
export function pooledTotal(hits: Hit[], date: string, owner: OwnerScope, pl: FoldedLens | null): { b: number; o: number } {
  if (!pl) { const t = liveTotal(hits, date, u => ownerOk(u, owner)); return { b: t.b, o: t.o } }
  const D = scanAt(date)
  const per = new Map<string, [number, number, number, number]>()
  for (const h of hits) {
    if (!(h.vf <= D && D < h.vt)) continue
    const size = Number(h.size), n = Number(h.n)
    let t = per.get(h.path)
    if (!t) per.set(h.path, (t = [0, 0, 0, 0]))
    t[0] += size; t[1] += n
    if (ownerOk(h.usr === '' ? null : h.usr, owner)) { t[2] += size; t[3] += n }
  }
  let b = 0, o = 0
  for (const [p, [ab, ao, mb, mo]] of per) {
    b += Math.max(0, pl.value(p, ab, mb))
    o += Math.max(0, Math.round(pl.o.value(p, ao, mo)))
  }
  return { b, o }
}
