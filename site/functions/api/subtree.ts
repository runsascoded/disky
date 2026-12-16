/** Pixel-budget subtree of any path, served from the index tiers
 * (specs/done/view-serving.md; the folding lives in `_lib/view.ts`).
 *
 *   GET /api/subtree?date=<scan>&path=<P>&w=<px>&h=<px>[&minArea=<px²>]
 *                    [&lens=user:<id>|user:me][&o=owned|unowned][&q=<name filter>][&g=<bucket group>]
 *
 * `g=<name>` (specs/bucket-groups.md, `_lib/groups.ts`): at the root, the store's root restricted to that bucket
 * group's members (`groupSubtree`); below the root it is ignored.
 *
 * The page's scope axes (specs/done/view-serving.md §2) are applied server-side:
 * the owner axis (`lens` for a user, `o` for the pools), the name filter
 * (`q`). Responses are immutable per (date, path, w₁₂₈, h₁₂₈, minArea,
 * atten, scope) plus the ledger head under a user lens — and cached in the
 * edge cache accordingly. w/h arrive quantized-up to 128px so resizes mostly
 * re-hit the cache.
 */
import { filterJson, hiddenNotFound, isHidden, restrictedGroupRefused, restrictedScopeRefused, restrictedSearchRefused, restrictionFor, restrictSubtree, scopeReachesHidden } from '../_lib/restrict.js'
import { type Env, type Identity, presentsCredentials, requireViewer } from '../_lib/auth.js'
import { asOfScans, intervalsOn, ivRefusal, ivRetry, pathGens, withPathStore, storeReady, type Lens } from '../_lib/index.js'
import { withChildAges } from '../_lib/childAges.js'
import { hasLedger, ledgerHead } from '../_lib/ledger.js'
import { parseOwner, queryParam, QueryError, classKey, parseClasses } from '../_lib/scope.js'
import { extrasFor, hasExtras } from '../_lib/extras.js'
import { ATTEN_DEFAULT, buildView, FILTER_VIEW_V, LensUnavailable, MIN_AREA_DEFAULT, NotFound, QUANT, readRootAgg, readRootRows, scopedTag, type ViewNode } from '../_lib/view.js'
import { hexNote, hexQuery, indexedGate, staticTag } from '../_lib/staticFilter.js'
import { FilterRejected, indexedOnly, pathTerms, rejectBody, rejectQuery, rejectScope } from '../_lib/indexedOnly.js'
import { cacheEnvTag, cacheKeyFor, cacheMatch, cacheStore, cutReason, isPartial, keepFor, memberTimings, serverTiming, UPGRADE_DETAIL_GROUPS, UPGRADE_DETAILS_MS, UPGRADE_PHASE2_MS, UPGRADE_SEARCH_LIMITS, upgradePartial } from '../_lib/edgeCache.js'
import type { SearchLimits } from '../_lib/search.js'
import { LENS_PRIMARY_ONLY, storeKey, withStore } from '../_lib/stores.js'
import { lensParam, ME_UNRESOLVED, resolveLens } from '../_lib/me.js'
import { isScanId } from '../../src/scanSlug.js'
import { indexedScan, noScan, scanArg } from '../_lib/scanArg.js'
import { ahead, loadScopes, traceJoins } from '../_lib/shared.js'
import { type FilteredRoot, filteredVector, type Member, memberOf, memberRequest, type Refusal, refusalOf, refusalResponse, type Resolved, resolveUnion, UnionOverlap, unionFiltered, unionFilterFields, unionFor, unionRoot, vectorOf } from '../_lib/union.js'
import { atRoot, groupBlock, groupOf, groupReachesHidden, groupRoot, memberRequestOf, requestedGroup } from '../_lib/groups.js'
import { filterThreshold } from '../_lib/filter.js'
import { isPrimary, type UnionView } from '../_lib/stores.js'
import { BeTrack, beOf, stampBe, vmMeta, vmServe, vmWhyNot } from '../_lib/vmServe.js'
import { carriesOwners, hydrateProvenance, subtreeBody } from '../_lib/vmAdapter.js'
import { vmOwnerScope } from '../_lib/vmRegions.js'


type SubtreeCtx = { request: Request; env: Env; waitUntil?: (p: Promise<unknown>) => void }

export const onRequestGet = (ctx0: SubtreeCtx): Promise<Response> => {
  // A union view (`STORES_JSON` `union`, `_lib/union.ts`): its members' roots side by side; a deployment
  // without one never leaves `subtree`.
  const u = unionFor(ctx0.request, ctx0.env)
  if (u instanceof Response) return Promise.resolve(u)
  if (u) return unionSubtree(ctx0, u)
  // A bucket group's root (`g=`, `_lib/groups.ts`); below the root `g` is ignored.
  const g = requestedGroup(ctx0.request)
  return g !== null && atRoot(ctx0.request) ? groupSubtree(ctx0, g) : subtree(ctx0, true)
}

