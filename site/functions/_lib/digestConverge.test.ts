/** The Workers digest converge (specs/slack-in-workers.md): a month's thread posted, then converged again as scans land,
 * resumed after a step's budget runs out, and run as a shadow, over an in-memory store and a fake Slack. */
import { afterEach, describe, expect, it, vi } from 'vitest'
import type { R2Bucket } from '@cloudflare/workers-types'
import type { SlackClient } from '@open-athena/thrds'
import { Converger, type ConvergeConfig, type ConvergeDeps, dataBase, leaseKey, relinkDesired, relinkText, resolvedAlert, stateKey, type ThreadState, unsupported } from './digestConverge'
import { SLACK_SECTION_LIMIT, toSlack } from './digestWire'
import { alertBody, provisionalReply } from '../../src/digest/index'
import type { SnapshotStore } from './digestStore'
import type { QuotaRows, QuotaScan } from '../../src/digest/quota'
import type { CostRows } from '../../src/digest/cost'
import { Budget, daySlugs, digestJob, OutOfBudget, step } from './slackJobs'
import { sqliteD1 } from './testD1'

/** r2's converge config (`dt-cloud digest-config -T quota -C job/digest.yml`), its buckets cut to two. */
const CFG: ConvergeConfig = {
  version: 1, template: 'quota',
  cfg: {
    template: 'quota', title: 'Open Athena R2', site_url: 'https://r2.oa.dev', host: 'r2.oa.dev', unit: { name: 'TB', bytes: 1e12, short: 'T' },
    primary: 'marin-na', buckets: { 'marin-na': { label: 'marin-na', path: null, zone: null, quotas: [] }, 'marin-discord': { label: 'marin-discord', path: null, zone: null, quotas: [] } },
    prices: {}, icons_base: 'https://oa-r2-usage-icons.pages.dev',
  },
  params: '',
  reply: { quota_marks: 'warning', total_headline: false, reply_hour: 0, provisional: false, alert_pct: null, op_sender: { icon_url: 'https://oa-r2-usage-icons.pages.dev/mark.png' }, avatar_rev: 4 },
  root: 'r2://oa-r2-usage-index/snapshots/r2', state: 'digest/r2/{channel}/{variant}', preview: null, variant: 'weekly',
  variants: ['sender', 'body', 'weekly'], edited_variants: ['body', 'weekly'], track_scan: true, pin: true, split_reply: false, discord: false,
  title: 'Open Athena R2', op_sender: { icon_url: 'https://oa-r2-usage-icons.pages.dev/mark.png' },
}

/** A store in memory: versions count writes; a write at a stale version is refused. */
function memStore(): SnapshotStore & { objects: Map<string, { value: unknown; version: string }> } {
  const objects = new Map<string, { value: unknown; version: string }>()
  let n = 0
  return {
    where: 'r2://oa-r2-usage-index', objects,
    list: async prefix => [...objects.keys()].filter(k => k.startsWith(prefix)),
    getText: async key => (objects.has(key) ? JSON.stringify(objects.get(key)!.value) : null),
    getJson: async <T,>(key: string) => (objects.has(key) ? { value: structuredClone(objects.get(key)!.value) as T, version: objects.get(key)!.version } : null),
    putJson: async (key, value, ifVersion) => {
      if ((objects.get(key)?.version ?? null) !== ifVersion) return null
      const version = `v${++n}`
      objects.set(key, { value: structuredClone(value), version })
      return version
    },
  }
}

interface Call { method: string; body: Record<string, unknown> }

/** Slack: posts get sequential ts (after ``first``: a later run's client continues the thread's); every call is recorded; `budget` counts them as a step's client would. */
function fakeSlack(budget?: Budget, first = 0): SlackClient & { calls: Call[] } {
  let n = first
  const calls: Call[] = []
  return {
    calls,
    api: async (method: string, body: Record<string, unknown> = {}) => {
      budget?.check()
      calls.push({ method, body })
      if (method === 'chat.postMessage') return { ok: true, ts: `100.${String(++n).padStart(6, '0')}` }
      if (method === 'chat.getPermalink') return { ok: true, permalink: `https://slack.example.org/archives/C1/p${String(body['message_ts']).replace('.', '')}` }
      return { ok: true }
    },
  } as unknown as SlackClient & { calls: Call[] }
}

const scan = (id: string, tb: number): QuotaScan => ({ scan: id, slug: null, tb, extra: { 'marin-discord': 1.1 }, classes: null, objs: 1000 })
/** December's first days, a scan a day at 07Z, after November's last. */
const rows = (days: number): QuotaRows => ({
  template: 'quota', closed: false, pre: [],
  lead: [scan('2026-11-30T0702', 280)],
  rows: Array.from({ length: days }, (_, i) => scan(`2026-12-0${i + 1}T0702`, 280 + 0.4 * (i + 1))),
})

