/** A hand starter's emoji as an image: what leaves, and what happens when Slack doesn't answer. */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import type { Env } from './env'
import { FACES_RETRY_MS, FACES_TTL_MS, resetFaces, starterFaces } from './faces'
import type { FleetDoc } from './fleetTypes'
import { NOW } from './testFleet'

const doc = (...starters: (string | undefined)[]): FleetDoc => ({
  now: NOW,
  days: 30,
  deployments: [{
    name: 'a', url: 'https://a.test', color: '#000000', health: null, last: null, meta: null, objects: null, errors: {},
    runs: starters.map((e, i) => ({ run_id: `r${i}`, scan: 's', status: 'succeeded', trigger: 'manual', started: NOW, secs: 1, cost_usd: 1, failed_at: null, open_issues: [], known_issues: [], ...(e ? { trigger_emoji: e } : {}) })),
  }],
})
const env = { DISKY_SLACK_BOT_TOKEN: 'xoxb-test' } as Env

let asked = 0
let answer: () => Response
const warned: string[] = []
beforeEach(() => {
  resetFaces()
  asked = 0
  warned.length = 0
  vi.useFakeTimers({ toFake: ['Date'], now: NOW * 1000 })
  vi.stubGlobal('fetch', async () => { asked++; return answer() })
  vi.spyOn(console, 'warn').mockImplementation((m: string) => { warned.push(m) })
})
afterEach(() => { vi.useRealTimers(); vi.unstubAllGlobals(); vi.restoreAllMocks() })

const emoji = { ada: 'https://emoji.test/ada.png', bob: 'alias:ada', plain: 'http://emoji.test/plain.png', stock: 'alias:tada', other: 'https://emoji.test/other.png' }

describe('starterFaces', () => {
  it('each starter\'s image, an alias resolved; none for one that is stock, not https or not the workspace\'s', async () => {
    answer = () => Response.json({ ok: true, emoji })
    expect(await starterFaces(env, doc(':ada:', ':ada:', ':bob:', ':plain:', ':stock:', ':nobody:', undefined)))
      .toEqual({ ':ada:': 'https://emoji.test/ada.png', ':bob:': 'https://emoji.test/ada.png' })
  })

  it('asks Slack nothing with no starter or no token', async () => {
    answer = () => Response.json({ ok: true, emoji })
    expect([await starterFaces(env, doc(undefined)), await starterFaces({} as Env, doc(':ada:')), asked]).toEqual([{}, {}, 0])
  })

  it('keeps the list for an hour, and a failed read (an empty answer, never an error) for five minutes', async () => {
    const steps: [number, () => Response][] = [
      [0, () => Response.json({ ok: false, error: 'missing_scope' })],
      [FACES_RETRY_MS - 1, () => Response.json({ ok: true, emoji })],
      [1, () => Response.json({ ok: true, emoji })],
      [FACES_TTL_MS - 1, () => Response.json({ ok: true, emoji: {} })],
      [1, () => Response.json({ ok: true, emoji: {} })],
    ]
    const got: unknown[] = []
    for (const [ms, a] of steps) {
      vi.setSystemTime(Date.now() + ms)
      answer = a
      got.push([await starterFaces(env, doc(':ada:')), asked])
    }
    const ada = { ':ada:': 'https://emoji.test/ada.png' }
    expect(got).toEqual([[{}, 1], [{}, 1], [ada, 2], [ada, 2], [{}, 3]])
    expect(warned.map(w => w.replace(/\(.*\)/, '(<why>)'))).toEqual(['fleet faces: emoji.list failed (<why>); hand starters show as 👤'])
  })
})
