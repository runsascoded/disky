/**
 * Where a digest's inputs and converge state live, for a Worker's converge (specs/slack-in-workers.md): the snapshots
 * root's scan metas (read) and the per-month thread state JSON beside them (read, then written by compare-and-swap).
 * One interface over R2 (a bucket binding) and GCS (the JSON API under the site's service-account key), so a
 * deployment's converge reads and writes exactly what the job's `blobfs` does, at the same keys.
 *
 * A write names the version it read (R2's etag, GCS's generation; null: the object must not exist yet) and is refused,
 * not applied, when another writer moved it meanwhile: the caller re-reads and re-plans. A call the service fails
 * (`transient`) is made again (`retrying`).
 */
import type { R2Bucket } from '@cloudflare/workers-types'
import { gcpToken } from './gcp.js'
import { costMonthRows, monthIds, monthRows, scanIds, type ScanMeta } from '../../src/digest/load.js'
import type { CostRows } from '../../src/digest/cost.js'
import type { QuotaRows } from '../../src/digest/quota.js'

export interface Versioned<T> { value: T; version: string }

export interface SnapshotStore {
  /** The store's URL scheme and bucket (`r2://oa-r2-usage-index`), for messages. */
  readonly where: string
  /** Every key under ``prefix``. */
  list(prefix: string): Promise<string[]>
  /** ``key``'s text; null when there's none. */
  getText(key: string): Promise<string | null>
  /** ``key``'s JSON with its version; null when there's none. */
  getJson<T>(key: string): Promise<Versioned<T> | null>
  /** ``value`` at ``key`` if it's still at ``ifVersion`` (null: absent); its new version, or null when refused. */
  putJson(key: string, value: unknown, ifVersion: string | null): Promise<string | null>
}

const LIST_PAGE = 1000

/** A store's HTTP error. */
export class StoreError extends Error {
  constructor(readonly status: number, message: string) { super(message) }
}

/** Whether ``e`` is the service's own trouble, which a retry gets past: R2's internal error (10001), unavailable (10043)
 *  and too many requests (10058), GCS's 429 and 5xx, a lost connection. */
const transient = (e: unknown): boolean => e instanceof StoreError ? e.status === 429 || e.status >= 500
  : /\((10001|10043|10058)\)\s*$|Network connection lost/.test(String((e as Error | null)?.message ?? e))

/** The waits before a call that failed (`transient`) is made again: four tries in all, well inside a step's lease. */
export const STORE_RETRY_MS = [500, 1_500, 4_000]

/** ``store`` with each call the service fails made again, after each of ``waits``. A converge saves a message's ts right
 *  after posting it, so a save given up on posts that message twice. A write answered with an error may have landed: its
 *  retry is then refused (the version moved), and what's there being what was written says it was this one. */
export function retrying(store: SnapshotStore, waits: readonly number[] = STORE_RETRY_MS): SnapshotStore {
  async function tries<T>(what: string, call: (again: boolean) => Promise<T>): Promise<T> {
    for (let n = 0; ; n++) {
      try {
        return await call(n > 0)
      } catch (e) {
        if (n >= waits.length || !transient(e)) throw e
        console.warn(`${store.where}/${what}: ${(e as Error).message}: again in ${waits[n] / 1000} s`)
        await new Promise(r => setTimeout(r, waits[n]))
      }
    }
  }
  return {
    where: store.where,
    list: prefix => tries(prefix, () => store.list(prefix)),
    getText: key => tries(key, () => store.getText(key)),
    getJson: <T>(key: string) => tries(key, () => store.getJson<T>(key)),
    putJson: (key, value, ifVersion) => tries(key, async again => {
      const version = await store.putJson(key, value, ifVersion)
      if (version !== null || !again) return version
      const there = await store.getJson<unknown>(key)
      return there && JSON.stringify(there.value) === JSON.stringify(value) ? there.version : null
    }),
  }
}