/** Fill the edge cache for a subtree URL without a caller identity: what a
 * share card's unfurl does so the clickthrough's first paint is warm
 * (`og/serve.ts`). The response never leaves the Worker. */
export const warmSubtree = (env: Env, url: string, waitUntil?: (p: Promise<unknown>) => void): Promise<Response> =>
  subtree({ request: new Request(url), env, waitUntil }, false)

/** A union member's read (`unionSubtree`): the identity its gate already resolved, and the union root's
 * common byte threshold (one fleet-wide budget, never each member's own). */
interface MemberRead {
  id: Identity | null
  threshold?: number
}

/** One store's subtree (`subtreeOf`), saying which backend answered it: the session's pin (`?be=`, the `disky_be`
 *  cookie) picks `vmd` or the index reader, and a `vm` session's request `vmd` can't answer falls back, saying why
 *  (`_lib/vmServe.ts`, specs/vm-pilot.md step 4). */
async function subtree(ctx0: SubtreeCtx, gate: boolean, member?: MemberRead): Promise<Response> {
  const be = new BeTrack(ctx0.request, ctx0.env)
  return stampBe(await subtreeOf(ctx0, gate, be, member), be)
}

async function subtreeOf(ctx0: SubtreeCtx, gate: boolean, be: BeTrack, member?: MemberRead): Promise<Response> {
  const st = serverTiming()
  // `store=<key>`: a secondary store's env overlay (none = the primary, as is).
  const ctx1 = withStore(ctx0)
  if (ctx1 instanceof Response) return ctx1
  const ctx = await withPathStore(ctx1)
  traceJoins(ctx.env, st.trace)
  if (!storeReady(ctx.env)) {
    return new Response('subtree API not configured (missing index store creds)', { status: 503 })
  }
  const url = new URL(ctx.request.url)
  const date0 = url.searchParams.get('date') ?? ''
  const path = (url.searchParams.get('path') ?? '').replace(/\/+$/, '')
  const w = Math.ceil((Number(url.searchParams.get('w')) || 1280) / QUANT) * QUANT
  const h = Math.ceil((Number(url.searchParams.get('h')) || 800) / QUANT) * QUANT
  const minArea = Number(url.searchParams.get('minArea')) || MIN_AREA_DEFAULT
  const atten = Number(url.searchParams.get('atten')) || ATTEN_DEFAULT
  if (!isScanId(date0) && !url.searchParams.has('d')) return new Response('bad date', { status: 400 })
  if (path.includes('..') || path.startsWith('/')) return new Response('bad path', { status: 400 })

  // Optional lens: `lens=user:<id>` — a treemap of that user's bytes, read
  // from the by-user sort. `user:me` resolves to the caller below, once the
  // gate has identified them.
  const lensRaw = url.searchParams.get('lens')
  let lens: Lens | undefined
  if (lensRaw) {
    if (ctx.env.STORE_KEY) return new Response(LENS_PRIMARY_ONLY, { status: 400 })
    const m = /^user:(.+)$/.exec(lensRaw)
    if (!m) return new Response('bad lens (want user:<id>)', { status: 400 })
    lens = { key: m[1] }
  }

  const rawOwner = url.searchParams.get('o')
  const owner = parseOwner(rawOwner)
  const by = url.searchParams.get('by') ?? undefined
  // `depth=N`: cap the read N levels below the root (see ViewOpts.maxDepth).
  const depth = Number(url.searchParams.get('depth')) || undefined
  const classes = parseClasses(url.searchParams.get('cl'))
  const qRaw = url.searchParams.get('q') ?? ''
  const full = url.searchParams.get('full') === '1'
  // `q=` in `qs=`'s syntax: a parse error (or an unknown syntax) is a 400
  // whose text the filter box shows under itself.
  let qp: ReturnType<typeof queryParam>
  try {
    qp = queryParam(url.searchParams, ctx.env.QUERY_SYNTAX, indexedOnly(ctx.env))
  } catch (e) {
    // Indexed-only: a form it refuses is refused as such (`a b` is "one term", not "too short").
    const r = e instanceof QueryError && indexedOnly(ctx.env) ? rejectQuery(url.searchParams.get('q'), pathTerms(ctx.env)) : null
    if (r) return new Response(rejectBody(r), { status: 400, headers: { 'content-type': 'application/json' } })
    if (e instanceof QueryError) return new Response(`bad query: ${e.message}`, { status: 400 })
    throw e
  }
  const query = qp.query
  // An indexed-only deployment: what the static index answers, no user lens or class scope (`_lib/indexedOnly.ts`), before auth or any read.
  const refused = query && indexedOnly(ctx.env) ? rejectQuery(qRaw, pathTerms(ctx.env)) ?? rejectScope(!!(lens || classes)) : null
  if (refused) return new Response(rejectBody(refused), { status: 400, headers: { 'content-type': 'application/json' } })

  // Data is gated (store-specific scope), like /data/*. The gate runs beside what the answer needs whoever asks
  // (`shared.ahead`: started now for a request that may pass it, used only once it has).
  const gating = gate && !member
  const gated = gating ? st.time('auth', requireViewer(ctx as never)) : Promise.resolve(member?.id ?? null)
  gated.catch(() => {})
  await loadScopes()
  const early = ahead(ctx.env, !gating || await presentsCredentials(ctx as never))
  try {
    return await subtreeGated(ctx, st, early, gated, { date0, path, w, h, minArea, atten, lens, rawOwner, owner, by, depth, classes, qRaw, full, qp, query, member, be })
  } finally {
    early.done()
  }
}

