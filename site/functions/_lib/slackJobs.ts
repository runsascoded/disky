/**
 * Slack jobs (specs/slack-in-workers.md): Slack work the site does in steps, each a request, over a D1 row
 * (`slack_jobs`, recipe `slack-jobs`). A job is a converge: its progress is what it has written (the digest's thread
 * state), so a step converges again from there, and the row holds only what a step needs to go on: a lease (one step
 * at a time), what the job mustn't repeat (`memo`), its Slack call count, when Slack said to come back (`retry_at`),
 * and a shadow run's report. Whoever started a job drives it, one `step` per request, until it's done: the scan job's
 * `dt-cloud digest-cfn`, or `/admin/slack`.
 *
 * A step stops at `SLACK_STEP_CALLS` Slack calls (default 40) or `STEP_WALL_MS` of wall time, whichever first, and
 * never sleeps out a `Retry-After` past `MAX_WAIT_MS`: it records `retry_at` and returns, and its driver comes back.
 * A message Slack refused over its image (`ImageRefused`) is sent again the same way, after each of `IMAGE_RETRY_MS`.
 */
import type { D1Database } from '@cloudflare/workers-types'
import { SlackApiError, SlackClient } from '@open-athena/thrds'
import { fallback, workspaceCustom } from '@disk-tree/pages-kit/emoji'
import {
  Converger, convergeConfig, type ConvergeConfig, desiredVariant, ImageRefused, type JobMemo, leaseKey, liveOf, priorMonth,
  type LinkMatch, type LinkSearch, type ShadowWrite, stateKey, SwitchRefused, threadStates, type ThreadState, unsupported,
} from './digestConverge.js'
import { dryRunText, formatSwitchPlan, rewritePlan } from './digestPlan.js'
import { DiscordBot, DiscordRateLimited, DiscordWebhook } from './discord.js'
import { type SnapshotStore, storeFor, type StoreEnv } from './digestStore.js'
import { postPayload } from './digestWire.js'
import { scanTriggers } from '../../src/digest/load.js'

export const TABLE = 'slack_jobs'
export const DEFAULT_STEP_CALLS = 40
export const STEP_WALL_MS = 20_000
export const MAX_WAIT_MS = 10_000
/** The waits before a message Slack refused over its image is sent again: three tries in all, then the job fails, since
 *  a malformed message is refused with the same code every time. */
export const IMAGE_RETRY_MS = [5_000, 20_000]
/** A step's lease: longer than a step can run, so a crashed step's job is taken again soon after. */
export const LEASE_MS = 60_000

export type JobState = 'pending' | 'running' | 'done' | 'failed'
export type JobKind = 'digest-converge' | 'digest-plan'

export interface SlackJob {
  id: string; kind: JobKind; key: string; args: string; state: JobState; shadow: number; memo: string; report: string | null
  lease_until: number; retry_at: number | null; calls: number; steps: number; error: string | null
  created_by: string; created_at: number; updated_at: number
}

export interface DigestArgs { month: string; current: boolean }

/** The job's id: its kind, its thread and when it was made. */
const newId = (kind: string, now: number): string => `${kind}-${new Date(now).toISOString().replace(/[-:.]/g, '').toLowerCase()}-${crypto.randomUUID().slice(0, 8)}`

/** The live job for ``key``, else a new one; a race for one key ends with both callers on the same row. */
export async function createOrJoin(db: D1Database, j: { kind: JobKind; key: string; args: unknown; shadow: boolean; by: string }, now = Date.now()): Promise<SlackJob> {
  const live = () => db.prepare(`SELECT * FROM ${TABLE} WHERE key = ? AND state IN ('pending', 'running')`).bind(j.key).first<SlackJob>()
  const have = await live()
  if (have) return have
  const id = newId(j.kind, now)
  try {
    await db.prepare(`INSERT INTO ${TABLE} (id, kind, key, args, state, shadow, created_by, created_at, updated_at) VALUES (?, ?, ?, ?, 'pending', ?, ?, ?, ?)`)
      .bind(id, j.kind, j.key, JSON.stringify(j.args), j.shadow ? 1 : 0, j.by, now, now).run()
  } catch (e) {
    if (!/UNIQUE/i.test(String((e as Error)?.message))) throw e
    const raced = await live()
    if (raced) return raced
    throw e
  }
  return (await db.prepare(`SELECT * FROM ${TABLE} WHERE id = ?`).bind(id).first<SlackJob>())!
}

