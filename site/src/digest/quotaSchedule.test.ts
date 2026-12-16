/** A quota schedule (`Quota.changes`, `digest.Quota.at`): the quota in force at a time, the change a clause names, and
 * the OP's pool rows and plot request over a month the quota changed in (hf's private allowance, raised by a grant
 * that later ends). The replies' side is a reply golden (`classes-schedule-sender`). */
import { describe, expect, it } from 'vitest'
import { cfgAt, type DigestCfg, imageRequest, opText, type Quota, type QuotaRows, type QuotaScan, quotaAt, quotaNotice } from './index'
import { parseParams } from './codec'
import { poolRows, quotaLine } from './pools'

const TB = 1e12
const t = (d: number, h = 0) => Date.UTC(2026, 9, d, h)
const pub: Quota = { bytes: 200 * TB, name: '200 TB public', short: '200T public', classes: [1] }
const priv: Quota = {
  bytes: 5 * TB, name: '5 TB private', short: '5T private', classes: [5], changes: [
    { at: '2026-10-02T12:00:00Z', bytes: 100 * TB, name: '100 TB private', short: '100T private', why: 'a grant', known: null },
    { at: '2026-10-25T00:00:00Z', bytes: TB, name: '1 TB private', short: '1T private', why: 'the grant ends', known: null },
  ],
}
const cfg: DigestCfg = {
  template: 'quota', title: 'HF usage', site_url: 'https://hf.example.org', host: 'hf.example.org', unit: { name: 'TB', bytes: TB, short: 'T' },
  primary: 'org', buckets: { org: { label: 'org', path: '', zone: null, quotas: [pub, priv] } }, prices: {}, icons_base: '',
}
const scan = (d: number, p: number, q: number): QuotaScan => ({
  scan: `2026-10-${String(d).padStart(2, '0')}T0800`, slug: null, tb: p + q + 1, extra: {}, classes: { 1: p, 5: q, 6: 1 },
})
const rows: QuotaRows = { template: 'quota', closed: false, pre: [], lead: [], rows: [scan(1, 20, 4.6), scan(3, 21, 50), scan(20, 22, 60)] }

describe('quotaAt', () => {
  it('the first value before the first change, each change\'s from its `at` on; `changes`: those still to come', () => {
    const at = (x: number, notice?: number) => { const q = quotaAt(priv, x, notice); return [q.bytes / TB, (q.changes ?? []).map(c => c.bytes / TB)] }
    expect([at(t(1)), at(t(2, 12)), at(t(3), 7 * 86400_000), at(t(30))]).toEqual([[5, [100, 1]], [100, [1]], [100, []], [1, []]])
    expect(quotaAt(pub, t(1))).toBe(pub)
    // a change `known` only from a later day isn't one still to come before it
    const late: Quota = { ...priv, changes: [priv.changes![0], { ...priv.changes![1], known: '2026-10-15T00:00:00Z' }] }
    expect([t(3), t(15), t(16)].map(x => (quotaAt(late, x).changes ?? []).map(c => c.bytes / TB))).toEqual([[], [1], [1]])
  })
  it('a clause names the next change due within `quota_notice_days` (`cfgAt`)', () => {
    const notice = (c: DigestCfg, x: number) => quotaNotice(cfgAt(c, x).buckets.org.quotas[1])
    expect([notice(cfg, t(1)), notice(cfg, t(3)), notice(cfg, t(30)), notice({ ...cfg, quota_notice_days: 10 }, t(3))])
      .toEqual(['100T private from 10/2', '1T private from 10/25', '', ''])
  })
})

