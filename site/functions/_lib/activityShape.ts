/**
 * The activity feed's pure parts (specs/done/activity-feed.md): event kinds and their defaults, which requests and
 * session-log events are which kind, bursts, and the Slack / Discord renderings. No Workers or DOM types; the D1 and
 * sink I/O is `activity.ts`.
 */
import { benignError, isErrorEvent, isFailedApi, offlineFailure, type SlogEvent, summarize, TRUNC } from './sessionLogShape.js'

export const NOTIFY = ['off', 'count', 'line'] as const
export type Notify = typeof NOTIFY[number]

export interface KindDef {
  kind: string
  source: 'server' | 'client'
  /** What the kind covers (the `/admin` table). */
  covers: string
  /** Counted noun: one, many. */
  noun: [string, string]
  log: boolean
  notify: Notify
}

const def = (kind: string, source: KindDef['source'], covers: string, noun: [string, string], notify: Notify, log = true): KindDef =>
  ({ kind, source, covers, noun, log, notify })

/** Every kind, in report order, with its defaults. */
export const KIND_DEFS: KindDef[] = [
  def('assign', 'server', 'Owner assigned or cleared (a folder or an object)', ['assignment', 'assignments'], 'line'),
  def('note', 'server', 'Chart note added, edited or removed', ['note', 'notes'], 'line'),
  def('stage', 'server', 'Staged-deletion edits (each plan has its own thread)', ['staging edit', 'staging edits'], 'count'),
  def('deletion', 'server', 'Deletion runs dispatched, stopped, undone or purged', ['deletion action', 'deletion actions'], 'line'),
  def('access', 'server', 'Grants, share links, access requests, the sign-in allowlist', ['access change', 'access changes'], 'line'),
  def('admin', 'server', 'Admin console actions and site settings', ['admin action', 'admin actions'], 'line'),
  def('token', 'server', 'Agent / CLI token minted', ['token', 'tokens'], 'line'),
  def('profile', 'server', 'Profile name or avatar', ['profile edit', 'profile edits'], 'count'),
  def('digest', 'server', "The Slack digest job's own syncs (the OP's state, its plot)", ['digest sync', 'digest syncs'], 'off'),
  def('write', 'server', 'Any other change', ['other change', 'other changes'], 'count'),
  def('denied', 'server', 'Refused requests from a service link: expired, revoked or disabled (its notice says why)', ['refused request', 'refused requests'], 'line'),
  def('view', 'client', 'Page loads', ['page load', 'page loads'], 'count'),
  def('nav', 'client', 'URL changes: routes, drills, query params, the section in view', ['URL change', 'URL changes'], 'count'),
  def('click', 'client', 'Clicks on controls (buttons, links, menus, checkboxes)', ['click', 'clicks'], 'count'),
  def('filter', 'client', 'Path-filter input', ['filter', 'filters'], 'count'),
  def('pick', 'client', 'Picker choices (selects, the assign and scan pickers)', ['pick', 'picks'], 'count'),
  def('resume', 'client', 'A tab picked up again after a gap: its earlier burst (and thread) continues', ['resumption', 'resumptions'], 'line'),
  def('error', 'client', 'Errors: uncaught, rejected, console, failed requests (each a thread reply)', ['error', 'errors'], 'line'),
  def('api', 'client', 'Other requests the page made', ['request', 'requests'], 'off'),
  def('prefetch', 'client', 'Hover prefetches', ['prefetch', 'prefetches'], 'off'),
  def('viewport', 'client', 'Window size', ['resize', 'resizes'], 'off'),
  def('vis', 'client', 'Tab shown / hidden', ['visibility change', 'visibility changes'], 'off'),
  def('life', 'client', 'Browser connectivity hints, lifecycle changes and long timer gaps', ['browser event', 'browser events'], 'off'),
]
export const KIND_BY_NAME: Record<string, KindDef> = Object.fromEntries(KIND_DEFS.map(d => [d.kind, d]))

export interface KindConf { log: boolean; notify: Notify }
export type KindsConf = Record<string, KindConf>
export interface KindRow { kind: string; log: number; notify: string }

