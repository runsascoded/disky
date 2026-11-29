/** The `cost` template's goldens: `cloud/tests/fixtures/digest/load/cost.json` holds a snapshots root's listing, its
 * metas and `scan_runs` rows, and each case's rows and replies as the job reads and renders them (pinned by
 * `cloud/tests/test_digest_cost_parity.py`). */
import { describe, expect, it } from 'vitest'
import type { DigestCfg } from './common'
import { costReplies, type CostRows } from './cost'
import { costMonthRows, monthIds, type RunTrigger, scanIds, type ScanMeta, scanTriggers, senders } from './load'
import type { RenderedReply } from './quotaReply'

interface Fs { readFile(p: string, enc: 'utf8'): Promise<string> }
const fsp = () => import(/* @vite-ignore */ 'node:fs/promises' as string) as Promise<Fs>
const FILE = new URL('../../../cloud/tests/fixtures/digest/load/cost.json', import.meta.url).pathname

interface Case { name: string; month: string; as_of: string | null; rows: CostRows | null; replies: Record<string, RenderedReply[]> | null }
interface Fixture {
  now: string; cfg: DigestCfg; avatar_rev: number; op_sender: { icon_url?: string; icon_emoji?: string }
  keys: string[]; metas: Record<string, ScanMeta>; runs: RunTrigger[]; triggers: Record<string, string>; cases: Case[]
}

const fixture = async (): Promise<Fixture> => JSON.parse(await (await fsp()).readFile(FILE, 'utf8'))

describe('digest cost goldens', () => {
  it('picks each day\'s sender: its first scheduled scan, else its last manual one once the day is behind', () => {
    const t = { '2026-11-02T0502': 'manual', '2026-11-12T0702': 'manual', '2026-11-13T0702': 'manual' }
    const scans = ['2026-11-02T0502', '2026-11-02T0702', '2026-11-12T0702', '2026-11-13T0702']
    expect([senders(scans, t), senders(scans, t, true)]).toEqual([
      ['2026-11-02T0702', '2026-11-12T0702'],
      ['2026-11-02T0702', '2026-11-12T0702', '2026-11-13T0702'],
    ])
  })
  it('loads each case\'s month and renders its replies in both styles exactly', async () => {
    const f = await fixture()
    expect([f.cases.map(c => c.name), scanTriggers(f.runs)]).toEqual([['november', 'november-as-of-10th', 'december-open', 'january-none'], f.triggers])
    const scans = scanIds(f.keys)
    const o = { avatarRev: f.avatar_rev, opSender: f.op_sender }
    for (const c of f.cases) {
      const ids = monthIds(scans, c.month, c.as_of)
      const rows = ids && costMonthRows(ids, f.metas, f.cfg.prices, f.triggers, new Date(f.now))
      const replies = rows && { sender: costReplies(rows, f.cfg, 'sender', o), weekly: costReplies(rows, f.cfg, 'weekly', o) }
      expect([c.name, rows, replies]).toEqual([c.name, c.rows, c.replies])
    }
  })
})
