/**
 * The staged-deletion review loop in Slack (specs/done/staged-slack.md): one thread
 * per staged plan: a new thread in the deployment's staged channel (`stagedChannel`: `SLACK_STAGED_CHANNEL`, else
 * `SLACK_ADMIN_CHANNEL`), a plan's thread staying in the channel it started in (a moved `SLACK_STAGED_CHANNEL` takes
 * the threads that start after it, not the ones already running). The parent message is re-rendered on
 * every event (counts, size, the latest dry-run, whether it still matches the
 * plan); each event is a reply, a stage's naming its paths. Nothing here acts: the
 * messages link to `/staged`, where dry runs, deletes and unstaging are. A stager's stages within
 * `COALESCE_S` of their reply's last update edit that one reply in place. A ✅
 * on the parent (or an emptied queue) moves the plan to a new thread on the
 * next event. Automatic posts name people in plain text, never by mention.
 * The pure parts (`renderParent`, `stageReply`, the event texts) are what the
 * unit tests pin; the rest is Slack + D1 I/O,
 * best-effort — a Slack failure never fails the gesture that caused it.
 */
import type { D1Database } from '@cloudflare/workers-types'
import type { RunOutcome } from '../../src/runs.js'
import { batchDeletions, type DeletedPath, type FinishedRun, openPlanId, planDigest, planHistory, planItemLines, planRuns, type RunRow, scanDeletions, unstageDeleted } from './plans.js'
import { withoutDeleted } from '../../src/stagedScan.js'
import { slackApi, slackPeople, type SlackPerson, slackReady, stagedChannel, type SlackEnv, type SlackResult } from './slack.js'
import { badgedAvatarUrl, badgeOf, type Badge } from './badgedAvatar.js'
import type { Env } from './auth.js'
import { runHasNoUndo, runPromisedNothing, undoneText, type UndoUnavailable, undoUnavailableText } from '../../src/softDelete.js'
import { runUndoNow } from './softDeleteNow.js'
import { pathScans, storeReady } from './index.js'
import { MAX_PREFIXES, type PrefixStat, prefixesAt } from './prefixes.js'
import { expDay, IMAGE_TTL_DAYS, imagePath, ogKey } from './og/sign.js'
import { imageParams } from './og/cred.js'
import { serverToken } from './og/tokens.js'
import { canonId, loadRegistry } from './identity.js'
import type { Registry } from '../../src/identityRegistry.js'
import { BATCH_GAP_S } from './batchGroups.js'
import { slackEmojiClient } from '@open-athena/auth/oidc'
import { Memo, reqOf } from './shared.js'
import { lastRunOutcome } from './sweepOutcome.js'
import { slackPermalink } from './activityShape.js'

export type { RunRow }

export const fmtBytes = (n: number): string => {
  const u = ['B', 'KiB', 'MiB', 'GiB', 'TiB', 'PiB']
  let i = 0
  let v = n
  while (v >= 1024 && i < u.length - 1) { v /= 1024; i++ }
  return `${i ? v.toFixed(1) : v} ${u[i]}`
}
const fmtN = (n: number): string => n.toLocaleString('en-US')
/** A count at a glance: `33.9M`, exact below a million. */
const fmtCount = (n: number): string => n < 1e6 ? fmtN(n) : n < 1e9 ? `${(n / 1e6).toFixed(1)}M` : `${(n / 1e9).toFixed(1)}B`
const utc = (ts: number): string => new Date(ts * 1000).toISOString().slice(0, 16).replace('T', ' ') + 'Z'
const plural = (n: number, one: string, many = `${one}s`): string => `${fmtN(n)} ${n === 1 ? one : many}`

/** `s` in Slack's markup as itself: no link, mention or entity of its own. */
const esc = (s: string): string => s.replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
/** `s` as a code span. */
const code = (s: string): string => `\`${esc(s.replace(/`/g, "'"))}\``
/** The staged page, or one batch of it, opened and scrolled to (`src/stagedParams.ts` `sectionOfHash`). */
const stagedUrl = (siteUrl: string, batch?: number): string => `${siteUrl}/staged${batch == null ? '' : `#batch-${batch}`}`

/** Lowercased email → how automatic posts name them (their Slack name; absent
 *  = the email's local part). Never a mention: these posts notify no one. */
export type Names = Record<string, string>
/** Lowercased email → that person's Slack emoji (`:name:`, OA's broker: `slackEmojiClient`), shown before their name in
 *  the parent's text. Absent: the name alone. */
export type Faces = Record<string, string>

export interface ParentView {
  planId: number
  siteUrl: string
  items: number
  batches: number
  stagers: string[]
  runs: RunRow[]
  digest: string
  closed: boolean
  names?: Names
  /** The staged set's size at the latest scan. */
  size?: Sized
  /** The plan's share card (a signed, full-tier `/og/staged.png` URL). */
  image?: string
  /** What is still queued: the items no real run has deleted (the title and
   *  "staged by"). */
  queued?: { items: number; batches: number; stagers: string[] }
  /** What real runs deleted since this thread's parent was posted (`threadDeleted`). Absent: nothing yet, or a parent
   *  about to be posted (a new thread starts with no history). Present, the counts split into staged (deleted + left),
   *  deleted and left, so the parent keeps what happened in its thread. */
  done?: Deleted
  /** With `done`: who staged in this thread, those whose items are all deleted included (`queued.stagers` names only
   *  the queued items'). */
  stagedBy?: string[]
  /** Unix seconds: whether a real run is still undoable (default: now). */
  now?: number
  /** People's Slack emoji, shown before their names. */
  faces?: Faces
  /** What the thread staged, as the parent names it (`topFolders`): the prefixes its real runs deleted (sized by what
   *  they deleted) and those still staged and non-empty (sized at the scan). Absent: no paths line. */
  paths?: { prefixes: string[]; stats: Record<string, PrefixStat> }
  /** What the last real run's run dir says of its totals (`lastRunOutcome`); absent or null: nothing to add. */
  lastOutcome?: RunOutcome | null
  /** The last real run's recorded undo can't be done now: soft delete is off on a bucket it deleted from (`runUndoNow`). Absent
   *  or null: not known off. */
  undoUnavailable?: UndoUnavailable | null
  /** Nothing says whether its buckets' soft delete is still on (no reading, or none of a bucket of it): the deadline is
   *  stated as depending on it. Absent: every bucket of it is on as of the reading, or an executor that needs none. */
  undoUnseen?: boolean
}

/** A staged set at one scan: totals and its largest owners (by display name). */
export interface Sized {
  scan: string
  b: number
  o: number
  /** Prefixes with nothing left at `scan` (`emptyAt`): left out of every
   *  count, and named apart. */
  empty: number
  owners: { label: string; b: number }[]
}

/** What a thread's real runs deleted (`threadDeleted`): distinct prefixes, and their bands' totals. */
export interface Deleted {
  prefixes: number
  b: number
  o: number
  /** Objects they held back (`CompletionBand.held`: changed since staging, left in place); absent: none. */
  held?: number
  runs: number
  actors: string[]
}

/** What a run, a batch or a thread held back, as each of their posts says it; '' when nothing. */
const heldNote = (held: number | undefined): string => held ? ` · *${fmtCount(held)} held back* (changed since staging)` : ''

const who = (email: string, names?: Names): string => names?.[email.toLowerCase()] ?? email.replace(/@.*$/, '')
/** `who`, with their Slack emoji before it when the broker knows one. */
const whoFace = (email: string, names?: Names, faces?: Faces): string => {
  const f = faces?.[email.toLowerCase()]
  return f ? `${f} ${who(email, names)}` : who(email, names)
}

/** A staged prefix with nothing under it at the scan (no bytes, no objects;
 *  absent from the lookup): `/staged`'s "Empty at scan". Not counted as staged. */
export const emptyAt = (st: PrefixStat | undefined): boolean => !st || (!st.bytes && !st.objects)

/** The queue's total, as the parent's first line states it: `4,886 prefixes · 51.0 TiB · 179.3M objects* at scan 2026-10-02`
 *  (unsized: the prefixes alone). */
export const totalLine = (items: number, z?: Sized): string => {
  const prefixes = plural(items, 'prefix', 'prefixes')
  return z ? `*${prefixes} · ${fmtBytes(z.b)} · ${fmtCount(z.o)} objects* at scan ${z.scan}` : `*${prefixes}*`
}

/** The parent's counts. Nothing deleted in its thread: the queue's total (`totalLine`). Once a real run deleted some of
 *  it: what was deleted and by whom, then what is left; everything deleted: one line saying so. A run that held objects
 *  back (changed since staging) never reads as "all deleted": it says what it held back, under a warning. */
export function tallyLines(items: number, z: Sized | undefined, done: Deleted | undefined, names?: Names, faces?: Faces): string[] {
  if (!done) return [totalLine(items, z)]
  const runs = `${plural(done.runs, 'real run')}: ${done.actors.map(e => whoFace(e, names, faces)).join(', ')}`
  const what = `${plural(done.prefixes, 'prefix', 'prefixes')} · ${fmtCount(done.o)} objects (${runs})`
  const held = heldNote(done.held)
  if (!items) return [held ? `:warning: *reviewed*: deleted *${fmtBytes(done.b)}* · ${what}${held}` : `:white_check_mark: *all deleted*: *${fmtBytes(done.b)}* · ${what}`]
  return [`${held ? ':warning:' : ':white_check_mark:'} deleted *${fmtBytes(done.b)}* · ${what}${held}`, `left: ${totalLine(items, z)}`]
}

/** The lines under the total: the largest owners only when they hold most of it (a few names beside a mostly unowned
 *  total say nothing), and how many staged prefixes were empty at the scan. */
export function sizeNotes(z: Sized): string[] {
  const named = z.owners.reduce((n, o) => n + o.b, 0)
  return [
    ...(z.owners.length && 2 * named >= z.b ? [`owners: ${z.owners.map(o => `${o.label} ${fmtBytes(o.b)}`).join(', ')}`] : []),
    ...(z.empty ? [`+${plural(z.empty, 'staged prefix', 'staged prefixes')} empty at scan, not counted`] : []),
  ]
}

/** The plan's newest real run. */
const lastRealRun = (runs: readonly RunRow[]): RunRow | undefined => [...runs].filter(r => r.mode === 'real').sort((a, b) => b.started_ts - a.started_ts)[0]

/** What a real run's event says of undo: that it was undone (nothing is left to qualify), or its window (or, `unavailable`, that
 * soft delete is off now where it deleted; after a partial undo, the rest's), that it has none, or (no record either way) nothing. */
const undoNote = (r: RunRow, unavailable?: UndoUnavailable | null): string => {
  const undone = undoneText(r)
  const since = undone ? `; since ${undone}` : ''
  if (r.undo_state === 'full') return since
  return since + (r.undo_deadline ? unavailable ? `; ${undoUnavailableText(unavailable)}` : `${since ? ', the rest' : ';'} undoable until ${utc(r.undo_deadline)} (www)`
    : runPromisedNothing(r) && r.mode === 'real' ? '; no undo promised (no soft-delete minimum)'
    : runHasNoUndo(r) ? '; no undo (soft delete off)' : '')
}