describe('the OP over a month its quota changed in', () => {
  it('each pool row against the quota at the latest scan, naming the change due', () => {
    const last = rows.rows[2]
    expect(poolRows(last, cfgAt(cfg, Date.UTC(2026, 9, 20, 8)), 90, 'runway', rows.rows).map(r => r.text)).toEqual([
      '11% of 200T public', '60.0% of 100T private (40.0 T free; 1T private from 10/25)',
    ])
  })
  it('the plot: a point measured against another quota carries it, each change in the span a mark', () => {
    const img = imageRequest(rows, '2026-10', cfg, parseParams('qs,pp,lp'))
    expect([img.pools, img.changes]).toEqual([
      [
        { name: 'org (200T public)', quota: 200 * TB, points: [20, 21, 22].map((v, i) => ({ scan: rows.rows[i].scan, bytes: v * TB })) },
        {
          name: 'org (100T private)', quota: 100 * TB, points: [
            { scan: '2026-10-01T0800', bytes: 4.6 * TB, quota: 5 * TB }, { scan: '2026-10-03T0800', bytes: 50 * TB }, { scan: '2026-10-20T0800', bytes: 60 * TB },
          ],
        },
      ],
      [
        { at: '2026-10-02T12:00:00Z', label: '5T private → 100T private · a grant' },
        { at: '2026-10-25T00:00:00Z', label: '100T private → 1T private · the grant ends' },
      ],
    ])
    // a change under `MARK_MIN_CHANGE` (public 200 → 199 TB) still measures its points, but draws no rule
    const nudged: DigestCfg = { ...cfg, buckets: { org: { ...cfg.buckets.org, quotas: [{ ...pub, changes: [{ at: '2026-10-02T00:00:00Z', bytes: 199 * TB, name: '199 TB public', short: '199T public', why: null, known: null }] }, priv] } } }
    const ni = imageRequest(rows, '2026-10', nudged, parseParams('qs,pp,lp'))
    expect([(ni.pools as { points: object[] }[])[0].points[0], (ni.changes as { label: string }[]).map(c => c.label)]).toEqual([
      { scan: '2026-10-01T0800', bytes: 20 * TB, quota: 200 * TB }, ['5T private → 100T private · a grant', '100T private → 1T private · the grant ends'],
    ])
    // the usage plot over the primary's first quota, which has no schedule: no marks, no per-point quota
    const usage = imageRequest(rows, '2026-10', cfg)
    expect([usage.quota, usage.changes, (usage.points as object[]).map(p => Object.keys(p))]).toEqual([
      { bytes: 200 * TB, name: '200 TB public' }, undefined, [['scan', 'bytes'], ['scan', 'bytes'], ['scan', 'bytes']],
    ])
  })
})

describe('a quota\'s icon (hf: 🌎 public, 🔒 private)', () => {
  const iconic: DigestCfg = { ...cfg, buckets: { org: { ...cfg.buckets.org, quotas: [{ ...pub, icon: ':earth_americas:' }, { ...priv, icon: ':lock:' }] } } }
  const url = (s: string) => s.replace(/\]\([^)]*\)/g, '](<url>)')
  it('sets the icon before the bucket\'s name in the OP\'s pool rows and weekly lines, not the quota in brackets', () => {
    const op = opText(rows, '2026-10', iconic, { plotUrl: null, prevUrl: null }, parseParams('qs,pp,lp')).split('\n').map(url)
    expect(op.filter(l => /:earth_americas:|:lock:/.test(l))).toEqual([
      ':pool-chip-8-0: :earth_americas: [org](<url>) 22 T (+2.0) · 11% of 200T public',
      ':pool-chip-8-0: :lock: [org](<url>) 60 T (+55.4) · 60.0% of 100T private (40.0 T free; 1T private from 10/25)',
      ':arrow_deg80: [wk of 9/28](<url>): **+46.4 TB** · :earth_americas: [org](<url>) +1.0 · :lock: [org](<url>) +45.4',
      ':arrow_deg60: [wk of 10/19](<url>) _(partial)_: **+11.0 TB** · :earth_americas: [org](<url>) +1.0 · :lock: [org](<url>) +10.0',
    ])
    // the plot keeps the bracketed names: its font draws no emoji
    expect((imageRequest(rows, '2026-10', iconic, parseParams('qs,pp,lp')).pools as { name: string }[]).map(p => p.name))
      .toEqual(['org (200T public)', 'org (100T private)'])
  })
  it('and in the quota line', () => {
    expect(quotaLine(rows.rows[2], cfgAt(iconic, Date.UTC(2026, 9, 20, 8)), 90, 'circles', rows.rows)).toBe(
      '*Quotas:* :large_yellow_circle: :lock: org 60.0% of 100T private (40.0 T free; 1T private from 10/25) · :large_green_circle: :earth_americas: org 11% of 200T public')
  })
})