/** The defaults, overridden by the stored rows (rows for unknown kinds, or bad `notify` values, are ignored). */
export function mergeKinds(rows: readonly KindRow[]): KindsConf {
  const out: KindsConf = Object.fromEntries(KIND_DEFS.map(d => [d.kind, { log: d.log, notify: d.notify }]))
  for (const r of rows) {
    if (!out[r.kind] || !(NOTIFY as readonly string[]).includes(r.notify)) continue
    out[r.kind] = { log: !!r.log, notify: r.notify as Notify }
  }
  return out
}

/** Writes that are reads or plumbing, never events. */
const NOT_EVENTS = [
  /^\/api\/session-log(\/sessions.*)?$/, /^\/api\/footer-cache$/, /^\/api\/digest-image$/, /^\/api\/static-bench$/,
  /^\/api\/prefixes$/, /^\/auth\//, /^\/api\/auth\/(exchange|logout|track|request|email)(\/|$)/,
  /^\/slack\//,
]

/** A successful write's kind, or null when it isn't an event. */
export function serverKind(method: string, path: string): string | null {
  if (method === 'GET' || method === 'HEAD' || method === 'OPTIONS') return null
  if (NOT_EVENTS.some(re => re.test(path))) return null
  if (path === '/api/actions') return 'assign'
  if (path === '/api/annotations') return 'note'
  if (path.startsWith('/api/plans')) return 'stage'
  if (path === '/api/sweep/settings') return 'admin'
  if (/^\/api\/(plan-)?sweep\//.test(path)) return 'deletion'
  if (path === '/api/token') return 'token'
  if (path === '/api/auth/profile' || path === '/api/auth/avatar') return 'profile'
  if (path.startsWith('/api/auth/') || path.startsWith('/api/og/')) return 'access'
  if (path === '/api/digest-op') return 'digest'
  if (path.startsWith('/api/db') || path === '/api/admins' || path === '/api/session-log/switch' || path.startsWith('/api/activity/') || path === '/api/digest-settings') return 'admin'
  return 'write'
}

/** A session-log event's kind, or null (`dropped` markers). */
export function clientKind(e: Pick<SlogEvent, 'k'> & { s?: unknown, err?: unknown }): string | null {
  switch (e.k) {
    case 'start': return 'view'
    case 'error': case 'reject': case 'console': return 'error'
    case 'api': return isFailedApi(e) ? 'error' : 'api'
    case 'dropped': return null
    default: return e.k
  }
}

/** The auth package's admin writes, as what they did. */
export function authLine(method: string, path: string): string {
  const seg = path.replace(/^\/api\/auth\/?/, '').split('/').filter(Boolean)
  const [what, id, verb] = seg
  if (what === 'grants') {
    if (!id) return 'minted a grant'
    if (verb) return `${verb === 'disable' ? 'disabled' : verb === 'enable' ? 'enabled' : verb === 'revoke' ? 'revoked' : verb === 'rotate' ? 'rotated' : verb} grant ${id}`
    return method === 'PATCH' ? `edited grant ${id}` : `${method} grant ${id}`
  }
  if (what === 'requests' && id && (verb === 'approve' || verb === 'deny')) return `${verb === 'approve' ? 'approved' : 'denied'} access request ${id}`
  if (what === 'decide') return 'decided an access request (emailed link)'
  if (what === 'allowed') {
    if (id === 'sync') return 'synced the sign-in allowlist'
    if (method === 'DELETE' && id) return `removed ${decodeURIComponent(id)} from the sign-in allowlist`
    return 'added to the sign-in allowlist'
  }
  if (what === 'profile' || what === 'avatar') return what === 'avatar' ? 'changed their avatar' : 'edited their profile'
  return `${method} ${path}`
}

/** A route's line when it set none of its own. */
export function genericLine(method: string, path: string): string {
  return path.startsWith('/api/auth/') ? authLine(method, path) : `${method} ${path}`
}

/** One server event, as recorded. */
export interface ServerEvent {
  ts: number
  kind: string
  actor: string
  via: string
  method: string
  route: string
  line: string
  detail?: Record<string, unknown>
}

/** A route's account of one thing a request did: its line and any structured fields (`bytes`, `owner`, …). */
export interface Detail {
  line: string
  kind?: string
  [k: string]: unknown
}

/** A manual refresh of existing activity summaries. Targets are kept even when their counts happen to agree. */
export interface ActivityRefresh {
  action: 'activity-render'
  requested: number[]
  rendered: number[]
  since?: string
  reason?: string
}

export function activityRefreshLine(d: ActivityRefresh, fmt?: Fmt, origin = ''): string {
  const esc = fmt?.esc ?? ((s: string) => s)
  const rendered = new Set(d.rendered)
  const skipped = d.requested.filter(id => !rendered.has(id)).length
  const line = `refreshed ${d.rendered.length} activity ${d.rendered.length === 1 ? 'summary' : 'summaries'} (${d.requested.length} requested, ${skipped} skipped)`
  const scope = d.since ? `active since ${esc(d.since)}` : ''
  const reason = d.reason ? `reason: ${esc(d.reason)}` : 'display refresh of existing activity posts'
  const targets = d.rendered.slice(0, 5).map(id => fmt && origin
    ? fmt.link(`${origin}/admin/activity?burst=${id}`, `#${id}`)
    : `#${id}`)
  if (d.rendered.length > targets.length) targets.push(`+${d.rendered.length - targets.length} more`)
  return [line, scope, reason, ...(targets.length ? [`summaries: ${targets.join(', ')}`] : [])].filter(Boolean).join(' · ')
}

/** A recorded refresh's targets as links; older events only kept the count. */
export function activityEventLine(e: Pick<ServerEvent, 'line' | 'route' | 'detail'>, fmt: Fmt, origin: string): string {
  const d = e.detail
  const ids = (v: unknown): v is number[] => Array.isArray(v) && v.every(id => Number.isSafeInteger(id) && id > 0)
  if (d?.action === 'activity-render' && ids(d.requested) && ids(d.rendered)) {
    return activityRefreshLine({ action: 'activity-render', requested: d.requested, rendered: d.rendered,
      ...(typeof d.since === 'string' ? { since: d.since } : {}), ...(typeof d.reason === 'string' ? { reason: d.reason } : {}),
    }, fmt, origin)
  }
  const old = e.route === '/api/activity/render' && /^re-rendered (\d+) activity bursts?$/.exec(e.line)
  return old ? `refreshed ${old[1]} existing activity summaries (display refresh; target IDs were not recorded)` : e.line
}

/** One actor's activity: no gap over `gapS` between events. */
export interface Burst {
  id: number
  actor: string
  via: string
  origin: string
  first_ts: number
  last_ts: number
  counts: Record<string, number>
  /** Paths viewed (`view` / `nav`), by count. */
  pages: Record<string, number>
  /** Paths viewed, in order: the latest `TRAIL_KEEP` stops. */
  trail: Trail
  sids: string[]
}

/** A burst as stored: when it was last rendered, and whether it changed since. */
export type StoredBurst = Burst & { rendered_ms: number | null; dirty: boolean }

/** A burst's path trail: `n` stops in all (a repeat of the previous path is the same stop, counted), the latest
 *  `TRAIL_KEEP` kept as `[path, views]`. */
export interface Trail { n: number; last: [string, number][] }
export const TRAIL_KEEP = 10
export const emptyTrail = (): Trail => ({ n: 0, last: [] })

/** `trail` with `paths` (in order) appended: a path equal to the previous stop adds a view to it. */
export function addTrail(trail: Trail, paths: readonly string[], keep = TRAIL_KEEP): Trail {
  const last = trail.last.map(([p, n]) => [p, n] as [string, number])
  let n = trail.n
  for (const p of paths) {
    const prev = last[last.length - 1]
    if (prev && prev[0] === p) prev[1]++
    else { last.push([p, 1]); n++ }
  }
  return { n, last: last.slice(-keep) }
}

/** Whether an event at `ts` joins the actor's latest burst (else it starts a new one). */
export const joins = (latest: Pick<Burst, 'last_ts'> | null, ts: number, gapS: number): boolean =>
  !!latest && ts - latest.last_ts <= gapS && ts >= latest.last_ts - gapS

/** `pages` with `more` added, kept to the `keep` most-viewed (ties by path). */
export function addPages(pages: Record<string, number>, more: Record<string, number>, keep = 20): Record<string, number> {
  const all = { ...pages }
  for (const [p, n] of Object.entries(more)) all[p] = (all[p] ?? 0) + n
  return Object.fromEntries(Object.entries(all).sort((a, b) => b[1] - a[1] || (a[0] < b[0] ? -1 : 1)).slice(0, keep))
}

/** One client error, as the feed records it: when (epoch s), its line, and the page it happened on. */
export interface ClientError { ts: number; line: string; page: string | null }

/** A batch's client events, per kind (the recorded kinds only), the paths viewed (by count, and in order), and its
 *  errors (when `error` is recorded). An error's page is the latest `view` / `nav` before it in the batch;
 *  the auth package's `offlineFailure`s count as requests (`receivedMs`: when the batch arrived). */
export function tallyClient(events: readonly SlogEvent[], conf: KindsConf, receivedMs?: number): {
  counts: Record<string, number>; pages: Record<string, number>; trail: string[]; errors: ClientError[]
} {
  const counts: Record<string, number> = {}
  const pages: Record<string, number> = {}
  const trail: string[] = []
  const errors: ClientError[] = []
  let page: string | null = null
  for (const e of events) {
    const k = offlineFailure(e, receivedMs) ? 'api' : clientKind(e)
    if ((e.k === 'start' || e.k === 'nav') && typeof e.u === 'string') page = pathOf(e.u)
    if (!k || !conf[k]?.log || (k === 'error' && benignError(e.msg))) continue
    counts[k] = (counts[k] ?? 0) + 1
    if ((k === 'view' || k === 'nav') && page !== null) {
      pages[page] = (pages[page] ?? 0) + 1
      trail.push(page)
    }
    if (k === 'error' && isErrorEvent(e)) errors.push({ ts: Math.floor(e.t / 1000), line: cutLine(summarize(e)), page })
  }
  return { counts, pages, trail, errors }
}

const cutLine = (s: string, n: number = TRUNC.msg): string => s.length > n ? `${s.slice(0, n - 1)}…` : s

/** A logged URL's path (no query or hash). */
export const pathOf = (u: string): string => {
  const p = u.replace(/^[a-z]+:\/\/[^/]+/i, '').replace(/[?#].*$/, '')
  return p || '/'
}

/** The events a batch keeps: the recorded kinds (`dropped` markers always). */
export const keptEvents = (events: readonly SlogEvent[], conf: KindsConf): SlogEvent[] =>
  events.filter(e => { const k = clientKind(e); return k === null || !!conf[k]?.log })

/** Whether any of a burst's counted kinds is reported. */
export const reported = (counts: Record<string, number>, conf: KindsConf): boolean =>
  Object.entries(counts).some(([k, n]) => n > 0 && (conf[k]?.notify ?? 'off') !== 'off')

/** Whether a burst posts to the admin channel: a reported kind, and not an agent's tab off production (the dev stack
 *  or a preview, by `hostTag`): an agent checking its own work there stays on `/admin/activity`, unposted. */
export const posts = (b: Pick<Burst, 'counts' | 'via' | 'origin'>, conf: KindsConf, env: HostTagEnv): boolean =>
  reported(b.counts, conf) && !(b.via === 'agent' && hostTag(b.origin, env, SLACK) !== '')

// ---- rendering ----

export interface Fmt {
  bold: (s: string) => string
  link: (url: string, text: string) => string
  code: (s: string) => string
  /** Literal text (a client's error message), escaped for the sink. */
  esc: (s: string) => string
}
export const SLACK: Fmt = {
  bold: s => `*${s}*`,
  link: (url, text) => `<${url}|${text.replace(/[<>|]/g, '')}>`,
  code: s => `\`${s.replace(/`/g, "'")}\``,
  esc: s => s.replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;'),
}
export const DISCORD: Fmt = {
  bold: s => `**${s}**`,
  link: (url, text) => `[${text.replace(/[[\]]/g, '')}](<${url}>)`,
  code: s => `\`${s.replace(/`/g, "'")}\``,
  esc: s => s.replace(/([*_~`|\\])/g, '\\$1'),
}

const fmtN = (n: number): string => n.toLocaleString('en-US')
const hm = (ts: number): string => new Date(ts * 1000).toISOString().slice(11, 16)

/** A gap in seconds, at most two units: `45s`, `3m 07s`, `4h 17m`, `2d 03h`. */
export function fmtGap(s: number): string {
  const t = Math.max(0, Math.round(s))
  if (t < 60) return `${t}s`
  const m = Math.floor(t / 60)
  if (m < 60) return `${m}m ${String(t % 60).padStart(2, '0')}s`
  const h = Math.floor(m / 60)
  if (h < 24) return `${h}h ${String(m % 60).padStart(2, '0')}m`
  return `${Math.floor(h / 24)}d ${String(h % 24).padStart(2, '0')}h`
}
const day = (ts: number): string => new Date(ts * 1000).toISOString().slice(0, 10)

/** IEC, as the staged-deletion threads in the same channel print sizes. */
export const fmtBytes = (n: number): string => {
  const u = ['B', 'KiB', 'MiB', 'GiB', 'TiB', 'PiB']
  let i = 0
  let v = n
  while (v >= 1024 && i < u.length - 1) { v /= 1024; i++ }
  return `${i ? v.toFixed(1) : v} ${u[i]}`
}

/** How a burst names its actor: the email's local part, else the grant's name as given. */
/** A burst actor's short name: an email's local part, a grant's label (`grant:<name>`, or `grant:<id>` unnamed). */
export const actorName = (actor: string): string =>
  actor.startsWith('grant:') ? actor.slice('grant:'.length) : actor.includes('@') ? actor.replace(/@.*$/, '') : actor

/** `n noun(s)` for a kind. */
export const countText = (kind: string, n: number): string => {
  const d = KIND_BY_NAME[kind]
  return `${fmtN(n)} ${d ? (n === 1 ? d.noun[0] : d.noun[1]) : kind}`
}

/** What the summary shows besides counts, from the burst's server events. */
export interface Highlights {
  /** The assignment with the most bytes. */
  largest?: { pattern: string; bytes: number; owner: string | null }
  /** Owners assigned to (null = cleared), in first-seen order. */
  owners?: (string | null)[]
  /** The staged plans touched (staging edits, deletion runs). */
  plans?: number[]
  /** A plan's Slack thread, where a deletion event recorded it (`detail.thread`). */
  threads?: Record<number, { channel: string; ts: string }>
}

/** A Slack message's link (`chat.getPermalink`'s shape without the workspace: slack.com redirects to it). */
export const slackPermalink = (channel: string, ts: string): string => `https://slack.com/archives/${channel}/p${ts.replace('.', '')}`

export function highlights(events: readonly Pick<ServerEvent, 'kind' | 'detail'>[]): Highlights {
  const out: Highlights = {}
  const owners: (string | null)[] = []
  const plans: number[] = []
  const threads: Record<number, { channel: string; ts: string }> = {}
  for (const e of events) {
    const d = e.detail ?? {}
    if (e.kind === 'assign') {
      const owner = typeof d.owner === 'string' ? d.owner : null
      if (!owners.includes(owner)) owners.push(owner)
      if (typeof d.bytes === 'number' && typeof d.pattern === 'string' && (!out.largest || d.bytes > out.largest.bytes)) {
        out.largest = { pattern: d.pattern, bytes: d.bytes, owner }
      }
    }
    if ((e.kind === 'stage' || e.kind === 'deletion') && typeof d.plan === 'number') {
      if (!plans.includes(d.plan)) plans.push(d.plan)
      const t = d.thread as { channel?: unknown; ts?: unknown } | undefined
      if (typeof t?.channel === 'string' && typeof t.ts === 'string') threads[d.plan] = { channel: t.channel, ts: t.ts }
    }
  }
  if (owners.length) out.owners = owners
  if (plans.length) out.plans = plans
  if (Object.keys(threads).length) out.threads = threads
  return out
}

export interface SummaryOpts {
  fmt: Fmt
  conf: KindsConf
  highlights: Highlights
  /** `/admin/activity?burst=<id>` etc. are built from the burst's origin. */
  topPages?: number
  /** A service link's notice (`Notice`), leading the headline / summary. */
  notice?: Notice
  /** Who the burst is, as resolved for its sender (a profile's or grant's name); default `actorName(actor)`. */
  name?: string
  /** Which server the burst came from (`hostTag`), leading the headline / summary; empty for production. */
  tag?: string
}

/** The vars `hostTag` reads: the dev stack's custom host, the Pages project's `pages.dev` subdomain (`isPreviewHost`),
 *  the repository PRs link into, and the Slack workspace's PR emoji (a shortcode; unset: none). */
export interface HostTagEnv { DEV_HOST?: string; PAGES_SUBDOMAIN?: string; REPO_URL?: string; SLACK_PR_EMOJI?: string }

/** Which server an `origin` is, for an admin post: nothing for production (or any host it can't place), `🚧 dev` for
 *  the dev stack (`DEV_HOST`, or the `dev` alias under `PAGES_SUBDOMAIN`), `[#N]` for a PR's `pr-N` preview (the PR
 *  linked under `REPO_URL`), after `emoji` when the sink's workspace has one (`SLACK_PR_EMOJI`), and `[<label>]` for any
 *  other preview host (a deployment hash). */
export function hostTag(origin: string, env: HostTagEnv, fmt: Fmt, emoji?: string): string {
  let host: string
  try { host = new URL(origin).hostname.toLowerCase() } catch { return '' }
  if (env.DEV_HOST && host === env.DEV_HOST.toLowerCase()) return '🚧 dev'
  const sub = env.PAGES_SUBDOMAIN?.toLowerCase()
  if (!sub || !host.endsWith(`.${sub}`)) return ''
  const label = host.slice(0, -sub.length - 1)
  if (!/^[a-z0-9-]+$/.test(label)) return ''
  if (label === 'dev') return '🚧 dev'
  const pr = /^pr-([1-9][0-9]*)$/.exec(label)
  if (!pr) return `[${label}]`
  const ref = env.REPO_URL ? fmt.link(`${env.REPO_URL.replace(/\/+$/, '')}/pull/${pr[1]}`, `#${pr[1]}`) : `#${pr[1]}`
  return `${emoji ? `${emoji} ` : ''}[${ref}]`
}

const via = (v: string): string =>
  v === 'grant' ? 'agent token / share link' : v === 'agent' ? 'agent' : v === 'service' ? 'service' : v === 'public' ? 'signed out' : 'browser'

const spanText = (b: Pick<Burst, 'first_ts' | 'last_ts'>): string =>
  `${day(b.first_ts)} ${b.first_ts === b.last_ts ? hm(b.first_ts) : `${hm(b.first_ts)}–${hm(b.last_ts)}`}Z`
const countsText = (b: Pick<Burst, 'counts'>, conf: KindsConf): string[] =>
  KIND_DEFS.filter(d => (b.counts[d.kind] ?? 0) > 0 && conf[d.kind]?.notify !== 'off').map(d => countText(d.kind, b.counts[d.kind]))
const activityLink = (b: Pick<Burst, 'origin' | 'id'>, fmt: Fmt): string => fmt.link(`${b.origin}/admin/activity?burst=${b.id}`, 'activity')

/** The burst's summary (Discord's one message): who, how, when, the reported counts, highlights, links. */
export function renderSummary(b: Burst, o: SummaryOpts): string {
  const { fmt, conf } = o
  const counts = countsText(b, conf)
  const lead = [...(o.tag ? [o.tag] : []), ...(o.notice ? [noticeText(o.notice, fmt)] : [])].map(x => `${x} · `).join('')
  const lines = [`${lead}${fmt.bold(o.name ?? actorName(b.actor))} (${via(b.via)}) · ${spanText(b)}`, ...(counts.length ? [counts.join(' · ')] : [])]
  return [...lines, ...detailLines(b, o, [activityLink(b, fmt)])].join('\n')
}

/** A burst's Slack post, one line: the counts, when, the activity link. Sent as its actor (`asUser`: their name and
 *  face as the sender) the line leaves out who, keeping how for a grant (`agent token / share link`) or an agent's tab
 *  (`agent`); otherwise it leads with who and how. */
export function renderHeadline(b: Burst, o: Pick<SummaryOpts, 'fmt' | 'conf' | 'name' | 'notice' | 'tag'>, asUser: boolean): string {
  const { fmt, conf } = o
  const who = asUser ? (b.via === 'session' ? [] : [via(b.via)]) : [`${fmt.bold(o.name ?? actorName(b.actor))} (${via(b.via)})`]
  return [...(o.tag ? [o.tag] : []), ...(o.notice ? [noticeText(o.notice, fmt)] : []), ...who, ...countsText(b, conf), spanText(b), activityLink(b, fmt)].join(' · ')
}

/** The rest of a burst's Slack post, as its first reply: highlights, pages, session / plan links. */
export const renderDetails = (b: Burst, o: SummaryOpts): string => detailLines(b, o, []).join('\n')

function detailLines(b: Burst, o: SummaryOpts, lead: string[]): string[] {
  const { fmt, conf } = o
  const lines: string[] = []
  const h = o.highlights
  if (h.largest) lines.push(`Largest assignment: ${fmt.code(h.largest.pattern)} (${fmtBytes(h.largest.bytes)}) → ${h.largest.owner ?? 'nobody'}`)
  if (h.owners && (h.owners.length > 1 || !h.largest)) lines.push(`Owners: ${h.owners.map(x => x ?? 'cleared').join(', ')}`)
  if (conf.view?.notify !== 'off') lines.push(...pageLines(b, fmt, o.topPages ?? 5))
  const links = [...lead, ...sessionLinks(b, fmt)]
  for (const p of h.plans ?? []) {
    const t = h.threads?.[p]
    links.push(fmt.link(`${b.origin}/staged?plan=${p}`, `plan ${p}`) + (t ? ` (${fmt.link(slackPermalink(t.channel, t.ts), 'thread')})` : ''))
  }
  if (links.length) lines.push(links.join(' · '))
  return lines
}

/** Who a signed-in burst's Slack post is sent as: the profile's name, else the email's local part. */
export const senderName = (actor: string, profileName: string | null | undefined): string => profileName?.trim() || actorName(actor)

/** A visited path, linked to that page on the burst's site (code-formatted when the burst has no origin). */
const stop = (fmt: Fmt, origin: string, [p, n]: [string, number]): string =>
  `${origin ? fmt.link(`${origin}${p}`, p) : fmt.code(p)}${n > 1 ? ` ×${n}` : ''}`

/** Where the burst went: up to `TRAIL_KEEP` stops, in order; past that, the most-viewed `top` paths, then the last
 *  `TRAIL_KEEP` stops. A burst from before trails were kept lists its most-viewed paths. */
export function pageLines(b: Pick<Burst, 'origin' | 'pages' | 'trail'>, fmt: Fmt, top: number): string[] {
  const hist = (n: number) => Object.entries(b.pages).slice(0, n).map(e => stop(fmt, b.origin, e)).join(', ')
  if (!b.trail.n) return Object.keys(b.pages).length ? [`Pages: ${hist(top)}`] : []
  const path = b.trail.last.map(e => stop(fmt, b.origin, e)).join(' → ')
  if (b.trail.n <= b.trail.last.length) return [`Pages: ${path}`]
  return [`Pages (${fmtN(b.trail.n)} stops): ${hist(top)}`, `Last ${b.trail.last.length}: ${path}`]
}

/** Sessions linked one by one (their sid's first 8 characters) up to this many; past it, the actor's session list. */
export const MAX_SESSION_LINKS = 3

/** `session 9109d590` links, each to its timeline. */
export function sessionLinks(b: Pick<Burst, 'origin' | 'actor' | 'sids'>, fmt: Fmt, max = MAX_SESSION_LINKS): string[] {
  if (!b.sids.length) return []
  if (b.sids.length > max) return [fmt.link(`${b.origin}/admin/sessions?u=${encodeURIComponent(b.actor)}`, `${b.sids.length} sessions`)]
  return b.sids.map(sid => fmt.link(sessionUrl(b.origin, sid), `session ${sid.slice(0, 8)}`))
}

/** A session's timeline, optionally filtered (`show=errors`). */
export const sessionUrl = (origin: string, sid: string, show?: string): string =>
  `${origin}/admin/sessions/${encodeURIComponent(sid)}${show ? `?show=${show}` : ''}`

/** Lines one reply (or Discord section) lists, before `+N more`. */
export const MAX_LINES = 30

/** A `line` kind's list: a header, then one line per distinct line (oldest first; repeats folded in as `×N`, from
 *  the first's time), cut at `max`. An event's `href` (an error's session) links its time. */
export function renderLines(kind: string, events: readonly (Pick<ServerEvent, 'ts' | 'line'> & { href?: string; route?: string })[], fmt: Fmt, max = MAX_LINES): string {
  const groups = new Map<string, { ts: number; href?: string; n: number; requests: boolean }>()
  for (const e of events) {
    const g = groups.get(e.line)
    if (g) { g.n++; g.requests &&= e.route === '/api/activity/render' }
    else groups.set(e.line, { ts: e.ts, href: e.href, n: 1, requests: e.route === '/api/activity/render' })
  }
  const all = [...groups]
  const out = [
    fmt.bold(countText(kind, events.length)),
    ...all.slice(0, max).map(([line, g]) => `• ${g.href ? fmt.link(g.href, hm(g.ts)) : hm(g.ts)} ${line}${g.n > 1 ? (kind === 'admin' ? ` (${fmtN(g.n)} ${g.requests ? 'requests' : 'actions'})` : ` ×${fmtN(g.n)}`) : ''}`),
  ]
  if (all.length > max) out.push(`+${fmtN(all.length - max)} more`)
  return out.join('\n')
}

// ---- service links (`grants.service`) ----
// The package's service-link activity (`@open-athena/auth/activity`, `serviceReasons`), so disky's posts read the same
// before it moves onto that feed: routine bursts post nothing; a notable one posts red, why first; the next clean one
// after a red posts green.

/** A service burst with at least this many errors (failed requests, uncaught or console errors) is notable. */
export const SERVICE_ERRORS = 3

/** A service burst's notice: red with why, or green once it's clean again. */
export interface Notice { color: 'red' | 'green'; reasons: string[] }

/** Why a service burst is notable (none: it's routine): at least `SERVICE_ERRORS` errors, any refused request (its
 *  `denied` lines, up to three of the distinct ones, say which), a client its earlier sessions didn't use. */
export function serviceReasons(counts: Record<string, number>, deniedLines: readonly string[], newClients: number, threshold = SERVICE_ERRORS): string[] {
  const reasons: string[] = []
  const errors = counts.error ?? 0
  if (errors >= threshold) reasons.push(`${errors} errors`)
  const denied = counts.denied ?? 0
  if (denied) {
    const why = [...new Set(deniedLines.filter(Boolean))].slice(0, 3)
    reasons.push(`${denied} refused ${denied === 1 ? 'request' : 'requests'}${why.length ? ` (${why.join('; ')})` : ''}`)
  }
  if (newClients) reasons.push(newClients === 1 ? 'a new client' : `${newClients} new clients`)
  return reasons
}

/** A notice's lead, before the burst's headline. */
export const noticeText = (n: Notice, fmt: Fmt): string => n.color === 'red' ? `🔴 ${fmt.esc(n.reasons.join('; '))}` : '🟢 clean again'

/** A user agent without its version numbers: the client fingerprint a service's sessions are compared by, so a
 *  browser or library update is the same client, another tool or platform is not. */
export const uaFamily = (ua: string): string => ua.replace(/\d+(?:[._]\d+)*/g, '#')

const SERVICE_SUFFIX = ' (service)'
/** A service link's sender name: what it is, and that it's no person. */
export const serviceName = (name: string): string => `${name}${SERVICE_SUFFIX}`
/** The name `serviceName` was given. */
export const plainName = (name: string): string => name.endsWith(SERVICE_SUFFIX) ? name.slice(0, -SERVICE_SUFFIX.length) : name

/** Discord's message limit. */
export const DISCORD_MAX = 2000

/** One Discord message: the summary, then each `line` kind's list, cut to fit (`+N more` and the activity link
 *  stay). */
export function renderDiscord(summary: string, sections: readonly string[], activityUrl: string, max = DISCORD_MAX): string {
  let out = summary
  const tail = `\n…more in [activity](<${activityUrl}>)`
  for (const s of sections) {
    const next = `${out}\n\n${s}`
    if (next.length > max) {
      const room = max - out.length - tail.length - 2
      const cut = room > 40 ? `\n\n${s.slice(0, s.lastIndexOf('\n', room) > 0 ? s.lastIndexOf('\n', room) : room)}` : ''
      return (out + cut + tail).slice(0, max)
    }
    out = next
  }
  return out
}
