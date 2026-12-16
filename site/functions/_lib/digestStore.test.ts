/** A digest store's retries (`retrying`): a call the service fails is made again, and a write is made once. */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { retrying, type SnapshotStore, STORE_RETRY_MS, StoreError } from './digestStore'

const R2_DOWN = new Error('put: Please look at https://www.cloudflarestatus.com for issues or contact customer support. (10043)')
const GCS_DOWN = new StoreError(503, 'gs://b/k: write 503 Service Unavailable')

type Outcome = Error | 'ok'
/** A store holding ``k``, whose nth write answers ``puts[n]`` (an error after writing, when ``landed``), and whose nth
 *  read answers ``gets[n]``; past them, every call works. ``rival``: what another writer puts there after a failed write. */
function store({ puts = [], gets = [], landed = false, rival }: { puts?: Outcome[]; gets?: Outcome[]; landed?: boolean; rival?: unknown }) {
  let at = { value: { n: 0 } as unknown, version: 'v0' }
  let w = 0
  const calls: string[] = []
  const write = (value: unknown) => { at = { value, version: `v${++w}` } }
  const s: SnapshotStore = {
    where: 'r2://b',
    list: async () => ['k'],
    getText: async () => JSON.stringify(at.value),
    getJson: async <T,>() => {
      calls.push('get')
      const o = gets.shift() ?? 'ok'
      if (o !== 'ok') throw o
      return { value: structuredClone(at.value) as T, version: at.version }
    },
    putJson: async (_key, value, ifVersion) => {
      calls.push(`put if ${ifVersion}`)
      const o = puts.shift() ?? 'ok'
      if (o !== 'ok') {
        if (landed && ifVersion === at.version) write(value)
        if (rival !== undefined) write(rival)
        throw o
      }
      if (ifVersion !== at.version) return null
      write(value)
      return at.version
    },
  }
  return { s: retrying(s), calls, held: () => at }
}

describe('retrying', () => {
  let waits: number[]
  beforeEach(() => {
    waits = []
    vi.stubGlobal('setTimeout', (f: () => void, ms: number) => { waits.push(ms); queueMicrotask(f) })
    vi.spyOn(console, 'warn').mockImplementation(() => {})
  })
  afterEach(() => { vi.unstubAllGlobals(); vi.restoreAllMocks() })

  it.each([['R2', R2_DOWN], ['GCS', GCS_DOWN]])('a write %s lost is made again', async (_, down) => {
    const t = store({ puts: [down, down] })
    expect([await t.s.putJson('k', { n: 1 }, 'v0'), t.held(), t.calls, waits])
      .toEqual(['v1', { value: { n: 1 }, version: 'v1' }, ['put if v0', 'put if v0', 'put if v0'], [500, 1_500]])
  })

  it.each([['R2', R2_DOWN], ['GCS', GCS_DOWN]])('a write that landed under %s\'s error is its own, at the version it has', async (_, down) => {
    const t = store({ puts: [down], landed: true })
    expect([await t.s.putJson('k', { n: 1 }, 'v0'), t.held(), t.calls]).toEqual(['v1', { value: { n: 1 }, version: 'v1' }, ['put if v0', 'put if v0', 'get']])
  })

  it('a write another writer beat is refused, after an error or with none', async () => {
    const t = store({ puts: [R2_DOWN], rival: { n: 9 } })
    expect([await t.s.putJson('k', { n: 1 }, 'v0'), t.held()]).toEqual([null, { value: { n: 9 }, version: 'v1' }])
    const u = store({})
    expect([await u.s.putJson('k', { n: 0 }, 'v-old'), u.calls]).toEqual([null, ['put if v-old']])
  })

  it('a service down past the last wait is the call\'s error', async () => {
    const t = store({ puts: [R2_DOWN, R2_DOWN, R2_DOWN, R2_DOWN] })
    await expect(t.s.putJson('k', { n: 1 }, 'v0')).rejects.toBe(R2_DOWN)
    expect([t.calls.length, waits]).toEqual([4, STORE_RETRY_MS])
  })

  it('reads are made again too', async () => {
    const t = store({ gets: [new Error('Network connection lost.')] })
    expect([await t.s.getJson('k'), waits]).toEqual([{ value: { n: 0 }, version: 'v0' }, [500]])
  })

  it('a refusal is not the service\'s trouble: no retry', async () => {
    const denied = new StoreError(403, 'gs://b/k: write 403 Forbidden')
    const t = store({ puts: [denied] })
    await expect(t.s.putJson('k', { n: 1 }, 'v0')).rejects.toBe(denied)
    expect([t.calls, waits]).toEqual([['put if v0'], []])
  })
})
