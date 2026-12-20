// `/api/quotas`: the newest quota table the `quotas` step wrote (`snapshots/quotas/latest.json`), its age, or none.
import { describe, expect, it } from 'vitest'
import { NO_QUOTAS, quotasNow, QUOTAS_LATEST } from './quotas'
import { fakeR2 } from '../_lib/testR2'

const env = (files: Record<string, string>, broken: string[] = []) => ({ SERVED_R2: '1', INDEX_R2: fakeR2(files, broken) }) as never
const POOL = {
  id: 'zone:08a', name: '08a', icon: null, buckets: ['hero', 'rho'], classes: [], used: 299 * 2 ** 40,
  quota: { bytes: 500 * 2 ** 40, name: '500 TiB', short: '500Ti' }, next: null, growth_per_day: 7 * 2 ** 40, runway_days: 28.7, runway_span: '1d',
}
const DOC = { version: 1, scan: '2026-12-19T1200', at: '2026-12-19T12:00:00Z', unit: { name: 'TiB', bytes: 2 ** 40, short: 'Ti' }, pools: [POOL] }
const NOW = Date.parse('2026-12-19T13:30:00Z')

describe('quotasNow', () => {
  it('the newest table, configured, its age in seconds', async () => {
    expect(await quotasNow(env({ [QUOTAS_LATEST]: JSON.stringify(DOC), 'snapshots/quotas/2026-12-18T1200.json': '{}' }), NOW))
      .toEqual([200, { ...DOC, configured: true, age: 5400 }])
  })
  it('a deployment that runs the step and declares no quotas: configured, no pools', async () => {
    expect(await quotasNow(env({ [QUOTAS_LATEST]: JSON.stringify({ ...DOC, pools: [] }) }), NOW))
      .toEqual([200, { ...DOC, pools: [], configured: true, age: 5400 }])
  })
  it('no table written, or no store: not configured', async () => {
    expect(await quotasNow(env({}), NOW)).toEqual([200, NO_QUOTAS])
    expect(await quotasNow({} as never, NOW)).toEqual([200, NO_QUOTAS])
  })
  it('a failed read, or a version this site doesn\'t read: a 503 saying which', async () => {
    expect(await quotasNow(env({ [QUOTAS_LATEST]: JSON.stringify(DOC) }, [QUOTAS_LATEST]), NOW))
      .toEqual([503, { error: `quotas: r2 get failed: ${QUOTAS_LATEST}` }])
    expect(await quotasNow(env({ [QUOTAS_LATEST]: JSON.stringify({ ...DOC, version: 2 }) }), NOW))
      .toEqual([503, { error: 'quotas: table version 2, this site reads 1' }])
  })
})