export const getJob = (db: D1Database, id: string): Promise<SlackJob | null> => db.prepare(`SELECT * FROM ${TABLE} WHERE id = ?`).bind(id).first<SlackJob>()

export async function recentJobs(db: D1Database, limit = 50): Promise<SlackJob[]> {
  return (await db.prepare(`SELECT * FROM ${TABLE} ORDER BY updated_at DESC LIMIT ?`).bind(limit).all<SlackJob>()).results
}

/** The job, leased for one step; null when it's done, failed, leased by another step, or asked to wait. */
async function lease(db: D1Database, id: string, now: number): Promise<SlackJob | null> {
  return db.prepare(`UPDATE ${TABLE} SET state = 'running', lease_until = ?, steps = steps + 1, updated_at = ? WHERE id = ? AND state IN ('pending', 'running') AND lease_until < ? AND (retry_at IS NULL OR retry_at <= ?) RETURNING *`)
    .bind(now + LEASE_MS, now, id, now, now).first<SlackJob>()
}

interface StepEnd { state: JobState; memo: JobMemo; report?: unknown; calls: number; retryAt?: number | null; error?: string | null }

async function release(db: D1Database, id: string, e: StepEnd, now: number): Promise<SlackJob> {
  return (await db.prepare(`UPDATE ${TABLE} SET state = ?, memo = ?, report = COALESCE(?, report), calls = calls + ?, retry_at = ?, error = ?, lease_until = 0, updated_at = ? WHERE id = ? RETURNING *`)
    .bind(e.state, JSON.stringify(e.memo), e.report === undefined ? null : JSON.stringify(e.report), e.calls, e.retryAt ?? null, e.error ?? null, now, id).first<SlackJob>())!
}

/** A step's Slack budget: `beforeCall` counts each call and refuses the one past it (`OutOfBudget`), or past the wall. */
export class OutOfBudget extends Error {}
export class Budget {
  calls = 0
  constructor(readonly max: number, readonly until: number, readonly now: () => number = Date.now) {}
  check = (): void => {
    if (this.calls >= this.max) throw new OutOfBudget(`step budget: ${this.max} Slack calls`)
    if (this.now() >= this.until) throw new OutOfBudget(`step budget: ${STEP_WALL_MS / 1000} s`)
    this.calls += 1
  }
}

export interface DigestJobEnv extends StoreEnv {
  DB?: D1Database
  SLACK_BOT_TOKEN?: string
  /** The digest bot's token, when the stack's `SLACK_BOT_TOKEN` is unset (a dev stack: activity posts read that one, and
   *  must stay off there); a shadow only reads with it. */
  SLACK_DIGEST_TOKEN?: string
  SLACK_DIGEST_CHANNEL?: string
  /** A user token with `search:read` (a bot token can't search): a switch's dry run looks up the links to each reply
   *  it would delete with it. Unset: its plan says the links weren't checked. */
  SLACK_SEARCH_TOKEN?: string
  /** The Discord twin's webhook URL (a secret: it embeds the webhook's token) and the bot that opens its threads and
   *  owns the app emoji; both needed where `DIGEST_CONFIG` asks for the twin (`discord`). */
  DIGEST_DISCORD_WEBHOOK?: string
  DISCORD_BOT_TOKEN?: string
  DIGEST_CONFIG?: string
  /** `"1"`: converges write; `"shadow"`: a converge records the writes it would make, and audits the thread against
   *  what it would render (the dev stack's mode: it never writes the prod thread). Unset: no Worker converge. */
  DIGEST_CFN?: string
  SLACK_STEP_CALLS?: string
}

