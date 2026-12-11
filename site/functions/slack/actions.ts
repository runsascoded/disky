/**
 * POST /slack/actions — Slack interactivity for the staged-deletion thread
 * (specs/done/staged-slack.md). Nothing acts from Slack: dry runs, deletes and
 * rejecting a batch are `/staged`'s, behind a site session. The thread's
 * messages carry links, no buttons; the ones posted before that still do, and
 * Slack keeps calling here for them. A click on one that used to act
 * (`staged_dry`, `staged_reject`, `staged_real`) is answered, to the clicker
 * alone, with where to do it. Their URL buttons opened a page already: acked.
 *
 * The request is verified with the app's signing secret and nothing else is
 * asked: no D1, no Slack profile, no one's permissions. Unconfigured (no
 * signing secret) it answers 503.
 */
import { verifySlackSignature } from '../_lib/slack.js'

interface PagesCtx { request: Request; env: { SLACK_SIGNING_SECRET?: string }; waitUntil: (p: Promise<unknown>) => void }

interface BlockActions {
  type: string
  response_url?: string
  actions: { action_id: string }[]
}

/** What a click on an old message's button is told, by its `action_id`. */
const SAID: Record<string, string> = {
  staged_dry: 'Slack no longer starts dry runs',
  staged_reject: 'Slack no longer rejects batches',
  staged_real: 'Slack no longer starts deletes',
}

async function tell(url: string | undefined, text: string): Promise<void> {
  if (!url) return
  await fetch(url, { method: 'POST', headers: { 'content-type': 'application/json' }, body: JSON.stringify({ response_type: 'ephemeral', replace_original: false, text }) })
    .catch(() => undefined)
}

export const onRequestPost = async (ctx: PagesCtx): Promise<Response> => {
  const { env, request } = ctx
  if (!env.SLACK_SIGNING_SECRET) return new Response('slack actions not configured', { status: 503 })
  const body = await request.text()
  const ok = await verifySlackSignature(env.SLACK_SIGNING_SECRET, request.headers.get('x-slack-request-timestamp'), request.headers.get('x-slack-signature'), body)
  if (!ok) return new Response('bad signature', { status: 401 })
  const raw = new URLSearchParams(body).get('payload')
  let p: BlockActions
  try { p = JSON.parse(raw ?? '') as BlockActions } catch { return new Response('bad payload', { status: 400 }) }
  const clicked = p.type === 'block_actions' ? p.actions?.[0]?.action_id : undefined
  if (clicked && Object.hasOwn(SAID, clicked)) {
    ctx.waitUntil(tell(p.response_url, `${SAID[clicked]}, and this click did nothing. Use <${new URL(request.url).origin}/staged|the staged page>.`))
  }
  return new Response('', { status: 200 })
}