function deps(store: SnapshotStore, slack: SlackClient, over: Partial<ConvergeDeps> = {}): ConvergeDeps {
  return {
    store, slack, channel: 'C1', have: null, settings: null, triggers: {}, memo: {}, log: () => {},
    plot: async () => 'https://r2.oa.dev/a/ab.png', now: () => new Date('2026-12-03T08:00:00Z'), ...over,
  }
}

const KEY = stateKey(CFG, 'C1', 'weekly', '2026-12')
/** The calls that write: not the reads (permalinks, a thread's replies). */
const writes = (calls: Call[]) => calls.filter(c => c.method !== 'chat.getPermalink' && c.method !== 'conversations.replies').map(c => [c.method, c.body['ts'] ?? c.body['thread_ts'] ?? null, c.body['username'] ?? null])

describe('the Workers digest converge', () => {
  it('keys state and the lease as the job does', () => {
    expect([KEY, leaseKey(CFG, 'C1', '2026-12'), stateKey({ ...CFG, root: 'gs://d/snapshots/cw' }, 'C1', 'body', '2026-12'), dataBase('gs://d/x/snapshots/cw')])
      .toEqual(['digest/r2/C1/weekly/2026-12.json', 'digest/r2/C1/2026-12.lease.json', 'digest/r2/C1/body/2026-12.json', 'x'])
  })

  it('names what it can\'t converge yet, so the job refuses the config rather than drop it', () => {
    expect([unsupported(CFG), unsupported({ ...CFG, backlinks: true }), unsupported({ ...CFG, split_reply: true, backlinks: true })])
      .toEqual([[], ['backlinks'], ['the split reply', 'backlinks']])
  })

  it('converges a cost month: the OP, then a reply a day under its size headline, keyed by its day', async () => {
    const C: ConvergeConfig = {
      ...CFG, template: 'cost', variant: 'sender', variants: ['sender', 'weekly'], edited_variants: ['weekly'], track_scan: false,
      cfg: { ...CFG.cfg, template: 'cost', title: 'GCS usage', prices: { 1: 0.02, 2: 0.01, 3: 0.004, 4: 0.0012 } },
    }
    const day = (date: string, prev: string, tb: number, dtb: number) =>
      ({ date, slug: null, tb, cost: Math.round(tb * 20.48), dtb, dcost: 20, std: tb, near: 0, cold: 0, arch: 0, prev })
    const month: CostRows = { template: 'cost', pre: [], rows: [day('2026-12-01T0702', '2026-11-30T0702', 1000, 1), day('2026-12-02T0702', '2026-12-01T0702', 1002, 2)] }
    const store = memStore()
    const slack = fakeSlack()
    await new Converger(C, deps(store, slack)).converge('2026-12', 'sender', false, month)
    expect(writes(slack.calls)).toEqual([
      ['chat.postMessage', null, 'Open Athena R2 — December 2026'],
      ['chat.postMessage', '100.000001', '12/1 — 1,000 TiB (+1.0, 0.1%)'],
      ['chat.postMessage', '100.000001', '12/2 — 1,002 TiB (+2.0, 0.2%)'],
    ])
    expect(store.objects.get(stateKey(C, 'C1', 'sender', '2026-12'))!.value).toEqual({
      variant: 'sender', op_ts: '100.000001', posted: { '2026-12-01': '100.000002', '2026-12-02': '100.000003' },
    })
  })

  it('mirrors a month to Discord: the OP with its plot, a thread off it, each day reply posted once', async () => {
    const C: ConvergeConfig = {
      ...CFG, template: 'cost', variant: 'sender', variants: ['sender', 'weekly'], edited_variants: ['weekly'], track_scan: false,
      discord: true, discord_state: 'digest/discord/{webhook}', cfg: { ...CFG.cfg, template: 'cost', prices: { 1: 0.02 } },
    }
    const day = (date: string, prev: string, tb: number, dtb: number) =>
      ({ date, slug: null, tb, cost: Math.round(tb * 20.48), dtb, dcost: 20, std: tb, near: 0, cold: 0, arch: 0, prev })
    const d1 = day('2026-12-01T0702', '2026-11-30T0702', 1000, 1), d2 = day('2026-12-02T0702', '2026-12-01T0702', 1002, 2), d3 = day('2026-12-03T0702', '2026-12-02T0702', 1003, 1)
    const calls: unknown[][] = []
    let n = 0
    const hook = {
      info: async () => ({ id: '42', channel_id: 'C9' }),
      post: async (_: string, o: { threadId?: string; username?: string; file?: { name: string } }) => { calls.push(['post', o.threadId ?? null, o.username ?? null, o.file?.name ?? null]); return `m${++n}` },
      edit: async (id: string, _: string, o: { file?: { name: string } }) => { calls.push(['edit', id, o.file?.name ?? null]) },
    }
    const bot = { createThread: async (ch: string, id: string, name: string) => { calls.push(['thread', ch, id, name]); return 'T1' }, appEmojis: async () => ({}) }
    const discord = { hook, bot } as unknown as Parameters<Converger['convergeDiscord']>[1]
    const store = memStore()
    const dep = () => deps(store, fakeSlack(), { fetchBytes: async () => new Uint8Array(5) })
    await new Converger(C, dep()).convergeDiscord('2026-12', discord, { template: 'cost', pre: [], rows: [d1, d2] })
    expect(calls).toEqual([
      ['post', null, 'Open Athena R2 — December 2026', 'digest-2026-12.png'],
      ['thread', 'C9', 'm1', 'Open Athena R2 — December 2026'],
      ['post', 'T1', '12/1 — 1,000 TiB (+1.0, 0.1%)', null],
      ['post', 'T1', '12/2 — 1,002 TiB (+2.0, 0.2%)', null],
    ])
    expect(store.objects.get('digest/discord/42/2026-12.json')!.value).toEqual({ op_id: 'm1', thread_id: 'T1', posted: { '2026-12-01': 'm2', '2026-12-02': 'm3' } })
    // the next day: the OP edited with its new plot, only the new day posted
    calls.length = 0
    await new Converger(C, dep()).convergeDiscord('2026-12', discord, { template: 'cost', pre: [], rows: [d1, d2, d3] })
    expect(calls).toEqual([['edit', 'm1', 'digest-2026-12.png'], ['post', 'T1', '12/3 — 1,003 TiB (+1.0, 0.1%)', null]])
  })

  it('posts the OP and a weekly reply, then edits only what a new scan changes', async () => {
    const store = memStore()
    let slack = fakeSlack()
    await new Converger(CFG, deps(store, slack)).converge('2026-12', 'weekly', false, rows(2))
    expect(writes(slack.calls)).toEqual([
      ['chat.postMessage', null, 'Open Athena R2 — December 2026'],
      ['chat.postMessage', '100.000001', 'wk of 11/30'],
    ])
    expect(store.objects.get(KEY)!.value).toEqual({
      variant: 'weekly', op_ts: '100.000001', posted: { 'wk-2026-11-30': { ts: '100.000002', scan: '2026-12-02T0702' } },
    })
    // the same scans again: the OP is edited (its window moves), the reply isn't
    slack = fakeSlack()
    await new Converger(CFG, deps(store, slack)).converge('2026-12', 'weekly', false, rows(2))
    expect(writes(slack.calls)).toEqual([['chat.update', '100.000001', null]])
    // a third day lands: the week's reply is edited to it
    slack = fakeSlack()
    await new Converger(CFG, deps(store, slack)).converge('2026-12', 'weekly', false, rows(3))
    expect(writes(slack.calls)).toEqual([['chat.update', '100.000001', null], ['chat.update', '100.000002', null]])
    expect((store.objects.get(KEY)!.value as ThreadState).posted).toEqual({ 'wk-2026-11-30': { ts: '100.000002', scan: '2026-12-03T0702' } })
  })

  it('re-applies exactly the selected, posted messages, under candidate settings, writing nothing', async () => {
    const store = memStore()
    await new Converger(CFG, deps(store, fakeSlack())).converge('2026-12', 'weekly', false, rows(2))
    const slack = fakeSlack()
    const logged: string[] = []
    const settings = { params: '', quota_marks: 'runway', variant: null }
    const conv = new Converger(CFG, deps(store, slack, { settings, log: m => logged.push(m) }))
    const changes = await conv.selected('2026-12', 'weekly', true, ['wk-2026-11-30', 'wk-2026-12-07', 'wk-2026-11-30'], rows(2))
    expect(changes.map(c => [c.what, c.ts])).toEqual([['op', '100.000001'], ['wk-2026-11-30', '100.000002']])
    // the bodies a converge under the same settings renders
    const fresh = new Converger(CFG, deps(memStore(), fakeSlack(), { settings }))
    await fresh.converge('2026-12', 'weekly', false, rows(2))
    expect(changes.map(c => c.body)).toEqual([fresh.rendered.op, fresh.rendered.replies['wk-2026-11-30']])
    expect(logged).toEqual(["digest: wk-2026-12-07: no posted reply in 2026-12's thread; skipped"])
    expect(writes(slack.calls)).toEqual([])
    expect(store.objects.get(KEY)!.value).toEqual({
      variant: 'weekly', op_ts: '100.000001', posted: { 'wk-2026-11-30': { ts: '100.000002', scan: '2026-12-02T0702' } },
    })
    await expect(conv.selected('2026-11', 'weekly', true, [], rows(2))).rejects.toThrow('digest: 2026-11 has no OP in C1 yet (converge posts it)')
  })

  it('posts the quota alert to the thread and the channel, edits it, and strikes it through once resolved', async () => {
    const at = (pct: number): ConvergeConfig => ({
      ...CFG, reply: { ...CFG.reply, alert_pct: pct },
      cfg: { ...CFG.cfg, buckets: { ...CFG.cfg.buckets, 'marin-na': { ...CFG.cfg.buckets['marin-na'], quotas: [{ bytes: 300e12, name: '300 TB', short: '300T', classes: [] }] } } },
    })
    const store = memStore()
    let slack = fakeSlack()
    await new Converger(at(90), deps(store, slack)).converge('2026-12', 'weekly', false, rows(2))
    const alert = slack.calls.find(c => c.body['username'] === 'Open Athena R2: quota alert')!
    expect([writes(slack.calls), alert.body['reply_broadcast'], alert.body['icon_emoji']]).toEqual([[
      ['chat.postMessage', null, 'Open Athena R2 — December 2026'],
      ['chat.postMessage', '100.000001', 'wk of 11/30'],
      ['chat.postMessage', '100.000001', 'Open Athena R2: quota alert'],
    ], true, ':warning:'])
    expect((store.objects.get(KEY)!.value as ThreadState).alert).toEqual({ ts: '100.000003', body: alertBody(rows(2), at(90).cfg, { ...at(90).reply, triggers: {} }) })
    // a third scan: its numbers move, so the alert is edited in place
    slack = fakeSlack(undefined, 3)
    await new Converger(at(90), deps(store, slack)).converge('2026-12', 'weekly', false, rows(3))
    expect(writes(slack.calls)).toEqual([['chat.update', '100.000001', null], ['chat.update', '100.000002', null], ['chat.update', '100.000003', null]])
    const edited = (store.objects.get(KEY)!.value as ThreadState).alert!.body
    // every quota back under the threshold: struck through, a line at a time, with when it resolved; the state forgets it
    slack = fakeSlack(undefined, 3)
    await new Converger(at(99), deps(store, slack)).converge('2026-12', 'weekly', false, rows(3))
    const resolve = slack.calls.find(c => c.method === 'chat.update' && c.body['ts'] === '100.000003')!
    expect([resolve.body['text'], (store.objects.get(KEY)!.value as ThreadState).alert])
      .toEqual([toSlack(resolvedAlert(edited, ':white_check_mark: Resolved: every quota is back under 99% · _as of 12/3 07:02Z_')), undefined])
    expect(resolvedAlert('a\n\nb', 'n')).toEqual('~a~\n\n~b~\nn')
  })

  it('posts the open day\'s provisional reply, edits it as its scans land, and deletes it once the day\'s reply posts', async () => {
    // scans at 07Z and 11Z, before `reply_hour`: a day's reply waits for the next day, its earlier scans post `so far`
    const P: ConvergeConfig = { ...CFG, variant: 'sender', reply: { ...CFG.reply, provisional: true, reply_hour: 12 } }
    const SK = stateKey(P, 'C1', 'sender', '2026-12')
    const plus = (r: QuotaRows, s: QuotaScan): QuotaRows => ({ ...r, rows: [...r.rows, s].sort((a, b) => a.scan.localeCompare(b.scan)) })
    const late = scan('2026-12-02T1102', 281)
    const at = (slack: ReturnType<typeof fakeSlack>) => writes(slack.calls).map(([m, ts]) => [m, ts])
    const store = memStore()
    let slack = fakeSlack()
    await new Converger(P, deps(store, slack)).converge('2026-12', 'sender', false, rows(2))
    const open = provisionalReply(rows(2), P.cfg, { ...P.reply, triggers: {} }, 'sender')!
    expect([at(slack), slack.calls.at(-1)!.body['username'], open.key]).toEqual([
      [['chat.postMessage', null], ['chat.postMessage', '100.000001'], ['chat.postMessage', '100.000001']], open.username, '2026-12-02'])
    expect((store.objects.get(SK)!.value as ThreadState).provisional).toEqual({ '2026-12-02': { ts: '100.000003', scan: '2026-12-02T0702' } })
    // a later scan the same day, still before the reply hour: the provisional reply is edited to it
    slack = fakeSlack(undefined, 3)
    await new Converger(P, deps(store, slack)).converge('2026-12', 'sender', false, plus(rows(2), late))
    expect(at(slack)).toEqual([['chat.update', '100.000001'], ['chat.update', '100.000003']])
    // the next day: 12/2's reply posts (its last scan stands in), its provisional one goes, 12/3's is posted
    slack = fakeSlack(undefined, 3)
    await new Converger(P, deps(store, slack)).converge('2026-12', 'sender', false, plus(rows(3), late))
    expect(at(slack)).toEqual([['chat.update', '100.000001'], ['chat.postMessage', '100.000001'], ['chat.delete', '100.000003'], ['chat.postMessage', '100.000001']])
    const st = store.objects.get(SK)!.value as ThreadState
    expect([st.posted, st.provisional]).toEqual([
      { '2026-12-01': { ts: '100.000002', scan: '2026-12-01T0702' }, '2026-12-02': { ts: '100.000004', scan: '2026-12-02T1102' } },
      { '2026-12-03': { ts: '100.000005', scan: '2026-12-03T0702' } },
    ])
  })

  it("stamps only the current day's reply with its scan's time, and edits it off once a later day's scan lands", async () => {
    // Ryan, 2026-11-30: the stamp says which scan a day still under way reads (`stampDay`, as `QuotaTemplate.stamp_key`)
    const S: ConvergeConfig = { ...CFG, variant: 'sender' }
    const SK = stateKey(S, 'C1', 'sender', '2026-12')
    const store = memStore()
    const stamps = (slack: ReturnType<typeof fakeSlack>) => slack.calls.filter(c => c.method === 'chat.postMessage' || c.method === 'chat.update')
      .map(c => [c.method, c.body['ts'] ?? c.body['thread_ts'] ?? null, /\n_as of \d+\/\d+ \d\d:\d\dZ_$/.test(String(c.body['text'] ?? ''))])
    let slack = fakeSlack()
    await new Converger(S, deps(store, slack)).converge('2026-12', 'sender', false, rows(1))
    expect([stamps(slack), (store.objects.get(SK)!.value as ThreadState).stamped]).toEqual([
      [['chat.postMessage', null, false], ['chat.postMessage', '100.000001', true]], '2026-12-01'])
    slack = fakeSlack(undefined, 2)
    await new Converger(S, deps(store, slack)).converge('2026-12', 'sender', false, rows(2))
    expect([stamps(slack), (store.objects.get(SK)!.value as ThreadState).stamped]).toEqual([
      [['chat.update', '100.000001', false], ['chat.postMessage', '100.000001', true], ['chat.update', '100.000002', false]], '2026-12-02'])
  })

  it('a step out of budget resumes where it stopped, posting nothing twice', async () => {
    const store = memStore()
    const memo = {}
    const b1 = new Budget(1, Number.MAX_SAFE_INTEGER)
    const s1 = fakeSlack(b1)
    await expect(new Converger(CFG, deps(store, s1, { memo })).converge('2026-12', 'weekly', false, rows(2))).rejects.toBeInstanceOf(OutOfBudget)
    expect(writes(s1.calls)).toEqual([['chat.postMessage', null, 'Open Athena R2 — December 2026']])
    const s2 = fakeSlack()
    await new Converger(CFG, deps(store, s2, { memo })).converge('2026-12', 'weekly', false, rows(2))
    // the OP isn't edited again within the job (`memo`), the reply is posted once
    expect(writes(s2.calls)).toEqual([['chat.postMessage', '100.000001', 'wk of 11/30']])
  })

  it('pins the current month\'s OP and unpins the last month\'s', async () => {
    const store = memStore()
    await store.putJson(stateKey(CFG, 'C1', 'sender', '2026-11'), { variant: 'sender', op_ts: '90.000001', pinned: '90.000001', prev_url: null, next_url: 'x' }, null)
    const slack = fakeSlack()
    const conv = new Converger(CFG, deps(store, slack))
    conv.linkPrev = async () => {}
    await conv.converge('2026-12', 'weekly', true, rows(1))
    expect(writes(slack.calls).slice(0, 3)).toEqual([
      ['chat.postMessage', null, 'Open Athena R2 — December 2026'],
      ['pins.add', null, null],
      ['pins.remove', null, null],
    ])
    expect(slack.calls.filter(c => c.method.startsWith('pins.')).map(c => c.body['timestamp'])).toEqual(['100.000001', '90.000001'])
    // November's thread (another style) is linked from December's OP
    const op = slack.calls.find(c => c.method === 'chat.postMessage')!.body['text'] as string
    expect(op.split('\n').filter(l => l.includes('November'))).toEqual(['<https://slack.example.org/archives/C1/p90000001|← November>'])
  })

  it('a shadow writes nothing, and records what it would', async () => {
    const store = memStore()
    const slack = fakeSlack()
    const shadow = { writes: [], states: new Map() }
    await new Converger(CFG, deps(store, slack, { shadow })).converge('2026-12', 'weekly', false, rows(2))
    expect([store.objects.size, slack.calls.filter(c => c.method !== 'chat.getPermalink').length]).toEqual([0, 0])
    expect(shadow.writes.map((w: { method: string; body: Record<string, unknown> }) => [w.method, w.body['thread_ts'] ?? null])).toEqual([
      ['chat.postMessage', null], ['chat.postMessage', 'shadow.1'],
    ])
  })
})