/** The Slack methods a shadow may call: reads only. */
export const SHADOW_READS = new Set(['emoji.list', 'chat.getPermalink', 'conversations.replies', 'conversations.history', 'auth.test'])

export const cfnMode = (env: DigestJobEnv): 'live' | 'shadow' | null =>
  env.DIGEST_CFN === '1' ? 'live' : env.DIGEST_CFN === 'shadow' ? 'shadow' : null

/** The current UTC month. */
export const thisMonth = (now = Date.now()): string => new Date(now).toISOString().slice(0, 7)

/** The digest converge job for ``month`` (default the current one: the scheduled run's), created or joined. */
export async function digestJob(env: DigestJobEnv, by: string, month?: string, now = Date.now()): Promise<SlackJob> {
  const mode = cfnMode(env)
  if (!mode) throw new Error('DIGEST_CFN is unset: no Worker converge on this deployment')
  const channel = env.SLACK_DIGEST_CHANNEL
  if (!channel) throw new Error('SLACK_DIGEST_CHANNEL is unset')
  const m = month ?? thisMonth(now)
  const args: DigestArgs = { month: m, current: m === thisMonth(now) }
  return createOrJoin(env.DB!, { kind: 'digest-converge', key: `${mode === 'shadow' ? 'shadow:' : ''}digest:${channel}/${m}`, args, shadow: mode === 'shadow', by }, now)
}

/** What a digest step reads from outside: the plot's renderer, the time. */
export interface DigestStepDeps {
  plot(req: Record<string, unknown>): Promise<string | null>
  now(): number
  log?(msg: string): void
}

/** One step of job ``id``: leased, run, released. Returns the job after it (unchanged when it couldn't be leased). */
export async function step(env: DigestJobEnv, id: string, deps: DigestStepDeps): Promise<SlackJob | null> {
  const db = env.DB!
  const t0 = deps.now()
  const job = await lease(db, id, t0)
  if (!job) return getJob(db, id)
  const memo = JSON.parse(job.memo || '{}') as JobMemo
  const budget = new Budget(Number(env.SLACK_STEP_CALLS) || DEFAULT_STEP_CALLS, t0 + STEP_WALL_MS, deps.now)
  try {
    const report = job.kind === 'digest-plan' ? await planStep(env, job, budget, deps) : await digestStep(env, job, memo, budget, deps)
    return release(db, id, { state: 'done', memo, report, calls: budget.calls }, deps.now())
  } catch (e) {
    if (e instanceof OutOfBudget) return release(db, id, { state: 'running', memo, calls: budget.calls, error: e.message }, deps.now())
    if (e instanceof SlackApiError && e.code === 'ratelimited') {
      const wait = (e.retryAfterS ?? 30) * 1000
      return release(db, id, { state: 'running', memo, calls: budget.calls, retryAt: deps.now() + wait, error: `Slack rate limit: back in ${wait / 1000} s` }, deps.now())
    }
    if (e instanceof DiscordRateLimited) return release(db, id, { state: 'running', memo, calls: budget.calls, retryAt: deps.now() + e.retryAfterS * 1000, error: e.message }, deps.now())
    if (e instanceof ImageRefused) {
      const n = memo.image_refused = (memo.image_refused ?? 0) + 1
      const wait = IMAGE_RETRY_MS[n - 1]
      const said = `${e.message} (refused ${n} of ${IMAGE_RETRY_MS.length + 1} tries)`
      return release(db, id, wait === undefined ? { state: 'failed', memo, calls: budget.calls, error: said }
        : { state: 'running', memo, calls: budget.calls, retryAt: deps.now() + wait, error: `${said}: sent again in ${wait / 1000} s` }, deps.now())
    }
    if (e instanceof Busy) return release(db, id, { state: 'running', memo, calls: budget.calls, retryAt: deps.now() + 60_000, error: e.message }, deps.now())
    return release(db, id, { state: 'failed', memo, calls: budget.calls, error: e instanceof Error ? e.message : String(e) }, deps.now())
  }
}

