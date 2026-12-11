// `/slack/actions`: nothing acts from Slack. A click on a button still in an old message (Dry-run, Reject, Delete for real…)
// is told, alone, to use `/staged`; the request is verified and nothing else is asked.
import { afterEach, describe, expect, it, vi } from 'vitest'
import { onRequestPost } from './actions'

afterEach(() => { vi.unstubAllGlobals() })

const SITE = 'https://site.example.test'
const RESPOND = 'https://hooks.slack.test/respond'
const SECRET = 'signing'

/** POST a payload signed with `secret`: the answer, and every request the handler made (URL, body). */
async function post(payload: unknown, { secret = SECRET, env = { SLACK_SIGNING_SECRET: SECRET } as { SLACK_SIGNING_SECRET?: string } } = {}) {
  const asked: [string, unknown][] = []
  vi.stubGlobal('fetch', vi.fn(async (url: string, init?: RequestInit) => { asked.push([url, JSON.parse(String(init!.body))]); return new Response('ok') }))
  const body = new URLSearchParams({ payload: JSON.stringify(payload) }).toString()
  const ts = String(Math.floor(Date.now() / 1000))
  const key = await crypto.subtle.importKey('raw', new TextEncoder().encode(secret), { name: 'HMAC', hash: 'SHA-256' }, false, ['sign'])
  const mac = await crypto.subtle.sign('HMAC', key, new TextEncoder().encode(`v0:${ts}:${body}`))
  const signature = `v0=${[...new Uint8Array(mac)].map(b => b.toString(16).padStart(2, '0')).join('')}`
  const waits: Promise<unknown>[] = []
  const res = await onRequestPost({
    request: new Request(`${SITE}/slack/actions`, { method: 'POST', headers: { 'x-slack-request-timestamp': ts, 'x-slack-signature': signature }, body }),
    env,
    waitUntil: p => { waits.push(p) },
  })
  await Promise.all(waits)
  return { status: res.status, body: await res.text(), asked }
}
const click = (action_id: string, o: Record<string, unknown> = {}) => ({ type: 'block_actions', user: { id: 'U1' }, response_url: RESPOND, actions: [{ action_id, value: '1:r3' }], ...o })
const OK = { status: 200, body: '', asked: [] }

it.each([
  ['staged_dry', 'Slack no longer starts dry runs'],
  ['staged_reject', 'Slack no longer rejects batches'],
  ['staged_real', 'Slack no longer starts deletes'],
])('an old `%s` button does nothing, and links its clicker to /staged', async (action, said) => {
  expect(await post(click(action))).toEqual({
    ...OK,
    asked: [[RESPOND, { response_type: 'ephemeral', replace_original: false, text: `${said}, and this click did nothing. Use <${SITE}/staged|the staged page>.` }]],
  })
})

it.each<[string, unknown]>([
  ['an old link button (the page is already open)', click('staged_open')],
  ["an old delete link (the same)", click('staged_delete_link')],
  ['an action of no message of ours', click('toString')],
  ['a click with nowhere to answer', click('staged_dry', { response_url: undefined })],
  ['no actions', click('', { actions: [] })],
  ['another interaction', { type: 'view_submission', response_url: RESPOND }],
])('%s: acked, nothing asked', async (_, payload) => {
  expect(await post(payload)).toEqual(OK)
})

describe('before any of that', () => {
  it('a bad signature is a 401', async () => {
    expect(await post(click('staged_dry'), { secret: 'other' })).toEqual({ status: 401, body: 'bad signature', asked: [] })
  })
  it('no signing secret is a 503', async () => {
    expect(await post(click('staged_dry'), { env: {} })).toEqual({ status: 503, body: 'slack actions not configured', asked: [] })
  })
})
