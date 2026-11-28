/** Two-tier cache for the auth-gated, per-scan-immutable JSON endpoints
 * (`/api/subtree`, `/api/diff`): the colo cache (Workers Cache API) in front
 * of a global KV tier.
 *
 * The client copy is `private` (browsers may keep it; shared proxies must
 * not — the data is behind sign-in). But the Workers Cache API refuses to
 * store a response whose Cache-Control says not to share it: `cache.put`
 * reports that as a 413, which the endpoints never checked, so every diff and
 * subtree was recomputed for every viewer (a repeated 7-day root diff took
 * 21 s, 2026-09-15). The stored copy therefore carries `public, s-maxage`;
 * a hit is rewritten back to `private` on the way out. The scope gate
 * (`requireScope`) runs before `match`, so a hit still only reaches an
 * authorized viewer.
 *
 * The colo cache is per data-center, so the daily job's warm-up
 * (`dt-cloud warm-cache`, run in us-central1) would reach one colo; KV is
 * global, so a warmed key is a hit for the first viewer anywhere. A KV hit
 * back-fills the colo cache. Values are small JSON (≤ ~350 KB); keys are the
 * SHA-256 of the cache key URL (KV keys are capped at 512 bytes). */

import { isPreviewHost } from './previewHost.js'
import { PRIMARY_STORE } from './stores.js'
import { SEARCH_LIMITS, type SearchLimits } from './search.js'
import { colo, isolatePut, IsoMap, IsoSet, type Trace } from './shared.js'
import { currentMeter } from './usage.js'

const TTL = 86400
const KV_TTL = 30 * 86400
// The browser's copy is short-lived: the answer for a (scan pair, path) is
// immutable per scan, but a deploy that changes a reader rule is not, and a
// day-long `max-age` had the page (and every probe from it) replaying the
// pre-deploy diff while every other window was fresh (2026-09-17). The edge
// tiers keep the long TTL behind the versioned key.
const PRIVATE = 'private, max-age=300'
/** A partial answer's browser copy: none. Its full one replaces it at the edge within seconds (`upgradePartial`),
 *  and the next ask — the client's re-ask while `budgetCut`, or a reload — must reach the edge to get it: a
 *  browser copy (it was `max-age=<ttl>`, 120 s) served the cut answer again, instantly, on every reload. */
const PARTIAL_CLIENT = 'no-store'
const JSON_HDR = { 'content-type': 'application/json; charset=utf-8' }

export interface CacheEnv { CACHE_KV?: KVNamespace; CACHE_NS?: string; PROD_HOST?: string; PAGES_SUBDOMAIN?: string }

// Bumped whenever a cached endpoint's answer for the same inputs changes
// (a reader rule, a diff walk rule): a stale entry lives a day in the colo
// cache and a month in KV, and neither knows a deploy happened. 2026-09-17:
// one-sided diff nodes expand. 3 (2026-10-07): owner pools fold the live
// ledger, objects included (a preview of the bytes-only fold wrote pool
// answers with unconserved object counts into KV). 4: pool and user-lens
// object counts exact from the manifest's per-user objects (`uo`). 5 (2026-10-14): a
// node's `d` is its newest write, not the byte-weighted mean. 6 (2026-10-16): an mtime of 0
// (a listing's unknown) gives no `d` (it read as 1970-01-01). 7 (2026-10-21): a node with a `d` carries `t`, that
// newest write's instant (epoch seconds). 8 (2026-11-01): a diff cut to `top` keeps every expanded row's (and the root's)
// `(other)` (`capDiffRows`: its totals less its drawn children); entries cached before it dropped cut leaves (hf: a cut
// root child missing from `open-athena/models`'s answer, served from KV after the fix deployed).
// 9 (2026-11-01): a union root's `(other)` is each changed member's totals less its drawn depth-1 rows (r2: a member
// that drew nothing at the union's threshold was missing from the root, its Δ in no row).
// 10 (2026-11-02): a view whose children are all under its threshold is one `(other)` (a flat folder of many small
// objects answered an empty tree, and the map drew nothing).
// 11 (2026-11-06): a thresholded path-first read keeps no ended version (a rewritten object drew at the sum of its two
// versions, a removed one could return), and a slice read for totals holds every slice of a path clearing its floor.
// 12 (2026-11-12): map nodes carry descriptive keys (`name kind bytes objects mtime last_read owners class_bytes
// children folded matched provenance store scan`; no `d`), specs/descriptive-field-names.md §3a. 13: diff rows and
// totals (`path depth kind status bytes_before bytes_after objects_before objects_after expanded lookup`) and level
// answers (§3b–c). 14: match lists (`matched` `{ path, bytes, objects }`, `matchCount` `{ count, bytes, objects }`), series
// points, cover items and roots, name matches (§3d).
export const CACHE_V = '14'

