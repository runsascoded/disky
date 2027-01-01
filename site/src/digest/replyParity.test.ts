/** The replies' goldens: each `cloud/tests/fixtures/digest/replies/*.json` holds what the job's preview bundle carries
 * and the replies the job renders from it (pinned by `cloud/tests/test_digest_reply_parity.py`). */
import { describe, expect, it } from 'vitest'
import { alertBody, provisionalReply, type QuotaRows, type DigestCfg, type RenderedReply, type ReplyCfg, replies, resolvedNote } from './index'
import { tokenize } from './mrkdwn'
import { ARROW_MARKS } from './pools'

interface Fs { readdir(p: string): Promise<string[]>; readFile(p: string, enc: 'utf8'): Promise<string> }
const fsp = () => import(/* @vite-ignore */ 'node:fs/promises' as string) as Promise<Fs>
const DIR = new URL('../../../cloud/tests/fixtures/digest/replies/', import.meta.url).pathname

interface Fixture { cfg: DigestCfg; rows: QuotaRows; reply: ReplyCfg; variant: string; replies: RenderedReply[]; alert: string | null; resolved: string | null }

const fixtures = async (): Promise<[string, Fixture][]> => {
  const fs = await fsp()
  const names = (await fs.readdir(DIR)).filter(n => n.endsWith('.json')).sort()
  return Promise.all(names.map(async n => [n, JSON.parse(await fs.readFile(DIR + n, 'utf8'))] as [string, Fixture]))
}

describe('digest reply goldens', () => {
  it('covers every fixture', async () => {
    expect((await fixtures()).map(([n]) => n)).toEqual([
      'alert-both-sender.json', 'alert-circles-sender.json', 'alert-days-chip-sender.json', 'circles-sender.json', 'classes-chip-sender.json', 'classes-roomy-loud-sender.json', 'classes-roomy-sender.json', 'classes-schedule-sender.json', 'dates-sender.json', 'runway-closed-sender.json', 'runway-hue-sender.json', 'runway-rules-sender.json', 'runway-sender.json', 'runway-total-sender.json',
      'runway-total-weekly.json', 'solo-sender.json', 'solo-weekly.json', 'total-only-sender.json', 'total-only-weekly.json', 'warning-body.json', 'warning-sender.json', 'warning-weekly.json',
    ])
  })
  it('renders each fixture\'s replies byte for byte', async () => {
    for (const [n, f] of await fixtures()) expect([n, replies(f.rows, f.cfg, f.reply, f.variant)]).toEqual([n, f.replies])
  })
  it('renders the open day\'s provisional reply apart from the day replies: together, the fixture\'s replies', async () => {
    const withProvisional = (await fixtures()).filter(([, f]) => f.reply.provisional)
    expect(withProvisional.length).toBeGreaterThan(0)
    for (const [n, f] of withProvisional) {
      const p = provisionalReply(f.rows, f.cfg, f.reply, f.variant)
      expect([n, [...(p ? [p] : []), ...replies(f.rows, f.cfg, { ...f.reply, provisional: false }, f.variant)]]).toEqual([n, f.replies])
    }
  })
  it('renders each fixture\'s quota alert and its resolved note byte for byte', async () => {
    for (const [n, f] of await fixtures()) {
      const resolved = f.reply.alert_pct !== null || f.reply.alert_days != null || f.rows.closed ? resolvedNote(f.rows, f.reply) : null
      expect([n, alertBody(f.rows, f.cfg, f.reply), resolved]).toEqual([n, f.alert, f.resolved])
    }
  })
  it('a candidate overrides the marks and the headline, and every arrow mark tokenizes to something drawn', async () => {
    const f = Object.fromEntries(await fixtures())['runway-sender.json']
    const total = Object.fromEntries(await fixtures())['runway-total-sender.json']
    expect(replies(f.rows, f.cfg, f.reply, f.variant, { total: true })).toEqual(total.replies)
    for (const marks of ARROW_MARKS) {
      const toks = replies(f.rows, f.cfg, f.reply, f.variant, { marks }).flatMap(r => tokenize(r.body))
      const kinds = new Set(toks.map(t => t.t))
      expect([marks, kinds.has(marks === 'arrow-circle' ? 'hue' : 'pool')]).toEqual([marks, true])
    }
  })
  it('a candidate puts each pool on its own line, changing nothing else', async () => {
    const f = Object.fromEntries(await fixtures())['runway-hue-sender.json']
    const lined = replies(f.rows, f.cfg, f.reply, f.variant, { lines: true })
    const onLines = (r: RenderedReply): string => {
      const parts = r.body.split(' · ')
      return r.icon_emoji ? `${parts.slice(0, 2).join(' · ')}\n${parts.slice(2).join('\n')}` : parts.join('\n') // a provisional reply's "as of" stays on its headline
    }
    expect(lined).toEqual(f.replies.map(r => ({ ...r, body: onLines(r) })))
  })
  it('a candidate\'s collage avatar has a tile per pool the reply marks, in its order, of the same step', async () => {
    const f = Object.fromEntries(await fixtures())['runway-hue-sender.json']
    const collaged = replies(f.rows, f.cfg, f.reply, f.variant, { collage: true })
    for (const [r, plain] of collaged.map((r, i) => [r, f.replies[i]] as const)) {
      if (plain.icon_emoji) {
        expect(r).toEqual(plain) // a provisional reply keeps its hourglass
        continue
      }
      expect(r.icon_url).toBeNull()
      const steps = [...plain.body.matchAll(/:runway-(?:[a-z]+-)?(\d):/g)].map(m => Number(m[1]))
      expect(r.icon_cells!.map(c => c.n)).toEqual(steps)
    }
  })
})
