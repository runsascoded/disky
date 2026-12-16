/** `GET /og/scans.png?v=…`: `/scans`' link-preview card (`scans.ts`), for any fetcher, as an unfurl reads it. Under the
 * `generic` policy, or for a deployment with no scan runs to draw, the page's named card (`serveCard`). `v` only makes
 * a new URL for a re-unfurl: the card and its colo cache key follow the version the runs say now (`scansHead`), so a
 * made-up `v` costs two D1 reads, never a render. */
import { deployOgSvg, OG_ZOOM } from '@disk-tree/pages-kit/og/deployCard'
import RESVG from './vendor/resvg.wasm'
import { BUILD } from '../build.js'
import { withPathStore } from '../index.js'
import { storeKey } from '../stores.js'
import { SERIES_COLOR } from './card.js'
import { deployData, type DeployEnv } from './deployData.js'
import { anonymousPolicy, genericImageOf } from './policy.js'
import { ensureWasm, svgToPng } from './render.js'
import { RUNNING_TTL_S } from './run.js'
import { scansHead, scansImagePath } from './scans.js'
import { fonts, type OgEnv, serveCard, siteOf } from './serve.js'

type Ctx = { request: Request; env: OgEnv; waitUntil?: (p: Promise<unknown>) => void }

export async function serveScansCard(ctx: Ctx): Promise<Response> {
  const url = new URL(ctx.request.url)
  const named = () => serveCard({ ...ctx, request: new Request(url.origin + genericImageOf('scans'), { signal: ctx.request.signal }) })
  if (anonymousPolicy(ctx.env) === 'generic') return named()
  const now = Math.floor(Date.now() / 1000)
  const head = await scansHead(ctx.env, storeKey(ctx.env), now)
  if (!head) return named()
  const cacheKey = new Request(`${url.origin}${scansImagePath(head.version)}&bld=${BUILD.sha}`)
  const hit = await caches.default.match(cacheKey)
  if (hit) return withTier(hit)
  const { env } = await withPathStore({ request: new Request(`${url.origin}/`), env: ctx.env })
  const data = await deployData(env as DeployEnv, url.origin, now)
  const svg = deployOgSvg({ ...data, name: siteOf(ctx.env).name, color: SERIES_COLOR, theme: 'dark', now })
  await ensureWasm(RESVG)
  const res = new Response(svgToPng(svg, await fonts(ctx.env, url.origin), OG_ZOOM), {
    headers: { 'content-type': 'image/png', 'cache-control': 'public, max-age=31536000' },
  })
  const put = caches.default.put(cacheKey, res.clone())
  if (ctx.waitUntil) ctx.waitUntil(put)
  else await put
  return withTier(res)
}

/** The card as a fetcher gets it: anonymous, and kept no longer than a running run's version lasts (its URL names a
 *  version, which the image follows only while it is the newest). */
function withTier(res: Response): Response {
  const h = new Headers(res.headers)
  h.set('x-og-tier', 'anon')
  h.set('cache-control', `public, max-age=${RUNNING_TTL_S}`)
  return new Response(res.body, { status: res.status, headers: h })
}
