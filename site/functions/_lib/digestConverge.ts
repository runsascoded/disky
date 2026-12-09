/**
 * A month's digest thread converged from a Worker (specs/slack-in-workers.md, phase 1): `digest.converge_slack` and
 * the scheduled run around it (`close_previous`'s check, the thread lease, the variant a run converges), ported. It
 * reads and writes the job's own state JSON at the job's keys (`digestStore.ts`), renders with the site's renderers
 * (`src/digest`, parity-tested) and posts what the job's thrds client would (`digestWire.ts`), so the job and a Worker
 * converge one thread interchangeably.
 *
 * Every write is persisted as the job persists it (the state after each post), so a converge cut short (its Slack call
 * budget spent, a 429 longer than a step waits, an error) is resumed by converging again: done work is a no-op. What
 * a step must not repeat within one job (the OP's edit, the pin, the previous month's relink, the preview bundle) is
 * remembered in the job's ``memo``.
 *
 * It converges both templates (`quota`, `cost`), every style (`sender`, `body`, `weekly`), the quota alert, the
 * provisional reply and the Discord twin (`convergeDiscord`). A config using what it doesn't port (the split reply) is
 * refused by name (`unsupported`), and that deployment keeps its Batch converge.
 */
import { apply, findIds, plan, type SlackClient, SlackApiError } from '@open-athena/thrds'
import { fallback, type Have } from '@disk-tree/pages-kit/emoji'
import { alertBody, type DigestCfg, type DigestRows, monthLinks, monthOf, opText, imageRequest, provisionalReply, type RenderedReply, type ReplyCfg, replies, resolvedNote, stampDay, type QuotaRows } from '../../src/digest/index.js'
import { costReplies } from '../../src/digest/cost.js'
import { discordify } from '@disk-tree/pages-kit/emoji'
import type { DiscordBot, DiscordWebhook } from './discord.js'
import { decodeParams } from '../../src/digest/codec.js'
import { MONTHS } from '../../src/digest/pyfmt.js'
import { loadCostMonth, loadMonth, parseRoot, type SnapshotStore } from './digestStore.js'
import { editPayload, postPayload, SLACK_SECTION_LIMIT, toSlack, type Sender } from './digestWire.js'

/** `digest.CONVERGE_CONFIG_VERSION`: keep identical. */
export const CONVERGE_CONFIG_VERSION = 1
/** `digest.PREVIEW_VERSION`. */
export const PREVIEW_VERSION = 1

/** `digest.converge_config`: the site's `DIGEST_CONFIG`. */
export interface ConvergeConfig {
  version: number
  template: 'quota' | 'cost'
  cfg: DigestCfg
  params: string
  reply: Omit<ReplyCfg, 'triggers'>
  root: string
  state: string
  preview: string | null
  variant: string
  variants: string[]
  edited_variants: string[]
  track_scan: boolean
  pin: boolean
  split_reply: boolean
  /** Backlinks under the replies and the quota alert (`digest_backlinks.py`); absent in a line printed before them. */
  backlinks?: boolean
  discord: boolean
  /** The Discord twin's state dir (`{webhook}`: the webhook's id), where `discord`. */
  discord_state?: string
  title: string
  op_sender: { icon_url?: string; icon_emoji?: string }
}

/** ``raw`` (`DIGEST_CONFIG`) parsed; throws on a missing var, bad JSON or another version. */
export function convergeConfig(raw: string | undefined): ConvergeConfig {
  if (!raw) throw new Error('DIGEST_CONFIG is unset (`dt-cloud digest-config` prints it)')
  const c = JSON.parse(raw) as ConvergeConfig
  if (c.version !== CONVERGE_CONFIG_VERSION) throw new Error(`DIGEST_CONFIG version ${c.version}: this site reads ${CONVERGE_CONFIG_VERSION}`)
  return c
}

/** What ``c`` uses that a Worker doesn't converge yet; empty: all of it. */
export function unsupported(c: ConvergeConfig): string[] {
  return [
    ...(c.split_reply ? ['the split reply'] : []),
    ...(c.backlinks ? ['backlinks'] : []),
  ]
}

/** A posted reply as the state records it: its ts, or (a tracked or edited style) `{ts, scan}`. */
export type Posted = string | { ts: string; scan: string }
/** A month's thread state, as the job writes it (`digest.load_state`): what this converge reads and writes of it. */
export interface ThreadState {
  op_ts?: string
  variant?: string
  pinned?: string
  posted?: Record<string, Posted>
  prev_url?: string | null
  next_url?: string | null
  plot_name?: string
  split_reply?: string
  provisional?: Record<string, { ts: string; scan: string }>
  alert?: { ts: string; body: string }
  /** The posted reply that carries its scan's time (`stampDay`), until a later day's scan or the month's close takes it off. */
  stamped?: string
  retired_for?: string
  retired_at?: string
  switching_from?: string
  stale?: string[]
  [k: string]: unknown
}

export const tsOf = (p: Posted): string => (typeof p === 'string' ? p : p.ts)
const scanOf = (p: Posted): string | null => (typeof p === 'string' ? null : p.scan)

/** `YYYY-MM` arithmetic. */
export const priorMonth = (m: string): string => { const t = new Date(monthOf(m)); t.setUTCMonth(t.getUTCMonth() - 1); return t.toISOString().slice(0, 7) }
export const nextMonth = (m: string): string => { const t = new Date(monthOf(m)); t.setUTCMonth(t.getUTCMonth() + 1); return t.toISOString().slice(0, 7) }
const monthName = (m: string): string => `${MONTHS[Number(m.slice(5, 7)) - 1]} ${m.slice(0, 4)}`

/** The key prefix the digest's state lives under: the root's path before its last `/snapshots` (`digest.state_path`:
 *  ``root.rsplit("/snapshots", 1)[0]``), `''` for a root at the bucket's `snapshots/`. */