/** `subtree` past its parameters: the gate, the scan's checks, the cache lookup and the build. */
async function subtreeGated(
  ctx: SubtreeCtx,
  st: ReturnType<typeof serverTiming>,
  early: ReturnType<typeof ahead>,
  gated: Promise<Identity | null | Response>,
  o: { date0: string; path: string; w: number; h: number; minArea: number; atten: number; lens?: Lens; rawOwner: string | null; owner: ReturnType<typeof parseOwner>; by?: string; depth?: number; classes: ReturnType<typeof parseClasses>; qRaw: string; full: boolean; qp: ReturnType<typeof queryParam>; query: ReturnType<typeof queryParam>['query']; member?: MemberRead; be: BeTrack },
): Promise<Response> {
  const { path, w, h, minArea, atten, rawOwner, owner, by, depth, classes, qRaw, full, qp, member, be } = o
  let { lens, query } = o
  let date = o.date0
  const url = new URL(ctx.request.url)
  // The scan (a `d=<slug>` resolved; a miss is the `Response` answered once the gate passes), and its pre-steps that
  // don't depend on who asks: the cache key's extras flag and generation, and whether it is indexed.
  const dated = early.later(async (): Promise<string | Response> => (url.searchParams.has('date') ? date : scanArg(ctx.env, url.searchParams)))
  // Each pre-step timed on its own (`pre-x`, `pre-gens`, `pre-scan`), beside `pre`: what a cold isolate pays first.
  const preFacts = (d: string): Promise<[boolean, string, string | null]> =>
    Promise.all([st.time('pre-x', hasExtras(ctx.env, d)), st.time('pre-gens', pathGens(ctx.env, [d])), st.time('pre-scan', indexedScan(ctx.env, d, true))])
  const facts = early.later(async () => {
    const d = await dated()
    return d instanceof Response ? null : preFacts(d)
  })
  const keyOf = (date: string, head: number, xtra: boolean, g: string, lensTag: string) => cacheKeyFor('subtree', cacheEnvTag(ctx.env, ctx.request),
    `${date}/${encodeURIComponent(path)}?w=${w}&h=${h}&a=${minArea}&t=${atten}&l=${lensTag}` +
      `&o=${rawOwner ?? ''}&b=${by ?? ''}&D=${depth ?? ''}&cl=${classKey(classes)}&x=${xtra ? 1 : 0}&F=${query && !full ? 0 : 1}&qs=${query ? qp.syntax : ''}&q=${encodeURIComponent(query ? qRaw : '')}&head=${head}&g=${g}&st=${staticTag(ctx.env, query)}${query ? `&fv=${FILTER_VIEW_V}` : ''}` +
      // A scoped read's answer version, where the view is one (absent otherwise, so no other key moves).
      scopedTag(ctx.env, { lens, owner, classes, by, query }) +
      // The root's answer carries the deployment's `ROOT_LABEL` (kept in the key: dropping it would flush prod's root entries).
      (path === '' ? `&rl=${encodeURIComponent(ctx.env.ROOT_LABEL ?? '')}` : '') +
      // A union root's member read: the union's threshold (absent otherwise, so no other key moves).
      (member?.threshold !== undefined ? `&T=${member.threshold}` : ''),
    storeKey(ctx.env),
  )
  // Unscoped and unfiltered (the map's views): the key is the gate's to none of (no lens, ledger head or name rule),
  // so its lookup starts beside the gate too. A `vm` session's first lookup is `vmd`'s key's, after the gate.
  const plain = !lens && !owner && !query && be.pin !== 'vm'
  const looked = plain ? early.later(async () => {
    const f = await facts()
    const d = await dated()
    if (!f || d instanceof Response || !f[2]) return null
    const key = keyOf(d, 0, f[0], f[1], lensParam(undefined))
    return { key, hit: await st.time('match', cacheMatch(ctx.env, key)) }
  }) : null

  const g0 = await gated
  if (g0 instanceof Response) return g0
  early.commit()
  const id: Identity | null = g0
  // A path-restricted link (`_lib/restrict.ts`): a hidden path is absent,
  // and every body (cached or fresh) is filtered on the way out.
  const restriction = restrictionFor(id, ctx.env)
  if (restriction && isHidden(path, restriction)) return hiddenNotFound()
  // A name filter's tree sums every match, hidden ones too, and a sum can't be filtered on the way out: answered, it
  // would let the link probe a hidden dir's contents by name.
  if (restriction && query) return restrictedSearchRefused()
  // An owner, class or lens scope at or above a hidden dir: its sums break down what's hidden, the same way.
  if (restriction && (lens || owner || classes) && scopeReachesHidden(path, restriction)) return restrictedScopeRefused()
  const out = (res: Response | Promise<Response>) =>
    restriction ? Promise.resolve(res).then(r => filterJson(r, (b: Parameters<typeof restrictSubtree>[0]) => restrictSubtree(b, restriction))) : res

  // A user lens or an owner pool folds the live ledger (assignments repaint
  // attribution, or move bytes in or out of a pool): its cache key carries the head.
  // Everything from here touches D1 or the store, so it all sits under one
  // guard: a D1 stall ("internal error") used to escape from the pre-steps
  // as Cloudflare's raw "Worker threw exception" page (2026-09-28); now it is
  // a 503 the client can retry, with the message the ledger head gave.
  try {
    // `me` → the caller's id, so the cache key (shared across viewers) and the
    // body carry the id, never the literal `me`.
    const resolved = await resolveLens(ctx.env, id, lens)
    if (resolved === null) return new Response(ME_UNRESOLVED, { status: 400 })
    lens = resolved
    const lensTag = lensParam(lens)
    // A `d=<slug>` resolves first (the latest indexed scan it names); an exact
    // `date` is checked alongside the other pre-steps. A miss is a 404, never
    // another scan.
    if (!url.searchParams.has('date')) {
      const scan = await dated()
      if (scan instanceof Response) return scan
      date = scan
    }
    // The static index's hex-run rule: substrings match where they `occur` under it, static or not (`hexRuns.ts`).
    const hx = await hexQuery(ctx.env, query)
    query = hx.query
    const facts1 = (): Promise<[boolean, string, string | null]> => facts().then(f => f ?? preFacts(date))
    const [head, [xtra, g, indexed]] = await st.time('pre', Promise.all([(lens || owner) && await hasLedger(ctx.env) ? ledgerHead(ctx.env) : Promise.resolve(0), facts1()]))
    if (!indexed) return noScan('date', date)
    const cacheKey = keyOf(date, head, xtra, g, lensTag)
    // A `vm` session: `vmd` answers what it can (its cache key is this one's plus the backend and the pack's pins);
    // anything else, or `vmd` down or loading, falls through to the index reader, and the response says why.
    if (be.pin === 'vm') {
      const not = vmWhyNot({ primary: isPrimary(ctx.env), store: storeKey(ctx.env), tenant: ctx.env.VM_TENANT, query, lens, owner, by, restricted: !!restriction })
      if (not?.outside) be.outside(not.why)
      else if (not) be.fallback(not.why)
      else {
        const ast = query?.ast
        const r = await vmServe(ctx, st, {
          scans: [date],
          view: { date, path, w, h, minArea, atten, maxDepth: depth, classes, ...(ast ? { query: ast } : {}), ...(member?.threshold !== undefined ? { floorBytes: member.threshold } : {}) },
          // A lens or an owner pool: its selection and the live ledger's regions under the view (`vmRegions.ts`).
          ...(lens || owner ? { scope: () => vmOwnerScope(ctx.env, { path, lens: lens?.key, owner, by }) } : {}),
          idxKey: cacheKey,
          body: async a => {
            const b = { ...subtreeBody(a, { date, w, h, minArea, atten, rootLabel: ctx.env.ROOT_LABEL ?? 'all buckets', ...(ast ? { query: { q: qRaw, ast } } : {}) }), ...(lens ? { lens: lensTag } : {}), ...(owner ? { owner } : {}), vm: vmMeta(a) }
            // The top owner's provenance on each node that carries owners (`vmd`'s breakdowns), from the scan's
            // attribution as the index reader reads it (`buildView`: `extrasFor` over the scan, the view's subtree and its
            // ancestors).
            if (xtra && carriesOwners(b.tree)) {
              const ex = await st.time('extras', extrasFor(asOfScans(ctx.env, [date]), date, path))
              if (ex) hydrateProvenance(b.tree, path, ex)
            }
            return b
          },
        })
        if (r instanceof Response) {
          be.vm()
          return r
        }
        be.fallback(r.why)
      }
    }
    // …and a scan the static index covers for this literal (else `scan-not-indexed`, not a path-store scan).
    if (query && indexedOnly(ctx.env)) {
      const r = await st.time('indexed', indexedGate(ctx.env, query.ast, path, [date], { firstPaint: !full }))
      if (r) return new Response(rejectBody(r), { status: 400, headers: { 'content-type': 'application/json' } })
    }
    // The worker's answer: the view's JSON and what to keep of it — `phase2Ms` (a background full run's) over
    // the viewer-facing default.
    const render = async (o: { phase2Ms?: number; detailsWait?: number; detailGroups?: number; searchLimits?: SearchLimits; trace?: typeof st.trace } = {}) => {
      // A broken interval-store run is cut out and the view read again: a scan before it answers, its own scans are a
      // 503 + `Retry-After` (`ivRefusal`), never read per-scan.
      const view = await ivRetry(() => buildView(ctx.env, { date, path, w, h, minArea, atten, lens, owner, by, maxDepth: depth, query, classes, firstPaint: !!query && !full, trace: o.trace, ...(o.phase2Ms ? { phase2Ms: o.phase2Ms } : {}), ...(o.detailsWait ? { detailsWait: o.detailsWait } : {}), ...(o.detailGroups ? { detailGroups: o.detailGroups } : {}), ...(o.searchLimits ? { searchLimits: o.searchLimits } : {}), ...(member?.threshold !== undefined ? { threshold: member.threshold } : {}) }))
      // Cut by a time budget (phase 2's, the search's or the roots' details'): kept briefly, upgraded at the edge, re-asked (`budgetCut`).
      const keep = keepFor(view)
      const body = JSON.stringify({
        date,
        path,
        w,
        h,
        minArea,
        atten,
        tier: view.tier,
        index: view.index,
        ...(lens ? { lens: lensTag } : {}),
        threshold: Math.round(view.threshold),
        nodes: view.nodes,
        truncated: view.truncated,
        ...(owner ? { owner } : {}),
        ...(query ? { q: qRaw, ...hexNote(hx.hexRuns, query.ast), matches: view.matches ?? [], matched: view.matched ?? [], ...(view.matchCount ? { matchCount: view.matchCount } : {}), ...(view.matchesCapped ? { matchesCapped: true } : {}), ...(view.rollup ? { rollup: view.rollup } : {}), ...(view.excluded ? { excluded: view.excluded } : {}), ...(view.firstPaint ? { firstPaint: true } : {}), ...(view.interiors ? { interiors: view.interiors } : {}), partial: view.partial, partialReason: view.partialReason, approximate: view.approximate, approximateReason: view.approximateReason, ...(view.dirsOnly ? { dirsOnly: true } : {}) } : {}),
        ...(keep !== true ? { budgetCut: true } : {}),
        tree: intervalsOn(ctx.env) && !lens && !owner && !classes && !query ? await withChildAges(ctx.env, date, path, view.tree) : view.tree,
      })
      return { body, keep, cut: cutReason(view) }
    }
    // A partial answer (phase 2 cut by its time budget) schedules the full one in the background, which
    // replaces it in the colo cache (`upgradePartial`): on the miss that produced it, and on a partial hit.
    const upgrade = (res: Response): Response => {
      res.headers.set('x-cache-upgrade', upgradePartial(ctx.env, cacheKey, trace => render({ phase2Ms: UPGRADE_PHASE2_MS, detailsWait: UPGRADE_DETAILS_MS, detailGroups: UPGRADE_DETAIL_GROUPS, searchLimits: UPGRADE_SEARCH_LIMITS, trace }), ctx.waitUntil?.bind(ctx)))
      return res
    }
    const early1 = looked && await looked()
    const hit = early1 && early1.key.url === cacheKey.url ? early1.hit : await st.time('match', cacheMatch(ctx.env, cacheKey))
    if (hit) return out(isPartial(hit) ? upgrade(hit) : hit)

    st.mark('fixed')
    const { body, keep } = await render({ trace: st.trace })
    // A phase 2 cut short by its time budget: kept briefly (`keepFor`), so a retry or a second viewer isn't
    // another full recompute; its totals and match counts are exact, only the drawn interiors partial.
    const res = await cacheStore(ctx.env, cacheKey, body, { 'server-timing': st.header() }, ctx.waitUntil?.bind(ctx), keep)
    return out(keep === true ? res : upgrade(res))
  } catch (e) {
    const refused = ivRefusal(e)
    if (refused) return refused
    if (e instanceof NotFound) return new Response('path not found', { status: 404 })
    if (e instanceof FilterRejected) return new Response(rejectBody(e.reject), { status: 400, headers: { 'content-type': 'application/json' } })
    // 409 (not 500): a lens index missing for this scan is deterministic —
    // the client falls back instead of retrying forever.
    if (e instanceof LensUnavailable) return new Response('lens index not available for this scan', { status: 409 })
    const msg = String((e as Error).message ?? e)
    if (/^(query|lookup) too wide/.test(msg)) return new Response(msg, { status: 413 })
    if (/D1_ERROR|internal error/i.test(msg)) return new Response(`index backend unavailable, retry: ${msg}`, { status: 503, headers: { 'retry-after': '5' } })
    return new Response(`subtree failed: ${msg}`, { status: 500 })
  }
}