// ---- a re-apply's dry run (`/api/digest-reapply`, `dt-cloud digest -n [-o | -y A..B] [-j]`) ------------------------

/** A dry run's request (`digest-reapply.ts` `ReapplyReq` less `dry_run`): its month and channel, `target` (`thread`,
 *  `op`, a day or `A..B`), candidate settings (`params`, `quota_marks`; null: the live ones) and style (`variant`). */
export interface PlanArgs { month: string; channel: string; target: string; params: string | null; quota_marks: string | null; variant: string | null }

/** A re-apply's dry run as a Slack job: its own each time (a dry run reads, so it never waits on a thread's converge). */
export async function planJob(env: DigestJobEnv, by: string, args: PlanArgs, now = Date.now()): Promise<SlackJob> {
  if (cfnMode(env) !== 'live') throw new Error('a dry run runs in the site only where it converges the digest (DIGEST_CFN = "1")')
  return createOrJoin(env.DB!, { kind: 'digest-plan', key: `plan:${args.channel}/${args.month}/${crypto.randomUUID().slice(0, 8)}`, args, shadow: false, by }, now)
}

/** `search.messages` under ``token`` (`digest_switch.link_search`), each call counted in the step's budget. */
function linkSearch(token: string, budget: Budget): LinkSearch {
  const c = new SlackClient({ token, channel: '', maxRetryWaitMs: MAX_WAIT_MS, beforeCall: (method: string) => { if (method !== 'search.messages') throw new Error(`dry run: refused Slack ${method}`); budget.check() } })
  return async query => ((await c.api('search.messages', { query, count: 20 }, { get: true }))['messages'] as { matches?: LinkMatch[] } | undefined)?.matches ?? []
}

/** Every UTC date of `A..B` (inclusive), or the one of `A` (`digest.day_range`). */
export function dayRange(spec: string): string[] {
  const [a, b = a] = spec.split('..')
  const out: string[] = []
  for (let t = Date.parse(`${a}T00:00:00Z`); t <= Date.parse(`${b}T00:00:00Z`); t += 86_400_000) out.push(new Date(t).toISOString().slice(0, 10))
  return out
}

// ---- the thread lease, as the job's (`digest_switch.thread_lease` → `append_runner.CoordinatorLease`) --------------

export class Busy extends Error {}
const LEASE_TTL_S = 900

interface LeaseRecord { owner: string; holder: string; at: string; since: string | null; ttl_s: number; region?: string }

/** Take ``month``'s thread lease (the record the job's `coordinator_lease` keeps), so a Worker's converge and a job's
 *  never run on one thread at once. Returns its release; throws `Busy` while another holds it. A stale record (past its
 *  `ttl_s`) is taken over; a release leaves a stale record behind (R2 can't delete conditionally), which the next taker,
 *  the job's included, takes over at once. */
export async function threadLease(store: SnapshotStore, key: string, holder: string, now: () => number): Promise<() => Promise<void>> {
  const owner = crypto.randomUUID().replaceAll('-', '')
  const at = () => new Date(now()).toISOString()
  const since = at()
  const record = (): LeaseRecord => ({ owner, holder, at: at(), since, ttl_s: LEASE_TTL_S })
  let version: string | null = null
  for (let i = 0; i < 3 && version === null; i++) {
    version = await store.putJson(key, record(), null)
    if (version !== null) break
    const cur = await store.getJson<LeaseRecord>(key)
    if (!cur) continue
    const age = (now() - Date.parse(cur.value.at)) / 1000
    if (age <= (cur.value.ttl_s ?? LEASE_TTL_S)) throw new Busy(`the thread lease is held by ${cur.value.holder ?? cur.value.owner} (since ${cur.value.since ?? cur.value.at})`)
    version = await store.putJson(key, record(), cur.version)
  }
  if (version === null) throw new Busy('the thread lease changed hands while being taken')
  const held = version
  return async () => {
    await store.putJson(key, { ...record(), at: new Date(0).toISOString(), ttl_s: 0 }, held)
  }
}

