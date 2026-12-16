/**
 * Who started a run by hand, as the page can show them: the document names a starter by their own Slack emoji
 * (`trigger_emoji`, `:name:`, which each deployment's `/api/scan-runs?emoji=1` asks OA's broker for and the Slack post
 * prints), and a web page needs its image. The bot that writes the post (`DISKY_SLACK_BOT_TOKEN`) reads its workspace's
 * `emoji.list`, as the post's `workspaceCustom` does; only the starters' own entries leave here. No name or address is
 * involved: the emoji is all the page is told. One with no image (no token, a failed read, a stock emoji, one the
 * workspace lacks) is absent, and the page shows 👤.
 */
import { customEmojiUrls } from '@disk-tree/pages-kit/emoji'
import { SlackClient } from '@open-athena/thrds'
import type { Env } from './env.js'
import type { FleetDoc } from './fleetTypes.js'

/** How long a workspace's list is kept per isolate (it's large, and changes when someone uploads an emoji), and how soon
 *  after a failed read it's asked again. */
export const FACES_TTL_MS = 60 * 60_000
export const FACES_RETRY_MS = 5 * 60_000
/** The page waits for this read: a slow Slack means 👤, not a slow page. */
const TIMEOUT_MS = 3_000

/** The kept list: its answer, never the pending read (a Worker can't await another request's I/O). */
let kept: { token: string; until: number; urls: Record<string, string> } | null = null

/** Forget the kept list (tests). */
export const resetFaces = (): void => { kept = null }

async function workspaceUrls(token: string): Promise<Record<string, string>> {
  if (kept && kept.token === token && Date.now() < kept.until) return kept.urls
  try {
    const r = await new SlackClient({ token, timeoutMs: TIMEOUT_MS, retries: 0 }).api('emoji.list') as { emoji?: Record<string, unknown> }
    kept = { token, until: Date.now() + FACES_TTL_MS, urls: customEmojiUrls(r.emoji ?? {}) }
  } catch (e) {
    console.warn(`fleet faces: emoji.list failed (${e instanceof Error ? e.message : String(e)}); hand starters show as 👤`)
    kept = { token, until: Date.now() + FACES_RETRY_MS, urls: {} }
  }
  return kept.urls
}

/** The image of each hand starter's emoji in `doc`, by its `:name:`. Asks nothing when there are none. */
export async function starterFaces(env: Env, doc: FleetDoc): Promise<Record<string, string>> {
  const names = [...new Set(doc.deployments.flatMap(d => d.runs.flatMap(r => (r.trigger_emoji ? [r.trigger_emoji] : []))))]
  if (!names.length || !env.DISKY_SLACK_BOT_TOKEN) return {}
  const urls = await workspaceUrls(env.DISKY_SLACK_BOT_TOKEN)
  return Object.fromEntries(names.flatMap(n => {
    const url = urls[n.slice(1, -1)]
    return url?.startsWith('https://') ? [[n, url]] : []
  }))
}