/** The deployment environment a response-cache key belongs to: `''` is prod's (keys exactly as before the
 * tag existed — no one-time flush), anything else a separate keyspace. A Pages preview (the dev stack)
 * binds the same `CACHE_KV` namespace as its prod and shares its zone's colo cache, so without the tag an
 * answer computed by dev's reader (new code, dev-only flags) was served on prod for up
 * to 30 days. `CACHE_NS`, when set, is the tag (`""` = prod's keys); else the request host, except
 * `PROD_HOST` itself — prod declares `PROD_HOST`, its preview env doesn't inherit `[vars]`, and a request to
 * the dev host (or a `*.pages.dev` alias) is never at the prod host. A preview host (`isPreviewHost`: a PR's
 * `pr-N`, the `dev` alias, a deployment hash) is always its own host, before `CACHE_NS`: it shares the dev stack's
 * environment (and so its `CACHE_NS`) but runs a PR's code, whose answers must never reach dev's keys, nor dev's it.
 * Every computed answer's cache key carries this tag; only immutable store bytes (`index-blob`, `index-footer`, the
 * static name index's) and per-origin, per-build keys (the OG cards) don't (`cacheKeys.test.ts`). */
export function cacheEnvTag(env: CacheEnv, request: Request): string {
  const host = new URL(request.url).host
  if (isPreviewHost(env, request)) return host
  if (env.CACHE_NS != null) return env.CACHE_NS
  return host === env.PROD_HOST ? '' : host
}

/** The cache key for `parts` of endpoint `kind`, in deployment environment `tag` (`cacheEnvTag`). A
 * non-prod tag adds a `~<tag>/` segment, which the KV key (a hash of the URL) inherits. A secondary store's
 * keys gain an `@<store>/` segment (specs/done/multi-store.md), so the same path in two stores can't collide;
 * the primary's (`store` omitted or `'primary'`) are exactly what they were before stores existed — no
 * one-time cache miss. */
export function cacheKeyFor(kind: string, tag: string, parts: string, store?: string): Request {
  const e = tag ? `~${encodeURIComponent(tag)}/` : ''
  const s = store && store !== PRIMARY_STORE ? `@${store}/` : ''
  return new Request(`https://${kind}.cache/v${CACHE_V}/${e}${s}${parts}`)
}

async function kvKey(key: Request): Promise<string> {
  const buf = await crypto.subtle.digest('SHA-256', new TextEncoder().encode(key.url))
  return [...new Uint8Array(buf)].map(b => b.toString(16).padStart(2, '0')).join('')
}

const publicRes = (body: string) => new Response(body, { headers: { ...JSON_HDR, 'cache-control': `public, s-maxage=${TTL}` } })
const clientRes = (body: string, tier: string) => new Response(body, { headers: { ...JSON_HDR, 'cache-control': PRIVATE, 'x-cache': tier } })

export async function cacheMatch(env: CacheEnv, key: Request): Promise<Response | null> {
  // The request's usage point says which tier answered (`_lib/usage.ts`).
  const m = currentMeter()
  const hit = await colo().match(key)
  if (hit) {
    m?.cached('edge-hit')
    const res = new Response(hit.body, hit)
    res.headers.set('cache-control', isPartial(hit) ? PARTIAL_CLIENT : PRIVATE)
    res.headers.set('x-cache', 'hit')
    return res
  }
  const body = env.CACHE_KV ? await env.CACHE_KV.get(await kvKey(key), 'text') : null
  if (body == null) {
    m?.cached('miss')
    return null
  }
  m?.cached('kv-hit')
  await colo().put(key, publicRes(body))
  return clientRes(body, 'kv')
}