// ---- the digest step -------------------------------------------------------------------------------------------------

interface ThreadRow { variant: string; deletes: string; edits: string | null; reorder: string | null }

async function digestStep(env: DigestJobEnv, job: SlackJob, memo: JobMemo, budget: Budget, deps: DigestStepDeps): Promise<unknown> {
  const c = convergeConfig(env.DIGEST_CONFIG)
  const missing = unsupported(c)
  if (missing.length) throw new Error(`a Worker doesn't converge this digest yet: it uses ${missing.join(', ')}`)
  const token = env.SLACK_DIGEST_TOKEN ?? env.SLACK_BOT_TOKEN
  if (!token || !env.SLACK_DIGEST_CHANNEL || !env.DB) throw new Error('needs SLACK_DIGEST_TOKEN (or SLACK_BOT_TOKEN), SLACK_DIGEST_CHANNEL and DB')
  const db = env.DB
  const channel = env.SLACK_DIGEST_CHANNEL
  const { month, current } = JSON.parse(job.args) as DigestArgs
  const shadow = job.shadow ? { writes: [] as ShadowWrite[], states: new Map<string, ThreadState>() } : undefined
  const store = storeFor(env, c.root)
  // A shadow's client refuses every write, whatever asks (its converge records writes instead of making them).
  const beforeCall = shadow
    ? (method: string) => { if (!SHADOW_READS.has(method)) throw new Error(`shadow: refused Slack ${method}`); budget.check() }
    : budget.check
  const slack = new SlackClient({ token, channel, maxRetryWaitMs: MAX_WAIT_MS, beforeCall })
  const log = deps.log ?? ((m: string) => console.log(m))

  // A shadow takes a lease of its own beside the thread's (never the thread's: the job's converge holds that), so the
  // store's compare-and-swap is exercised live, and checks that a create-only write over it is refused.
  const lease = shadow ? leaseKey(c, channel, month).replace(/\.lease\.json$/, '.shadow-lease.json') : leaseKey(c, channel, month)
  const release = await threadLease(store, lease, `site:${job.id}`, deps.now)
  const createOnly = shadow ? (await store.putJson(lease, { probe: job.id }, null)) === null : null
  try {
    const settings = await db.prepare('SELECT params, quota_marks, variant FROM digest_settings WHERE template = ?').bind(c.template)
      .first<{ params: string; quota_marks: string; variant: string | null }>().catch(() => null)
    const row = await db.prepare('SELECT variant, deletes, edits, reorder FROM digest_threads WHERE channel = ? AND month = ?').bind(channel, month)
      .first<ThreadRow>().catch(() => null)
    const runs = (await db.prepare("SELECT scan, trigger, started_ts FROM scan_runs WHERE store = 'primary' AND kind = 'scan'").all<{ scan: string; trigger: string | null; started_ts: number | null }>()).results
    const have = await workspaceCustom(slack, 'digest')
    const convDeps = {
      store, slack, channel, have, settings, triggers: scanTriggers(runs), shadow, log, now: () => new Date(deps.now()),
      plot: shadow ? async () => `${c.cfg.site_url}/a/shadow.png` : deps.plot,
    }
    const conv = new Converger(c, { ...convDeps, memo })

    // The month before (`close_previous`): a thread still holding a provisional reply or a quota alert is converged
    // first, closed now, which deletes the one and resolves the other.
    const prev = await threadStates(store, c, channel, priorMonth(month))
    const prevLive = liveOf(prev)
    const ps = prevLive ? prev.get(prevLive)!.value : null
    const lingering = ps && Object.keys(ps.provisional ?? {}).length ? 'provisional reply' : ps?.alert ? 'quota alert' : null
    if (lingering && prevLive && !memo.prev_closed) {
      log(`digest: ${priorMonth(month)} still has a ${lingering} — closing it first`)
      await new Converger(c, { ...convDeps, memo: {} }).converge(priorMonth(month), prevLive, false)
      memo.prev_closed = true
    }

    const live = liveOf(await threadStates(store, c, channel, month))
    const desired = desiredVariant(row, live, settings?.variant ?? null, c.variant)
    const list = (v: string | null | undefined): string[] => (v ? (JSON.parse(v) as string[]) : [])
    const switchRow = row ? { variant: row.variant, deletes: list(row.deletes), edits: list(row.edits), reorder: list(row.reorder) } : null
    const st = await conv.convergeThread(month, desired, switchRow, current)
    // the Discord twin (`platforms: [slack, discord]`), after the Slack thread
    if (c.discord) {
      if (!env.DIGEST_DISCORD_WEBHOOK || !env.DISCORD_BOT_TOKEN) throw new Error('DIGEST_CONFIG asks for the Discord twin: needs DIGEST_DISCORD_WEBHOOK and DISCORD_BOT_TOKEN')
      const o = { beforeCall: (label: string) => { if (shadow && !/^GET /.test(label)) throw new Error(`shadow: refused Discord ${label}`); budget.check() }, maxRetryWaitMs: MAX_WAIT_MS }
      await conv.convergeDiscord(month, { hook: new DiscordWebhook(env.DIGEST_DISCORD_WEBHOOK, o), bot: new DiscordBot(env.DISCORD_BOT_TOKEN, o) })
    }
    if (!shadow) return { month, variant: desired, op_ts: st?.value.op_ts ?? null }
    return { month, variant: desired, create_only_refused: createOnly, writes: shadow.writes.map(summarize), audit: await audit(conv, c, slack, channel, month, desired, store) }
  } finally {
    await release()
  }
}