/** An R2 bucket through its binding. */
export function r2Store(bucket: R2Bucket, name: string): SnapshotStore {
  return {
    where: `r2://${name}`,
    async list(prefix) {
      const out: string[] = []
      let cursor: string | undefined
      do {
        const page = await bucket.list({ prefix, cursor, limit: LIST_PAGE })
        out.push(...page.objects.map(o => o.key))
        cursor = page.truncated ? page.cursor : undefined
      } while (cursor)
      return out
    },
    async getText(key) {
      const o = await bucket.get(key)
      return o ? o.text() : null
    },
    async getJson<T>(key: string) {
      const o = await bucket.get(key)
      return o ? { value: (await o.json()) as T, version: o.etag } : null
    },
    async putJson(key, value, ifVersion) {
      const onlyIf = ifVersion === null ? new Headers({ 'if-none-match': '*' }) : { etagMatches: ifVersion }
      const put = await bucket.put(key, JSON.stringify(value, null, 2), { onlyIf, httpMetadata: { contentType: 'application/json' } })
      return put ? put.etag : null
    },
  }
}

const GCS = 'https://storage.googleapis.com'

/** A GCS bucket through the JSON API, authenticated as the site's service account (``saKey``: `GCP_SA_KEY`). */
export function gcsStore(saKey: string, name: string, fetcher: typeof fetch = fetch): SnapshotStore {
  const auth = async () => ({ authorization: `Bearer ${await gcpToken(saKey)}` })
  const obj = (key: string) => `${GCS}/storage/v1/b/${encodeURIComponent(name)}/o/${encodeURIComponent(key)}`
  const get = async (key: string): Promise<Response | null> => {
    const r = await fetcher(`${obj(key)}?alt=media`, { headers: await auth() })
    if (r.status === 404) return null
    if (!r.ok) throw new StoreError(r.status, `gs://${name}/${key}: ${r.status} ${await r.text()}`)
    return r
  }
  return {
    where: `gs://${name}`,
    async list(prefix) {
      const out: string[] = []
      let pageToken: string | undefined
      do {
        const q = new URLSearchParams({ prefix, fields: 'items(name),nextPageToken', maxResults: String(LIST_PAGE) })
        if (pageToken) q.set('pageToken', pageToken)
        const r = await fetcher(`${GCS}/storage/v1/b/${encodeURIComponent(name)}/o?${q}`, { headers: await auth() })
        if (!r.ok) throw new StoreError(r.status, `gs://${name}/${prefix}: list ${r.status} ${await r.text()}`)
        const page = (await r.json()) as { items?: { name: string }[]; nextPageToken?: string }
        out.push(...(page.items ?? []).map(i => i.name))
        pageToken = page.nextPageToken
      } while (pageToken)
      return out
    },
    async getText(key) {
      const r = await get(key)
      return r ? r.text() : null
    },
    async getJson<T>(key: string) {
      const r = await get(key)
      if (!r) return null
      const generation = r.headers.get('x-goog-generation')
      if (!generation) throw new Error(`gs://${name}/${key}: no generation in the answer`)
      return { value: (await r.json()) as T, version: generation }
    },
    async putJson(key, value, ifVersion) {
      const q = new URLSearchParams({ uploadType: 'media', name: key, ifGenerationMatch: ifVersion ?? '0' })
      const r = await fetcher(`${GCS}/upload/storage/v1/b/${encodeURIComponent(name)}/o?${q}`, {
        method: 'POST', headers: { ...(await auth()), 'content-type': 'application/json' }, body: JSON.stringify(value, null, 2),
      })
      if (r.status === 412) return null
      if (!r.ok) throw new StoreError(r.status, `gs://${name}/${key}: write ${r.status} ${await r.text()}`)
      return ((await r.json()) as { generation: string }).generation
    },
  }
}

