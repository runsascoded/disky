/** A Slack channel's name, for `/admin/slack`, which shows `#hf-usage` where it would otherwise show `C0C9G547AP7`.
 *
 *   GET /api/slack-channel?id=<C…|G…> → {id, name}                                                          admin
 *
 * `conversations.info` with the site's `SLACK_BOT_TOKEN` (`channels:read`, `groups:read` for a private one). A name read is
 * kept per isolate and token (a channel is rarely renamed); a failed read isn't, so the next page load asks again. No token,
 * a token lacking the scope, or a failed read: `name: null`, logged, and the page shows the ID. An `id` that can't be a
 * channel's: 400, and Slack isn't asked. */
import { SlackClient } from '@open-athena/thrds'
import { type Ctx, json, requireAdmin } from '../_lib/auth.js'

const CHANNEL_ID = /^[CG][A-Z0-9]{6,}$/

let cached: { token: string; names: Map<string, string> } | null = null

/** Forget the cached names (tests). */
export const resetSlackChannels = (): void => { cached = null }

/** `id`'s name, through the per-isolate cache; null when it can't be read (logged). */
export async function channelName(token: string | undefined, id: string): Promise<string | null> {
  if (!token) {
    console.warn(`slack-channel: no SLACK_BOT_TOKEN; ${id} shows as its ID`)
    return null
  }
  if (cached?.token !== token) cached = { token, names: new Map() }
  const names = cached.names
  const have = names.get(id)
  if (have !== undefined) return have
  try {
    // form-encoded: Slack's read methods ignore a JSON body's arguments (`channel` would go unsent)
    const r = await new SlackClient({ token }).api('conversations.info', { channel: id }, { form: true }) as { channel?: { name?: unknown } }
    const name = r.channel?.name
    if (typeof name !== 'string' || !name) throw new Error('no name in the answer')
    names.set(id, name)
    return name
  } catch (e) {
    console.warn(`slack-channel: conversations.info ${id} failed (${e instanceof Error ? e.message : String(e)}); it shows as its ID`)
    return null
  }
}

export const onRequestGet = async (ctx: Ctx): Promise<Response> => {
  const who = await requireAdmin(ctx)
  if (who instanceof Response) return who
  const id = new URL(ctx.request.url).searchParams.get('id') ?? ''
  if (!CHANNEL_ID.test(id)) return json({ error: `not a channel ID: ${JSON.stringify(id)}` }, 400)
  const env = ctx.env as unknown as { SLACK_BOT_TOKEN?: string }
  return json({ id, name: await channelName(env.SLACK_BOT_TOKEN, id) }, 200, { 'cache-control': 'no-store' })
}