describe('the Workers switch between styles', () => {
  /** December posted as `sender` (OP, a reply a day) by the job, then switched to `weekly` from `/admin/slack`. */
  async function senderThread() {
    const store = memStore()
    const slack = fakeSlack()
    await new Converger(CFG, deps(store, slack)).converge('2026-12', 'sender', false, rows(2))
    const sender = store.objects.get(stateKey(CFG, 'C1', 'sender', '2026-12'))!.value as ThreadState
    return { store, sender }
  }

  it('posts the new style, deletes only the reviewed old replies, and retires the old state', async () => {
    const { store, sender } = await senderThread()
    expect(sender.posted).toEqual({ '2026-12-01': { ts: '100.000002', scan: '2026-12-01T0702' }, '2026-12-02': { ts: '100.000003', scan: '2026-12-02T0702' } })
    const slack = fakeSlack(undefined, 3)
    const row = { variant: 'weekly', deletes: ['100.000002', '100.000003'], edits: [], reorder: [] }
    await new Converger(CFG, deps(store, slack)).convergeThread('2026-12', 'weekly', row, false, rows(2))
    expect(writes(slack.calls)).toEqual([
      ['chat.update', '100.000001', null],
      ['chat.postMessage', '100.000001', 'wk of 11/30'],
      ['chat.delete', '100.000002', null],
      ['chat.delete', '100.000003', null],
    ])
    const old = store.objects.get(stateKey(CFG, 'C1', 'sender', '2026-12'))!.value as ThreadState
    const now = store.objects.get(stateKey(CFG, 'C1', 'weekly', '2026-12'))!.value as ThreadState
    expect([old, now]).toEqual([
      { variant: 'sender', op_ts: '100.000001', retired_for: 'weekly', retired_at: '2026-12-03T08:00:00+00:00' },
      { op_ts: '100.000001', variant: 'weekly', posted: { 'wk-2026-11-30': { ts: '100.000004', scan: '2026-12-02T0702' } } },
    ])
  })

  it('plans a switch as its dry run reports it: what it posts, deletes and moves, and what a delete loses', async () => {
    const { store } = await senderThread()
    const thread = [
      { ts: '100.000001', bot_id: 'B1' },
      { ts: '100.000002', bot_id: 'B1', reactions: [{ name: 'eyes', count: 2 }], reply_count: 1 },
      { ts: '100.000025', user: 'U1' },
      { ts: '100.000003', bot_id: 'B1', files: [{}] },
    ]
    const calls: string[] = []
    const slack = { api: async (method: string) => { calls.push(method); return method === 'conversations.replies' ? { ok: true, messages: thread } : { ok: true } } } as unknown as SlackClient
    const searched: string[] = []
    const search = async (q: string) => { searched.push(q); return q === 'p100000002' ? [{ channel: { id: 'C9', name: 'general' }, username: 'ana', permalink: 'https://slack.example.org/archives/C9/p1' }] : [] }
    const plan = await new Converger(CFG, deps(store, slack)).switchPlan('2026-12', 'sender', 'weekly', search, rows(2))
    const fresh = new Converger(CFG, deps(memStore(), fakeSlack()))
    await fresh.converge('2026-12', 'weekly', false, rows(2))
    expect(plan).toEqual({
      digest_switch: 1, month: '2026-12', channel: 'C1', from: 'sender', to: 'weekly', at: '2026-12-03T08:00:00+00:00',
      edit: [],
      post: [{ key: 'wk-2026-11-30', scan: '2026-12-02T0702', headline: fresh.rendered.replies['wk-2026-11-30'].split('\n')[0] }],
      delete: [
        { key: '2026-12-01', ts: '100.000002', reactions: [{ name: 'eyes', count: 2 }], replies: 1, files: 0, links: [{ channel: 'general', author: 'ana', permalink: 'https://slack.example.org/archives/C9/p1' }] },
        { key: '2026-12-02', ts: '100.000003', reactions: [], replies: 0, files: 1, links: [] },
      ],
      reorder: [{ ts: '100.000025', user: 'U1' }],
      thread_read: true, links_checked: true,
      notes: ["no reply is edited in place: no weekly reply's sender matches a sender reply's (Slack can't change a message's sender)"],
    })
    expect([calls, searched]).toEqual([['conversations.replies'], ['p100000002', 'p100000003']])
  })

  it('holds a switch whose old replies weren\'t all reviewed, converging the live style', async () => {
    const { store } = await senderThread()
    const slack = fakeSlack()
    const row = { variant: 'weekly', deletes: ['100.000002'], edits: [], reorder: [] }
    await expect(new Converger(CFG, deps(store, slack)).convergeThread('2026-12', 'weekly', row, false, rows(2)))
      .rejects.toThrow("digest: 2026-12: switch to weekly pending: 1 of sender's replies aren't in the reviewed dry run (100.000003); re-run it")
    expect(writes(slack.calls)).toEqual([['chat.update', '100.000001', null]])
    expect(store.objects.has(stateKey(CFG, 'C1', 'weekly', '2026-12'))).toBe(false)
  })
})

