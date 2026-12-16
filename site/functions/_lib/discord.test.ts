/** The digest's Discord twin in a Worker (`discord.ts`, `discordify`): the requests the webhook and the bot make, a 429
 * waited out or handed back to the step, and the vocabulary's emoji as the app's. */
import { describe, expect, it } from 'vitest'
import { discordify } from '@disk-tree/pages-kit/emoji'
import { DiscordBot, DiscordRateLimited, DiscordWebhook } from './discord'

interface Sent { method: string; url: string; type: string | null; body: unknown }

/** A fetch answering each request in turn from ``answers`` (status, JSON body), recording what it was sent. */
function fakeFetch(answers: [number, unknown][]) {
  const sent: Sent[] = []
  const fetch = async (r: Request): Promise<Response> => {
    const type = r.headers.get('content-type')
    let body: unknown = null
    if (type?.startsWith('application/json')) body = await r.json()
    else if (type?.startsWith('multipart/form-data')) {
      const f = await r.formData()
      const file = f.get('files[0]') as File
      body = { payload_json: JSON.parse(f.get('payload_json') as string), file: [file.name, file.size] }
    }
    sent.push({ method: r.method, url: r.url, type: type && type.split(';')[0], body })
    const [status, json] = answers.shift()!
    return new Response(status === 204 ? null : JSON.stringify(json), { status })
  }
  return { sent, fetch }
}

const HOOK = 'https://discord.com/api/webhooks/42/secret'

describe('the Discord twin', () => {
  it('posts as a sender, into a thread, with the plot attached; edits in a thread', async () => {
    const f = fakeFetch([[200, { id: '42', channel_id: 'C9' }], [200, { id: 'm1' }], [200, { id: 'm2' }], [200, { id: 'm2' }]])
    const hook = new DiscordWebhook(HOOK, { fetch: f.fetch })
    expect(await hook.info()).toEqual({ id: '42', channel_id: 'C9' })
    expect(await hook.post('**OP**', { username: 'GCS usage — December 2026', avatarUrl: 'https://i.example/cal.png', file: { name: 'p.png', bytes: new Uint8Array(3) } })).toEqual('m1')
    expect(await hook.post('$1/mo', { threadId: 'T1', username: '12/1 — 1,000 TiB' })).toEqual('m2')
    await hook.edit('m2', '$2/mo', { threadId: 'T1' })
    const flags = { flags: 4, allowed_mentions: { parse: [] } }
    expect(f.sent).toEqual([
      { method: 'GET', url: HOOK, type: null, body: null },
      { method: 'POST', url: `${HOOK}?wait=true`, type: 'multipart/form-data', body: {
        payload_json: { content: '**OP**', ...flags, username: 'GCS usage — December 2026', avatar_url: 'https://i.example/cal.png', attachments: [{ id: 0, filename: 'p.png' }] },
        file: ['p.png', 3],
      } },
      { method: 'POST', url: `${HOOK}?wait=true&thread_id=T1`, type: 'application/json', body: { content: '$1/mo', ...flags, username: '12/1 — 1,000 TiB' } },
      { method: 'PATCH', url: `${HOOK}/messages/m2?thread_id=T1`, type: 'application/json', body: { content: '$2/mo', ...flags } },
    ])
  })

  it('the bot opens a thread and lists its app\'s emoji', async () => {
    const f = fakeFetch([[200, { id: 'T1' }], [200, { id: 'A1' }], [200, { items: [{ name: 'arrow_deg10', id: 7 }] }]])
    const bot = new DiscordBot('tok', { fetch: f.fetch })
    expect([await bot.createThread('C9', 'm1', 'GCS usage — December 2026'), await bot.appEmojis()]).toEqual(['T1', { arrow_deg10: '7' }])
    expect(f.sent.map(s => [s.method, s.url, s.body])).toEqual([
      ['POST', 'https://discord.com/api/v10/channels/C9/messages/m1/threads', { name: 'GCS usage — December 2026' }],
      ['GET', 'https://discord.com/api/v10/applications/@me', null],
      ['GET', 'https://discord.com/api/v10/applications/A1/emojis', null],
    ])
  })

  it('waits out a short 429, hands a long one back to the step, and counts every request', async () => {
    const calls: string[] = []
    const short = fakeFetch([[429, { retry_after: 0.01 }], [200, { id: 'm1' }]])
    expect(await new DiscordWebhook(HOOK, { fetch: short.fetch, beforeCall: l => calls.push(l) }).post('x')).toEqual('m1')
    expect(calls).toEqual(['POST webhook message', 'POST webhook message'])
    const long = fakeFetch([[429, { retry_after: 30 }]])
    const err = await new DiscordWebhook(HOOK, { fetch: long.fetch }).post('x').catch(e => e)
    expect([err instanceof DiscordRateLimited, err.retryAfterS, err.message]).toEqual([true, 30, 'Discord rate limit on POST webhook message: back in 30 s'])
    await expect(new DiscordWebhook(HOOK, { fetch: fakeFetch([[403, { message: 'no' }]]).fetch }).post('x')).rejects.toThrow('Discord POST webhook message: HTTP 403: {"message":"no"}')
    await expect(new DiscordWebhook(HOOK).post('x'.repeat(2001))).rejects.toThrow("Message exceeds Discord's 2000 char limit (2001 chars)")
  })

  it('writes the vocabulary\'s emoji as the app\'s, else as their stock characters', () => {
    expect(discordify(':arrow_deg10: up :arrow_deg-30: down :tada:', { arrow_deg10: '7' })).toEqual('<:arrow_deg10:7> up ↘️ down :tada:')
  })
})