/** …and the parent's line for its last real run, inside the window it recorded (`deadline`). */
const undoClause = (r: RunRow, deadline: number, v: Pick<ParentView, 'undoUnavailable' | 'undoUnseen'>): string => {
  const undone = undoneText(r)
  const since = undone ? `, since ${undone}` : ''
  if (r.undo_state === 'full') return since
  return since + (v.undoUnavailable ? `; ${undoUnavailableText(v.undoUnavailable)}`
    : `${since ? '; the rest' : ','} undoable until ${utc(deadline)}${v.undoUnseen ? ' if the buckets\' soft delete is still on (this site can\'t see it)' : ''}`)
}

const byLine = (stagers: readonly string[], names?: Names, faces?: Faces): string => stagers.length ? `staged by ${stagers.map(e => whoFace(e, names, faces)).join(', ')}` : 'nothing staged'

/** The staged paths' line (`topFolders` of `paths`), or none. */
const pathsLine = (paths?: ParentView['paths']): string[] => paths?.prefixes.length ? [topFolders(paths.prefixes, paths.stats, 3)] : []

/** The title with who staged beside it, then the counts (`tallyLines`), the largest staged paths, and the size notes:
 *  a few short lines, each saying one thing. */
function titled(title: string, stagers: readonly string[], items: number, v: Pick<ParentView, 'size' | 'done' | 'names' | 'faces' | 'paths'>): string[] {
  return [`${title} · ${byLine(stagers, v.names, v.faces)}`, ...tallyLines(items, v.size, v.done, v.names, v.faces), ...pathsLine(v.paths), ...(v.size ? sizeNotes(v.size) : [])]
}

/** The thread's parent message: `{ text, blocks }` for chat.postMessage / chat.update. */
export function renderParent(v: ParentView): { text: string; blocks: unknown[] } {
  const q = v.queued ?? { items: v.items, batches: v.batches, stagers: v.stagers }
  const page = stagedUrl(v.siteUrl)
  const title = v.closed ? `*<${page}|Staged plan #${v.planId}>* (closed)` : `*<${page}|Staged for deletion>* · plan #${v.planId}`
  const head = titled(title, v.done && v.stagedBy ? v.stagedBy : q.stagers, q.items, v)
  const now = v.now ?? Math.floor(Date.now() / 1000)
  // Only what bears on the current set: a dry-run of a set since changed, or a real run past its undo window, is history (the thread and www keep it).
  const latestDry = [...v.runs].filter(r => r.mode === 'dry').sort((a, b) => b.started_ts - a.started_ts)[0]
  const dryLine = !latestDry ? null
    : latestDry.finished_ts == null ? `Dry-run running (${who(latestDry.actor, v.names)}, scan ${latestDry.scan}).`
    : latestDry.plan_digest === '' ? `Latest dry-run (\`${latestDry.run_id}\`) ended without a result.`
    : latestDry.plan_digest === v.digest ? `Latest dry-run would delete *${fmtBytes(latestDry.deleted_bytes)}* / ${fmtN(latestDry.deleted_objects)} objects (scan ${latestDry.scan}) — matches the current plan.`
    : null
  const lastReal = lastRealRun(v.runs)
  const realLine = !lastReal ? null
    : lastReal.finished_ts == null ? `Real run in progress (${who(lastReal.actor, v.names)}).`
    : lastReal.undo_deadline != null && lastReal.undo_deadline > now ? `Last real run ${v.lastOutcome?.unread ? 'recorded' : v.lastOutcome?.attempted ? 'attempted' : 'deleted'} ${v.lastOutcome?.totals === 'lower-bound' ? 'at least ' : ''}${fmtBytes(lastReal.deleted_bytes)} / ${fmtN(lastReal.deleted_objects)} objects${undoClause(lastReal, lastReal.undo_deadline, v)}.${skipsLine(v.lastOutcome ?? undefined)}`
    : null
  const status = [dryLine, realLine].filter(Boolean).join('\n')
  const blocks = [
    { type: 'section', text: { type: 'mrkdwn', text: head.join('\n') } },
    // Slack refuses a section with no text.
    ...(status ? [{ type: 'section', text: { type: 'mrkdwn', text: status } }] : []),
    ...(v.image && (v.items || v.done) ? [{ type: 'image', image_url: v.image, alt_text: `Plan #${v.planId}: what its thread staged, as a treemap` }] : []),
  ]
  return { text: `Staged for deletion: plan #${v.planId}, ${plural(q.items, 'prefix', 'prefixes')}`, blocks }
}

type ParentMessage = ReturnType<typeof renderParent>

/** Post (`ts` null) or update the parent, what it says landing even when its card can't: Slack fetches an image block's
 *  URL during the call and refuses the whole message (`invalid_blocks`) when that fails or outlasts its wait, as a new
 *  card's cold render over a large plan can. Then the text goes without the card, the card is rendered (its colo copy is
 *  what Slack's next fetch reads), and the card is put back. */
export async function sendParent(env: SlackEnv, channel: string, ts: string | null, parent: ParentMessage): Promise<SlackResult> {
  const send = (at: string | null, m: ParentMessage): Promise<SlackResult> => at
    ? slackApi(env, 'chat.update', { channel, ts: at, ...m })
    : slackApi(env, 'chat.postMessage', { channel, ...m, ...PLAN_SENDER, unfurl_links: false })
  const got = await send(ts, parent)
  const image = (parent.blocks as { type: string; image_url?: string }[]).find(b => b.type === 'image')?.image_url
  if (got.ok || got.error !== 'invalid_blocks' || !image) return got
  const bare = await send(ts, { ...parent, blocks: (parent.blocks as { type: string }[]).filter(b => b.type !== 'image') })
  const at = ts ?? bare.ts
  if (!bare.ok || !at) return bare
  const rendered = await fetch(image).then(r => r.arrayBuffer().then(() => r.ok)).catch(() => false)
  if (rendered) await send(at, parent)
  return bare
}

/** The old parent once its plan moved to a new thread (`link`: the new parent), keeping what the thread staged, deleted
 *  and left when it ended (`summary`: `closedSummary`'s lines). */
export function closedParent(planId: number, siteUrl: string, link: string | null, summary: readonly string[] = [], image?: string): { text: string; blocks: unknown[] } {
  const to = link ? `<${link}|a new thread>` : 'a new thread'
  return {
    text: `Staged plan #${planId}: continued in a new thread`,
    blocks: [
      { type: 'section', text: { type: 'mrkdwn', text: [`*<${stagedUrl(siteUrl)}|Staged plan #${planId}>* · this thread is done; continued in ${to}.`, ...summary].join('\n') } },
      ...(image ? [{ type: 'image', image_url: image, alt_text: `Plan #${planId}: what this thread staged, as a treemap` }] : []),
    ],
  }
}

/** A closing thread's counts as it ended (`closedParent`): what `renderParent` would show under its title (who staged
 *  first, then the counts, paths and notes). */
export function closedSummary(items: number, stagers: readonly string[], v: Pick<ParentView, 'size' | 'done' | 'names' | 'faces' | 'paths'>): string[] {
  return [byLine(stagers, v.names, v.faces), ...tallyLines(items, v.size, v.done, v.names, v.faces), ...pathsLine(v.paths), ...(v.size ? sizeNotes(v.size) : [])]
}