/** A member bucket's `/api/subtree` body, as a group root reads it. */
type MemberBody = Omit<FilteredRoot, 'tree'> & { tree: ViewNode; tier: string; index: string; nodes: number; truncated: boolean; budgetCut?: true; lens?: string; owner?: unknown }

/**
 * `/api/subtree?g=<name>` at the root (specs/bucket-groups.md): the store's root restricted to the group's buckets, a
 * synthetic root labelled by the group with its members as children (`groupRoot`). Composed from each member's own
 * read (`path=<bucket>`, no `g`; its own cache keys), as a union root is from its members': first each member's one
 * level (`depth=1`, the same request a drill into it makes) or, under a name filter, its filtered read — whose totals
 * give the group's one byte threshold — then, past a `depth=1` request, each member drawn under that threshold
 * (`&T=`, attenuated one level: a bucket's children are the group root's grandchildren). A member a scope leaves
 * empty is absent (as a bucket is from a scoped root), and so is one the scan doesn't hold. The scope axes (`lens`,
 * `o`, `cl`, `q`) pass to each member. A path-restricted link is refused a group holding a hidden dir.
 */
async function groupSubtree(ctx0: SubtreeCtx, name: string): Promise<Response> {
  const ctx1 = withStore(ctx0)
  if (ctx1 instanceof Response) return ctx1
  const ctx = await withPathStore(ctx1)
  if (!storeReady(ctx.env)) return new Response('subtree API not configured (missing index store creds)', { status: 503 })
  const sp = new URL(ctx.request.url).searchParams
  if (!isScanId(sp.get('date') ?? '') && !sp.has('d')) return new Response('bad date', { status: 400 })
  const id = await requireViewer(ctx as never)
  if (id instanceof Response) return id
  const group = groupOf(ctx.env, name)
  if (group instanceof Response) return group
  const restriction = restrictionFor(id, ctx.env)
  if (restriction && groupReachesHidden(group, restriction)) return restrictedGroupRefused()
  try {
    const date = await scanArg(ctx.env, sp)
    if (date instanceof Response) return date
    const w = Math.ceil((Number(sp.get('w')) || 1280) / QUANT) * QUANT
    const h = Math.ceil((Number(sp.get('h')) || 800) / QUANT) * QUANT
    const minArea = Number(sp.get('minArea')) || MIN_AREA_DEFAULT
    const atten = Number(sp.get('atten')) || ATTEN_DEFAULT
    const depth = Number(sp.get('depth')) || undefined
    const q = (sp.get('q') ?? '').trim() ? sp.get('q')! : ''
    const scoped = !!(q || sp.get('lens') || parseOwner(sp.get('o')) || parseClasses(sp.get('cl')))
    const ask = (bucket: string, set: Record<string, string>, drop: string[], threshold?: number) =>
      subtree({ ...ctx0, request: memberRequestOf(ctx0.request, bucket, { date, ...set }, ['d', ...drop]) }, true, { id, ...(threshold === undefined ? {} : { threshold }) })
    /** Each member's answer (null: the scan doesn't hold it); a failure is the group's. */
    const read = async (buckets: readonly string[], one: (b: string) => Promise<Response>): Promise<{ bodies: (MemberBody | null)[]; reads: Response[] } | Response> => {
      const reads = await Promise.all(buckets.map(one))
      const bodies: (MemberBody | null)[] = []
      for (const r of reads) {
        if (r.status === 404) { bodies.push(null); continue }
        if (!r.ok) return r
        bodies.push(await r.json() as MemberBody)
      }
      return { bodies, reads }
    }
    const first = await read(group.buckets, b => ask(b, q ? {} : { depth: '1' }, []))
    if (first instanceof Response) return first
    const held = group.buckets.flatMap((bucket, i) => (first.bodies[i] ? [{ bucket, body: first.bodies[i]! }] : []))
    const threshold = (held.reduce((n, m) => n + m.body.tree.bytes, 0) * minArea) / (w * h)
    const drawn = held.filter(m => !scoped || m.body.tree.bytes > 0)
    let members = drawn
    let reads = first.reads
    let names: readonly string[] = group.buckets
    if (depth !== 1) {
      // Each member under the group's threshold; `depth=N` is N − 1 levels below a bucket.
      const below: Record<string, string> = depth && depth > 1 ? { depth: String(depth - 1) } : {}
      const second = await read(drawn.map(m => m.bucket), b => ask(b, below, depth ? [] : ['depth'], threshold * atten))
      if (second instanceof Response) return second
      members = drawn.flatMap((m, i) => (second.bodies[i] ? [{ bucket: m.bucket, body: second.bodies[i]! }] : []))
      reads = second.reads
      names = drawn.map(m => m.bucket)
    }
    // A `depth=1` answer is the members alone (each a drillable branch, its children not sent).
    const kids = members.map(({ bucket, body }) => {
      const { children: _c, folded: _f, ...node } = body.tree
      return depth === 1 ? { ...node, name: bucket } : { ...body.tree, name: bucket }
    })
    const bs = members.map(m => m.body)
    const lead = held[0]?.body
    return stampBe(new Response(JSON.stringify({
      date, path: '', w, h, minArea, atten,
      tier: bs[0]?.tier ?? lead?.tier ?? 'none', index: bs[0]?.index ?? lead?.index ?? 'none',
      ...(lead?.lens ? { lens: lead.lens } : {}),
      threshold: Math.round(threshold),
      nodes: bs.reduce((n, b) => n + b.nodes, 0),
      truncated: bs.some(b => b.truncated),
      ...(lead?.owner ? { owner: lead.owner } : {}),
      ...(q ? { q, ...unionFilterFields(members.map(m => ({ store: m.bucket, body: m.body })), []) } : {}),
      ...(bs.some(b => b.budgetCut) ? { budgetCut: true } : {}),
      group: groupBlock(group),
      tree: groupRoot(group.label, kids),
    }), { headers: unionHeaders(reads, names) }), beOf(ctx0.request, ctx0.env, reads))
  } catch (e) {
    const refused = ivRefusal(e)
    if (refused) return refused
    const msg = String((e as Error).message ?? e)
    if (/D1_ERROR|internal error/i.test(msg)) return new Response(`index backend unavailable, retry: ${msg}`, { status: 503, headers: { 'retry-after': '5' } })
    return new Response(`subtree failed: ${msg}`, { status: 500 })
  }
}