export function dataBase(root: string): string {
  const { prefix } = parseRoot(root)
  const path = `/${prefix}`
  const at = path.lastIndexOf('/snapshots')
  return (at >= 0 ? path.slice(0, at) : path).replace(/^\//, '')
}

/** The key of ``month``'s state for ``variant`` in ``channel`` (`digest.state_path`: beside the root's `snapshots/`). */
export function stateKey(c: ConvergeConfig, channel: string, variant: string, month: string): string {
  const base = dataBase(c.root)
  const dir = c.state.replaceAll('{channel}', channel).replaceAll('{variant}', variant)
  return [base, dir, `${month}.json`].filter(Boolean).join('/')
}

/** The thread lease's key (`digest_switch.lease_url`): the state dir without its variant, `<YYYY-MM>.lease.json`. */
export function leaseKey(c: ConvergeConfig, channel: string, month: string): string {
  const base = dataBase(c.root)
  const dir = c.state.replaceAll('{channel}', channel).replaceAll('{variant}', '').split('/').filter(Boolean).join('/')
  return [base, dir, `${month}.lease.json`].filter(Boolean).join('/')
}

export interface Versioned<T> { value: T; version: string | null }

/** ``month``'s states in ``channel`` by variant (`digest.thread_states`): only those that exist. */
export async function threadStates(store: SnapshotStore, c: ConvergeConfig, channel: string, month: string): Promise<Map<string, Versioned<ThreadState>>> {
  const out = new Map<string, Versioned<ThreadState>>()
  for (const v of c.variants) {
    const got = await store.getJson<ThreadState>(stateKey(c, channel, v, month))
    if (got && Object.keys(got.value).length) out.set(v, got)
  }
  return out
}

/** The live variant (`digest.live_of`): one with an OP that isn't retiring, minus one mid-switch from another live one.
 *  Two: refused, never guessed. */
export function liveOf(states: Map<string, Versioned<ThreadState>>): string | null {
  let live = [...states].filter(([, s]) => s.value.op_ts && !s.value.retired_for).map(([v]) => v)
  live = live.filter(v => !live.includes(states.get(v)!.value.switching_from ?? ''))
  if (live.length > 1) throw new Error(`digest: ${live.sort().join(' and ')} are both live; resolve the thread's state by hand`)
  return live[0] ?? null
}

/** The variant a run converges (`digest_switch.desired_variant`): the admin's row, else the live thread's, else the
 *  deployment's default (`digest_settings.variant`), else the config's. */
export const desiredVariant = (row: { variant: string } | null, live: string | null, dflt: string | null, file: string): string =>
  row?.variant || live || dflt || file

/** What survives a step within one job, so a resumed converge doesn't repeat a write it already made. */
export interface JobMemo {
  op?: string
  pinned?: boolean
  relinked?: boolean
  preview?: boolean
  /** The month before's thread was closed (`close_previous`: its provisional reply deleted, its quota alert resolved). */
  prev_closed?: boolean
  /** The Discord OP's body as last edited within this job. */
  discord_op?: string
  /** How many times Slack refused a message over its image in this job (`ImageRefused`). */
  image_refused?: number
}

/** The Discord twin's state (`converge_discord`'s): its OP, the thread the bot opened off it, each reply posted. */
export interface DiscordState { op_id?: string; thread_id?: string; posted?: Record<string, Posted> }

/** A Slack write a shadow run would have made: its method and body. */
export interface ShadowWrite { method: string; body: Record<string, unknown> }

export interface ConvergeDeps {
  store: SnapshotStore
  slack: SlackClient
  channel: string
  /** The workspace's custom emoji (`workspaceCustom`); a vocabulary emoji it lacks posts as its stock one. */
  have: Have
  /** The live settings row (`digest_settings`), when there is one. */
  settings: { params: string; quota_marks: string; variant: string | null } | null
  /** Each scan's trigger (`scan_triggers` over D1 `scan_runs`). */
  triggers: Record<string, string>
  /** The OP's plot: its public URL (drawn and stored), or null when there's none to draw. */
  plot(req: Record<string, unknown>): Promise<string | null>
  now(): Date
  memo: JobMemo
  /** A shadow run: Slack and state writes are recorded here, not made (reads still are). */
  shadow?: { writes: ShadowWrite[]; states: Map<string, ThreadState> }
  log(msg: string): void
  /** A URL's bytes (the Discord OP's plot attachment, read back from where `plot` stored it); default `fetch`. */
  fetchBytes?(url: string): Promise<Uint8Array>
}

/** ``url``'s body, or an error naming its status. */
async function fetchBytes(url: string): Promise<Uint8Array> {
  const r = await fetch(url)
  if (!r.ok) throw new Error(`${url}: HTTP ${r.status}`)
  return new Uint8Array(await r.arrayBuffer())
}

/** A state's replies: deleted by a switch (the OP, its split reply and the quota alert carry over). */
export const REPLY_KEYS = ['posted', 'extra', 'stale', 'provisional', 'stamped']
/** A state's own bookkeeping, never carried to the style a thread switches to. */
export const SWITCH_KEYS = ['variant', 'retired_for', 'retired_at', 'switching_from']

/** Every reply a state tracks, as [what, ts] (`digest_switch.replies`): `posted` and `extra` by key, the provisional
 *  ones, and `stale` ones a switch hasn't deleted yet. */
export function stateReplies(st: ThreadState): [string, string][] {
  const byKey: Record<string, Posted> = { ...((st['extra'] as Record<string, Posted> | undefined) ?? {}), ...(st.posted ?? {}) }
  return [
    ...Object.entries(byKey).map(([k, e]) => [k, tsOf(e)] as [string, string]),
    ...Object.entries(st.provisional ?? {}).map(([k, p]) => [`provisional ${k}`, p.ts] as [string, string]),
    ...(st.stale ?? []).map(ts => ['stale', ts] as [string, string]),
  ]
}

/** The admin's `digest_threads` row, parsed: what a switch may delete, edit in place and move. */
export interface SwitchRow { variant: string; deletes: string[]; edits: string[]; reorder: string[] }

/** What a switch does with the thread's replies (`digest_switch.Replies`). */
export interface SwitchReplies { edit: [string, string, RenderedReply][]; post: RenderedReply[]; delete: [string, string][] }

/** A message a re-apply would edit (`digest.Change`): `op` or a reply's key, its ts, its new body (markdown). */
export interface Change { what: string; ts: string; body: string }

/** `digest_switch.PLAN_VERSION`: keep identical (`digest-threads.ts` reads it back). */
export const SWITCH_PLAN_VERSION = 1

/** A switch plan (`digest_switch.switch_plan`), as a dry run writes it. */
export interface SwitchPlan {
  digest_switch: number; month: string; channel: string; from: string; to: string; at: string
  edit: { key: string; ts: string; to: string; scan: string; was: string; headline: string }[]
  post: { key: string; scan: string; headline: string }[]
  delete: { key: string; ts: string; reactions?: { name: string; count: number }[]; replies?: number; files?: number; links?: { channel: string; author: string; permalink: string }[] | null }[]
  reorder: { ts: string; user: string }[]
  thread_read: boolean; links_checked: boolean; notes: string[]
}

/** A thread message as `conversations.replies` returns it: what a switch plan reads of it. */
export interface ThreadMessage {
  ts: string; user?: string; bot_id?: string; subtype?: string; reply_count?: number; files?: unknown[]
  reactions?: { name: string; count?: number }[]
}

/** A `search.messages` match: where a message links to another. */
export interface LinkMatch { channel?: { id?: string; name?: string }; username?: string; user?: string; permalink?: string }
/** `search.messages` for a query (`digest_switch.link_search`: a user token with `search:read`). */
export type LinkSearch = (query: string) => Promise<LinkMatch[]>

/** The people's replies after the first of ``gone`` (no bot id; a plain message or one also sent to the channel). */
function movedAbove(msgs: ThreadMessage[], gone: ReadonlySet<string>): { ts: string; user: string | null }[] {
  const first = msgs.findIndex(m => gone.has(m.ts))
  if (first < 0) return []
  return msgs.slice(first + 1).filter(m => !m.bot_id && (m.subtype === undefined || m.subtype === 'thread_broadcast')).map(m => ({ ts: m.ts, user: m.user ?? null }))
}

/** The quota alert reply's sender icon (`digest.ALERT_ICON`). */
export const ALERT_ICON = ':warning:'

/** A resolved quota alert's text (`digest.resolved_alert`): its last body struck through (Slack's `~…~`, a line at a
 *  time: a strike can't span lines), then ``note`` (when it resolved). */
export const resolvedAlert = (body: string, note: string): string =>
  `${body.split('\n').map(l => (l.trim() ? `~${l}~` : l)).join('\n')}\n${note}`

/** A switch held back: the live style was converged, and this says why the switch waits. */
export class SwitchRefused extends Error {}

/** ``c`` under the live settings row (`digest.with_settings`). */
function withSettings(c: ConvergeConfig, s: ConvergeDeps['settings']): { params: string; reply: Omit<ReplyCfg, 'triggers'> } {
  return s ? { params: s.params, reply: { ...c.reply, quota_marks: s.quota_marks as ReplyCfg['quota_marks'] } } : { params: c.params, reply: c.reply }
}

const benign = (e: unknown, ...codes: string[]): boolean => e instanceof SlackApiError && codes.includes(e.code)

/** Slack refused a message that shows an image (`invalid_blocks`). It fetches each image block's URL during the call and
 *  refuses the whole message when that fails or outlasts its wait (r2 2026-12-09T2118: the stored plot served fine
 *  minutes later, the same message taken), so a step's driver sends it again (`slackJobs.IMAGE_RETRY_MS`). A malformed
 *  message gets the same code: the error names Slack's own reason, where it gives one, and the image. */
export class ImageRefused extends Error {}

function imageRefused(e: unknown, body: Record<string, unknown>): ImageRefused | null {
  if (!(e instanceof SlackApiError) || e.code !== 'invalid_blocks') return null
  const images = ((body['blocks'] ?? []) as { type: string; image_url?: string }[]).filter(b => b.type === 'image').map(b => b.image_url)
  if (!images.length) return null
  const why = (e.response?.['response_metadata'] as { messages?: string[] } | undefined)?.messages ?? []
  return new ImageRefused(`${e.message}${why.length ? ` (${why.join('; ')})` : ''}: image ${images.join(', ')}`, { cause: e })
}

/** The thread converger: one per step. */
export class Converger {
  private shadowTs = 0
  /** What the last `converge` rendered: the OP's body, each reply's by key (a shadow's audit compares them). */
  rendered: { op?: string; replies: Record<string, string> } = { replies: {} }
  constructor(readonly c: ConvergeConfig, readonly d: ConvergeDeps) {}

  private async write(method: string, body: Record<string, unknown>): Promise<Record<string, unknown>> {
    if (this.d.shadow) {
      this.d.shadow.writes.push({ method, body })
      return method === 'chat.postMessage' ? { ts: `shadow.${++this.shadowTs}` } : {}
    }
    try {
      return await this.d.slack.api(method, body)
    } catch (e) {
      throw imageRefused(e, body) ?? e
    }
  }

  private text(body: string): string { return fallback(body, this.d.have) }

  async post(body: string, o: { threadTs?: string; sender?: Sender; broadcast?: boolean } = {}): Promise<string> {
    const r = await this.write('chat.postMessage', postPayload(this.d.channel, this.text(body), o))
    return r['ts'] as string
  }
  async edit(ts: string, body: string): Promise<void> { await this.write('chat.update', editPayload(this.d.channel, ts, this.text(body))) }
  async delete(ts: string): Promise<void> {
    try { await this.write('chat.delete', { channel: this.d.channel, ts }) } catch (e) { if (!benign(e, 'message_not_found')) throw e }
  }
  async permalink(ts: string): Promise<string | null> {
    if (ts.startsWith('shadow.')) return null
    const r = await this.d.slack.api('chat.getPermalink', { channel: this.d.channel, message_ts: ts }, { get: true })
    return r['permalink'] as string
  }

  async load(key: string): Promise<Versioned<ThreadState>> {
    const s = this.d.shadow?.states.get(key)
    if (s) return { value: s, version: null }
    const got = await this.d.store.getJson<ThreadState>(key)
    return got ?? { value: {}, version: null }
  }
  /** ``st`` saved at ``key`` if no other writer moved it since it was read (``st.version``, updated). */
  async save(key: string, st: Versioned<ThreadState>): Promise<void> {
    if (this.d.shadow) { this.d.shadow.states.set(key, st.value); return }
    const v = await this.d.store.putJson(key, st.value, st.version)
    if (v === null) throw new Error(`${this.d.store.where}/${key}: changed by another writer while converging; the next step re-reads it`)
    st.version = v
  }

  /** The previous month's OP in the channel (its live state in any variant: a thread switched between styles links as
   *  one), or null. `digest._prev_op` asked only the run's own variant for the OP's link, so a month that changed style
   *  lost its `← <previous>` link; this asks all, as its pin does. */
  async prevOp(month: string): Promise<string | null> {
    const prev = await threadStates(this.d.store, this.c, this.d.channel, priorMonth(month))
    const live = liveOf(prev)
    return live ? prev.get(live)!.value.op_ts ?? null : null
  }

  /** `digest.pin_op`: pin the OP, unpin the previous month's; a failure is a warning, retried next run. */
  async pin(st: ThreadState, opTs: string, prevOp: string | null): Promise<boolean> {
    if (st.pinned === opTs) return false
    try {
      try {
        await this.write('pins.add', { channel: this.d.channel, timestamp: opTs })
      } catch (e) {
        if (benign(e, 'already_pinned')) { /* in place */ } else if (benign(e, 'not_in_channel')) {
          try { await this.write('conversations.join', { channel: this.d.channel }) } catch (j) { if (!benign(j, 'method_not_supported_for_channel_type')) throw j }
          try { await this.write('pins.add', { channel: this.d.channel, timestamp: opTs }) } catch (p) { if (!benign(p, 'already_pinned')) throw p }
        } else throw e
      }
      if (prevOp) {
        try { await this.write('pins.remove', { channel: this.d.channel, timestamp: prevOp }) } catch (e) { if (!benign(e, 'no_pin', 'message_not_found')) throw e }
      }
    } catch (e) {
      if (e instanceof SlackApiError && e.code !== 'ratelimited') {
        this.d.log(`digest: WARN could not pin the OP ${opTs}: ${e.code} (retried next run)`)
        return false
      }
      throw e
    }
    st.pinned = opTs
    this.d.log(`digest: pinned the OP ${opTs}${prevOp ? `, unpinned ${prevOp}` : ''}`)
    return true
  }

  /** `digest.link_prev`: the previous month's OP's month-link line rewritten to link this month's, in place (its text
   *  as Slack stores it, never re-rendered), its state recording the links. A failure is a warning. */
  async linkPrev(month: string): Promise<void> {
    const prev = priorMonth(month)
    try {
      await this.relink(prev)
    } catch (e) {
      if (e instanceof SlackApiError && e.code === 'ratelimited') throw e
      this.d.log(`digest: WARN could not link ${prev}'s OP to ${month}'s: ${(e as Error).message} (retried next run)`)
    }
  }

  private async opUrl(month: string): Promise<string | null> {
    const ts = await this.prevOpOf(month)
    return ts ? this.permalink(ts) : null
  }
  private async prevOpOf(month: string): Promise<string | null> {
    const states = await threadStates(this.d.store, this.c, this.d.channel, month)
    const live = liveOf(states)
    return live ? states.get(live)!.value.op_ts ?? null : null
  }

  /** `digest.relink` for one month. */
  async relink(month: string): Promise<void> {
    const states = await threadStates(this.d.store, this.c, this.d.channel, month)
    const live = liveOf(states)
    if (!live) return
    const key = stateKey(this.c, this.d.channel, live, month)
    const st = await this.load(key)
    const opTs = st.value.op_ts
    if (!opTs) return
    const [prevUrl, nextUrl] = [await this.opUrl(priorMonth(month)), await this.opUrl(nextMonth(month))]
    if ('prev_url' in st.value && 'next_url' in st.value && st.value.prev_url === prevUrl && st.value.next_url === nextUrl) return
    const line = toSlack(monthLinks(monthOf(month), { plotUrl: null, prevUrl, nextUrl }).at(-1) ?? '')
    if (this.d.shadow) {
      this.d.shadow.writes.push({ method: 'relink', body: { ts: opTs, line } })
      return
    }
    const p = await plan(await findIds(this.d.slack, [opTs]), f => relinkDesired(f.content, line))
    const outcomes = await apply(p, this.d.slack, { dryRun: false, paceMs: 0 })
    const shown = p.actions.some(a => a.ts === opTs && a.kind === 'noop') || outcomes.some(o => o.ts === opTs && (o.status === 'done' || o.status === 'already'))
    if (!shown) {
      const why = [...p.actions.filter(a => a.ts === opTs && a.reason).map(a => `${a.kind}: ${a.reason}`), ...outcomes.filter(o => o.ts === opTs).map(o => o.status)]
      this.d.log(`digest: WARN ${month}'s OP ${opTs} not relinked: ${why.join('; ') || 'not planned'}`)
      return
    }
    st.value.prev_url = prevUrl
    st.value.next_url = nextUrl
    await this.save(key, st)
    this.d.log(`digest: relinked ${month}'s OP ${opTs}`)
  }

  /** `digest.converge_slack` for ``month`` in ``variant``: the OP (posted or edited; with ``current``, pinned and the
   *  previous month linked to it), the preview bundle, then each reply posted, or edited once a later scan lands (an
   *  edited style). Returns the state, or null when the month has no scans. */
  async converge(month: string, variant: string, current: boolean, rows?: DigestRows | null): Promise<Versioned<ThreadState> | null> {
    const c = this.c
    const data = rows === undefined ? await this.monthRows(month) : rows
    if (!data) { this.d.log(`digest: no scans for ${month}`); return null }
    const { params } = withSettings(c, this.d.settings)
    const rc = this.replyCfg(data)
    const key = stateKey(c, this.d.channel, variant, month)
    const st = await this.load(key)
    const s = st.value

    const { body, plotUrl, prevOp, prevUrl } = await this.opBody(month, data, params, s)
    this.rendered.op = body
    if (c.variants.length > 1) s.variant = variant
    if (s.op_ts) {
      if (this.d.memo.op !== body) {
        await this.edit(s.op_ts, body)
        this.d.memo.op = body
        this.d.log(`digest: edited OP ${s.op_ts}`)
      }
    } else {
      s.op_ts = await this.post(body, { sender: { username: `${c.title} — ${monthName(month)}`, ...c.op_sender } })
      this.d.memo.op = body
      await this.save(key, st)
      this.d.log(`digest: posted OP ${s.op_ts}`)
    }
    const opTs = s.op_ts!
    if (current && c.pin && !this.d.memo.pinned) {
      if (await this.pin(s, opTs, prevOp)) await this.save(key, st)
      this.d.memo.pinned = true
    }
    if (current && !this.d.memo.relinked) {
      await this.save(key, st)
      await this.linkPrev(month)
      this.d.memo.relinked = true
    }
    if (!c.split_reply && s.split_reply) {
      await this.delete(s.split_reply)
      delete s.split_reply
      await this.save(key, st)
    }
    // the day replies, oldest first; the open day's provisional one apart (`provisional`, below), in the preview after them
    const units = this.dayReplies(data, rc, variant).reverse()
    const open = data.template === 'quota' && rc.provisional ? provisionalReply(data, c.cfg, rc, variant) : null
    this.rendered.replies = Object.fromEntries(units.map(u => [u.key, u.body]))
    if (c.preview && !this.d.memo.preview) {
      await this.writePreview(month, variant, { data, params, rc, body, plotUrl, prevUrl, opTs, nextUrl: s.next_url ?? null, units: open ? [...units, open] : units })
      this.d.memo.preview = true
    }

    const posted = (s.posted ??= {})
    const record = (ts: string, scan: string): Posted => (c.track_scan || c.edited_variants.includes(variant) ? { ts, scan } : ts)
    const stamp = data.template === 'quota' ? stampDay(data, variant) : null
    const old = s.stamped
    const edited = new Set<string>()
    for (const u of units) {
      const have = posted[u.key]
      if (have === undefined) {
        const ts = await this.post(u.body, { threadTs: opTs, sender: { username: u.username, icon_url: u.icon_url, icon_emoji: u.icon_emoji } })
        posted[u.key] = record(ts, u.scan)
        if (u.key === stamp) s.stamped = u.key
        await this.save(key, st)
        this.d.log(`digest: reply ${u.key} (${u.scan}) -> ${ts}`)
      } else if (c.edited_variants.includes(variant) && scanOf(have) !== u.scan) {
        await this.edit(tsOf(have), u.body)
        if (typeof have !== 'string') have.scan = u.scan
        if (u.key === stamp) s.stamped = u.key
        edited.add(u.key)
        await this.save(key, st)
        this.d.log(`digest: edited reply ${u.key} -> ${u.scan}`)
      }
    }
    // the reply that carried the stamp, once a later day is the current one (or the month closed): its time dropped,
    // unless this run already rewrote it
    if (old !== undefined && old !== stamp) {
      const u = units.find(x => x.key === old)
      if (u && posted[old] !== undefined && !edited.has(old)) {
        await this.edit(tsOf(posted[old]), u.body)
        this.d.log(`digest: unstamped reply ${old}`)
      }
      if (s.stamped === old) delete s.stamped
      await this.save(key, st)
    }
    await this.convergeProvisional(key, st, open, opTs)
    if (data.template === 'quota') await this.convergeAlert(key, st, data, opTs, rc)
    await this.save(key, st)
    return st
  }

  /** ``month``'s rows for this deployment's template (`Template.load`): a cost month by each day's sender (its scans'
   *  triggers) and the config's prices; null when it has no scans. */
  async monthRows(month: string): Promise<DigestRows | null> {
    const c = this.c
    return c.template === 'cost'
      ? loadCostMonth(this.d.store, c.root, month, c.cfg.prices, this.d.triggers)
      : loadMonth(this.d.store, c.root, month, c.cfg.primary!, c.cfg.unit.bytes)
  }

  /** The reply config the renderers read: the live settings row's, with the window's scans' triggers (quota). */
  private replyCfg(data: DigestRows): ReplyCfg {
    const { reply } = withSettings(this.c, this.d.settings)
    return { ...reply, triggers: data.template === 'quota' ? triggersOf(data, this.d.triggers) : {} }
  }

  /** The day replies, newest first (`Template.units`): never the open day's provisional one, which the converge keeps
   *  apart. */
  dayReplies(data: DigestRows, rc: ReplyCfg, variant: string, platform: 'slack' | 'discord' = 'slack'): RenderedReply[] {
    return data.template === 'quota'
      ? replies(data, this.c.cfg, { ...rc, provisional: false }, variant, platform === 'discord' ? { stamp: false } : {})
      : costReplies(data, this.c.cfg, variant, { avatarRev: rc.avatar_rev, opSender: this.c.op_sender, platform })
  }

  /** `digest.converge_discord`: the month's thread on Discord's split transports. The OP is a webhook message (the
   *  month's title as its sender, the plot attached, edited in place each run) that the bot opens a thread off (a
   *  webhook can't); each day reply of the first style not yet posted goes into that thread as a webhook message
   *  under its own sender. Its text is the Slack thread's, with the vocabulary's emoji as the app's (`discordify`; a
   *  reply's body is sent as it is, as the job sends it). State (`discord_state`, keyed by the webhook's id) is saved
   *  after each post, so an interrupted converge resumes without duplicates. A shadow records the writes it would make. */
  async convergeDiscord(month: string, discord: { hook: DiscordWebhook; bot: DiscordBot }, rows?: DigestRows | null): Promise<void> {
    const c = this.c
    const data = rows === undefined ? await this.monthRows(month) : rows
    if (!data) return
    const info = await discord.hook.info()
    const key = [dataBase(c.root), (c.discord_state ?? 'digest/discord/{webhook}').replaceAll('{webhook}', info.id), `${month}.json`].filter(Boolean).join('/')
    const st = (await this.load(key)) as unknown as Versioned<DiscordState>
    const s = st.value
    const { params } = withSettings(c, this.d.settings)
    const emoji = await discord.bot.appEmojis()
    const title = `${c.title} — ${monthName(month)}`
    const body = discordify(opText(data, month, c.cfg, { plotUrl: null, prevUrl: null }, decode(params)), emoji)
    const plotUrl = await this.d.plot(imageRequest(data, month, c.cfg, decode(params)))
    const file = plotUrl ? { name: `digest-${month}.png`, bytes: await (this.d.fetchBytes ?? fetchBytes)(plotUrl) } : undefined
    const record = (id: string, scan: string): Posted => (c.track_scan || c.edited_variants.includes(c.variants[0]) ? { ts: id, scan } : id)
    const save = () => this.save(key, st as unknown as Versioned<ThreadState>)
    if (this.d.shadow) {
      this.d.shadow.writes.push({ method: s.op_id ? 'discord edit' : 'discord post', body: { ts: s.op_id ?? null, text: body } })
    } else if (s.op_id) {
      if (this.d.memo.discord_op !== body) {
        await discord.hook.edit(s.op_id, body, { file })
        this.d.memo.discord_op = body
        this.d.log(`digest: edited the Discord OP ${s.op_id}`)
      }
    } else {
      s.op_id = await discord.hook.post(body, { username: title, avatarUrl: c.op_sender.icon_url ?? `${c.cfg.icons_base}/calendar.png?v=2`, file })
      await save()
      s.thread_id = await discord.bot.createThread(info.channel_id, s.op_id, title)
      this.d.memo.discord_op = body
      await save()
      this.d.log(`digest: posted the Discord OP ${s.op_id}, thread ${s.thread_id}`)
    }
    if (!s.thread_id) {
      if (!this.d.shadow && s.op_id) {
        s.thread_id = await discord.bot.createThread(info.channel_id, s.op_id, title)
        await save()
      } else return
    }
    const posted = (s.posted ??= {})
    for (const u of this.dayReplies(data, this.replyCfg(data), c.variants[0], 'discord').reverse()) {
      if (posted[u.key] !== undefined) continue
      if (this.d.shadow) { this.d.shadow.writes.push({ method: 'discord post', body: { thread_ts: s.thread_id, text: u.body } }); continue }
      posted[u.key] = record(await discord.hook.post(u.body, { threadId: s.thread_id, username: u.username, avatarUrl: u.icon_url ?? undefined }), u.scan)
      await save()
      this.d.log(`digest: Discord reply ${u.key} -> ${tsOf(posted[u.key])}`)
    }
  }

  /** The OP's body for ``month`` as a converge renders it: its plot drawn and stored, the previous month's OP linked. */
  private async opBody(month: string, data: DigestRows, params: string, s: ThreadState): Promise<{ body: string; plotUrl: string | null; prevOp: string | null; prevUrl: string | null }> {
    const plotUrl = await this.d.plot(imageRequest(data, month, this.c.cfg, decode(params)))
    const prevOp = await this.prevOp(month)
    const prevUrl = prevOp ? await this.permalink(prevOp) : null
    return { body: opText(data, month, this.c.cfg, { plotUrl, prevUrl, nextUrl: s.next_url ?? null }, decode(params)), plotUrl, prevOp, prevUrl }
  }

  /** `digest.apply_slack`'s dry run: exactly the selected, already-posted messages of ``month``'s ``variant`` thread as
   *  they'd render now (under the deps' settings): the OP (``op``: its plot drawn and stored, so a plan's edit names an
   *  image that's served) and the replies keyed by ``days`` (a `weekly` thread's are its weeks, `wk-<Monday>`). A
   *  selected key without a posted reply is skipped and logged. Writes nothing. */
  async selected(month: string, variant: string, op: boolean, days: readonly string[], rows?: DigestRows | null): Promise<Change[]> {
    const c = this.c
    const data = rows === undefined ? await this.monthRows(month) : rows
    if (!data) throw new Error(`digest: no scans for ${month}`)
    const { params } = withSettings(c, this.d.settings)
    const s = (await this.load(stateKey(c, this.d.channel, variant, month))).value
    const out: Change[] = []
    if (op) {
      if (!s.op_ts) throw new Error(`digest: ${month} has no OP in ${this.d.channel} yet (converge posts it)`)
      out.push({ what: 'op', ts: s.op_ts, body: (await this.opBody(month, data, params, s)).body })
    }
    const units = new Map(this.dayReplies(data, this.replyCfg(data), variant).map(u => [u.key, u]))
    for (const day of [...new Set(days)].sort()) {
      const u = units.get(day)
      const have = s.posted?.[day]
      if (!u || have === undefined) { this.d.log(`digest: ${day}: no posted reply in ${month}'s thread; skipped`); continue }
      out.push({ what: day, ts: tsOf(have), body: u.body })
    }
    return out
  }

  /** The provisional reply (`converge_slack`, ``cfg.provisional``): every one whose day is no longer open deleted (its
   *  final reply just posted, or a delete that failed last run: Slack's refusal is retried by the next converge, the
   *  lingering one reading `so far`), then the open day's posted, or edited when a later scan has landed. The state
   *  keeps each under `provisional[<day>]` as `{ts, scan}`, so a re-run edits rather than duplicates. */
  private async convergeProvisional(key: string, st: Versioned<ThreadState>, open: RenderedReply | null, opTs: string): Promise<void> {
    const s = st.value
    const provs = (s.provisional ??= {})
    for (const k of Object.keys(provs).filter(k => !open || k !== open.key)) {
      try {
        await this.delete(provs[k].ts)
      } catch (e) {
        if (!(e instanceof SlackApiError) || e.code === 'ratelimited') throw e
        this.d.log(`digest: WARN could not delete provisional reply ${k}: ${e.code}`)
        continue
      }
      delete provs[k]
      await this.save(key, st)
      this.d.log(`digest: deleted provisional reply ${k}`)
    }
    if (open) {
      const have = provs[open.key]
      if (!have) {
        const ts = await this.post(open.body, { threadTs: opTs, sender: { username: open.username, icon_url: open.icon_url, icon_emoji: open.icon_emoji } })
        provs[open.key] = { ts, scan: open.scan }
        await this.save(key, st)
        this.d.log(`digest: provisional reply ${open.key} (${open.scan}) -> ${ts}`)
      } else if (have.scan !== open.scan) {
        await this.edit(have.ts, open.body)
        have.scan = open.scan
        await this.save(key, st)
        this.d.log(`digest: edited provisional reply ${open.key} -> ${open.scan}`)
      }
    }
    if (!Object.keys(provs).length) delete s.provisional
  }

  /** The quota alert (`converge_slack`'s last step): one reply, also in the channel, while any quota is at or over
   *  `alert_pct` or within `alert_days` of full (`alertBody`). Slack can't take a reply back out of the channel, and a
   *  deleted one breaks every quote and forward of it, so a resolved alert stays, struck through, with when it resolved
   *  (`resolvedAlert`); a later alert is a new reply. A resolve that Slack refuses is retried by the next converge (its
   *  alert names its scan meanwhile). */
  private async convergeAlert(key: string, st: Versioned<ThreadState>, data: QuotaRows, opTs: string, rc: ReplyCfg): Promise<void> {
    const s = st.value
    const text = alertBody(data, this.c.cfg, rc)
    const have = s.alert
    if (text === null && have) {
      try {
        await this.edit(have.ts, resolvedAlert(have.body, resolvedNote(data, rc)))
      } catch (e) {
        if (!(e instanceof SlackApiError) || e.code === 'ratelimited') throw e
        this.d.log(`digest: WARN could not mark the quota alert resolved: ${e.code}`)
        return
      }
      delete s.alert
      await this.save(key, st)
      this.d.log('digest: marked the quota alert resolved (every quota back under, or its month closed)')
    } else if (text !== null && !have) {
      const ts = await this.post(text, { threadTs: opTs, broadcast: true, sender: { username: `${this.c.title}: quota alert`, icon_emoji: ALERT_ICON } })
      s.alert = { ts, body: text }
      await this.save(key, st)
      this.d.log(`digest: posted the quota alert -> ${ts}`)
    } else if (text !== null && have && have.body !== text) {
      await this.edit(have.ts, text)
      have.body = text
      await this.save(key, st)
      this.d.log('digest: edited the quota alert')
    }
  }

  // ---- the switch between styles (`digest_switch.converge_thread`) -----------------------------------------------

  /** Converge ``month``'s thread to ``desired`` (`desired_variant`): the plain converge when it's live (or there's no
   *  thread yet), else the switch: the old replies whose sender matches a new unit's edited in place, the rest posted,
   *  the old ones left over deleted. ``row`` is the admin's `digest_threads` row: its `deletes` and `edits` are the only
   *  old replies a switch (or a resumed retirement) touches, its `reorder` the only people's replies it may move above
   *  its new ones. Throws `SwitchRefused` (after converging the live style) when it can't switch yet. */
  async convergeThread(month: string, desired: string, row: SwitchRow | null, current: boolean, rows?: DigestRows | null): Promise<Versioned<ThreadState> | null> {
    const c = this.c
    const states = new Map<string, Versioned<ThreadState>>()
    for (const v of c.variants) {
      const got = await this.load(stateKey(c, this.d.channel, v, month))
      if (Object.keys(got.value).length) states.set(v, got)
    }
    const reviewed = new Set([...(row?.deletes ?? []), ...(row?.edits ?? [])])
    const held: string[] = []
    for (const [v, st] of states) {
      if (st.value.retired_for && !st.value.retired_at) {
        const why = await this.retire(stateKey(c, this.d.channel, v, month), st, reviewed)
        if (why) held.push(why)
      }
    }
    const live = liveOf(states)
    if (live === null || live === desired) {
      const st = await this.converge(month, desired, current, rows)
      if (held.length) throw new SwitchRefused(`digest: ${month}: ${held.join('; ')}`)
      return st
    }
    const oldKey = stateKey(c, this.d.channel, live, month)
    const old = states.get(live)!
    const newKey = stateKey(c, this.d.channel, desired, month)
    let target: Versioned<ThreadState> = states.get(desired) ?? { value: {}, version: null }
    if (target.value.retired_for && !target.value.retired_at) held.push(`the ${desired} state is still retiring; it can't take the thread back until its deletes finish`)
    const unreviewed = stateReplies(old.value).map(([, ts]) => ts).filter(ts => !reviewed.has(ts))
    if (unreviewed.length) held.push(`switch to ${desired} pending: ${unreviewed.length} of ${live}'s replies aren't in the reviewed dry run (${unreviewed.slice(0, 5).join(', ')}); re-run it`)
    const resumed = target.value.switching_from === live
    const data = rows === undefined ? await this.monthRows(month) : rows
    const rs = data ? this.planReplies(data, old.value, live, desired, resumed ? target.value.posted ?? {} : {}) : null
    if (rs && !held.length) {
      const moved = await this.scanThread(old.value.op_ts!, rs)
      const ok = new Set(row?.reorder ?? [])
      const unmoved = moved.filter(m => !ok.has(m.ts))
      if (unmoved.length) {
        held.push(`switch to ${desired} pending: ${unmoved.length} people's replies would end up above its new replies (${unmoved.slice(0, 5).map(m => `${m.ts} by ${m.user}`).join(', ')}) and the switch doesn't allow it; preview it again`)
      }
    }
    if (held.length) {
      await this.converge(month, live, current, data)
      throw new SwitchRefused(`digest: ${month}: ${held.join('; ')}`)
    }
    if (!resumed) {
      const carried = Object.fromEntries(Object.entries(old.value).filter(([k]) => !REPLY_KEYS.includes(k) && !SWITCH_KEYS.includes(k)))
      target = { value: { ...structuredClone(carried), switching_from: live }, version: target.version }
      await this.save(newKey, target)
    }
    this.d.log(`digest: switching ${month} from ${live} to ${desired}`)
    if (rs) {
      const posted = (target.value.posted ??= {})
      for (const [, ts, u] of rs.edit) {
        await this.edit(ts, u.body)
        posted[u.key] = c.track_scan || c.edited_variants.includes(desired) ? { ts, scan: u.scan } : ts
        await this.save(newKey, target)
        this.d.log(`digest: edited reply ${ts} in place -> ${u.key} (${u.scan})`)
      }
    }
    const fresh = await this.converge(month, desired, current, data)
    if (!fresh) return fresh
    const kept = new Set(Object.values(fresh.value.posted ?? {}).map(tsOf))
    const stale = stateReplies(old.value).map(([, ts]) => ts).filter(ts => !kept.has(ts))
    for (const k of REPLY_KEYS) delete old.value[k]
    old.value.retired_for = desired
    old.value.stale = stale
    await this.save(oldKey, old)
    delete fresh.value.switching_from
    await this.save(newKey, fresh)
    const why = await this.retire(oldKey, old, reviewed)
    if (why) throw new SwitchRefused(`digest: ${month}: switched to ${desired}, but ${why}`)
    this.d.log(`digest: switched ${month} from ${live} to ${desired} (${rs?.edit.length ?? 0} edited in place, ${stale.length} deleted)`)
    return fresh
  }

  /** `digest_switch.plan_replies`: ``to``'s units paired with ``frm``'s posted replies in thread order where their
   *  senders match (edited in place), the units after the first unpaired one posted, the old replies paired with none
   *  deleted. ``done``: what a resumed switch already made (never posted, edited or deleted again). */
  planReplies(data: DigestRows, old: ThreadState, frm: string, to: string, done: Record<string, Posted>): SwitchReplies {
    const rc = this.replyCfg(data)
    const reused = new Set(Object.values(done).map(tsOf))
    const oldUnits = new Map(this.dayReplies(data, rc, frm).map(u => [u.key, u]))
    const units = this.dayReplies(data, rc, to).reverse().filter(u => !(u.key in done))
    const posted = Object.entries(old.posted ?? {}).map(([k, e]) => [k, tsOf(e)] as [string, string]).filter(([, ts]) => !reused.has(ts))
    const sender = (u: { username: string; icon_url: string | null; icon_emoji: string | null }) => JSON.stringify([u.username, u.icon_url, u.icon_emoji])
    const edit: [string, string, RenderedReply][] = []
    let i = 0
    for (const u of units) {
      let j = -1
      for (let k = i; k < posted.length; k++) {
        const ou = oldUnits.get(posted[k][0])
        if (ou && sender(ou) === sender(u)) { j = k; break }
      }
      if (j < 0) break
      edit.push([...posted[j], u])
      i = j + 1
    }
    const kept = new Set(edit.map(([, ts]) => ts))
    return { edit, post: units.slice(edit.length), delete: stateReplies(old).filter(([, ts]) => !kept.has(ts) && !reused.has(ts)) }
  }

  /** The thread under ``opTs`` as `conversations.replies` returns it, every page. */
  async readThread(opTs: string): Promise<ThreadMessage[]> {
    const msgs: ThreadMessage[] = []
    let cursor: string | undefined
    do {
      const r = await this.d.slack.api('conversations.replies', { channel: this.d.channel, ts: opTs, limit: 200, ...(cursor ? { cursor } : {}) }, { get: true })
      msgs.push(...((r['messages'] ?? []) as ThreadMessage[]))
      cursor = (r['response_metadata'] as { next_cursor?: string } | undefined)?.next_cursor || undefined
    } while (cursor)
    return msgs
  }

  /** `digest_switch.scan_thread`'s first half: the people's replies a switch would move above its new ones (after the
   *  first reply it deletes, when it posts any: Slack only appends). */
  async scanThread(opTs: string, rs: SwitchReplies): Promise<{ ts: string; user: string | null }[]> {
    if (!rs.post.length) return []
    return movedAbove(await this.readThread(opTs), new Set(rs.delete.map(([, ts]) => ts)))
  }

  /** `digest_switch.switch_plan`: the switch of ``month``'s thread from ``frm`` (live) to ``to``, as its dry run reports
   *  it and `PUT /api/digest-threads` stores it: the replies edited in place, posted and deleted (`planReplies`); the
   *  thread read once for the people's replies it would move (`reorder`) and what each deleted reply loses (reactions,
   *  its own replies, files); with ``search`` (a user token's `search.messages`), the messages linking to each deleted
   *  reply (`links`; null: not checked). Writes nothing. */
  async switchPlan(month: string, frm: string, to: string, search: LinkSearch | null, rows?: DigestRows | null): Promise<SwitchPlan> {
    const c = this.c
    const data = rows === undefined ? await this.monthRows(month) : rows
    if (!data) throw new Error(`digest: no scans for ${month}`)
    const states = await threadStates(this.d.store, c, this.d.channel, month)
    const old = states.get(frm)?.value
    if (!old) throw new Error(`digest: ${month} has no ${frm} thread in ${this.d.channel}`)
    const target = states.get(to)?.value
    const rs = this.planReplies(data, old, frm, to, target?.switching_from === frm ? target.posted ?? {} : {})
    const oldUnits = new Map(this.dayReplies(data, this.replyCfg(data), frm).map(u => [u.key, u]))
    const msgs = old.op_ts ? await this.readThread(old.op_ts) : null
    const gone = new Set(rs.delete.map(([, ts]) => ts))
    const moved = msgs && rs.post.length ? movedAbove(msgs, gone) : []
    const lost = new Map((msgs ?? []).filter(m => gone.has(m.ts)).map(m => [m.ts, {
      reactions: (m.reactions ?? []).map(r => ({ name: r.name, count: r.count ?? 1 })), replies: m.reply_count ?? 0, files: m.files?.length ?? 0,
    }]))
    const links = async (ts: string): Promise<SwitchPlan['delete'][number]['links']> => {
      if (!search) return null
      return (await search(`p${ts.replace('.', '')}`)).map(m => ({ channel: m.channel?.name || m.channel?.id || '', author: m.username || m.user || '', permalink: m.permalink ?? '' }))
    }
    const headline = (u: RenderedReply, variant: string): string => (variant === 'sender' ? u.username : u.body.split('\n', 1)[0])
    const notes = !rs.edit.length && rs.post.length && Object.keys(old.posted ?? {}).length
      ? [`no reply is edited in place: no ${to} reply's sender matches a ${frm} reply's (Slack can't change a message's sender)`] : []
    const del: SwitchPlan['delete'] = []
    for (const [key, ts] of rs.delete) del.push({ key, ts, ...(lost.get(ts) ?? {}), links: await links(ts) })
    return {
      digest_switch: SWITCH_PLAN_VERSION, month, channel: this.d.channel, from: frm, to,
      edit: rs.edit.map(([key, ts, u]) => ({ key, ts, to: u.key, scan: u.scan, was: headline(oldUnits.get(key)!, frm), headline: headline(u, to) })),
      post: rs.post.map(u => ({ key: u.key, scan: u.scan, headline: headline(u, to) })),
      delete: del, thread_read: msgs !== null, links_checked: search !== null,
      reorder: moved.map(m => ({ ts: m.ts, user: m.user ?? '' })), notes,
      at: this.d.now().toISOString().replace(/\.\d+Z$/, '+00:00'),
    }
  }

  /** `digest_switch._retire`: a retiring state's `stale` replies deleted (only reviewed ones), then the state marked
   *  retired. Returns why it was held back, or null. A step that runs out mid-way keeps what's left in `stale`. */
  async retire(key: string, st: Versioned<ThreadState>, reviewed: ReadonlySet<string>): Promise<string | null> {
    const stale = st.value.stale ?? []
    const unreviewed = stale.filter(ts => !reviewed.has(ts))
    if (unreviewed.length) return `${unreviewed.length} of the retiring ${st.value.variant} state's replies aren't in the reviewed dry run (${unreviewed.slice(0, 5).join(', ')})`
    const left = [...stale]
    const failed: string[] = []
    while (left.length) {
      const ts = left[0]
      try {
        await this.delete(ts)
        this.d.log(`digest: deleted old reply ${ts}`)
      } catch (e) {
        if (e instanceof SlackApiError && e.code !== 'ratelimited') {
          this.d.log(`digest: WARN could not delete old reply ${ts}: ${e.code}`)
          failed.push(ts)
        } else {
          st.value.stale = [...failed, ...left]
          await this.save(key, st)
          throw e
        }
      }
      left.shift()
    }
    if (failed.length) st.value.stale = failed
    else {
      delete st.value.stale
      st.value.retired_at = this.d.now().toISOString().replace(/\.\d+Z$/, '+00:00')
    }
    await this.save(key, st)
    return failed.length ? `${failed.length} of the retiring ${st.value.variant} state's replies not deleted yet (retried next run)` : null
  }

  private async writePreview(month: string, variant: string, a: {
    data: DigestRows; params: string; rc: ReplyCfg; body: string; plotUrl: string | null; prevUrl: string | null; opTs: string
    nextUrl: string | null; units: ReturnType<typeof replies>
  }): Promise<void> {
    const c = this.c
    const url = c.preview!.replaceAll('{channel}', this.d.channel).replaceAll('{variant}', variant).replace(/\/+$/, '')
    const { bucket, prefix } = parseRoot(`${url}/x`)
    if (`${parseRoot(c.root).scheme}://${bucket}` !== this.d.store.where) throw new Error(`digest preview ${url}: not in the digest's store ${this.d.store.where}`)
    const bundle = {
      version: PREVIEW_VERSION, month, channel: this.d.channel, variant, posted_at: this.d.now().toISOString().replace(/\.\d+Z$/, 'Z'),
      op_ts: a.opTs, permalink: await this.permalink(a.opTs), plot_url: a.plotUrl, prev_url: a.prevUrl, next_url: a.nextUrl,
      cfg: c.cfg, rows: a.data, params: a.params, op: a.body, image: imageRequest(a.data, month, c.cfg, decode(a.params)),
      replies: [...a.units].reverse().map(u => ({ key: u.key, scan: u.scan, username: u.username, body: u.body, icon_url: u.icon_url, icon_emoji: u.icon_emoji })),
      // the job's bundle carries the reply config only for the template whose replies the site re-renders (quota)
      reply: a.data.template === 'quota' ? a.rc : null,
    }
    const key = `${prefix.replace(/\/x$/, '')}/${month}.json`
    if (this.d.shadow) { this.d.shadow.writes.push({ method: 'preview', body: { key } }); return }
    const cur = await this.d.store.getJson<unknown>(key)
    await this.d.store.putJson(key, bundle, cur?.version ?? null)
  }
}

const decode = (p: string) => decodeParams(p)

/** The window's scans' triggers (`QuotaTemplate.reply_json`'s `triggers`): only those of the rows it renders. */
function triggersOf(rows: QuotaRows, all: Record<string, string>): Record<string, string> {
  const out: Record<string, string> = {}
  for (const r of [...rows.pre, ...rows.lead, ...rows.rows]) if (all[r.scan]) out[r.scan] = all[r.scan]
  return out
}

// ---- relink: the month-link line of an OP as Slack stores it (`digest.relink_text` / `relink_desired`) -----------

const WIRE_MONTH = String.raw`<[^|>\n]+\|(?:← [A-Z][a-z]+|[A-Z][a-z]+ →)>`
const WIRE_MONTHS_LINE = new RegExp(String.raw`^${WIRE_MONTH}(?: · ${WIRE_MONTH})*$`)
const WIRE_MONTHS_TAIL = new RegExp(String.raw`(?<= )${WIRE_MONTH}(?: · ${WIRE_MONTH})*$`)
const IMAGE_ADDED = new Set(['image_width', 'image_height', 'image_bytes', 'fallback', 'is_animated'])

/** ``wire`` with its month-link line replaced by ``line`` (`""` drops it and the blank line before it), else ``line``
 *  appended after a blank line; a text whose newlines Slack flattened has its links at the end of its last line. */
export function relinkText(wire: string, line: string): string {
  const lines = wire.split('\n')
  const at = lines.map((s, i) => (WIRE_MONTHS_LINE.test(s) ? i : -1)).filter(i => i >= 0)
  if (at.length) {
    const i = at[at.length - 1]
    if (line) lines[i] = line
    else {
      lines.splice(i, 1)
      if (i && !lines[i - 1]) lines.splice(i - 1, 1)
    }
    return lines.join('\n')
  }
  let last = -1
  lines.forEach((s, i) => { if (s.trim()) last = i })
  if (last >= 0) {
    const t = lines[last].trimEnd()
    const m = WIRE_MONTHS_TAIL.exec(t)
    if (m) {
      const head = t.slice(0, m.index)
      lines[last] = line ? `${head}${line}` : head.trimEnd()
      return lines.join('\n')
    }
  }
  return line ? `${wire.replace(/\n+$/, '')}\n\n${line}` : wire
}

type Block = Record<string, unknown>

/** The rewrite target for an OP as read back: its text and its last mrkdwn section relinked (an OP over a section's
 *  limit is several sections, its month-link line in the last; an earlier section's month-link line, which a relink of
 *  the first section only left, dropped; a line that would take the last section past `SLACK_SECTION_LIMIT` in a
 *  section of its own after it), other blocks as stored (an image's Slack-added fields dropped); an OP with only
 *  Slack's own rendering of its text is text only. */
export function relinkDesired(found: { text: string; blocks?: Block[] | null }, line: string): { text: string; blocks?: Block[] } {
  const text = relinkText(found.text, line)
  const blocks = found.blocks ?? []
  if (!blocks.length || blocks.every(b => b['type'] === 'rich_text')) return { text }
  const mrkdwn = (b: Block) => b['type'] === 'section' && (b['text'] as { type?: string } | undefined)?.type === 'mrkdwn'
  const last = blocks.reduce((at, b, i) => (mrkdwn(b) ? i : at), -1)
  return {
    text,
    blocks: blocks.flatMap((b, i): Block[] => {
      if (mrkdwn(b)) {
        const t = b['text'] as { type: string; text?: string }
        const linked = relinkText(t.text ?? '', i === last ? line : '')
        if ([...linked].length > SLACK_SECTION_LIMIT) {
          return [{ ...b, text: { ...t, text: relinkText(t.text ?? '', '') } }, { type: 'section', text: { type: 'mrkdwn', text: line } }]
        }
        return [{ ...b, text: { ...t, text: linked } }]
      }
      if (b['type'] === 'image') return [Object.fromEntries(Object.entries(b).filter(([k]) => !IMAGE_ADDED.has(k)))]
      return [b]
    }),
  }
}