/** A digest root URL (`r2://<bucket>/<prefix>`, `gs://<bucket>/<prefix>`) split. */
export function parseRoot(root: string): { scheme: 'r2' | 'gs'; bucket: string; prefix: string } {
  const m = /^(r2|gs):\/\/([a-z0-9][a-z0-9._-]*)\/(.+?)\/?$/.exec(root)
  if (!m) throw new Error(`digest root ${JSON.stringify(root)}: not an r2:// or gs:// URL with a path`)
  return { scheme: m[1] as 'r2' | 'gs', bucket: m[2], prefix: m[3] }
}

export interface StoreEnv { INDEX_R2?: R2Bucket; STORE_BUCKET?: string; GCP_SA_KEY?: string }

/** ``root``'s store: an `r2://` root on the bucket the site binds (`INDEX_R2`, named by `STORE_BUCKET`), or a `gs://`
 *  root through `GCP_SA_KEY`; either `retrying`. Anything else is a config error, said as one. */
export function storeFor(env: StoreEnv, root: string): SnapshotStore {
  const { scheme, bucket } = parseRoot(root)
  if (scheme === 'r2') {
    if (!env.INDEX_R2 || env.STORE_BUCKET !== bucket) throw new Error(`digest root ${root}: the site binds no R2 bucket ${bucket} (INDEX_R2 is ${env.STORE_BUCKET ?? 'unset'})`)
    return retrying(r2Store(env.INDEX_R2, bucket))
  }
  if (!env.GCP_SA_KEY) throw new Error(`digest root ${root}: no GCP_SA_KEY to read GCS with`)
  return retrying(gcsStore(env.GCP_SA_KEY, bucket))
}

/** The number of meta reads in flight at once (Workers allow 6 open connections an invocation). */
const READS = 6

type MonthIds = NonNullable<ReturnType<typeof monthIds>>

/** The ids ``month``'s rows are read from (`monthIds`) under ``root`` and each one's `meta.json`; null when it has no
 *  scans. */
async function readMonth(store: SnapshotStore, root: string, month: string, asOf: string | null): Promise<{ ids: MonthIds; metas: Record<string, ScanMeta> } | null> {
  const { prefix } = parseRoot(root)
  const ids = monthIds(scanIds((await store.list(`${prefix}/`)).map(k => k.slice(prefix.length))), month, asOf)
  if (!ids) return null
  const want = [...ids.pre, ...ids.lead, ...ids.inMonth]
  const metas: Record<string, ScanMeta> = {}
  for (let i = 0; i < want.length; i += READS) {
    await Promise.all(want.slice(i, i + READS).map(async s => {
      const t = await store.getText(`${prefix}/${s}/meta.json`)
      if (t === null) throw new Error(`${store.where}/${prefix}/${s}/meta.json: listed, then gone`)
      metas[s] = JSON.parse(t) as ScanMeta
    }))
  }
  return { ids, metas }
}

/** ``month``'s rows from ``root``'s scans (`load_month` → `rows_json`), as of ``now``; null when it has no scans. */
export async function loadMonth(store: SnapshotStore, root: string, month: string, primary: string, unit: number,
  { asOf = null, now = new Date() }: { asOf?: string | null; now?: Date } = {}): Promise<QuotaRows | null> {
  const m = await readMonth(store, root, month, asOf)
  return m && monthRows(m.ids, m.metas, primary, unit, now)
}

/** The `cost` template's month (`digest_cost.load_month` → `rows_json`): each day's sender (``triggers``), priced
 *  (``prices``), as of ``now``; null when it has no scans. */
export async function loadCostMonth(store: SnapshotStore, root: string, month: string, prices: Readonly<Record<string, number>>,
  triggers: Readonly<Record<string, string>>, { asOf = null, now = new Date() }: { asOf?: string | null; now?: Date } = {}): Promise<CostRows | null> {
  const m = await readMonth(store, root, month, asOf)
  return m && costMonthRows(m.ids, m.metas, prices, triggers, now)
}