/** The params a union root refuses: each is one store's axis (the ledger's lens and pools, storage classes), not
 *  yet composed across members. A drill below the root takes them (its member answers). The name filter (`q`) is
 *  composed: `unionFilteredRoot`. */
const UNION_ROOT_UNSCOPED = ['lens', 'o', 'by', 'cl', 'g'] as const

/** A union answer's headers: as private as its members' answers; a member's uncacheable one (a budget-cut
 *  partial) makes it so. */
const unionHeaders = (reads: readonly Response[], names: readonly string[]): Record<string, string> => {
  const timing = memberTimings(reads.map((res, i) => ({ name: names[i], res })))
  return {
    'content-type': 'application/json; charset=utf-8',
    'cache-control': reads.map(r => r.headers.get('cache-control')).find(c => c === 'no-store') ?? reads[0]?.headers.get('cache-control') ?? 'no-store',
    'x-cache': reads.map(r => r.headers.get('x-cache') ?? '-').join(','),
    // each member's own entries (`<member>.<name>`): a `vm` member's `vmd-*` survive the composite
    ...(timing.length ? { 'server-timing': timing.join(', ') } : {}),
  }
}

type FilteredBody = FilteredRoot & { tier: string; index: string; nodes: number; truncated: boolean; budgetCut?: true }

