/**
 * Discord for the digest's twin thread in a Worker (specs/slack-in-workers.md; `digest.converge_discord`, thrds'
 * `DiscordWebhookClient` / `DiscordClient`, ported as far as the digest uses them): a webhook posts and edits under a
 * per-message sender (the OP with its plot attached, each reply into the thread), the bot opens the thread off the OP
 * (a webhook can't) and lists its application emoji (`discordify`'s ids).
 *
 * Each request is counted by ``beforeCall`` (a step's budget). A 429 past a step's wait is `DiscordRateLimited` (the
 * step records `retry_at`, as for Slack's); any other failure throws with the method and status, never the webhook's
 * URL (it embeds the webhook's secret token).
 */

export const DISCORD_API = 'https://discord.com/api/v10'
/** thrds' `MESSAGE_LIMIT`. */
export const MESSAGE_LIMIT = 2000
/** thrds' `MAX_FILE_BYTES`: Discord's default (non-boosted) per-file upload cap. */
export const MAX_FILE_BYTES = 8 * 1024 * 1024
/** thrds' `NO_MENTIONS`: a digest never pings anyone. */
export const NO_MENTIONS = { parse: [] as string[] }
/** `flags: 4` (SUPPRESS_EMBEDS): no link previews under a digest message. */
const SUPPRESS_EMBEDS = 4

export class DiscordRateLimited extends Error {
  constructor(readonly label: string, readonly retryAfterS: number) { super(`Discord rate limit on ${label}: back in ${retryAfterS} s`) }
}

export interface DiscordOpts {
  fetch?: (req: Request) => Promise<Response>
  /** Called before each request with its label (a step's budget). */
  beforeCall?: (label: string) => void
  /** The longest 429 a request waits out itself; past it, `DiscordRateLimited`. */
  maxRetryWaitMs?: number
}

/** A file attached to a message: its name and bytes. */
export interface Attachment { name: string; bytes: Uint8Array; type?: string }

class DiscordHttp {
  constructor(readonly o: DiscordOpts = {}) {}

  async request(label: string, url: string, init: { method: string; headers?: Record<string, string>; body?: BodyInit }): Promise<Record<string, unknown> | null> {
    const fetchFn = this.o.fetch ?? ((r: Request) => fetch(r))
    for (let attempt = 0; ; attempt++) {
      this.o.beforeCall?.(label)
      const res = await fetchFn(new Request(url, init))
      if (res.status === 429) {
        const body = (await res.json().catch(() => ({}))) as { retry_after?: number }
        const waitS = typeof body.retry_after === 'number' ? body.retry_after : 2 ** attempt
        if (attempt >= 3 || waitS * 1000 > (this.o.maxRetryWaitMs ?? 10_000)) throw new DiscordRateLimited(label, Math.ceil(waitS))
        await new Promise(r => setTimeout(r, waitS * 1000))
        continue
      }
      if (!res.ok) throw new Error(`Discord ${label}: HTTP ${res.status}: ${(await res.text()).slice(0, 300)}`)
      return res.status === 204 ? null : ((await res.json()) as Record<string, unknown>)
    }
  }
}

/** A message body as JSON, or (with a file) as multipart: `payload_json` and `files[0]` (thrds' `_files_form`). */
function messageBody(data: Record<string, unknown>, file?: Attachment): { headers?: Record<string, string>; body: BodyInit } {
  if (!file) return { headers: { 'content-type': 'application/json' }, body: JSON.stringify(data) }
  if (file.bytes.length > MAX_FILE_BYTES) throw new Error(`${file.name} is ${file.bytes.length} bytes; exceeds Discord's default ${MAX_FILE_BYTES}-byte per-file upload limit`)
  const form = new FormData()
  form.append('payload_json', JSON.stringify({ ...data, attachments: [{ id: 0, filename: file.name }] }))
  form.append('files[0]', new Blob([file.bytes], { type: file.type ?? 'image/png' }), file.name)
  return { body: form }
}