/** One step of a dry run: everything it does is reads (its client refuses any other call), so a step cut short is
 *  simply run again. The OP or days (`target`): the messages' new bodies under the request's settings and style, and
 *  their thrds rewrite plan (`report.plan`, which `/api/digest-reapply/<job>/{plan,check,apply}` reviews and applies).
 *  The whole thread: the converge run as a shadow, the writes it would make; naming a style other than the thread's
 *  live one, a switch's preview: its plan (`report.switch`, `digest_switch.switch_plan`), which `PUT
 *  /api/digest-threads` stores with the admin's switch. `report.output`: the CLI's dry-run text. */
async function planStep(env: DigestJobEnv, job: SlackJob, budget: Budget, deps: DigestStepDeps): Promise<unknown> {
  const c = convergeConfig(env.DIGEST_CONFIG)
  const missing = unsupported(c)
  if (missing.length) throw new Error(`a Worker doesn't render this digest yet: it uses ${missing.join(', ')}`)
  const token = env.SLACK_DIGEST_TOKEN ?? env.SLACK_BOT_TOKEN
  if (!token || !env.DB) throw new Error('needs SLACK_DIGEST_TOKEN (or SLACK_BOT_TOKEN) and DB')
  const db = env.DB
  const a = JSON.parse(job.args) as PlanArgs
  const store = storeFor(env, c.root)
  const beforeCall = (method: string) => { if (!SHADOW_READS.has(method)) throw new Error(`dry run: refused Slack ${method}`); budget.check() }
  const slack = new SlackClient({ token, channel: a.channel, maxRetryWaitMs: MAX_WAIT_MS, beforeCall })
  const log = deps.log ?? ((m: string) => console.log(m))
  const live = await db.prepare('SELECT params, quota_marks, variant FROM digest_settings WHERE template = ?').bind(c.template)
    .first<{ params: string; quota_marks: string; variant: string | null }>().catch(() => null)
  const settings = { params: a.params ?? live?.params ?? c.params, quota_marks: a.quota_marks ?? live?.quota_marks ?? c.reply.quota_marks, variant: live?.variant ?? null }
  const row = await db.prepare('SELECT variant, deletes, edits, reorder FROM digest_threads WHERE channel = ? AND month = ?').bind(a.channel, a.month)
    .first<ThreadRow>().catch(() => null)
  const runs = (await db.prepare("SELECT scan, trigger, started_ts FROM scan_runs WHERE store = 'primary' AND kind = 'scan'").all<{ scan: string; trigger: string | null; started_ts: number | null }>()).results
  const have = await workspaceCustom(slack, 'digest')
  const threadLive = liveOf(await threadStates(store, c, a.channel, a.month))
  const desired = desiredVariant(row, threadLive, settings.variant, c.variant)
  const shadow = a.target === 'thread' ? { writes: [] as ShadowWrite[], states: new Map<string, ThreadState>() } : undefined
  const conv = new Converger(c, {
    store, slack, channel: a.channel, have, settings, triggers: scanTriggers(runs), memo: {}, shadow, log, now: () => new Date(deps.now()), plot: deps.plot,
  })
  if (shadow && a.variant && threadLive && a.variant !== threadLive) {
    // a switch's preview: its plan, which `PUT /api/digest-threads` stores with the admin's switch
    const search: LinkSearch | null = env.SLACK_SEARCH_TOKEN ? linkSearch(env.SLACK_SEARCH_TOKEN, budget) : null
    const plan = await conv.switchPlan(a.month, threadLive, a.variant, search)
    return { month: a.month, channel: a.channel, variant: a.variant, target: a.target, output: formatSwitchPlan(plan), switch: plan }
  }
  if (shadow) {
    const variant = a.variant ?? desired
    const list = (v: string | null | undefined): string[] => (v ? (JSON.parse(v) as string[]) : [])
    const switchRow = row ? { variant: row.variant, deletes: list(row.deletes), edits: list(row.edits), reorder: list(row.reorder) } : null
    let held: string | null = null
    try {
      await conv.convergeThread(a.month, variant, switchRow, a.month === thisMonth(deps.now()))
    } catch (e) {
      if (!(e instanceof SwitchRefused)) throw e
      held = e.message
    }
    const writes = shadow.writes.map(summarize)
    const output = [
      `digest ${a.month} in ${a.channel} (${variant}): ${writes.length} write(s) a converge would make; dry-run, nothing written`,
      ...writes.flatMap(w => [`  ${w['method']}${w['ts'] ? ` ts=${w['ts']}` : ''}`, ...String(w['text'] ?? '').split('\n').filter(Boolean).map(l => `    ${l}`)]),
      ...(held ? [`switch held: ${held}`] : []),
      ...(a.variant ? [`switch plan: none, ${a.month}'s thread is ${threadLive ? `already ${threadLive}` : 'not posted yet'}; nothing written`] : []),
    ].join('\n')
    return { month: a.month, channel: a.channel, variant, target: a.target, output, writes }
  }
  // re-applying edits the thread's messages as they are: the live style's, unless the request names another
  const variant = a.variant ?? threadLive ?? desired
  const op = a.target === 'op'
  const changes = await conv.selected(a.month, variant, op, op ? [] : dayRange(a.target))
  const plan = await rewritePlan(slack, a.channel, changes, have)
  return { month: a.month, channel: a.channel, variant, target: a.target, output: dryRunText(a.month, a.channel, variant, changes, plan), plan }
}