/** How long a budget-cut answer (phase 2 stopped by its time budget: `interiors.late`) is kept in the colo
 * cache, seconds. Its totals and match counts are exact; only the drawn interiors are partial, and a
 * recompute pays the same budget again (gcs 10-09 `nemotron`: every retry of the root diff re-ran both
 * sides' 900 ms phase 2 and drew nothing more). Short, and colo-only (never KV): a later miss may complete. */
export const PARTIAL_TTL = 120

/** What `cacheStore` keeps: `true` both tiers for a day / a month; `false` nothing (served only);
 * `{ partialTtl }` the colo tier only, for that many seconds (a budget-cut answer, `PARTIAL_TTL`). */
export type Keep = boolean | { partialTtl: number }

/** What a filter view or diff keeps: one cut by a time budget — phase 2's (`interiors.late`), the search's
 *  (`searchLate`) or a filtered diff's lookups (`lookups_late`: unanswered names folded into `(other)`) — briefly,
 *  else all. A read budget's cut is deterministic, so kept like a whole answer. */
export const keepFor = (a: { interiors?: { late?: number }; searchLate?: true; detailsLate?: true; lookups_late?: true }): Keep => a.interiors?.late || a.searchLate || a.detailsLate || a.lookups_late ? { partialTtl: PARTIAL_TTL } : true

/** Which time budgets cut an answer (`keepFor`'s causes, `+`-joined: `phase2`, `search`, `details`, `lookups`), or
 *  `null` for a whole one: what an upgrade's `cut` line names. */
export function cutReason(a: { interiors?: { late?: number }; searchLate?: true; detailsLate?: true; lookups_late?: true }): string | null {
  const r = [a.interiors?.late ? 'phase2' : '', a.searchLate ? 'search' : '', a.detailsLate ? 'details' : '', a.lookups_late ? 'lookups' : ''].filter(Boolean)
  return r.length ? r.join('+') : null
}

/** Store `body` (already-serialized JSON) per `keep` and return the client response. With ``waitUntil``
 * (the Pages `EventContext`'s) the writes run after the response is sent — a KV put is hundreds of ms the
 * viewer needn't wait for; without it they complete first. A partial answer's client copy says so
 * (`x-cache-partial: ttl=<s>`), on a hit too (the stored copy carries the header). */
export async function cacheStore(env: CacheEnv, key: Request, body: string, headers: Record<string, string> = {}, waitUntil?: (p: Promise<unknown>) => void, keep: Keep = true): Promise<Response> {
  // `false`: an answer that must not be kept at all is served only.
  if (keep === false) {
    const res = clientRes(body, 'miss')
    for (const [k, v] of Object.entries(headers)) res.headers.set(k, v)
    res.headers.set('x-cache-store', 'skipped')
    return res
  }
  const partial = typeof keep === 'object' ? keep.partialTtl : null
  const puts = async () => {
    if (partial != null) {
      await colo().put(key, new Response(body, { headers: { ...JSON_HDR, 'cache-control': `public, s-maxage=${partial}`, 'x-cache-partial': `ttl=${partial}` } }))
      return
    }
    const ps: Promise<unknown>[] = [colo().put(key, publicRes(body))]
    if (env.CACHE_KV) { const kv = env.CACHE_KV; const k = await kvKey(key); ps.push(isolatePut(() => kv.put(k, body, { expirationTtl: KV_TTL }))) }
    await Promise.all(ps)
  }
  let stored = partial != null ? `partial;ttl=${partial}` : 'deferred'
  if (waitUntil) waitUntil(puts().catch(() => undefined))
  else { const t0 = performance.now(); await puts(); stored = `${partial != null ? `partial;ttl=${partial};` : ''}awaited;dur=${Math.round(performance.now() - t0)}` }
  const res = clientRes(body, 'miss')
  for (const [k, v] of Object.entries(headers)) res.headers.set(k, v)
  res.headers.set('x-cache-store', stored)
  if (partial != null) {
    res.headers.set('x-cache-partial', `ttl=${partial}`)
    res.headers.set('cache-control', PARTIAL_CLIENT)
  }
  return res
}