describe('relinkText', () => {
  const URL = 'https://slack.example.org/archives/C1/p'
  const line = `<${URL}1|← August> · <${URL}3|October →>`
  it('matches the job\'s', () => {
    expect([
      relinkText(`a\n\n<${URL}1|← August>`, line),
      relinkText(`a\n\n<${URL}1|← August>\n\nb`, line),
      relinkText('a\nb\n', line),
      relinkText(`see <${URL}1|← August> here`, line),
      relinkText(`a\n\n<${URL}1|← August>`, ''),
      relinkText('a', ''),
      relinkText(`a b *Weekly* c <${URL}1|← August>`, line),
      relinkText(`a b <${URL}1|← August> · <${URL}3|October →> `, line),
      relinkText(`a b <${URL}1|← August>`, ''),
    ]).toEqual([
      `a\n\n${line}`, `a\n\n${line}\n\nb`, `a\nb\n\n${line}`, `see <${URL}1|← August> here\n\n${line}`, 'a', 'a',
      `a b *Weekly* c ${line}`, `a b ${line}`, 'a b',
    ])
  })
})

describe('relinkDesired', () => {
  const URL = 'https://slack.example.org/archives/C1/p'
  const back = `<${URL}1|← October>`
  const line = `<${URL}1|← October> · <${URL}3|December →>`
  const section = (text: string, id: string) => ({ type: 'section', block_id: id, text: { type: 'mrkdwn', text, verbatim: false } })
  const image = { type: 'image', image_url: 'https://icons.example.org/plot-a.png?v=1', alt_text: 'plot' }
  const stored = { ...image, image_width: 1600, image_height: 900, image_bytes: 81234, fallback: '1600x900px image', is_animated: false }

  it('relinks a split OP\'s last section, dropping the line a first-section relink left (the job\'s)', () => {
    const head = '*November*\n\n*Buckets*\nb'
    const weekly = '*Weekly changes*\nwk'
    expect(relinkDesired({
      text: `${head}\n\n${weekly}\n\n${back}`,
      blocks: [section(`${head}\n\n${line}`, 'b1'), section(`${weekly}\n\n${back}`, 'b2'), stored],
    }, line)).toEqual({
      text: `${head}\n\n${weekly}\n\n${line}`,
      blocks: [section(head, 'b1'), section(`${weekly}\n\n${line}`, 'b2'), image],
    })
  })

  it('puts a line past the section limit in a section of its own', () => {
    const weekly = 'w'.repeat(SLACK_SECTION_LIMIT - back.length - 2)
    const d = relinkDesired({ text: `head\n\n${weekly}\n\n${back}`, blocks: [section('head', 'b1'), section(`${weekly}\n\n${back}`, 'b2'), stored] }, line)
    expect(d).toEqual({
      text: `head\n\n${weekly}\n\n${line}`,
      blocks: [section('head', 'b1'), section(weekly, 'b2'), { type: 'section', text: { type: 'mrkdwn', text: line } }, image],
    })
    expect(relinkDesired(d, line).blocks).toEqual(d.blocks)
  })
})