/** Slack's stored text unescaped (it keeps `&`, `<` and `>` as entities outside its own link syntax). */
const unescape = (t: string | undefined): string | undefined => t?.replaceAll('&lt;', '<').replaceAll('&gt;', '>').replaceAll('&amp;', '&')

/** A shadow write, short: its method, the message it touches, its text. */
function summarize(w: ShadowWrite): Record<string, unknown> {
  const b = w.body
  return { method: w.method, ts: b['ts'] ?? b['thread_ts'] ?? null, text: typeof b['text'] === 'string' ? (b['text'] as string).slice(0, 400) : undefined }
}

/** An audited message: `same` (exactly as rendered), `slugs` (the same but for its `?d=` links' slug forms: a scan's
 *  shortest unambiguous slug shortens as its day and hour close, so a reply posted earlier carries a longer form than a
 *  render now; the job never edits a `sender` reply), or `differs`. */
export interface AuditLine { what: string; ts: string; same: 'same' | 'slugs' | 'differs'; live?: string; want?: string }

interface LiveMessage { ts: string; text?: string; blocks?: { type: string; text?: { text?: string } }[] }

/** A message's body as Slack shows it: its `section` blocks' text, paragraphs apart (a block message's flat `text` is
 *  only its notification fallback, which Slack stores with its newlines flattened), else its text; entities unescaped. */