const unscheme = (p: string): string => p.replace(/^[a-z0-9]+:\/\//, '')
/** `p`'s parent folder (`gs://b/x/y/` → `gs://b/x/`); a bucket root is its own. */
const parentOf = (p: string): string => {
  const s = p.replace(/\/$/, '')
  const i = s.lastIndexOf('/')
  return i > s.indexOf('://') + 2 ? s.slice(0, i + 1) : p
}
/** A path for a phone-width line: past `max` chars, the bucket, `…`, and the
 *  last two folders. */
export function shortPath(p: string, max = 48): string {
  const s = unscheme(p)
  if (s.length <= max) return s
  const segs = s.replace(/\/$/, '').split('/')
  return segs.length > 3 ? `${segs[0]}/…/${segs.slice(-2).join('/')}/` : s
}

/** The largest few folders of a staged set, as one line: the prefixes
 *  themselves when there are at most `n`, else grouped by parent folder (a
 *  folder holding one staged prefix shows that prefix). By bytes at the scan,
 *  or, unsized (`stats` null), by how many prefixes. */
export function topFolders(prefixes: readonly string[], stats: Record<string, PrefixStat> | null, n = 3): string {
  const groups = new Map<string, { k: number; b: number; only: string }>()
  for (const p of prefixes) {
    const key = prefixes.length <= n ? p : parentOf(p)
    const g = groups.get(key)
    const b = stats?.[p]?.bytes ?? 0
    if (g) { g.k++; g.b += b } else groups.set(key, { k: 1, b, only: p })
  }
  const sorted = [...groups].sort(([ka, a], [kb, b]) => (stats ? b.b - a.b : 0) || b.k - a.k || (ka < kb ? -1 : ka > kb ? 1 : 0))
  const top = sorted.slice(0, n).map(([key, g]) => ({ path: unscheme(g.k === 1 ? g.only : key), g }))
  // The folder every shown path shares, named once; each path then reads
  // from there, so what tells them apart (usually a run name) survives.
  const shared = top.length > 1 ? commonFolder(top.map(t => t.path)) : ''
  const root = shared.split('/').filter(Boolean).length > 1 ? shared : ''  // just the bucket: not worth a line of its own
  const shown = top.map(({ path, g }) => {
    const name = code(root ? relPath(path.slice(root.length)) : shortPath(path))
    const count = g.k > 1 ? ` (${fmtN(g.k)})` : ''
    return `${name}${count}${stats ? ` ${fmtBytes(g.b)}` : ''}`
  })
  const more = sorted.length - shown.length
  return (root ? `in ${code(shortPath(root))}: ` : '') + shown.join(', ') + (more > 0 ? `, +${fmtN(more)} more` : '')
}

/** The deepest folder (ending in `/`) that every path lies under; '' if none. */
export function commonFolder(paths: readonly string[]): string {
  if (!paths.length) return ''
  let c = paths[0]
  for (const p of paths.slice(1)) { let i = 0; while (i < c.length && i < p.length && c[i] === p[i]) i++; c = c.slice(0, i) }
  const cut = c.lastIndexOf('/')
  const root = cut < 0 ? '' : c.slice(0, cut + 1)
  // A shown path equal to the root would read as empty: back off one level.
  return paths.some(p => p === root) ? root.slice(0, root.slice(0, -1).lastIndexOf('/') + 1) : root
}

/** A path relative to a shared folder, for a phone-width line: past `max`
 *  chars, its first folder (the one that tells siblings apart; a long one
 *  elided in its middle), `…`, and its last. */
export function relPath(rel: string, max = 52): string {
  if (rel.length <= max) return rel
  const segs = rel.replace(/\/$/, '').split('/')
  const first = segs[0].length > 40 ? `${segs[0].slice(0, 24)}…${segs[0].slice(-14)}` : segs[0]
  return segs.length === 1 ? `${first}/` : segs.length === 2 ? `${first}/${segs[1]}/` : `${first}/…/${segs[segs.length - 1]}/`
}

/** Up to this many paths, a post names each on a line of its own; past it, the largest folders (`topFolders`). */
const LISTED_PATHS = 5
/** A named path is shown whole up to this long (it wraps), then as `shortPath` cuts it. */
const PATH_CHARS = 160
const namedPath = (p: string): string => shortPath(p, PATH_CHARS)

/** A path a post names: its size (null: unknown), whether a real run deleted it, and what that run held back there. */
interface PathRow { prefix: string; bytes: number | null; deleted: boolean; held?: number }

/** What a real run did to a path, as its line ends: `deleted`, `deleted, 3 held back`, or (nothing deleted) `3 held back`. */
const pathFate = (r: PathRow): string => !r.deleted ? '' : !r.held ? ' · deleted' : r.bytes ? ` · deleted, ${fmtCount(r.held)} held back` : ` · ${fmtCount(r.held)} held back`

/** Paths one per line, what is still staged first, then by size: `• b/x/ 1.0 TiB · deleted`. */
function pathList(rows: readonly PathRow[]): string {
  const order = (a: PathRow, b: PathRow) => Number(a.deleted) - Number(b.deleted) || (b.bytes ?? 0) - (a.bytes ?? 0) || (a.prefix < b.prefix ? -1 : a.prefix > b.prefix ? 1 : 0)
  return [...rows].sort(order).map(r => `• ${code(namedPath(r.prefix))}${r.bytes == null ? '' : ` ${fmtBytes(r.bytes)}`}${pathFate(r)}`).join('\n')
}

/** A verb and the paths it was done to, linked to `href`: one named (`<staged> path`; the verb is the link, since Slack
 *  draws a linked code span as plain code), several counted (`staged <3 paths>`). */
const didPaths = (verb: string, prefixes: readonly string[], href: string): string =>
  prefixes.length === 1 ? `<${href}|${verb}> ${code(namedPath(prefixes[0]))}` : `${verb} <${href}|${plural(prefixes.length, 'path')}>`

/** An unstage's (or an admin's add's) reply: the one path in the sentence, a few listed under it, more counted. */
export function itemsEvent(name: string, verb: 'added' | 'unstaged', prefixes: readonly string[], siteUrl: string): string {
  const n = prefixes.length
  const list = n > 1 && n <= LISTED_PATHS ? `\n${pathList(prefixes.map(prefix => ({ prefix, bytes: null, deleted: false })))}` : n > 1 ? `\n${topFolders(prefixes, null)}` : ''
  return `:leftwards_arrow_with_hook: ${name} ${didPaths(verb, prefixes, stagedUrl(siteUrl))}${list}`
}

/** A stage reply: one stager's batches (one, or several coalesced). */
export interface ReplyView {
  /** The stager, as named (`who`). */
  by: string
  /** Every batch it covers, live or not (counted only once nothing is left). */
  batchIds: number[]
  /** What its batches still have staged. */
  prefixes: string[]
  /** What real runs deleted of its batches (`batchDeletions`), each path with the batch it was in. The reply then reads
   *  staged (deleted + left) / deleted / left, as the parent does. */
  deleted?: (DeletedPath & { batch: number })[]
  /** Each prefix's batch: the counts shown are of the batches still holding a
   *  path (a batch absorbed or unstaged entirely drops out), as the parent's are. */
  batchOf: Record<string, number>
  /** Bytes / objects by prefix at the latest scan; null = unsized. */
  stats: Record<string, PrefixStat> | null
  /** The latest batch note, if any. */
  note: string | null
  siteUrl: string
}

/** A stage reply, compact enough for a phone: who staged what, linked to its batch on `/staged`, and its size. One path
 *  is named in the sentence; up to `LISTED_PATHS` each get a line; more, their largest folders. Then the latest note.
 *  Once a real run deleted some of it, the first line sizes what it staged (the deleted bands plus what is left at the
 *  latest scan, as the parent's tally does) and the second splits that into deleted and left. */
export function stageReply(v: ReplyView): { text: string; blocks: unknown[] } {
  const gone = v.deleted ?? []
  // Sized, the paths empty at the scan are left out of the counts and named apart.
  const held = v.stats ? v.prefixes.filter(p => !emptyAt(v.stats![p])) : v.prefixes
  const empty = v.prefixes.length - held.length
  const allEmpty = !gone.length && !held.length && empty > 0
  const sum = (xs: readonly ({ bytes: number; objects: number } | null | undefined)[]) => xs.reduce<{ bytes: number; objects: number }>((t, x) => ({ bytes: t.bytes + (x?.bytes ?? 0), objects: t.objects + (x?.objects ?? 0) }), { bytes: 0, objects: 0 })
  const left = sum(held.map(p => v.stats?.[p]))
  const lost = sum(gone.map(d => d.band))
  const all = sum([left, lost])
  const objects = (o: number) => o === 1 ? '1 object' : `${fmtCount(o)} objects`

  const rows: PathRow[] = [
    ...(allEmpty ? v.prefixes : held).map(prefix => ({ prefix, bytes: allEmpty ? null : v.stats?.[prefix]?.bytes ?? null, deleted: false })),
    ...gone.map(d => ({ prefix: d.prefix, bytes: d.band?.bytes ?? null, deleted: true, ...(d.held ? { held: d.held } : {}) })),
  ]
  const batches = [...new Set([...(allEmpty ? v.prefixes : held).map(p => v.batchOf[p]), ...gone.map(d => d.batch)])]
  const href = stagedUrl(v.siteUrl, Math.max(...(batches.length ? batches : v.batchIds)))
  const note = v.note ? `\n> ${esc((v.note.length > 140 ? `${v.note.slice(0, 139)}…` : v.note).replace(/\s*\n\s*/g, ' '))}` : ''
  const say = (mark: string, text: string, body: string) => ({ text, blocks: [{ type: 'section', text: { type: 'mrkdwn', text: `${mark} *${v.by}* ${body}${note}` } }] })

  if (!rows.length) {
    const n = plural(v.batchIds.length, 'batch', 'batches')
    return say(':wastebasket:', `${v.by} staged ${n}: nothing left staged`, `staged <${href}|${n}> · nothing left staged`)
  }
  const one = rows.length === 1
  const inBatches = batches.length > 1 ? ` in ${plural(batches.length, 'batch', 'batches')}` : ''
  const plain = `${v.by} staged ${one ? esc(namedPath(rows[0].prefix)) : plural(rows.length, 'path')}${inBatches}`
  const what = didPaths('staged', rows.map(r => r.prefix), href) + inBatches
  if (allEmpty) {
    const said = ` · ${one ? '' : 'all '}empty at scan`
    return say(':wastebasket:', plain + said, what + said + (one ? '' : `\n${rows.length <= LISTED_PATHS ? pathList(rows) : topFolders(v.prefixes, null)}`))
  }
  const sized = v.stats || gone.some(d => d.band)
  const emptyNote = empty ? ` (+${fmtN(empty)} empty at scan)` : ''
  const size = sized ? ` · *${fmtBytes(all.bytes)}* · ${objects(all.objects)}` : ''
  const list = one ? '' : `\n${rows.length <= LISTED_PATHS ? pathList(rows) : topFolders(held.length ? held : gone.map(d => d.prefix), held.length ? v.stats : bandStats(gone))}`
  if (!gone.length) return say(':wastebasket:', plain + (sized ? ` · ${fmtBytes(all.bytes)}${emptyNote}` : ''), what + size + emptyNote + list)
  // What its real runs left in place (changed since staging): a reply never says "all deleted" over it.
  const kept = gone.reduce((n, d) => n + (d.held ?? 0), 0)
  if (!v.prefixes.length) {
    if (kept) return say(':warning:', `${plain}: reviewed · deleted ${fmtBytes(lost.bytes)} · ${fmtCount(kept)} held back`, `${what} · reviewed · deleted *${fmtBytes(lost.bytes)}* · ${objects(lost.objects)}${heldNote(kept)}${list}`)
    const done = one ? 'deleted' : 'all deleted'
    return say(':white_check_mark:', `${plain}${sized ? ` · ${fmtBytes(all.bytes)}` : ''}: ${done}`, `${what}${size} · *${done}*${list}`)
  }
  const split = (n: number, t: { bytes: number; objects: number }, known: boolean) => `${fmtN(n)}${known ? ` · ${fmtBytes(t.bytes)} · ${objects(t.objects)}` : ''}`
  const tally = [`deleted ${split(gone.length, lost, gone.some(d => d.band))}${kept ? ` (${fmtCount(kept)} held back)` : ''}`, `left ${split(held.length, left, !!v.stats)}${emptyNote}`]
  return say(':wastebasket:', `${plain}: ${tally.join(', ')}`, `${what}${size}\n${tally[0]} · *${tally[1]}*${list}`)
}

/** Deleted paths' bands by path, as `topFolders` sizes them. */
const bandStats = (gone: readonly DeletedPath[]): Record<string, PrefixStat> => {
  const out: Record<string, PrefixStat> = {}
  for (const { prefix, band } of gone) out[prefix] = { bytes: (out[prefix]?.bytes ?? 0) + (band?.bytes ?? 0), objects: (out[prefix]?.objects ?? 0) + (band?.objects ?? 0) }
  return out
}

/** A run's page on the site: `/staged?run=<id>` opens and scrolls to its row
 *  (the run id, or its Batch job's id before the executor records it). */
export const runUrl = (siteUrl: string, runId: string): string => `${siteUrl}/staged?run=${encodeURIComponent(runId)}`

/** What a run left alone, as its `/staged` row says it; empty when nothing was. */
function skipsLine(o?: RunOutcome): string {
  const preserved = o?.preserved ? ` Preserved since staging: *${fmtBytes(o.preserved.bytes)}* / ${fmtN(o.preserved.objects)} newer or changed objects.` : ''
  if (!o?.skipped) return preserved
  const notSwept = o.notSwept.length ? ` *Not swept:* ${o.notSwept.map(b => `\`${b}\``).join(', ')} (no object in them had a generation; their prefixes stay staged).` : ''
  return `${preserved} Skipped, no generation: *${fmtBytes(o.skipped.bytes)}* / ${fmtN(o.skipped.objects)} objects left in place.${notSwept}`
}

/** What a real run left in place outside the reviewed manifest or overwritten since (changed since staging): its
 *  `/staged` row's "outside review" (`drift_dirs` + `ledger_drift_dirs`) and "overwritten". */
export const heldBack = (r: Pick<RunRow, 'drift_dirs' | 'ledger_drift_dirs' | 'skipped_overwritten'>): number =>
  (r.drift_dirs ?? 0) + (r.ledger_drift_dirs ?? 0) + (r.skipped_overwritten ?? 0)

/** A real run's held-back line; '' when it held nothing back. */
const heldLine = (r: RunRow): string => {
  const n = heldBack(r)
  return n ? ` Held back: *${fmtN(n)}* objects changed since staging, left in place.` : ''
}

/** A run's thread reply: the actor by name, the run id linking to its row on
 *  `/staged`. A real run that held objects back says so, under a warning. */
export function runEvent(r: RunRow, phase: 'dispatched' | 'finished' | 'failed', o: { via?: string | null; names?: Names; siteUrl?: string; reason?: string; outcome?: RunOutcome; expected?: { bytes: number; objects: number }; undoUnavailable?: UndoUnavailable | null } = {}): string {
  const kind = r.mode === 'dry' ? 'Dry-run' : '*Real deletion*'
  const id = o.siteUrl ? `<${runUrl(o.siteUrl, r.run_id)}|${r.run_id}>` : `\`${r.run_id}\``
  if (phase === 'dispatched') return `${r.mode === 'dry' ? ':test_tube:' : ':rotating_light:'} ${kind} dispatched by ${who(r.actor, o.names)}${o.via ? ` via ${o.via}` : ''} on scan ${r.scan} (${id})${o.expected ? `: expected ${fmtBytes(o.expected.bytes)} / ${fmtN(o.expected.objects)} objects` : ''}`
  if (phase === 'failed' && o.outcome?.totals) {
    const verb = o.outcome.attempted ? 'attempted' : 'deleted'
    const size = `*${fmtBytes(r.deleted_bytes)}* / ${fmtN(r.deleted_objects)} objects`
    const until = undoNote(r, o.undoUnavailable)
    const why = o.reason ? ` (\`${o.reason.replace(/`/g, "'").replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')}\`)` : ''
    if (o.outcome.totals === 'exact') return `:warning: ${kind} ${id} ended unsuccessfully${why}: ${verb} ${size}${until}.${heldLine(r)}${skipsLine(o.outcome)}`
    const said = o.outcome.totals === 'lower-bound'
      ? `: ${verb} at least ${size}, from its progress files, which can lag what it did`
      : `, and what it wrote couldn't be read, so it may have deleted more than its recorded ${size}`
    return `:warning: ${kind} ${id} ended before recording its end${why}${said}${until}.${runHasNoUndo(r) || (r.undo_deadline && o.undoUnavailable) ? '' : ' Undo restores only what its log names.'}`
  }
  if (phase === 'failed' && o.reason) return `:x: ${kind} ${id} ended without a result: \`${o.reason.replace(/`/g, "'").replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')}\``
  if (phase === 'failed') return `:x: ${kind} ${id} ended without a result (its Batch job stopped before the run summary); check its logs in www.`
  const skips = skipsLine(o.outcome)
  if (r.mode === 'dry') return `:test_tube: Dry-run ${id} finished: would delete *${fmtBytes(r.deleted_bytes)}* / ${fmtN(r.deleted_objects)} objects (gone since scan: ${fmtN(r.skipped_gone)}, overwritten: ${fmtN(r.skipped_overwritten)}).${skips}`
  if (o.outcome?.unread) return `:warning: Real deletion ${id} finished, totals unread: recorded *${fmtBytes(r.deleted_bytes)}* / ${fmtN(r.deleted_objects)} objects${undoNote(r, o.undoUnavailable)}.`
  const held = heldLine(r)
  const undo = r.deleted_objects === 0 && r.deleted_bytes === 0 && o.outcome?.totals !== 'lower-bound' && o.outcome?.totals !== 'unread'
    ? held ? '; nothing to undo' : '; nothing to undo (no objects processed)' : undoNote(r, o.undoUnavailable)
  return `${skips || held ? ':warning:' : ':white_check_mark:'} Real deletion ${id} finished: ${o.outcome?.attempted ? 'attempted' : 'deleted'} *${fmtBytes(r.deleted_bytes)}* / ${fmtN(r.deleted_objects)} objects${undo}.${held}${skips}`
}

