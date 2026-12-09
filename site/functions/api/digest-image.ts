/** The digest's image, drawn by the site: the job posts the month's points (and the headline interval, whose map is
 * the in-app diff's) and gets the PNG back to host beside the Slack thread. The request's kinds (`usage`: the quota template's line
 * + quota + diff map; `tiers`: the cost template's total line over stacked storage classes + diff map; `pools`: the
 * quota template's quota pools as % of quota + diff map) are
 * `_lib/og/digestRequest.ts`'s; the cards are `_lib/og/digestCard.ts`'s.
 *
 *   POST /api/digest-image {kind?: 'usage' | 'tiers' | 'pools', title, note, month: 'YYYY-MM', points, …}
 *     → image/png (1.5× the 900px-wide layout)
 *
 * `part: 'chart' | 'map'` draws one of the card's two halves (`whole`, the default, both), so a post can attach them
 * as two images; the answer names the part it drew in `X-Digest-Part` (a site before `part` sends none, and the job
 * then attaches the whole card).
 *
 * Viewer-gated (the job's grant); nothing cached — one render a run. */
import { type Env, requireViewer } from '../_lib/auth.js'
import { ivRefusal, ivRetry, storeReady, withPathStore } from '../_lib/index.js'
import { indexedScan, noScan } from '../_lib/scanArg.js'
import { ATTEN_DEFAULT, buildDiff, MIN_AREA_DEFAULT } from '../_lib/view.js'
import { digestSvg, DIGEST_W, mapSvg, poolsSvg, tiersSvg } from '../_lib/og/digestCard.js'
import { type DigestRequest, parseDigestRequest } from '../_lib/og/digestRequest.js'
import { ensureWasm, svgToPng } from '../_lib/og/render.js'
import { fonts, type OgEnv } from '../_lib/og/serve.js'
import RESVG from '../_lib/og/vendor/resvg.wasm'
import { diffRoot } from '../../src/diffStyle.js'

export const ZOOM = 1.5
const MAP_W = DIGEST_W - 48
const MAP_H = 440

/** The digest image for a parsed request (`parseDigestRequest`), drawn as the route draws it: the PNG, `null` when a
 *  map part has nothing to draw, or the refusal to answer with (a 503 while the store is unready or a scan was cut
 *  out; a 404 for a diff scan the store doesn't hold). The route and the Workers converge (`_lib/digestPlot.ts`) both
 *  call it; ``env`` is past `withPathStore`. */
export async function renderDigestImage(env: OgEnv, origin: string, req: DigestRequest): Promise<Uint8Array | null | Response> {
  let diff = null
  if (req.diff && req.part !== 'chart') {
    const { from: f, to: t, path, title } = req.diff
    if (!storeReady(env as unknown as Env)) return new Response('diff not configured (missing index store creds)', { status: 503 })
    // A scan this isolate's copy of the store's state doesn't hold (cached up to 60 s at the colo and 60 s more here past
    // the job's append) would draw as an empty side: a 200 whose every byte reads added or removed, a blank plot Slack may
    // keep. Each side is asked of the store as `/api/subtree` asks (`indexedScan`: past both caches on a miss), and one it
    // lacks is subtree's 404, which the job reads as a failed render, never a plot.
    for (const [k, d] of [['from', f], ['to', t]] as const) {
      if (!await indexedScan(env as unknown as Env, d, true)) return noScan(k, d)
    }
    let data
    try {
      data = await ivRetry(() => buildDiff(env as unknown as Env, { from: f, to: t, path, w: MAP_W, h: MAP_H, minArea: MIN_AREA_DEFAULT, atten: ATTEN_DEFAULT, top: 500 }))
    } catch (e) {
      // A scan a broken interval-store run cut out: 503 + `Retry-After`, the job retries.
      const r = ivRefusal(e)
      if (r) return r
      throw e
    }
    const built = diffRoot({ ...data, prev: f, curr: t }, 'delta', true, !path, path || 'all')
    diff = built ? { root: built.root, title } : null
  }
  const svg = req.part === 'map'
    ? (diff ? mapSvg({ ...req, diff }) : null)
    : req.kind === 'tiers' ? tiersSvg({ ...req, diff }) : req.kind === 'pools' ? poolsSvg({ ...req, diff }) : digestSvg({ ...req, diff })
  // the map part of an interval with nothing to draw: no image (the job attaches the chart alone)
  if (svg === null) return null
  await ensureWasm(RESVG)
  return svgToPng(svg, await fonts(env, origin), ZOOM)
}

export const onRequestPost = async (ctx0: { request: Request; env: OgEnv }): Promise<Response> => {
  const ctx = (await withPathStore(ctx0 as { request: Request; env: Env })) as { request: Request; env: OgEnv }
  const gated = await requireViewer(ctx)
  if (gated instanceof Response) return gated
  const req = parseDigestRequest(await ctx.request.json().catch(() => null))
  if (typeof req === 'string') return new Response(req, { status: 400 })
  const png = await renderDigestImage(ctx.env, new URL(ctx.request.url).origin, req)
  if (png instanceof Response) return png
  if (png === null) return new Response('no diff map for this interval', { status: 404 })
  return new Response(png, { headers: { 'content-type': 'image/png', 'cache-control': 'no-store', 'x-digest-part': req.part } })
}