const checkLength = (content: string): void => {
  if ([...content].length > MESSAGE_LIMIT) throw new Error(`Message exceeds Discord's ${MESSAGE_LIMIT} char limit (${[...content].length} chars)`)
}

/** A webhook: its own id and channel (`GET` the webhook), posts and edits under a sender per message. */
export class DiscordWebhook {
  private readonly http: DiscordHttp
  constructor(readonly url: string, o: DiscordOpts = {}) { this.http = new DiscordHttp(o) }

  /** The webhook's id (its state's key) and channel (`discord_api.webhook_info`). */
  async info(): Promise<{ id: string; channel_id: string }> {
    const r = await this.http.request('GET webhook', this.url, { method: 'GET' })
    return { id: String(r!['id']), channel_id: String(r!['channel_id']) }
  }

  /** Post ``content`` as ``username`` with ``avatarUrl`` (into ``threadId``, when given); returns the message id. */
  async post(content: string, o: { threadId?: string; username?: string; avatarUrl?: string; file?: Attachment } = {}): Promise<string> {
    checkLength(content)
    const data: Record<string, unknown> = { content, flags: SUPPRESS_EMBEDS, allowed_mentions: NO_MENTIONS }
    if (o.username !== undefined) data['username'] = o.username
    if (o.avatarUrl !== undefined) data['avatar_url'] = o.avatarUrl
    const url = `${this.url}?wait=true${o.threadId ? `&thread_id=${o.threadId}` : ''}`
    const r = await this.http.request('POST webhook message', url, { method: 'POST', ...messageBody(data, o.file) })
    return String(r!['id'])
  }

  /** Edit message ``id`` to ``content`` (in ``threadId``, when it's there); ``file`` replaces its attachments, none
   *  keeps them. */
  async edit(id: string, content: string, o: { threadId?: string; file?: Attachment } = {}): Promise<void> {
    checkLength(content)
    const data: Record<string, unknown> = { content, flags: SUPPRESS_EMBEDS, allowed_mentions: NO_MENTIONS }
    const url = `${this.url}/messages/${id}${o.threadId ? `?thread_id=${o.threadId}` : ''}`
    await this.http.request(`PATCH webhook message ${id}`, url, { method: 'PATCH', ...messageBody(data, o.file) })
  }
}

/** The bot: opens a thread off a message, lists its application's emoji. */
export class DiscordBot {
  private readonly http: DiscordHttp
  private appId: string | null = null
  constructor(readonly token: string, o: DiscordOpts = {}) { this.http = new DiscordHttp(o) }

  private call(label: string, method: string, path: string, body?: unknown) {
    return this.http.request(label, `${DISCORD_API}${path}`, {
      method, headers: { authorization: `Bot ${this.token}`, ...(body === undefined ? {} : { 'content-type': 'application/json' }) },
      ...(body === undefined ? {} : { body: JSON.stringify(body) }),
    })
  }

  /** A thread off message ``messageId`` in ``channelId`` named ``name``; returns its id. */
  async createThread(channelId: string, messageId: string, name: string): Promise<string> {
    return String((await this.call('POST thread', 'POST', `/channels/${channelId}/messages/${messageId}/threads`, { name }))!['id'])
  }

  /** This app's application emoji as `{name: id}` (`DiscordClient.app_emojis`). */
  async appEmojis(): Promise<Record<string, string>> {
    this.appId ??= String((await this.call('GET application', 'GET', '/applications/@me'))!['id'])
    const r = await this.call('GET application emoji', 'GET', `/applications/${this.appId}/emojis`)
    const items = (Array.isArray(r) ? r : (r?.['items'] as unknown[] | undefined) ?? []) as { name: string; id: string | number }[]
    return Object.fromEntries(items.map(e => [e.name, String(e.id)]))
  }
}
