/** `hasExtras`'s sidecar check through the colo cache: a new isolate's first view of a scan reads it there, not with
 *  a listing and reads of the store (`pre-x`, 300–380 ms on dev.r2 before). */
import { afterEach, describe, expect, it } from 'vitest'
import type { Env } from './auth'
import { EXTRAS_COLO_S, hasExtras } from './extras'
import { storeKey } from './stores'

describe('hasExtras through the colo cache', () => {
  const real = (globalThis as unknown as { caches?: unknown }).caches
  afterEach(() => { (globalThis as unknown as { caches?: unknown }).caches = real })

  it('a miss is read from the store once and kept in the colo; a held answer is the colo\'s, no store read', async () => {
    const colo = new Map<string, { body: string; cc: string | null }>()
    ;(globalThis as unknown as { caches: unknown }).caches = {
      default: {
        match: async (r: Request) => { const e = colo.get(r.url); return e ? new Response(e.body) : undefined },
        put: async (r: Request, v: Response) => { colo.set(r.url, { body: await v.text(), cc: v.headers.get('cache-control') }) },
      },
    }
    const reads: string[] = []
    const r2 = {
      list: async (o: { prefix?: string }) => { reads.push(`list ${o.prefix}`); return { objects: [], delimitedPrefixes: [], truncated: false } },
      get: async (k: string) => { reads.push(`get ${k}`); return null },
      head: async (k: string) => { reads.push(`head ${k}`); return null },
    }
    const env = { SERVED_R2: '1', INDEX_R2: r2, PROD_HOST: 'r2.example' } as unknown as Env
    const key = (date: string) => `https://extras.cache/r2.example/${encodeURIComponent(storeKey(env))}/${date}`

    expect(await hasExtras(env, '2026-11-29T1457')).toEqual(false)
    expect([reads.length > 0, [...colo.entries()]]).toEqual([true, [[key('2026-11-29T1457'), { body: '0', cc: `max-age=${EXTRAS_COLO_S}` }]]])

    // Another scan whose answer the colo holds (another isolate read it): no store read.
    reads.length = 0
    colo.set(key('2026-11-29T1251'), { body: '1', cc: null })
    expect([await hasExtras(env, '2026-11-29T1251'), reads]).toEqual([true, []])
  })
})