/** A background full run's phase-2 time budget, ms (`upgradePartial`): what the viewer-facing 1.5 s (0.9 s a
 *  diff side) cut short gets ~7× more, after the response is sent. A Pages Function's `waitUntil` may run
 *  30 s past the response, and phase 2 stops decoding at its budget, so a diff (both sides at once, then its
 *  walk) stays well inside. */
export const UPGRADE_PHASE2_MS = 10_000
/** …and its search's time budget (`SearchLimits.wallMs`), in place of the viewer-facing one. */
export const UPGRADE_SEARCH_LIMITS: SearchLimits = { ...SEARCH_LIMITS, wallMs: 10_000 }
/** …and its match roots' detail lookups (`ViewOpts.detailsWait`), in place of `FILTER_DETAILS_MS`. */
export const UPGRADE_DETAILS_MS = 10_000
/** …and the most row groups those lookups read (`ViewOpts.detailGroups`), in place of the viewer-facing 16, which
 *  shares the request's connections with phase 2: the rollup path's budget. */
export const UPGRADE_DETAIL_GROUPS = 60
/** …and a filtered diff's lookup walk (`DiffOpts.walkMs`), in place of `FILTER_WALK_MS`. */
export const UPGRADE_WALK_MS = 5_000

/** Per isolate: keys with a background full run in flight (one each: concurrent partial hits don't
 *  stampede), and keys whose run was cut short too — not retried until the partial they'd replace expires
 *  (`PARTIAL_TTL`), so a heavy key doesn't re-run every hit. */
const upgrading = new IsoSet<string>('edge-upgrading')
const gaveUp = new IsoMap<string, number>('edge-gave-up')

/** What `upgradePartial` did: `scheduled`, or why not. */
export type Upgrade = 'scheduled' | 'no-waituntil' | 'in-flight' | 'gave-up'

/** A background run's result: the body, what to keep, and (cut short) which budgets cut it (`cutReason`). */
export type UpgradeRun = { body: string; keep: Keep; cut?: string | null }

/** Where an upgrade's lines go (tests swap it). */
export const upgradeLog = { line: (s: string): void => console.log(s) }

/** One upgrade event as a line a tail can count: `upgrade: <key> <event> <reason> <ms> <groups>`, five fields after the
 *  colon, none with spaces. `started` when the run begins; then exactly one of `done` (whole, stored), `cut` (a budget cut
 *  it again: the reason names which), `failed` (it threw: the reason is the message). A `started` with no end line is a
 *  run the isolate didn't survive (`exceededMemory`, a CPU or wall kill). `ms`: since the start; `groups`: row groups the
 *  run decoded (its trace's `group` calls). */
export function upgradeLine(key: string, ev: 'started' | 'done' | 'cut' | 'failed', reason: string, ms: number, groups: number): string {
  const tok = (x: string) => x.replace(/\s+/g, '_').slice(0, 160) || '-'
  return `upgrade: ${tok(key.replace(/^https:\/\//, ''))} ${ev} ${tok(reason)} ${Math.round(ms)} ${groups}`
}

/** After serving a partial answer (budget-cut: the miss that produced it, or a partial hit), compute the full
 *  one in the background (`waitUntil`) with `compute` (the endpoint's build at `UPGRADE_PHASE2_MS`). A whole
 *  answer replaces the colo entry, at the normal TTL (and goes to KV, as any whole answer does); one cut
 *  short again leaves the partial as it is. Every run logs its start and its end (`upgradeLine`); `compute` gets the
 *  trace that counts its decoded groups. */
