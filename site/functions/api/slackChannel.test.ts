// `/api/slack-channel`: a channel's name for `/admin/slack` (`#hf-usage`, not its ID), `conversations.info` with the
// site's bot token, a name kept per isolate, a failure not kept, `name: null` without a token or the scope.
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { gateFor } from '../_lib/auth'
import { sqliteD1 } from '../_lib/testD1'
import { onRequestGet, resetSlackChannels } from './slack-channel'

const ORIGIN = 'https://site.example.test'
const ID = 'C0C9G547AP7'

let env: Record<string, unknown>
let admin: string
let viewer: string
/** What Slack's `conversations.info` answers next. */
let slack: unknown
let warn: ReturnType<typeof vi.spyOn>

beforeEach(async () => {
  resetSlackChannels()
  const d = await sqliteD1()
  env = { DB: d.db, SESSION_SECRET: 's'.repeat(32), BASE_SCOPE: 'cw', SLACK_BOT_TOKEN: 'xoxb-test' }
  const gate = gateFor(env as never)!
  const mint = (scopes: string[]) => gate.mint({ email: 'ops@example.test', scopes, name: 'ops', createdBy: 'test', expiresAt: null, maxRedeems: null })
  admin = (await mint(['cw', 'admin'])).token
  viewer = (await mint(['cw'])).token
  slack = { ok: true, channel: { id: ID, name: 'hf-usage' } }
  warn = vi.spyOn(console, 'warn').mockImplementation(() => {})
})
afterEach(() => { vi.unstubAllGlobals(); vi.restoreAllMocks() })

/** The route's status and body, and the Slack calls it made (`<HTTP method> <API method>[?query][ <content type> <body>]`),
 *  for `id` as `token` (none: signed out). */
async function call(token: string | null, id: string = ID): Promise<[number, unknown, string[]]> {
  const fetched = vi.fn(async (input: string | URL | Request, init?: RequestInit) => {
    void init
    const url = String(input instanceof Request ? input.url : input)
    return url.startsWith('https://slack.com/api/conversations.info') ? Response.json(slack) : new Response('not found', { status: 404 })
  })
  vi.stubGlobal('fetch', fetched)
  const r = await onRequestGet({
    request: new Request(`${ORIGIN}/api/slack-channel?id=${encodeURIComponent(id)}`, { headers: token ? { authorization: `Bearer ${token}` } : {} }),
    env: env as never,
  } as never)
  const calls = fetched.mock.calls.map(([input, init]) => {
    const url = String(input instanceof Request ? input.url : input)
    const type = new Headers(init?.headers).get('content-type')
    const sent = init?.body === undefined ? '' : ` ${type} ${String(init.body)}`
    return `${init?.method ?? 'GET'} ${/^https:\/\/slack\.com\/api\/(.+)$/.exec(url)?.[1] ?? url}${sent}`
  })
  return [r.status, await r.json(), calls]
}
/** The one call the route makes: `conversations.info` as Slack documents it, a GET with `channel` in the query (Slack
 *  ignores a read method's JSON body, so `channel` would go unsent). */
const INFO = `GET conversations.info?channel=${ID}`

describe('/api/slack-channel', () => {
  it('answers the channel’s name, asking Slack once per isolate', async () => {
    expect([await call(admin), await call(admin)]).toEqual([
      [200, { id: ID, name: 'hf-usage' }, [INFO]],
      [200, { id: ID, name: 'hf-usage' }, []],
    ])
    expect(warn.mock.calls).toEqual([])
  })

  it('with a token lacking the scope, answers no name, says so, and asks again next time', async () => {
    slack = { ok: false, error: 'missing_scope', needed: 'channels:read', provided: 'chat:write' }
    expect([await call(admin), await call(admin)]).toEqual([
      [200, { id: ID, name: null }, [INFO]],
      [200, { id: ID, name: null }, [INFO]],
    ])
    expect(warn.mock.calls).toEqual([
      [`slack-channel: conversations.info ${ID} failed (conversations.info: missing_scope); it shows as its ID`],
      [`slack-channel: conversations.info ${ID} failed (conversations.info: missing_scope); it shows as its ID`],
    ])
  })

  it('without a token, answers no name and says so', async () => {
    delete env.SLACK_BOT_TOKEN
    expect(await call(admin)).toEqual([200, { id: ID, name: null }, []])
    expect(warn.mock.calls).toEqual([[`slack-channel: no SLACK_BOT_TOKEN; ${ID} shows as its ID`]])
  })

  it('refuses an id that can’t be a channel’s without asking Slack', async () => {
    expect([await call(admin, ''), await call(admin, 'U0922LQRRM0'), await call(admin, 'c0c9g547ap7')]).toEqual([
      [400, { error: 'not a channel ID: ""' }, []],
      [400, { error: 'not a channel ID: "U0922LQRRM0"' }, []],
      [400, { error: 'not a channel ID: "c0c9g547ap7"' }, []],
    ])
  })

  it('is for admins only: Slack isn’t asked for anyone else', async () => {
    expect([await call(null), await call(viewer)]).toEqual([
      [401, { error: 'unauthenticated' }, []],
      [403, { error: 'forbidden' }, []],
    ])
  })
})
