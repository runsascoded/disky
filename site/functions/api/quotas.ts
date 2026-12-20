/** The deployment's storage quotas at its newest measured scan (specs/fleet-quotas.md): the scan step `quotas`'
 * table (`dt-cloud quota snapshot`, `latest.json` under `snapshots/quotas/`, moved only forward), read through the
 * served seam. What disky.oa.dev's Quotas panel reads from each deployment.
 *
 *   GET /api/quotas → {version, scan, at, unit, pools: [{id, name, icon, buckets, classes, used, quota, next,
 *                      growth_per_day, runway_days, runway_span}], configured, age}   viewer
 *
 * `configured: false` (`scan: null`, no pools): no table written here (the step isn't run, or hasn't yet), which the
 * fleet tells apart from a deployment that runs it and declares no quotas (`pools: []`). `age`: seconds since the
 * table's scan; a scan whose step failed leaves the last one, older. Whole-bucket sums, so a path-restricted link is
 * refused (`RESTRICTED_BLOCKED`): a pool's `used` counts whatever it hides. */
import { type Ctx, type Env, json, requireViewer } from '../_lib/auth.js'
import { servedStore, storeReady } from '../_lib/index.js'

export const QUOTAS_PREFIX = 'snapshots/quotas/'
export const QUOTAS_LATEST = `${QUOTAS_PREFIX}latest.json`
/** The table's format (`quota_snapshot.VERSION`). */
export const QUOTAS_VERSION = 1

/** No table written here. */
export const NO_QUOTAS = { version: QUOTAS_VERSION, scan: null, pools: [], configured: false }

/** The newest table as the route answers it, at ``now`` (ms), with its status: 503 when the store fails or holds a
 *  version this site doesn't read. */
export async function quotasNow(env: Env, now: number): Promise<[number, Record<string, unknown>]> {
  if (!(env.SERVED_R2 ? env.INDEX_R2 : storeReady(env))) return [200, NO_QUOTAS]
  let doc: { version: number; at: string } & Record<string, unknown>
  try {
    doc = JSON.parse(new TextDecoder().decode((await servedStore(env, [QUOTAS_PREFIX]).get(QUOTAS_LATEST)).bytes))
  } catch (error) {
    if ((error as Error).name === 'NotFoundError') return [200, NO_QUOTAS]
    return [503, { error: `quotas: ${(error as Error).message}` }]
  }
  if (doc.version !== QUOTAS_VERSION) return [503, { error: `quotas: table version ${doc.version}, this site reads ${QUOTAS_VERSION}` }]
  return [200, { ...doc, configured: true, age: Math.round((now - Date.parse(doc.at)) / 1000) }]
}

export const onRequestGet = async (ctx: Ctx): Promise<Response> => {
  const gated = await requireViewer(ctx)
  if (gated instanceof Response) return gated
  const [status, body] = await quotasNow(ctx.env, Date.now())
  return json(body, status, status === 200 ? { 'cache-control': 'private, max-age=300' } : {})
}