/** No claim that anything is deleted: an XML reply can't prove it, and a run with skips left objects under its prefixes. */
export const QUEUE_EMPTIED = ':checkered_flag: Queue emptied: nothing staged here is left to delete (each prefix had a real run recorded, or was empty at the scan).'

/** Was the queue empty before this stage? Every item other than the ones just
 *  staged (`fresh`) is either deleted by a real run (`deleted`) or holds no
 *  bytes at the latest scan (`stats`: bytes by prefix, absent = none; null =
 *  sizes unknown, so only recorded deletions count). Then the plan's Slack
 *  thread has run its course and the stage starts a new one. */
export function queueWasEmpty(items: readonly string[], fresh: ReadonlySet<string>, deleted: ReadonlySet<string>, stats: Record<string, number> | null): boolean {
  return items.every(p => fresh.has(p) || deleted.has(p) || (stats !== null && !stats[p]))
}

// ── I/O ────────────────────────────────────────────────────────────────────

export type NotifyEnv = SlackEnv

/** A stager's stages within this many seconds of their reply's last update
 *  edit that reply instead of posting a new one. */
export const COALESCE_S = BATCH_GAP_S

/** The parent reaction that closes a thread: the next event starts a new one. */
export const DONE_REACTION = 'white_check_mark'

/** A thread reply; `by` (an email) posts it as that person, `text` then naming them (`name`) as the workspace or
 *  the registry does. */
interface Event { text: string | ((name: string) => string); blocks?: unknown[]; sender?: Sender; by?: { email: string; verb: string } }
/** The plan's full-tier card for the parent message, or null when the
 * deployment draws no cards (or has no `og_tokens` table). Slack fetches it
 * once per URL, so the view carries the plan's digest (`v`): a new batch is
 * a new image. Like any full card it's backed by an `og_tokens` row, minted
 * by `slack:staged` and reused while it has a week left, so revoking that row
 * on /admin reverts the thread's card on its next fetch. */
export async function stagedCardUrl(env: NotifyEnv & Env & { OG_CARDS?: string; SESSION_SECRET?: string }, db: D1Database, siteUrl: string, digest: string, now = Math.floor(Date.now() / 1000), deleted = '', thread?: { since: number; until: number }): Promise<string | null> {
  // Slack fetches the image itself, so a non-https origin (a local stack) gets none: its URL would fail the post (`invalid_blocks`).
  if (!env.OG_CARDS || !env.SESSION_SECRET || !siteUrl.startsWith('https://')) return null
  const key = await ogKey(env.SESSION_SECRET)
  const tok = await serverToken(db, 'staged', {}, '/staged', 'slack:staged', now, IMAGE_TTL_DAYS).catch(() => null)
  if (!tok) return null
  const version = await stagedImageVersion(env, digest)
  // a closed thread's card: its own window (`th`), not the plan's current thread
  const view: Record<string, string> = thread ? { th: `${thread.since}-${thread.until}` } : {}
  return siteUrl + await imagePath(key, 'staged', imageParams(view, deleted ? `${version}.${deleted}` : version, { t: tok.token }), 'full', Math.min(expDay(now, IMAGE_TTL_DAYS), tok.day))
}

/** The staged card's version: the plan's digest (first 8 hex) and the
 *  latest scan, which the card sizes against — so a new batch or a new scan
 *  is a new image URL, and neither Slack nor the colo cache serves a card
 *  drawn from the plan or scan before. */
export async function stagedImageVersion(env: Env, digest: string): Promise<string> {
  const scans = storeReady(env) ? (await pathScans(env, true).catch(() => null))?.results ?? [] : []
  const scan = scans[scans.length - 1]?.date
  const v = `${digest.slice(0, 8)}${STAGED_CARD_V}`
  return scan ? `${v}.${scan}` : v
}
/** The staged card's renderer, in its URL's version: Slack keeps an image by its URL, so a change to how the card looks
 *  (`og/pages.ts` `stagedCard`) bumps this and every re-render carries the new card. */
const STAGED_CARD_V = 'c3'

/** A stage batch, announced (with its stager's other recent batches) in one reply. */
export interface StageArgs { stage: { planId: number; batchId: number; by: string; prefixes: string[]; covered: number; note: string | null; siteUrl: string } }
/** A run's reply, rendered here so it can carry its actor's name (and, for a
 *  dispatch, post as them). */
export interface RunArgs { run: RunRow; phase: 'dispatched' | 'finished' | 'failed'; via?: string | null; reason?: string; outcome?: RunOutcome; expected?: { bytes: number; objects: number } }

/** How automatic posts name `emails`: their Slack names where the workspace
 *  knows them (callers fall back to the local part). */
export async function slackNames(env: SlackEnv, emails: readonly string[]): Promise<Names> {
  const people = await slackPeople(env, emails)
  return Object.fromEntries(Object.entries(people).flatMap(([e, p]) => p.name ? [[e, p.name]] : []))
}

/** Who a message posts as (`username` / `icon_*`; honoured only with the
 *  `chat:write.customize` scope, ignored otherwise). The thread's parent is
 *  the plan itself; an event posts as the person who did it. */
export { slackPeople, type SlackPerson }

export interface Sender {
  username: string
  icon_url?: string
  icon_emoji?: string
  /** A person's face to badge with what they did (`badgedAvatar.ts`); resolved to `icon_url` when the post is sent. */
  face?: { email: string; image: string | null; badge: Badge }
}
/** `email` as the deployment's registry knows them (the site's own name and GitHub avatar), for someone the Slack
 *  workspace doesn't (a sign-in email outside it). */
export function registryPerson(reg: Registry, email: string): SlackPerson | undefined {
  const rec = reg[canonId(email, reg)]
  return rec ? { name: rec.name, image: rec.github ? `https://avatars.githubusercontent.com/${rec.github}?s=192` : null } : undefined
}
export const PLAN_SENDER: Sender = { username: 'Staged deletions', icon_emoji: ':wastebasket:' }
export function personSender(email: string, person: SlackPerson | undefined, verb: string, mode?: string | null): Sender {
  const name = person?.name ?? email.replace(/@.*$/, '')
  const badge = badgeOf(verb, mode)
  return {
    username: `${name} · ${verb === 'dispatched' && mode && mode !== 'real' ? 'dry run' : verb}`,
    ...(person?.image ? { icon_url: person.image } : { icon_emoji: ':bust_in_silhouette:' }),
    ...(badge ? { face: { email, image: person?.image ?? null, badge } } : {}),
  }
}

/** `sender` as Slack takes it: a badged face (`face`) made into its `icon_url`, else the plain one. */
export async function senderFields(env: SlackEnv & { SESSION_SECRET?: string }, db: D1Database, siteUrl: string, sender: Sender): Promise<Omit<Sender, 'face'>> {
  const { face, ...plain } = sender
  if (!face) return plain
  const url = await badgedAvatarUrl(env, db, siteUrl, face, face.badge)
  return url ? { username: plain.username, icon_url: url } : plain
}

/** Prefixes with their numbers at one scan. */
export interface ScanStats { scan: string; stats: Record<string, PrefixStat> }

/** `prefixes` at the latest scan, every one of them: sorted (neighbours share
 *  row groups) and looked up `MAX_PREFIXES` at a time, as `/staged` chunks its
 *  `POST /api/prefixes`. Null when the index isn't readable here; a failed
 *  lookup throws (an unsized prefix is never counted as empty). */
export async function stagedStats(env: Env, prefixes: readonly string[], db: D1Database | null = null): Promise<ScanStats | null> {
  if (!prefixes.length || !storeReady(env)) return null
  const scans = (await pathScans(env, true)).results
  const scan = scans[scans.length - 1]?.date
  if (!scan) return null
  const sorted = [...new Set(prefixes)].sort()
  const stats: Record<string, PrefixStat> = {}
  for (let i = 0; i < sorted.length; i += MAX_PREFIXES) Object.assign(stats, (await prefixesAt(env, scan, sorted.slice(i, i + MAX_PREFIXES))).stats)
  // Given the plan's D1: a queue's sizes, less what's been deleted since this scan (an activity row's are the scan's own).
  return { scan, stats: db ? withoutDeleted(stats, await scanDeletions(db, scan)) : stats }
}