export function upgradePartial(
  env: CacheEnv,
  key: Request,
  compute: (trace: Trace) => Promise<UpgradeRun>,
  waitUntil: ((p: Promise<unknown>) => void) | undefined,
  now = Date.now(),
): Upgrade {
  if (!waitUntil) return 'no-waituntil'
  const k = key.url
  if (upgrading.has(k)) return 'in-flight'
  const until = gaveUp.get(k)
  if (until != null) {
    if (now < until) return 'gave-up'
    gaveUp.delete(k)
  }
  upgrading.add(k)
  let groups = 0
  const trace: Trace = name => { if (name === 'group') groups++ }
  const t0 = performance.now()
  const log = (ev: 'started' | 'done' | 'cut' | 'failed', reason: string) => upgradeLog.line(upgradeLine(k, ev, reason, performance.now() - t0, groups))
  log('started', '-')
  waitUntil((async () => {
    try {
      const { body, keep, cut } = await compute(trace)
      if (keep === true) {
        await cacheStore(env, key, body)
        log('done', '-')
      } else {
        gaveUp.set(k, now + PARTIAL_TTL * 1000)
        log('cut', cut ?? 'budget')
      }
    } catch (e) {
      gaveUp.set(k, now + PARTIAL_TTL * 1000)
      log('failed', (e as Error)?.message ?? String(e))
    } finally {
      upgrading.delete(k)
    }
  })())
  return 'scheduled'
}

/** Tests: forget the isolate's upgrade state. */
export const resetUpgrades = (): void => { upgrading.clear(); gaveUp.clear() }

/** Whether a cached response is a partial answer (`x-cache-partial`). */
export const isPartial = (r: Response): boolean => r.headers.has('x-cache-partial')

/** A `Trace` sink plus its `Server-Timing` rendering (`fetch;dur=812,…`;
 * counts ride as `dur` too — DevTools shows them the same way). `mark(name)`: the
 * time from the sink's creation (the request's start) to now, once — the first
 * call sticks (`fixed`: the request's fixed phase, up to its first data read). */
/** A composite answer's members' Server-Timing entries (a union's stores, a group's buckets), each name prefixed with
 *  its member (`<member>.<name>`, the member's name made a header token), so the composite keeps what each member's
 *  read cost: a `vm` member's `vm-status` / `vmd-*`, a reader's phases. The members' `be` entries are left out:
 *  `stampBe` writes the composite's one. */
export function memberTimings(members: readonly { name: string; res: Response }[]): string[] {
  return members.flatMap(({ name, res }) => {
    const tok = name.replace(/[^A-Za-z0-9!#$%&'*+.^_`|~-]/g, '_')
    return (res.headers.get('server-timing') ?? '').split(/,\s*/).filter(e => e && !/^be(;|$)/.test(e)).map(e => `${tok}.${e}`)
  })
}

export function serverTiming(): { trace: (name: string, ms: number, desc?: string) => void; time: <T>(name: string, p: Promise<T>) => Promise<T>; mark: (name: string) => void; lap: (name: string) => void; header: () => string } {
  const t: Record<string, number> = {}
  // A phase's `desc`: the distinct labels its calls carried (the index sort
  // that answered a read — `bysize`, `path`, …), in first-seen order, so a
  // request that read both says `bysize+path`.
  const d: Record<string, string[]> = {}
  const t0 = performance.now()
  // `lap`: the request's critical path as consecutive phases (`ph-<name>`, time since the previous lap), so they sum to
  // `total` by construction, whatever overlapped; the header's `ph-rest` is what follows the last lap.
  let last: number | null = null
  const trace = (name: string, ms: number, desc?: string) => {
    t[name] = (t[name] ?? 0) + ms
    if (desc && !(d[name] ??= []).includes(desc)) d[name].push(desc)
  }
  return {
    trace,
    time: async (name, p) => { const s = performance.now(); try { return await p } finally { trace(name, performance.now() - s) } },
    mark: name => { if (!(name in t)) t[name] = performance.now() - t0 },
    lap: name => {
      const n = performance.now()
      trace(`ph-${name}`, n - (last ?? t0))
      last = n
    },
    header: () => {
      const n = performance.now()
      return [...Object.entries(t), ...(last == null ? [] : [['ph-rest', n - last] as [string, number]]), ['total', n - t0] as [string, number]]
        .map(([k, v]) => `${k};dur=${Math.round(v)}${d[k] ? `;desc="${d[k].join('+')}"` : ''}`).join(', ')
    },
  }
}