/**
 * A union root's name filter (`q=`): each ready member answers it for its own roots at its resolved scan through
 * its own read path — its own static name index (`STORES_JSON` `vars.STATIC_GEN`) and cache keys; a member without
 * one refuses for its mount (`scan-not-indexed`), never a walk or another store's index. Read twice when more than
 * one member matches: first each under its own budget (its matched total), then those under the union's one
 * threshold from the members' matched totals (`filterThreshold`, `&T=` in their keys). Merged by `unionFiltered`;
 * a refusing member names itself in the `union` vector and `partialReason`. Every member refusing: the first
 * refusal, as its member gave it.
 */
async function unionFilteredRoot(ctx0: SubtreeCtx, view: UnionView, resolved: Resolved, id: Identity | null, o: { w: number; h: number; minArea: number; atten: number; q: string }): Promise<Response> {
  const ready = resolved.members.filter(m => m.date !== null)
  const ask = (m: Member, threshold?: number) =>
    subtree({ ...ctx0, request: memberRequest(ctx0.request, m.store, { date: m.date! }, ['d']) }, true, { id, ...(threshold === undefined ? {} : { threshold }) })
  const reads = await Promise.all(ready.map(m => ask(m)))
  const refused: Refusal[] = []
  const bodies = new Map<number, FilteredBody>()
  for (const [i, r] of reads.entries()) {
    if (r.ok) { bodies.set(i, await r.json() as FilteredBody); continue }
    const x = await refusalOf(ready[i].store, r)
    if (!x) return r
    refused.push(x)
  }
  if (!bodies.size && refused.length) return refusalResponse(refused[0])
  const threshold = filterThreshold([...bodies.values()].reduce((n, b) => n + b.tree.bytes, 0), o.w, o.h, o.minArea)
  const drawn = [...bodies.keys()].filter(i => bodies.get(i)!.tree.bytes > 0)
  if (drawn.length > 1) {
    const again = await Promise.all(drawn.map(i => ask(ready[i], threshold)))
    const bad = again.find(r => !r.ok)
    if (bad) return bad
    for (const [k, i] of drawn.entries()) { reads[i] = again[k]; bodies.set(i, await again[k].json() as FilteredBody) }
  }
  const answered = [...bodies.keys()].sort((a, b) => a - b)
  const parts = answered.map(i => ({ store: ready[i].store, date: ready[i].date!, body: bodies.get(i)! }))
  const { tree, ...fields } = unionFiltered(view, ctx0.env.ROOT_LABEL ?? 'all buckets', parts, refused)
  const bs = parts.map(p => p.body)
  return stampBe(new Response(JSON.stringify({
    date: resolved.date, path: '', w: o.w, h: o.h, minArea: o.minArea, atten: o.atten,
    tier: bs[0]?.tier ?? 'none', index: bs[0]?.index ?? 'none',
    threshold: Math.round(threshold),
    nodes: bs.reduce((n, x) => n + x.nodes, 0),
    truncated: bs.some(x => x.truncated),
    union: filteredVector(resolved, refused),
    q: o.q,
    ...fields,
    ...(bs.some(x => x.budgetCut) ? { budgetCut: true } : {}),
    tree,
  }), { headers: unionHeaders(answered.map(i => reads[i]), answered.map(i => ready[i].store)) }), beOf(ctx0.request, ctx0.env, answered.map(i => reads[i])))
}