/** `prefixes`' totals and top owners (by attributed bytes) from `at`. */
export function sizeOf(at: ScanStats, prefixes: readonly string[], ownerName: (id: string) => string, topOwners = 4): Sized {
  let b = 0, o = 0, empty = 0
  const byOwner = new Map<string, number>()
  for (const p of prefixes) {
    const st = at.stats[p]
    if (emptyAt(st)) { empty++; continue }
    b += st.bytes; o += st.objects
    for (const [u, ub] of st.owners ?? []) byOwner.set(u, (byOwner.get(u) ?? 0) + ub)
  }
  const owners = [...byOwner].sort((x, y) => y[1] - x[1]).slice(0, topOwners).map(([u, ub]) => ({ label: ownerName(u), b: ub }))
  return { scan: at.scan, b, o, empty, owners }
}

/** A staged item, as the parent counts it. */
export interface QueuedItem { prefix: string; added_by: string; batch_id: number | null }

/** The staged items every count shows (the Slack parent's title, size line
 *  and the plan's card): those no real run `deleted`, less those empty at the
 *  scan (`stats`; null = unsized, so none is known empty). */
export function countedItems<T extends { prefix: string }>(items: readonly T[], deleted: ReadonlySet<string>, stats: Record<string, PrefixStat> | null): T[] {
  return items.filter(i => !deleted.has(i.prefix) && !(stats && emptyAt(stats[i.prefix])))
}

/** What the parent title counts of the `held` items (`countedItems`): their
 *  prefixes, batches, stagers. */
export function queuedOf(held: readonly QueuedItem[]): NonNullable<ParentView['queued']> {
  return {
    items: held.length,
    batches: new Set(held.map(i => i.batch_id).filter(b => b != null)).size,
    stagers: [...new Set(held.map(i => i.added_by))].sort(),
  }
}

async function loadView(db: D1Database, planId: number, siteUrl: string): Promise<(ParentView & { slack_ts: string | null; slack_channel: string | null; deleted: Set<string>; prefixes: string[]; live: QueuedItem[] }) | null> {
  const plan = await db.prepare('SELECT id, state, slack_ts, slack_channel FROM plans WHERE id = ?').bind(planId)
    .first<{ id: number; state: string; slack_ts: string | null; slack_channel: string | null }>()
  if (!plan) return null
  const items = (await db.prepare('SELECT prefix, added_by, batch_id FROM plan_items WHERE plan_id = ?').bind(planId).all<QueuedItem>()).results
  const batches = await db.prepare('SELECT count(DISTINCT batch_id) AS n FROM plan_items WHERE plan_id = ? AND batch_id IS NOT NULL').bind(planId).first<{ n: number }>()
  const runs = await planRuns(db, planId)
  const deleted = await deletedItems(db, planId)
  const live = items.filter(i => !deleted.has(i.prefix))
  // The thread's history starts at its parent's post (a Slack ts is its Unix time).
  const since = plan.slack_ts ? Math.floor(Number(plan.slack_ts)) : null
  const done = since == null ? undefined : await threadDeleted(db, planId, since) ?? undefined
  const stagedBy = since == null ? undefined : [...new Set([
    ...await threadStagers(db, planId, plan.slack_ts!, since),
    ...live.map(i => i.added_by),
  ])].sort()
  return {
    done, stagedBy,
    queued: queuedOf(live),
    live,
    deleted,
    prefixes: items.map(i => i.prefix),
    planId, siteUrl, runs,
    items: items.length,
    batches: batches?.n ?? 0,
    stagers: [...new Set(items.map(i => i.added_by))].sort(),
    digest: await planDigest(await planItemLines(db, planId)),
    closed: plan.state !== 'open',
    slack_ts: plan.slack_ts,
    slack_channel: plan.slack_channel,
  }
}

/** What the plan's real runs started since `since` deleted (`ParentView.done`): the bands `deletedItems` counts (a finished
 *  run, nothing undone), so staged = deleted + left, and what they held back (a band's `drift_new_objects` + `overwritten`;
 *  a band that only held back counts its run and actor, not its prefix). Null when none deleted or held back anything. */
export async function threadDeleted(db: D1Database, planId: number, since: number, until: number | null = null): Promise<Deleted | null> {
  const row = await db.prepare(`
    SELECT count(DISTINCT CASE WHEN b.bytes > 0 OR b.objects > 0 THEN b.prefix END) AS prefixes, coalesce(sum(b.bytes), 0) AS b,
      coalesce(sum(b.objects), 0) AS o, coalesce(sum(b.drift_new_objects + b.overwritten), 0) AS held,
      count(DISTINCT r.run_id) AS runs, group_concat(DISTINCT r.actor) AS actors
    FROM deletion_runs r JOIN deletion_bands b ON b.run_id = r.run_id
    WHERE r.plan_id = ? AND r.mode = 'real' AND r.finished_ts IS NOT NULL AND r.started_ts >= ? AND (? IS NULL OR r.started_ts < ?)
      AND b.undone_objects = 0 AND (b.bytes > 0 OR b.objects > 0 OR b.drift_new_objects > 0 OR b.overwritten > 0)
  `).bind(planId, since, until, until).first<{ prefixes: number; b: number; o: number; held: number; runs: number; actors: string | null }>()
  return row?.prefixes || row?.held ? { prefixes: row.prefixes, b: row.b, o: row.o, ...(row.held ? { held: row.held } : {}), runs: row.runs, actors: (row.actors ?? '').split(',').filter(Boolean).sort() } : null
}

/** What the plan's real runs started since `since` deleted, by prefix (the bands `threadDeleted` sums): the parent's paths
 *  line and the card size a deleted prefix by these. */
export async function threadBands(db: D1Database, planId: number, since: number, until: number | null = null): Promise<Record<string, PrefixStat>> {
  const { results } = await db.prepare(`
    SELECT b.prefix, coalesce(sum(b.bytes), 0) AS bytes, coalesce(sum(b.objects), 0) AS objects
    FROM deletion_runs r JOIN deletion_bands b ON b.run_id = r.run_id
    WHERE r.plan_id = ? AND r.mode = 'real' AND r.finished_ts IS NOT NULL AND r.started_ts >= ? AND (? IS NULL OR r.started_ts < ?)
      AND b.undone_objects = 0 AND (b.bytes > 0 OR b.objects > 0)
    GROUP BY b.prefix
  `).bind(planId, since, until, until).all<{ prefix: string; bytes: number; objects: number }>()
  return Object.fromEntries(results.map(r => [r.prefix, { bytes: r.bytes, objects: r.objects } as PrefixStat]))
}

/** The thread's staged paths (`ParentView.paths`): the prefixes it deleted (`deleted`: `threadBands`), then the still-staged
 *  ones non-empty at the scan (`live`, sized by `stats`). */
export function threadPaths(deleted: Record<string, PrefixStat>, live: readonly string[], stats: Record<string, PrefixStat> | null): NonNullable<ParentView['paths']> {
  const held = stats ? live.filter(p => !deleted[p] && !emptyAt(stats[p])) : live.filter(p => !deleted[p])
  return { prefixes: [...Object.keys(deleted), ...held], stats: { ...Object.fromEntries(held.map(p => [p, stats?.[p] ?? { bytes: 0, objects: 0 } as PrefixStat])), ...deleted } }
}

/** One broker emoji client per isolate (it caches answers), per issuer + client. */
const emojiClients = new Map<string, ReturnType<typeof slackEmojiClient>>()
/** `emails`' Slack emoji (`Faces`) from OA's broker (`OA_LOGIN_*`, the deployment's own client); none without the client,
 *  or when the lookup fails (the names stand alone). */
