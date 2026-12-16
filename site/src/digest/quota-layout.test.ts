/** `layout: 'pools'`: the OP's headline and weeks over every bucket, a line per pool. */
import { describe, expect, it } from 'vitest'
import { DEFAULT_PARAMS, type DigestCfg, opText } from './index'
import type { QuotaRows, QuotaScan } from './quota'

const TIB = 1024 ** 4
const quotas = [{ bytes: 100 * TIB, name: '100 TiB', short: '100Ti', classes: [] }]
const cfg: DigestCfg = {
  template: 'quota', title: 'T', site_url: 'https://x.test', host: 'x.test', unit: { name: 'TiB', bytes: TIB, short: 'Ti' }, primary: 'main', prices: {}, icons_base: '',
  buckets: {
    main: { label: 'main', path: null, zone: null, quotas },
    a: { label: 'a', path: null, zone: 'z', quotas, shape: 'star' },
    b: { label: 'b', path: null, zone: 'z', quotas, shape: 'star' },
    still: { label: 'still', path: null, zone: null, quotas, shape: 'diamond' },
  },
}
const scan = (s: string, tb: number, extra: Record<string, number>): QuotaScan => ({ scan: s, slug: s.slice(5, 10).replace('-', ''), tb, extra, classes: null })
const rows: QuotaRows = {
  template: 'quota', closed: false, pre: [],
  lead: [scan('2026-08-31T1200', 50, { a: 10, still: 5 })],
  rows: [scan('2026-09-07T1200', 60, { a: 15, still: 5 }), scan('2026-09-14T1200', 58, { a: 15.5, b: 20, still: 5 })],
}
const text = (quotas: 'runway-hue' | 'arrow-chip' | 'off') =>
  opText(rows, '2026-09', cfg, { plotUrl: null, prevUrl: null }, { ...DEFAULT_PARAMS, layout: 'pools', quotas }).replace(/\]\([^)]*\)/g, ']').split('\n')

const WEEKS = [
  '*Weekly changes*',
  ':arrow_deg60: [wk of 9/7]: **+15.0 TiB** · [main] +10.0 · [z] +5.0',
  ':arrow_deg-30: [wk of 9/14] _(partial)_: **−1.5 TiB** · [main] −2.0 · new: [b] 20',
]

describe("the OP's per-pool layout", () => {
  it("totals every bucket, a bucket's first scan counting as new rather than growth", () => {
    expect(text('runway-hue')).toEqual([
      ':arrow_deg50: **+13.5 TiB** [month-to-date] · 98 TiB total · [dashboard]',
      '_as of 9/14 12:00Z_',
      '',
      '*Buckets* (Δ month-to-date)',
      ':runway-8: [main] (+8.0): 58.0% of 100Ti (42.0 Ti free)',
      ':runway-star-6: [z] (+5.5): [a] 16, [b] 20 · 35.5% of 100Ti (64.5 Ti free), +2.9 Ti/d [over 7d], ≈22d to full',
      ':runway-diamond-8: [still]: 5% of 100Ti',
      '',
      ...WEEKS,
    ])
  })
  it('says what the chips mean, under the heading, only when the marks are chips', () => {
    expect(text('arrow-chip').slice(3, 5)).toEqual([
      '*Buckets* (Δ month-to-date)',
      '_Color: days until full. Arrow: growth rate, the fastest over the last 7 days (a span under a day only once it added ¼ of the free space)._',
    ])
    expect(text('runway-hue')[4]).toEqual(':runway-8: [main] (+8.0): 58.0% of 100Ti (42.0 Ti free)')
  })
  it("links each pool's name to its diff, and its runway's look-back to the diff over it: a bucket's under its path, a zone's as its bucket group (`?g=`)", () => {
    const lines = opText(rows, '2026-09', cfg, { plotUrl: null, prevUrl: null }, { ...DEFAULT_PARAMS, layout: 'pools', quotas: 'runway-hue' }).split('\n')
    // the Buckets list: month-to-date, since the lead-in day's scan
    expect(lines[5]).toEqual(
      ':runway-star-6: [z](https://x.test/?d=0914-14d&g=z#over-time) (+5.5): [a](https://x.test/a?d=0914-14d#over-time) 16, ' +
        '[b](https://x.test/b?d=0914-14d#over-time) 20 · 35.5% of 100Ti (64.5 Ti free), +2.9 Ti/d [over 7d](https://x.test/?d=0914-7d&g=z#over-time), ≈22d to full',
    )
    // the weeks: each over its week
    expect(lines.slice(lines.indexOf('*Weekly changes*') + 1)).toEqual([
      ':arrow_deg60: [wk of 9/7](https://x.test/?d=0907-7d#over-time): **+15.0 TiB** · [main](https://x.test/main?d=0907-7d#over-time) +10.0 · ' +
        '[z](https://x.test/?d=0907-7d&g=z#over-time) +5.0',
      ':arrow_deg-30: [wk of 9/14](https://x.test/?d=0914-7d#over-time) _(partial)_: **−1.5 TiB** · [main](https://x.test/main?d=0914-7d#over-time) −2.0 · ' +
        'new: [b](https://x.test/b?d=0914-7d#over-time) 20',
    ])
  })
  it('keeps the lines without marks when the quota marks are off', () => {
    expect(text('off').slice(4, 7)).toEqual([
      '[main] (+8.0): 58.0% of 100Ti (42.0 Ti free)',
      '[z] (+5.5): [a] 16, [b] 20 · 35.5% of 100Ti (64.5 Ti free), +2.9 Ti/d [over 7d], ≈22d to full',
      '[still]: 5% of 100Ti',
    ])
  })
  it("moves a quota over storage classes by those classes alone (hf: one bucket, public and private pools)", () => {
    const byClass: DigestCfg = { ...cfg, primary: 'org', buckets: { org: { label: 'org', path: null, zone: null, quotas: [
      { bytes: 100 * TIB, name: '100 TiB public', short: 'pub', classes: [1] }, { bytes: 100 * TIB, name: '100 TiB private', short: 'priv', classes: [5] },
    ] } } }
    const at = (s: string, pub: number, priv: number): QuotaScan => ({ ...scan(s, pub + priv + 1, {}), classes: { 1: pub, 5: priv, 6: 1 } })
    const m: QuotaRows = { template: 'quota', closed: false, pre: [], lead: [at('2026-08-31T1200', 15, 4)], rows: [at('2026-09-07T1200', 55, 4), at('2026-09-14T1200', 55, 3)] }
    const lines = opText(m, '2026-09', byClass, { plotUrl: null, prevUrl: null }, { ...DEFAULT_PARAMS, layout: 'pools', quotas: 'off' })
      .replace(/\]\([^)]*\)/g, ']').split('\n')
    // a quota not shown as `100Ti` (`pub`) keeps its size: its share alone wouldn't say it
    expect(lines.slice(4, 6)).toEqual(['[org] 55 Ti (+40.0) · 55.0% of pub (45.0 Ti free)', '[org] 3 Ti (−1.0) · 3% of priv'])
    // each week names the pools that moved by their own classes, not the bucket's whole change
    expect(lines.slice(lines.indexOf('*Weekly changes*') + 1).map(l => l.slice(l.indexOf(' ') + 1))).toEqual([
      '[wk of 9/7]: **+40.0 TiB** · [org (pub)] +40.0',
      '[wk of 9/14] _(partial)_: **−1.0 TiB** · [org (priv)] −1.0',
    ])
  })
})