/**
 * `/api/subtree` on a union view (`_lib/union.ts`). The root: every member's root read concurrently at its
 * resolved scan, under one byte threshold from the union's total (the pixel budget is the union's, not each
 * member's), merged — each member's top-level nodes tagged with their store (`src`) and scan (`at`), the
 * members' `(other)`s summed into one, the union's `ROOT_LABEL` at the top, and the resolved vector (`union`)
 * beside it. Below the root: the path's member answers, through its own read path at its resolved scan.
 */
async function unionSubtree(ctx0: SubtreeCtx, view: UnionView): Promise<Response> {
  const url = new URL(ctx0.request.url)
  const path = (url.searchParams.get('path') ?? '').replace(/\/+$/, '')
  if (path.includes('..') || path.startsWith('/')) return new Response('bad path', { status: 400 })
  try {
    const got = await resolveUnion(ctx0, view, true)
    if (got instanceof Response) return got
    const { resolved, id } = got
    if (path !== '') {
      const m = await memberOf(resolved, path)
      if (!m) return new Response('path not found', { status: 404 })
      return subtree({ ...ctx0, request: memberRequest(ctx0.request, m.store, { date: m.date! }, ['d']) }, true, { id })
    }
    const scoped = UNION_ROOT_UNSCOPED.filter(k => url.searchParams.get(k))
    if (scoped.length) return new Response(`a union view's root is unscoped (${scoped.join(', ')}: drill into one store)`, { status: 400 })
    const w = Math.ceil((Number(url.searchParams.get('w')) || 1280) / QUANT) * QUANT
    const h = Math.ceil((Number(url.searchParams.get('h')) || 800) / QUANT) * QUANT
    const minArea = Number(url.searchParams.get('minArea')) || MIN_AREA_DEFAULT
    const atten = Number(url.searchParams.get('atten')) || ATTEN_DEFAULT
    const q = url.searchParams.get('q') ?? ''
    if (q.trim()) return await unionFilteredRoot(ctx0, view, resolved, id, { w, h, minArea, atten, q })
    const ready = resolved.members.filter(m => m.date !== null)
    // Each member's root total (the union's threshold) and its every root (the table lists them all: `unionRoot`).
    const [roots, rows] = await Promise.all([
      Promise.all(ready.map(m => ivRetry(() => readRootAgg(m.ctx.env, { date: m.date!, path: '' })))),
      Promise.all(ready.map(m => ivRetry(() => readRootRows(m.ctx.env, m.date!)))),
    ])
    const total = roots.reduce((n, r) => n + (r?.b ?? 0), 0)
    const threshold = (total * minArea) / (w * h)
    const reads = await Promise.all(ready.map(m => subtree({ ...ctx0, request: memberRequest(ctx0.request, m.store, { date: m.date! }, ['d']) }, true, { id, threshold })))
    const bad = reads.find(r => !r.ok)
    if (bad) return bad
    type Body = { tier: string; index: string; nodes: number; truncated: boolean; budgetCut?: true; tree: ViewNode }
    const bodies = await Promise.all(reads.map(r => r.json() as Promise<Body>))
    const tree = unionRoot(view, ctx0.env.ROOT_LABEL ?? 'all buckets', bodies.map((b, i) => ({ store: ready[i].store, date: ready[i].date!, tree: b.tree, roots: rows[i] })))
    return stampBe(new Response(JSON.stringify({
      date: resolved.date, path, w, h, minArea, atten,
      tier: bodies[0]?.tier ?? 'none', index: bodies[0]?.index ?? 'none',
      threshold: Math.round(threshold),
      nodes: bodies.reduce((n, x) => n + x.nodes, 0),
      truncated: bodies.some(x => x.truncated),
      union: vectorOf(resolved),
      ...(bodies.some(x => x.budgetCut) ? { budgetCut: true } : {}),
      tree,
    }), { headers: unionHeaders(reads, ready.map(m => m.store)) }), beOf(ctx0.request, ctx0.env, reads))
  } catch (e) {
    const refused = ivRefusal(e)
    if (refused) return refused
    const msg = String((e as Error).message ?? e)
    if (e instanceof UnionOverlap) return new Response(msg, { status: 500 })
    if (/D1_ERROR|internal error/i.test(msg)) return new Response(`index backend unavailable, retry: ${msg}`, { status: 503, headers: { 'retry-after': '5' } })
    return new Response(`subtree failed: ${msg}`, { status: 500 })
  }
}