/** R2's answer while it's unavailable (`digest early`, 2026-12-11). */
const UNAVAILABLE = 'put: Please look at https://www.cloudflarestatus.com for issues or contact customer support. (10043)'

/** An R2 binding over ``objects`` (key → text), its conditional puts as R2's. ``broken``: what the nth put answers with
 *  `UNAVAILABLE` (`lost`: nothing written; `landed`: written all the same). */
function r2Bucket(objects: Record<string, string>, broken: (nth: number) => 'lost' | 'landed' | null = () => null): R2Bucket {
  const at = new Map(Object.entries(objects).map(([k, v]) => [k, { v, etag: 'e0' }]))
  let n = 0
  let puts = 0
  return {
    list: async ({ prefix }: { prefix: string }) => ({ objects: [...at.keys()].filter(k => k.startsWith(prefix)).map(key => ({ key })), truncated: false }),
    get: async (key: string) => {
      const o = at.get(key)
      return o ? { etag: o.etag, text: async () => o.v, json: async () => JSON.parse(o.v) as unknown } : null
    },
    put: async (key: string, v: string, { onlyIf }: { onlyIf: Headers | { etagMatches: string } }) => {
      const bad = broken(++puts)
      if (bad === 'lost') throw new Error(UNAVAILABLE)
      if ((at.get(key)?.etag ?? null) !== ('etagMatches' in onlyIf ? onlyIf.etagMatches : null)) return null
      const etag = `e${++n}`
      at.set(key, { v, etag })
      if (bad === 'landed') throw new Error(UNAVAILABLE)
      return { etag }
    },
  } as unknown as R2Bucket
}