export async function slackFaces(env: { OA_LOGIN_ISSUER?: string; OA_LOGIN_CLIENT_ID?: string; OA_LOGIN_CLIENT_SECRET?: string }, emails: readonly string[]): Promise<Faces> {
  const { OA_LOGIN_ISSUER: issuer, OA_LOGIN_CLIENT_ID: clientId, OA_LOGIN_CLIENT_SECRET: clientSecret } = env
  const want = [...new Set(emails.map(e => e.toLowerCase()).filter(e => e.includes('@')))]
  if (!issuer || !clientId || !clientSecret || !want.length) return {}
  const key = `${issuer}|${clientId}`
  let c = emojiClients.get(key)
  if (!c) emojiClients.set(key, c = slackEmojiClient({ issuer, clientId, clientSecret }))
  try {
    const found = await c.getMany(want)
    return Object.fromEntries(Object.entries(found).flatMap(([e, x]) => x && SLACK_EMOJI_RE.test(x) ? [[e.toLowerCase(), x]] : []))
  } catch (e) {
    console.log(`staged slack: face lookup failed: ${(e as Error).message}`)
    return {}
  }
}
const SLACK_EMOJI_RE = /^:[a-z0-9_+'-]{1,100}:$/

/** Items a real run of the plan deleted since they were staged (not undone). */
export async function deletedItems(db: D1Database, planId: number): Promise<Set<string>> {
  const { results } = await db.prepare(`
    SELECT DISTINCT i.prefix FROM plan_items i JOIN deletion_bands b ON b.prefix = i.prefix
    JOIN deletion_runs r ON r.run_id = b.run_id
    WHERE i.plan_id = ? AND r.plan_id = i.plan_id AND r.mode = 'real' AND r.finished_ts IS NOT NULL
      AND r.started_ts >= i.added_ts AND COALESCE(b.undone_objects, 0) = 0
  `).bind(planId).all<{ prefix: string }>()
  return new Set(results.map(r => r.prefix))
}

/** Does the parent message carry a ✅? Read via `conversations.replies` (the
 *  bot has `channels:history` / `groups:history`, not `reactions:read`): its
 *  first message is the parent, with its `reactions`. Unreadable = no. */
export async function parentDone(env: SlackEnv, channel: string, ts: string): Promise<boolean> {
  if (!env.SLACK_BOT_TOKEN) return false
  try {
    const r = await fetch(`https://slack.com/api/conversations.replies?channel=${encodeURIComponent(channel)}&ts=${encodeURIComponent(ts)}&limit=1`, { headers: { authorization: `Bearer ${env.SLACK_BOT_TOKEN}` } })
    const j = (await r.json().catch(() => null)) as { ok?: boolean; error?: string; messages?: { ts?: string; reactions?: { name: string }[] }[] } | null
    if (!j?.ok) { console.log(`slack conversations.replies failed: ${j?.error ?? `http ${r.status}`}`); return false }
    const parent = j.messages?.find(m => m.ts === ts)
    return !!parent?.reactions?.some(x => x.name === DONE_REACTION)
  } catch (e) {
    console.log(`slack conversations.replies threw: ${(e as Error).message}`)
    return false
  }
}

/** Detach the plan from thread `ts` (race-safe: only one caller wins). The
 *  loser gets the plan's thread as the winner left it. */
async function detach(db: D1Database, planId: number, ts: string): Promise<{ won: boolean; ts: string | null; channel: string | null }> {
  const cut = await db.prepare('UPDATE plans SET slack_ts = NULL WHERE id = ? AND slack_ts = ?').bind(planId, ts).run()
  if (cut.meta.changes) return { won: true, ts: null, channel: null }
  const row = await db.prepare('SELECT slack_channel, slack_ts FROM plans WHERE id = ?').bind(planId).first<{ slack_channel: string | null; slack_ts: string | null }>()
  return { won: false, ts: row?.slack_ts ?? null, channel: row?.slack_channel ?? null }
}

/** A stage reply's content from D1: a coalesced reply (`replyId`: its batches)
 *  or a pre-coalescing one (`batchId`). Null when it no longer exists. */
async function loadReply(db: D1Database, planId: number, ref: { replyId: number } | { batchId: number }): Promise<{ by: string; batchIds: number[]; prefixes: string[]; batchOf: Record<string, number>; note: string | null } | null> {
  const batches = 'replyId' in ref
    ? (await db.prepare('SELECT id, note, created_by FROM stage_batches WHERE reply_id = ? AND plan_id = ? ORDER BY id').bind(ref.replyId, planId).all<{ id: number; note: string | null; created_by: string }>()).results
    : (await db.prepare('SELECT id, note, created_by FROM stage_batches WHERE id = ? AND plan_id = ?').bind(ref.batchId, planId).all<{ id: number; note: string | null; created_by: string }>()).results
  if (!batches.length) return null
  const ids = batches.map(b => b.id)
  const items = (await db.prepare('SELECT prefix, batch_id FROM plan_items WHERE plan_id = ? AND batch_id IN (SELECT value FROM json_each(?)) ORDER BY prefix').bind(planId, JSON.stringify(ids)).all<{ prefix: string; batch_id: number }>()).results
  const note = [...batches].reverse().find(b => b.note)?.note ?? null
  return { by: batches[0].created_by, batchIds: ids, prefixes: items.map(i => i.prefix), batchOf: Object.fromEntries(items.map(i => [i.prefix, i.batch_id])), note }
}

/** `deletions`: each batch's deletions so far (`batchDeletions`). */
interface ReplyCtx { planId: number; siteUrl: string; names: Names; stats: Record<string, PrefixStat> | null; deletions: ReturnType<typeof batchDeletions> }

async function renderReply(db: D1Database, c: ReplyCtx, ref: { replyId: number } | { batchId: number }): Promise<{ text: string; blocks: unknown[] } | null> {
  const r = await loadReply(db, c.planId, ref)
  if (!r) return null
  return stageReply({
    by: who(r.by, c.names), batchIds: r.batchIds, prefixes: r.prefixes, batchOf: r.batchOf, stats: c.stats, note: r.note, siteUrl: c.siteUrl,
    deleted: r.batchIds.flatMap(batch => (c.deletions.get(batch) ?? []).map(d => ({ ...d, batch }))),
  })
}

/** A claimed reply not posted within this many seconds was claimed by a
 *  notify that died (a `waitUntil` cut short): the next announce re-claims. */
export const CLAIM_GRACE_S = 120

/** Batches of the plan that no posted or pending reply shows: never linked
 *  (`reply_id` NULL: their notify died before announcing), or linked to a
 *  reply closed without ever being posted. Bounded to batches still holding
 *  an item, staged no earlier than `COALESCE_S` before the deployment's first
 *  coalesced reply: older unlinked batches are pre-coalescing ones, announced
 *  by replies of their own. Binds `?1` = plan id, `?2` = now (the floor while
 *  there is no reply yet). */
const UNSHOWN = `b.plan_id = ?1
  AND (b.reply_id IS NULL OR b.reply_id IN (SELECT id FROM stage_replies WHERE slack_ts IS NULL AND open IS NULL))
  AND b.created_ts >= COALESCE((SELECT min(created_ts) FROM stage_replies), ?2) - ${COALESCE_S}
  AND EXISTS (SELECT 1 FROM plan_items i WHERE i.plan_id = b.plan_id AND i.batch_id = b.id)`

/** Stagers (lowercased) with batches no reply shows (`UNSHOWN`). */
export async function unshownStagers(db: D1Database, planId: number, now: number): Promise<string[]> {
  const { results } = await db.prepare(`SELECT DISTINCT lower(b.created_by) AS stager FROM stage_batches b WHERE ${UNSHOWN} ORDER BY stager`).bind(planId, now).all<{ stager: string }>()
  return results.map(r => r.stager)
}

/** Announce `stager`'s batches in thread `thread`: join their open reply
 *  there (updated within `COALESCE_S`) and edit it in place, or claim a new
 *  one and post it. The reply takes `batchId` (the stage being announced, if
 *  any) and every batch of theirs no reply shows (`UNSHOWN`), so a batch
 *  whose own notify died is announced by the next notify that runs — theirs,
 *  or anyone's (`notifyPlan`'s sweep). The claim is the `stage_replies_open`
 *  unique index (one open reply per plan and stager): concurrent stages
 *  insert, one wins, every one attaches its batch to the winner. The winner
 *  re-renders after recording its post's ts, and a joiner that finds that ts
 *  edits the reply itself, so every batch attached ends up shown. A claim
 *  left unposted past `CLAIM_GRACE_S` is closed and its batches re-adopted. */
async function announceStage(env: SlackEnv, db: D1Database, o: { channel: string; thread: string; batchId?: number; stager: string; now: number; ctx: ReplyCtx; sender: Sender }): Promise<void> {
  const { planId } = o.ctx
  const stager = o.stager.toLowerCase()
  await db.prepare(`UPDATE stage_replies SET open = NULL WHERE plan_id = ? AND stager = ? AND open = 1
    AND (channel != ? OR thread_ts != ? OR updated_ts < ? OR (slack_ts IS NULL AND created_ts < ?))`)
    .bind(planId, stager, o.channel, o.thread, o.now - COALESCE_S, o.now - CLAIM_GRACE_S).run()
  const openReply = () => db.prepare('SELECT id, slack_ts FROM stage_replies WHERE plan_id = ? AND stager = ? AND open = 1').bind(planId, stager).first<{ id: number; slack_ts: string | null }>()
  let r = await openReply()
  let claimed = false
  if (!r) {
    const ins = await db.prepare('INSERT OR IGNORE INTO stage_replies (plan_id, stager, channel, thread_ts, open, created_ts, updated_ts) VALUES (?, ?, ?, ?, 1, ?, ?)')
      .bind(planId, stager, o.channel, o.thread, o.now, o.now).run()
    claimed = ins.meta.changes > 0
    r = await openReply()
  }
  if (!r) return
  if (o.batchId != null) await db.prepare('UPDATE stage_batches SET reply_id = ? WHERE id = ? AND plan_id = ?').bind(r.id, o.batchId, planId).run()
  await db.prepare(`UPDATE stage_batches AS b SET reply_id = ?3 WHERE ${UNSHOWN} AND lower(b.created_by) = ?4`).bind(planId, o.now, r.id, stager).run()
  await db.prepare('UPDATE stage_replies SET updated_ts = max(updated_ts, ?) WHERE id = ?').bind(o.now, r.id).run()
  const ref = { replyId: r.id }
  // Edit the reply until what it shows is what D1 holds (a joiner may attach
  // a batch between a render and its update).
  const settle = async (ts: string, shown: string | null) => {
    for (let i = 0; i < 3; i++) {
      const m = await renderReply(db, o.ctx, ref)
      if (!m || JSON.stringify(m.blocks) === shown) return
      await slackApi(env, 'chat.update', { channel: o.channel, ts, ...m })
      shown = JSON.stringify(m.blocks)
    }
  }
  if (claimed) {
    const m = await renderReply(db, o.ctx, ref)
    const p = m ? await slackApi(env, 'chat.postMessage', { channel: o.channel, thread_ts: o.thread, ...m, ...await senderFields(env, db, o.ctx.siteUrl, o.sender), unfurl_links: false }) : null
    if (!m || !p?.ok || !p.ts) {
      // Nothing to show (a sweep raced the batch's own notify) or the post
      // failed: close the claim, so the next announce claims anew (after a
      // failed post, re-adopting its batches).
      await db.prepare('UPDATE stage_replies SET open = NULL WHERE id = ?').bind(r.id).run()
      return
    }
    await db.prepare('UPDATE stage_replies SET slack_ts = ? WHERE id = ?').bind(p.ts, r.id).run()
    await settle(p.ts, JSON.stringify(m.blocks))
  } else if (r.slack_ts) {
    await settle(r.slack_ts, null)
  }
}

/** A cost bound on how many times one notify re-renders a thread, not something correctness rests on: a change it misses has its own notify, which sends later and checks again. */
const SETTLE_ROUNDS = 3

/** Re-render the plan's parent message (posting it first if the plan has
 * none) and, with `event`, reply in its thread. Before replying, a thread
 * whose parent carries a ✅ (or a stage into an emptied queue) moves the plan
 * to a new thread: a new parent, a pointer in the old thread, and the old
 * parent marked done. The plan's thread stays in its channel; a new thread (a new plan's, or one continuing a thread
 * that ended) starts in `stagedChannel`, its pointer and the old parent's close in the old thread's channel.
 * Best-effort; never throws.
 * Returns the event reply's id (`<channel>/<ts>`) when it posted, else null. */
export async function notifyPlan(env: NotifyEnv, db: D1Database, planId: number, siteUrl: string, ev?: Event | StageArgs | RunArgs, opts: { now?: number; quiet?: boolean } = {}): Promise<string | null> {
  if (!slackReady(env)) return null
  let replied: string | null = null
  const now = opts.now ?? Math.floor(Date.now() / 1000)
  try {
    const v = await loadView(db, planId, siteUrl)
    if (!v) return null
    const full = env as NotifyEnv & Env
    const stage = ev && 'stage' in ev ? ev.stage : null
    const runEv = ev && 'run' in ev ? ev : null
    const said = ev && !('stage' in ev) && !('run' in ev) ? ev as Event : null
    const by = stage?.by ?? (runEv ? runEv.run.actor : said?.by?.email ?? null)
    const render = async (v: NonNullable<Awaited<ReturnType<typeof loadView>>>) => {
      const queued = v.prefixes.filter(p => !v.deleted.has(p))
      const since = v.slack_ts ? Math.floor(Number(v.slack_ts)) : null
      const [at, reg, people, faces, bands] = await Promise.all([
        stagedStats(full, queued, db).catch(e => { console.log(`staged slack sizing failed for plan ${planId}: ${(e as Error).message}`); return null }),
        loadRegistry(full).catch(() => ({}) as Awaited<ReturnType<typeof loadRegistry>>),
        slackPeople(env, [...v.stagers, ...v.runs.map(r => r.actor), ...(by ? [by] : [])]),
        slackFaces(full, [...v.stagers, ...(v.stagedBy ?? []), ...v.runs.map(r => r.actor)]),
        since == null ? Promise.resolve({} as Record<string, PrefixStat>) : threadBands(db, planId, since).catch(() => ({} as Record<string, PrefixStat>)),
      ])
      // The workspace's members first; anyone it doesn't know (a sign-in email outside it), as the site names them.
      for (const e of [...v.stagers, ...v.runs.map(r => r.actor), ...(by ? [by] : [])]) {
        const k = e.toLowerCase()
        const r = people[k] ? undefined : registryPerson(reg, e)
        if (r) people[k] = r
      }
      const names: Names = Object.fromEntries(Object.entries(people).flatMap(([e, p]) => p.name ? [[e, p.name]] : []))
      const ownerName = (u: string): string => reg[u]?.name ?? u
      const size = at ? sizeOf(at, queued, ownerName) : undefined
      // Sized, prefixes empty at the scan leave the title's counts (the size line names them apart).
      const last = lastRealRun(v.runs)
      const lastOutcome = last?.finished_ts ? await lastRunOutcome(full)?.(last) : null
      const undo = last?.finished_ts ? await runUndoNow(full, db, last, now) : null
      const paths = threadPaths(bands, queued, at?.stats ?? null)
      // The card changes as runs delete, not only as the plan or the scan does: what the thread deleted is in its URL too.
      const deletedKey = v.done ? `d${v.done.runs}.${v.done.prefixes}.${v.done.o}` : ''
      const view: ParentView = { ...v, lastOutcome, undoUnavailable: undo?.unavailable, undoUnseen: !!undo?.unseen, now, queued: queuedOf(countedItems(v.live, v.deleted, at?.stats ?? null)), names, faces, paths, size, image: await stagedCardUrl(env, db, siteUrl, v.digest, now, deletedKey) ?? undefined }
      return { at, people, names, view, ownerName, bands, queued, parent: renderParent(view) }
    }
    const { at, people, names, view, ownerName, parent, bands: bands0, queued: queued0 } = await render(v)
    // A run's own end: what it measured stands, unless the reading already shows soft delete off where it deleted.
    const runUndo = runEv && runEv.phase !== 'dispatched' && runEv.run.mode === 'real' ? await runUndoNow(full, db, runEv.run, now) : null
    const event: Event | undefined = runEv
      ? { text: runEvent(runEv.run, runEv.phase, { via: runEv.via, names, siteUrl, reason: runEv.reason, outcome: runEv.outcome, expected: runEv.expected, undoUnavailable: runUndo?.unavailable }), ...(by ? { sender: personSender(by, people[by.toLowerCase()], runEv.phase, runEv.run.mode) } : {}) }
      : said ? { ...said, text: typeof said.text === 'function' ? said.text(who(said.by?.email ?? '', names)) : said.text, ...(said.by ? { sender: personSender(said.by.email, people[said.by.email.toLowerCase()], said.by.verb) } : {}) }
      : undefined
    // The plan's thread stays where it started (Ryan, 2026-11-28: moving `SLACK_STAGED_CHANNEL` takes the threads that
    // start after it; old ones stay); a new thread starts in the staged channel.
    const staged = stagedChannel(env)
    let channel = v.slack_ts && v.slack_channel ? v.slack_channel : staged
    let ts = v.slack_ts
    // The thread this event ends, why (`ended`), and its channel (`oldChannel`: its pointer and closed parent go there).
    let old: string | null = null
    let oldChannel = channel
    let ended = ''
    if (ts && ev) {
      const stats = at ? Object.fromEntries(Object.entries(at.stats).map(([p, s]) => [p, s.bytes])) : null
      if (stage && queueWasEmpty(v.prefixes, new Set(stage.prefixes), v.deleted, stats)) ended = QUEUE_EMPTIED
      else if (await parentDone(env, channel, ts)) ended = ':white_check_mark: Marked done.'
      if (ended) {
        const d = await detach(db, planId, ts)
        oldChannel = channel
        channel = staged
        if (d.won) { old = ts; ts = null } else ts = d.channel === channel ? d.ts : null
      }
    }
    // The old thread's counts as it ended, less the stage that ends it (it opens the new thread).
    let summary: string[] = []
    if (old) {
      const fresh = new Set(stage?.prefixes ?? [])
      const left = countedItems(v.live.filter(i => !fresh.has(i.prefix)), v.deleted, at?.stats ?? null)
      const stagers = (await db.prepare('SELECT DISTINCT created_by FROM stage_batches WHERE plan_id = ? AND created_ts >= ? AND id IS NOT ?')
        .bind(planId, Math.floor(Number(old)), stage?.batchId ?? null).all<{ created_by: string }>()).results.map(r => r.created_by)
      const leftPrefixes = v.prefixes.filter(p => !v.deleted.has(p) && !fresh.has(p))
      summary = closedSummary(left.length, [...new Set([...stagers, ...left.map(i => i.added_by)])].sort(), { size: at ? sizeOf(at, leftPrefixes, ownerName) : undefined, done: view.done, names, faces: view.faces, paths: threadPaths(bands0, leftPrefixes, at?.stats ?? null) })
    }
    // `view`'s history is since `v.slack_ts`; any other parent (a new one, or one another notify just posted) starts its
    // thread and has none yet.
    const first = renderParent({ ...view, done: undefined, stagedBy: undefined, paths: threadPaths({}, queued0, at?.stats ?? null) })
    if (!ts) {
      const p = await sendParent(env, channel, null, first)
      if (!p.ok || !p.ts) return null
      // Two concurrent first events would each post a parent: the claim is
      // the tiebreak, and the loser deletes its own.
      const claim = await db.prepare('UPDATE plans SET slack_channel = ?, slack_ts = ? WHERE id = ? AND slack_ts IS NULL').bind(channel, p.ts, planId).run()
      if (claim.meta.changes) ts = p.ts
      else {
        await slackApi(env, 'chat.delete', { channel, ts: p.ts })
        const row = await db.prepare('SELECT slack_channel, slack_ts FROM plans WHERE id = ?').bind(planId).first<{ slack_channel: string; slack_ts: string }>()
        if (!row?.slack_ts || row.slack_channel !== channel) return null
        ts = row.slack_ts
        await sendParent(env, channel, ts, first)
      }
    } else {
      await sendParent(env, channel, ts, ts === v.slack_ts ? parent : first)
    }
    if (old) {
      // `chat.getPermalink` can fail (its scope, a rate limit); the workspace-free form still opens the new parent.
      const pl = await slackApi(env, 'chat.getPermalink', { channel, message_ts: ts }).catch(() => null)
      const link = pl?.ok && typeof pl.permalink === 'string' ? pl.permalink : slackPermalink(channel, ts)
      await slackApi(env, 'chat.postMessage', { channel: oldChannel, thread_ts: old, text: `${ended} Continued in ${link ? `<${link}|a new thread>` : 'a new thread'}.`, ...PLAN_SENDER, unfurl_links: false })
      const oldImage = await stagedCardUrl(env, db, siteUrl, v.digest, now, `c${now}`, { since: Math.floor(Number(old)), until: now }) ?? undefined
      await slackApi(env, 'chat.update', { channel: oldChannel, ts: old, ...closedParent(planId, siteUrl, link, summary, oldImage) })
    }
    const { edits, bands } = await planHistory(db, planId)
    const ctx: ReplyCtx = { planId, siteUrl, names, stats: at?.stats ?? null, deletions: batchDeletions(edits, bands) }
    if (stage) {
      await announceStage(env, db, {
        channel, thread: ts, batchId: stage.batchId, stager: stage.by, now, ctx,
        sender: personSender(stage.by, people[stage.by.toLowerCase()], 'staged'),
      })
    } else if (event) {
      const r = await slackApi(env, 'chat.postMessage', { channel, thread_ts: ts, text: event.text as string, ...(event.blocks ? { blocks: event.blocks } : {}), ...(event.sender ? await senderFields(env, db, siteUrl, event.sender) : PLAN_SENDER), unfurl_links: false })
      if (r.ok && typeof r.ts === 'string') replied = `${channel}/${r.ts}`
    }
    // What a run deleted, or someone unstaged, the stage replies say too.
    if (event && runEv?.phase !== 'dispatched') await updateReplies(env, db, planId, siteUrl).catch(e => console.log(`staged slack replies refresh failed for plan ${planId}: ${(e as Error).message}`))
    // Batches no reply shows (their own notify died) are announced now, by
    // whichever notify runs next, each in its stager's reply.
    if (!opts.quiet) for (const s of await unshownStagers(db, planId, now)) {
      await announceStage(env, db, { channel, thread: ts, stager: s, now, ctx, sender: personSender(s, people[s.toLowerCase()], 'staged') })
    }
    // Stages landing together have notifies that interleave, and whichever sends last wins whatever it rendered. So each
    // checks after sending: if the queue has moved on it renders again, and the last sender can't leave a stale thread.
    let shown = v.digest
    for (let i = 0; i < SETTLE_ROUNDS; i++) {
      const now2 = await loadView(db, planId, siteUrl)
      if (!now2 || now2.digest === shown || now2.slack_ts !== ts) break
      shown = now2.digest
      const again = await render(now2)
      await sendParent(env, channel, ts, again.parent)
      if (stage) await announceStage(env, db, {
        channel, thread: ts, stager: stage.by, now, ctx: { ...ctx, names: again.names, stats: again.at?.stats ?? null },
        sender: personSender(stage.by, again.people[stage.by.toLowerCase()], 'staged'),
      })
    }
  } catch (e) {
    console.log(`staged slack notify failed for plan ${planId}: ${(e as Error).message}`)
  }
  return replied
}

/** Re-render stage replies in place (`chat.update`: no one is notified), each in its own channel: the
 *  coalesced ones (`replyIds`; all of the plan's posted ones when omitted) and pre-coalescing single-batch ones
 *  (`legacy`: batch id → reply ts, in the plan's thread's channel). Returns each one's outcome. */
export async function updateReplies(env: NotifyEnv, db: D1Database, planId: number, siteUrl: string, { replyIds, legacy = {} }: { replyIds?: number[]; legacy?: Record<number, string> } = {}): Promise<{ replies: Record<string, string>; coalesced: Record<string, string> }> {
  const out = { replies: {} as Record<string, string>, coalesced: {} as Record<string, string> }
  if (!slackReady(env)) return out
  const rows = replyIds
    ? (await db.prepare(`SELECT id, channel, slack_ts FROM stage_replies WHERE plan_id = ? AND id IN (${replyIds.map(() => '?').join(',') || 'NULL'})`).bind(planId, ...replyIds).all<{ id: number; channel: string; slack_ts: string | null }>()).results
    : (await db.prepare('SELECT id, channel, slack_ts FROM stage_replies WHERE plan_id = ? AND slack_ts IS NOT NULL').bind(planId).all<{ id: number; channel: string; slack_ts: string | null }>()).results
  const posted = rows.filter((r): r is typeof r & { slack_ts: string } => r.slack_ts != null)
  const plan = await db.prepare('SELECT slack_channel FROM plans WHERE id = ?').bind(planId).first<{ slack_channel: string | null }>()
  const legacyChannel = plan?.slack_channel ?? null
  const legacyTs = legacyChannel ? Object.entries(legacy) : []
  if (!posted.length && !legacyTs.length) return out
  const items = (await db.prepare('SELECT prefix, added_by FROM plan_items WHERE plan_id = ?').bind(planId).all<{ prefix: string; added_by: string }>()).results
  const batchBy = (await db.prepare('SELECT created_by FROM stage_batches WHERE plan_id = ?').bind(planId).all<{ created_by: string }>()).results.map(b => b.created_by)
  const [at, names, { edits, bands }] = await Promise.all([
    stagedStats(env as NotifyEnv & Env, items.map(i => i.prefix), db).catch(() => null),
    slackNames(env, [...new Set(batchBy)]),
    planHistory(db, planId),
  ])
  const ctx: ReplyCtx = { planId, siteUrl, names, stats: at?.stats ?? null, deletions: batchDeletions(edits, bands) }
  for (const r of posted) {
    const m = await renderReply(db, ctx, { replyId: r.id })
    if (!m) { out.coalesced[r.id] = 'no batches'; continue }
    const u = await slackApi(env, 'chat.update', { channel: r.channel, ts: r.slack_ts, ...m })
    out.coalesced[r.id] = u.ok ? 'updated' : (u.error ?? 'failed')
  }
  for (const [batch, ts] of legacyTs) {
    const m = await renderReply(db, ctx, { batchId: Number(batch) })
    if (!m) { out.replies[batch] = 'no such batch'; continue }
    const u = await slackApi(env, 'chat.update', { channel: legacyChannel!, ts, ...m })
    out.replies[batch] = u.ok ? 'updated' : (u.error ?? 'failed')
  }
  return out
}

/** Re-render the plan's parent and every stage reply in place (`chat.update`:
 * no one is notified) — the coalesced ones from `stage_replies`, plus the
 * pre-coalescing single-batch ones named by `replies` (batch id → ts).
 * Returns what was updated. */
export async function refreshThread(env: NotifyEnv, db: D1Database, planId: number, siteUrl: string, replies: Record<number, string>): Promise<{ parent: boolean; replies: Record<string, string>; coalesced: Record<string, string> }> {
  const out = { parent: false, replies: {} as Record<string, string>, coalesced: {} as Record<string, string> }
  if (!slackReady(env)) return out
  const plan = await db.prepare('SELECT slack_ts FROM plans WHERE id = ?').bind(planId).first<{ slack_ts: string | null }>()
  if (!plan?.slack_ts) return out
  await notifyPlan(env, db, planId, siteUrl)
  out.parent = true
  return { ...out, ...await updateReplies(env, db, planId, siteUrl, { legacy: replies }) }
}

/** Who staged in the thread whose parent is `threadTs`: each batch whose reply was posted in it. A thread's opening batch
 *  is created just before its parent is posted (and the next thread's just before that one), so a batch's time places it
 *  only when it has no reply: then, created in `[since, until)`. */
export async function threadStagers(db: D1Database, planId: number, threadTs: string, since: number, until: number | null = null): Promise<string[]> {
  const { results } = await db.prepare(`SELECT DISTINCT b.created_by FROM stage_batches b LEFT JOIN stage_replies r ON r.id = b.reply_id
    WHERE b.plan_id = ?1 AND (r.thread_ts = ?2 OR (r.id IS NULL AND b.created_ts >= ?3 AND (?4 IS NULL OR b.created_ts < ?4)))`)
    .bind(planId, threadTs, since, until).all<{ created_by: string }>()
  return results.map(r => r.created_by)
}

/** Re-render a closed thread's parent in place (`closedParent`: its summary and its window's card), e.g. after the format
 *  changes: `ts` its parent, `until` the next thread's parent (when it ended), both Slack ts, in `channel` (default the
 *  staged channel). Its summary is what that window held: what its real runs deleted, and what it staged that is still
 *  queued. An edit only: no one is notified. Says whether Slack took it. */
export async function refreshClosed(env: NotifyEnv, db: D1Database, planId: number, siteUrl: string, ts: string, until: string, channel = stagedChannel(env), now = Math.floor(Date.now() / 1000)): Promise<boolean> {
  if (!slackReady(env)) return false
  const full = env as NotifyEnv & Env
  const since = Math.floor(Number(ts)), end = Math.floor(Number(until))
  const [done, bands, items, deleted] = await Promise.all([
    threadDeleted(db, planId, since, end),
    threadBands(db, planId, since, end),
    db.prepare('SELECT prefix, added_by, batch_id FROM plan_items WHERE plan_id = ? AND added_ts < ?').bind(planId, end).all<QueuedItem>().then(r => r.results),
    deletedItems(db, planId),
  ])
  const live = items.filter(i => !deleted.has(i.prefix))
  const at = await stagedStats(full, live.map(i => i.prefix), db).catch(() => null)
  const left = countedItems(live, deleted, at?.stats ?? null)
  const stagers = [...new Set([...await threadStagers(db, planId, ts, since, end), ...left.map(i => i.added_by)])].sort()
  const actors = done?.actors ?? []
  const [people, faces, reg] = await Promise.all([
    slackPeople(env, [...stagers, ...actors]),
    slackFaces(full, [...stagers, ...actors]),
    loadRegistry(full).catch(() => ({}) as Awaited<ReturnType<typeof loadRegistry>>),
  ])
  for (const e of [...stagers, ...actors]) {
    const r = people[e.toLowerCase()] ? undefined : registryPerson(reg, e)
    if (r) people[e.toLowerCase()] = r
  }
  const names: Names = Object.fromEntries(Object.entries(people).flatMap(([e, p]) => p.name ? [[e, p.name]] : []))
  const leftPrefixes = left.map(i => i.prefix)
  const summary = closedSummary(left.length, stagers, {
    size: at ? sizeOf(at, leftPrefixes, u => reg[u]?.name ?? u) : undefined,
    done: done ?? undefined, names, faces, paths: threadPaths(bands, leftPrefixes, at?.stats ?? null),
  })
  const pl = await slackApi(env, 'chat.getPermalink', { channel, message_ts: until }).catch(() => null)
  const link = pl?.ok && typeof pl.permalink === 'string' ? pl.permalink : slackPermalink(channel, until)
  const digest = await planDigest(await planItemLines(db, planId))
  const image = await stagedCardUrl(env, db, siteUrl, digest, now, `c${end}`, { since, until: end }) ?? undefined
  const r = await slackApi(env, 'chat.update', { channel, ts, ...closedParent(planId, siteUrl, link, summary, image) })
  return !!r.ok
}

/** A new scan has landed, and only an event re-renders the card: the job's post-scan ping (`dt-cloud staged-card`) brings the
 *  open plan's card up to it, in its thread's own channel. An edit in place and nothing else: no card without a thread yet,
 *  no reply for a batch a died notify left unshown. Says whether it edited. */
export async function refreshStagedCard(env: NotifyEnv, db: D1Database, siteUrl: string): Promise<boolean> {
  if (!slackReady(env)) return false
  const id = await openPlanId(db)
  if (id == null) return false
  const plan = await db.prepare('SELECT slack_ts FROM plans WHERE id = ?').bind(id).first<{ slack_ts: string | null }>()
  if (!plan?.slack_ts) return false
  await notifyPlan(env, db, id, siteUrl, undefined, { quiet: true })
  return true
}

/** Announce runs that just finished (an executor's reflection) in their
 * plans' threads: the totals, or that the run ended without a result. */
/** Where a run's end is posted (`deletion_run_posts.target`): the platform, not its channel, so a deployment that moves
 *  channels never re-posts old runs into the new one. `*` is a row recorded before targets were (`run-posts.sql`'s
 *  backfill): it covers every target. */
export const runPostTarget = (env: SlackEnv): string | null => slackReady(env) ? 'slack' : null
/** A run finished at least this long ago with no post is one whose own announcement never landed. */
export const MISSED_AFTER_S = 120
/** A claim (`post_id` NULL) older than this is a notify that died mid-post: its run is announced again. */
export const RUN_CLAIM_GRACE_S = 600
/** The retry reaches back this far, and announces at most `MISSED_MAX` runs a sweep. */
export const MISSED_WINDOW_S = 14 * 86400
export const MISSED_MAX = 3

/** Announce each finished run in its plan's thread (`notifyPlan`), once per target: a claimed `deletion_run_posts` row
 *  (`post_id` NULL) before posting, so concurrent refreshes post it once; the reply's id after; the claim dropped when
 *  the post fails, so `missedRuns` finds it again. */
export async function announceFinished(env: NotifyEnv, db: D1Database, runs: readonly FinishedRun[], siteUrl: string, now: number = Math.floor(Date.now() / 1000)): Promise<void> {
  const target = runPostTarget(env)
  for (const { run_id, ok, reason, outcome } of runs) {
    const r = await db.prepare('SELECT * FROM deletion_runs WHERE run_id = ?').bind(run_id).first<RunRow & { plan_id: number | null }>()
    if (r?.plan_id == null) continue
    // What the run deleted leaves the queue before the thread re-renders; the run event then re-renders every stage reply
    // (`notifyPlan` → `updateReplies`), so each shows what was deleted and what is left.
    if (ok) await unstageDeleted(db, r.plan_id, [run_id])
    if (!target) continue
    const claim = await db.prepare('INSERT OR IGNORE INTO deletion_run_posts (run_id, target, post_id, posted_ts) VALUES (?, ?, NULL, ?)').bind(run_id, target, now).run()
    if (!claim.meta.changes) continue
    const posted = await notifyPlan(env, db, r.plan_id, siteUrl, { run: r, phase: ok ? 'finished' : 'failed', reason, outcome })
    if (posted) await db.prepare('UPDATE deletion_run_posts SET post_id = ? WHERE run_id = ? AND target = ?').bind(posted, run_id, target).run()
    else await db.prepare('DELETE FROM deletion_run_posts WHERE run_id = ? AND target = ? AND post_id IS NULL').bind(run_id, target).run()
  }
}

/** Finished runs whose end was never posted to this deployment's target (their own announcement died, or failed to
 *  post): reflected (`plan_digest` set), finished `MISSED_AFTER_S`–`MISSED_WINDOW_S` ago, no row for the target or `*`;
 *  a claim older than `RUN_CLAIM_GRACE_S` is dropped first. Oldest first, at most `MISSED_MAX`; `ok` as the reflect
 *  recorded it (a failure's `plan_digest` is ''). `skip`: runs the caller is announcing already. */
export async function missedRuns(env: SlackEnv, db: D1Database, now: number = Math.floor(Date.now() / 1000), skip: readonly string[] = []): Promise<FinishedRun[]> {
  const target = runPostTarget(env)
  if (!target) return []
  await db.prepare('DELETE FROM deletion_run_posts WHERE target = ? AND post_id IS NULL AND posted_ts < ?').bind(target, now - RUN_CLAIM_GRACE_S).run()
  const { results } = await db.prepare(`
    SELECT r.run_id, r.plan_digest FROM deletion_runs r
    WHERE r.plan_id IS NOT NULL AND r.finished_ts IS NOT NULL AND r.plan_digest IS NOT NULL AND r.finished_ts < ? AND r.finished_ts >= ?
      AND NOT EXISTS (SELECT 1 FROM deletion_run_posts p WHERE p.run_id = r.run_id AND p.target IN ('*', ?))
    ORDER BY r.finished_ts, r.run_id LIMIT ?
  `).bind(now - MISSED_AFTER_S, now - MISSED_WINDOW_S, target, MISSED_MAX + skip.length).all<{ run_id: string; plan_digest: string }>()
  const seen = new Set(skip)
  return results.filter(r => !seen.has(r.run_id)).slice(0, MISSED_MAX).map(r => ({ run_id: r.run_id, ok: r.plan_digest !== '' }))
}