const shown = (m: { text?: unknown; blocks?: unknown }): string => {
  const sections = ((m.blocks ?? []) as { type: string; text?: { text?: string } }[]).filter(b => b.type === 'section').map(b => b.text?.text ?? '')
  return unescape(sections.length ? sections.join('\n\n') : (m.text as string | undefined) ?? '') ?? ''
}

/** ``s`` with each `?d=` slug cut to its day (`YYMMDD`), its look-back span kept. */
export const daySlugs = (s: string): string => s.replace(/\?d=(\d{6})\d*/g, '?d=$1')

/** The shadow's audit: each message the thread's state names (the OP, each reply) as Slack shows it, against what this
 *  converge renders for it, as the job's thrds would send it (`postPayload`, the workspace's emoji fallback applied).
 *  An image block isn't compared: the job's plot is hosted elsewhere. */
async function audit(conv: Converger, c: ConvergeConfig, slack: SlackClient, channel: string, month: string, variant: string, store: SnapshotStore): Promise<AuditLine[]> {
  const st = (await store.getJson<ThreadState>(stateKey(c, channel, variant, month)))?.value
  if (!st?.op_ts) return []
  const thread: Record<string, LiveMessage> = {}
  let cursor: string | undefined
  do {
    const r = await slack.api('conversations.replies', { channel, ts: st.op_ts, limit: 200, ...(cursor ? { cursor } : {}) }, { get: true })
    for (const m of (r['messages'] ?? []) as LiveMessage[]) thread[m.ts] = m
    cursor = (r['response_metadata'] as { next_cursor?: string } | undefined)?.next_cursor || undefined
  } while (cursor)
  const rendered = conv.rendered
  const out: AuditLine[] = []
  const line = (what: string, ts: string, body: string | undefined) => {
    if (body === undefined) return
    const want = shown(postPayload(channel, fallback(body, conv.d.have), { bust: '0' }))
    const live = thread[ts] ? shown(thread[ts]) : undefined
    const same = live === want ? 'same' : live !== undefined && daySlugs(live) === daySlugs(want) ? 'slugs' : 'differs'
    out.push(same === 'differs' ? { what, ts, same, live: live?.slice(0, 600), want: want.slice(0, 600) } : { what, ts, same })
  }
  line('op', st.op_ts, rendered.op)
  for (const [key, p] of Object.entries(st.posted ?? {})) line(key, typeof p === 'string' ? p : p.ts, rendered.replies[key])
  return out
}

/** A job as a route answers it: its row, `args` / `memo` / `report` parsed, `done` once it can't go on. */
export function jobView(j: SlackJob): Record<string, unknown> {
  return {
    id: j.id, kind: j.kind, key: j.key, args: JSON.parse(j.args), state: j.state, shadow: !!j.shadow, done: j.state === 'done' || j.state === 'failed',
    report: j.report ? JSON.parse(j.report) : null, retry_at: j.retry_at, calls: j.calls, steps: j.steps, error: j.error,
    created_by: j.created_by, created_at: j.created_at, updated_at: j.updated_at,
  }
}
