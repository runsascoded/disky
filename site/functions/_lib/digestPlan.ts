/**
 * A digest re-apply's dry run in a Worker (specs/slack-in-workers.md, phase 1 item 10): the selected messages'
 * edits as a thrds bulk-rewrite plan, the plan `/admin/slack` reviews and applies a selection of
 * (`/api/digest-reapply/<job>/{plan,check,apply}`), as `dt-cloud digest -n -j` writes it (`digest.rewrite_plan`,
 * `edit_desired`, `keep_live_images`), and the CLI's dry-run text beside it; a switch's plan as the CLI prints it
 * (`formatSwitchPlan`).
 *
 * Pure but for `rewritePlan`'s Slack reads (`findIds`).
 */
import { findIds, plan, planCounts, type RewritePlan, type SlackClient } from '@open-athena/thrds'
import { fallback, type Have } from '@disk-tree/pages-kit/emoji'
import type { Change, SwitchPlan } from './digestConverge.js'
import { editPayload } from './digestWire.js'

type Block = Record<string, unknown>
export interface Desired { text: string; blocks?: Block[] | null }

/** ``body`` (the digest's markdown) as a converge's `chat.update` sends it (`editPayload`), as a rewrite target: its
 *  text and its blocks (sections and image blocks), or the text alone when the edit carries none. The sender is left
 *  unset, so a `sender` reply plans as an edit, never a repost. */
export function editDesired(channel: string, body: string, bust?: string): Desired {
  const p = editPayload(channel, '0', body, bust === undefined ? {} : { bust })
  const blocks = p['blocks'] as Block[]
  return blocks.length ? { text: p['text'] as string, blocks } : { text: p['text'] as string }
}

/** ``desired`` with each image block's URL replaced by the live message's for the same file (matched by the URL path's
 *  last segment): the digest's images are named by their content, but a render carries a fresh cache-buster, so an
 *  unchanged image would otherwise plan as an edit. An image the live message doesn't carry keeps its new URL. */
export function keepLiveImages(desired: Desired, live: Block[] | null | undefined): Desired {
  if (!desired.blocks || !live?.length) return desired
  const name = (url: string): string => new URL(url).pathname.split('/').at(-1) ?? ''
  const have = new Map(live.filter(b => b['type'] === 'image' && typeof b['image_url'] === 'string').map(b => [name(b['image_url'] as string), b['image_url'] as string]))
  return {
    ...desired,
    blocks: desired.blocks.map(b => {
      const url = b['type'] === 'image' ? b['image_url'] : undefined
      return typeof url === 'string' && have.has(name(url)) ? { ...b, image_url: have.get(name(url)) } : b
    }),
  }
}

/** The plan of ``changes``: each change's message as read from Slack, planned to its new body after the workspace's
 *  emoji fallback (``have``), as a converge would post it; a found message without a change is skipped. */
export async function rewritePlan(slack: SlackClient, channel: string, changes: readonly Change[], have: Have, bust?: string): Promise<RewritePlan> {
  const want = new Map(changes.map(c => [c.ts, editDesired(channel, fallback(c.body, have), bust)]))
  return plan(await findIds(slack, changes.map(c => c.ts), { channel }), f => {
    const d = want.get(f.ts)
    return d ? keepLiveImages(d, f.content.blocks as Block[] | null | undefined) : { skip: 'not selected' }
  })
}

/** A plan's actions by kind, `edit 1, noop 2` (the kinds it has). */
export const planSummary = (p: RewritePlan): string =>
  Object.entries(planCounts(p)).filter(([, n]) => n).map(([k, n]) => `${k} ${n}`).join(', ')

/** The dry run's text, as the CLI prints it: the run, each change with its body, the plan's summary. */
export function dryRunText(month: string, channel: string, variant: string, changes: readonly Change[], p: RewritePlan | null): string {
  return [
    `digest ${month} in ${channel} (${variant}): ${changes.length} to edit; dry-run, nothing edited`,
    ...changes.flatMap(c => [`  ${c.what === 'op' ? 'OP' : c.what}  ts=${c.ts}`, ...c.body.split('\n').map(l => `    ${l}`)]),
    ...(p ? [`plan: ${planSummary(p) || 'nothing found'}`] : []),
  ].join('\n')
}

/** A string as Python's `repr` writes it (single quotes, unless it holds one and no double quote). */
export function pyRepr(s: string): string {
  const q = s.includes("'") && !s.includes('"') ? '"' : "'"
  return `${q}${s.replaceAll('\\', '\\\\').replaceAll(q, `\\${q}`).replaceAll('\n', '\\n')}${q}`
}

/** What deleting a reply loses, as the dry run prints it. */
function lostText(d: SwitchPlan['delete'][number]): string {
  const bits = [
    ...(d.reactions?.length ? [d.reactions.map(r => `:${r.name}: ${r.count}`).join(' ')] : []),
    ...(d.replies ? [`${d.replies} replies of its own`] : []),
    ...(d.files ? [`${d.files} file(s)`] : []),
    ...(d.links?.length ? [`linked from ${d.links.map(h => `#${h.channel} by ${h.author}`).join(', ')}`] : []),
  ]
  return bits.length ? `  (${bits.join('; ')})` : ''
}

/** `digest_switch.format_switch_plan`: a switch's dry run as the CLI prints it. */
export function formatSwitchPlan(p: SwitchPlan): string {
  return [
    `digest ${p.month} in ${p.channel}: switch ${p.from} -> ${p.to}; dry-run, nothing posted, edited or deleted`,
    ...p.notes.map(n => `  note: ${n}`),
    `  replies to edit in place: ${p.edit.length}`,
    ...p.edit.map(e => `    ${e.key}  ts=${e.ts}  ${pyRepr(e.was)} -> ${e.to} ${pyRepr(e.headline)}`),
    `  replies to post (${p.to}): ${p.post.length}`,
    ...p.post.map(x => `    ${x.key}  ${x.scan}  ${pyRepr(x.headline)}`),
    `  replies to delete (${p.from}): ${p.delete.length}`,
    ...p.delete.map(d => `    ${d.key}  ts=${d.ts}${lostText(d)}`),
    ...(p.thread_read ? [] : ["  thread not read (no Slack token): people's replies it would move, and what deleted replies lose, not checked"]),
    ...(p.delete.length && !p.links_checked ? ['  links not checked (no SLACK_SEARCH_TOKEN): a link elsewhere to a deleted reply would break'] : []),
    ...(p.reorder.length ? [`  held unless reorder is allowed: ${p.reorder.length} people's replies would end up above the new replies`, ...p.reorder.map(r => `    ts=${r.ts} by ${r.user}`)] : []),
  ].join('\n')
}