describe('a converge stepped as its driver does', () => {
  afterEach(() => { vi.unstubAllGlobals() })

  const PLOT = 'https://r2.oa.dev/a/ab.png'
  const WHY = '[ERROR] downloading image failed [json-pointer:/blocks/1/image_url]'
  /** December's job stepped as its driver does (again once `retry_at` is due) until it ends, Slack refusing each send
   *  ``refuse`` picks and R2 each put ``broken`` does: what each step ended as, and every post sent. */
  async function drive(refuse: (image: boolean, nth: number) => boolean, broken?: (nth: number) => 'lost' | 'landed' | null) {
    const { db } = await sqliteD1()
    const meta = (tb: number) => JSON.stringify({ total_bytes: tb * 1e12, total_objects: 1000, buckets: { 'marin-na': { total_bytes: tb * 1e12, total_objects: 1000 } } })
    const env = {
      DB: db, DIGEST_CFN: '1', DIGEST_CONFIG: JSON.stringify(CFG), SLACK_DIGEST_CHANNEL: 'C1', SLACK_BOT_TOKEN: 'test', STORE_BUCKET: 'oa-r2-usage-index',
      INDEX_R2: r2Bucket({ 'snapshots/r2/2026-11-30T0702/meta.json': meta(280), 'snapshots/r2/2026-12-01T0702/meta.json': meta(281) }, broken),
    }
    const sent: string[] = []
    let ts = 0
    vi.stubGlobal('fetch', async (url: string | URL, init?: RequestInit) => {
      const method = new URL(String(url)).pathname.split('/').pop()!
      if (method !== 'chat.postMessage' && method !== 'chat.update') return Response.json({ ok: true, emoji: {}, permalink: 'https://slack.example.org/p1' })
      const body = JSON.parse(String(init!.body)) as { blocks?: { type: string; image_url?: string }[] }
      const image = body.blocks?.find(b => b.type === 'image')?.image_url
      sent.push(image ? `${method} ${image}` : method)
      if (refuse(image !== undefined, sent.length)) return Response.json({ ok: false, error: 'invalid_blocks', ...(image ? { response_metadata: { messages: [WHY] } } : {}) })
      return Response.json({ ok: true, ts: `100.00000${++ts}` })
    })
    let now = Date.parse('2026-12-01T08:00:00Z')
    const { id } = await digestJob(env, 'test', undefined, now)
    const steps: [string, string | null, number | null][] = []
    for (let i = 0; i < 9; i++) {
      const j = (await step(env, id, { plot: async () => PLOT, now: () => now, log: () => {} }))!
      steps.push([j.state, j.error, j.retry_at === null ? null : j.retry_at - now])
      if (j.state !== 'running') break
      now = j.retry_at!
    }
    return { steps, sent }
  }
  const refused = `chat.postMessage: invalid_blocks (${WHY}): image ${PLOT}`

  it('refused over its image (`invalid_blocks`): sends it again after a wait, then converges the rest', async () => {
    expect(await drive((image, nth) => image && nth === 1)).toEqual({
      steps: [['running', `${refused} (refused 1 of 3 tries): sent again in 5 s`, 5_000], ['done', null, null]],
      sent: [`chat.postMessage ${PLOT}`, `chat.postMessage ${PLOT}`, 'chat.postMessage'],
    })
  })

  it('refused over its image every time (or malformed, the same code): fails on the third, naming Slack\'s reason and the image', async () => {
    expect(await drive(image => image)).toEqual({
      steps: [
        ['running', `${refused} (refused 1 of 3 tries): sent again in 5 s`, 5_000],
        ['running', `${refused} (refused 2 of 3 tries): sent again in 20 s`, 20_000],
        ['failed', `${refused} (refused 3 of 3 tries)`, null],
      ],
      sent: Array.from({ length: 3 }, () => `chat.postMessage ${PLOT}`),
    })
  })

  it('refused with no image in it: fails at once', async () => {
    expect(await drive(image => !image)).toEqual({
      steps: [['failed', 'chat.postMessage: invalid_blocks', null]],
      sent: [`chat.postMessage ${PLOT}`, 'chat.postMessage'],
    })
  })

  const posted = { steps: [['done', null, null]], sent: [`chat.postMessage ${PLOT}`, 'chat.postMessage'] }

  it('R2 unavailable for one put: writes it again in the same step, whether it was lost (the thread lease: 2026-12-11) or landed', async () => {
    expect(await drive(() => false, nth => (nth === 1 ? 'lost' : null))).toEqual(posted)
    expect(await drive(() => false, nth => (nth === 1 ? 'landed' : null))).toEqual(posted)
  })

  it('R2 unavailable for the save after the OP\'s post: no second OP, whether the save was lost or landed', async () => {
    expect(await drive(() => false, nth => (nth === 2 ? 'lost' : null))).toEqual(posted)
    expect(await drive(() => false, nth => (nth === 2 ? 'landed' : null))).toEqual(posted)
  })
})

describe('the shadow audit\'s slug forms', () => {
  it('cuts each `?d=` slug to its day, keeping its look-back', () => {
    expect(daySlugs('<https://r2.oa.dev/marin-na?d=2611010716-1d#over-time|marin-na> <https://r2.oa.dev/?d=26112819-27d22h#x|a> ?d=261120'))
      .toBe('<https://r2.oa.dev/marin-na?d=261101-1d#over-time|marin-na> <https://r2.oa.dev/?d=261128-27d22h#x|a> ?d=261120')
  })
})
