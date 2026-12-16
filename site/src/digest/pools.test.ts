/** The quota-pressure variants (specs/digest-quota-pressure.md) over the `cw-sep` parity fixture: `main` (main-data)
 * 790 of 910 TiB, `hot` (hot-data) 99.5 of 100 TiB at the month's last scan; `more-data` has no quota. */
import { describe, expect, it } from 'vitest'
import { DEFAULT_PARAMS, type DigestCfg, type DigestParams, type DigestRows, imageRequest, opText } from './index'
import type { QuotaRows, QuotaScan } from './quota'
import { growth, mark, pools, quotaLine, runway, RUNWAY_RULES, runwayHue, runwayMark, runwayRules, runwayText, shownDays } from './pools'

interface Fs { readFile(p: string, enc: 'utf8'): Promise<string> }
const fsp = () => import(/* @vite-ignore */ 'node:fs/promises' as string) as Promise<Fs>
const load = async () =>
  JSON.parse(await (await fsp()).readFile(new URL('../../../cloud/tests/fixtures/digest/parity/cw-sep.json', import.meta.url).pathname, 'utf8')) as
    { cfg: DigestCfg; month: string; rows: DigestRows }

const links = { plotUrl: null, prevUrl: null }
const TIB = 1024 ** 4

describe('quota pressure', () => {
  it('marks: red at the alert share or the quota, orange within 10 points below', () => {
    expect([mark(49.9, 90), mark(50, 90), mark(79.9, 90), mark(80, 90), mark(89.9, 90), mark(90, 90), mark(100, 100), mark(99, 100)]).toEqual([
      ':large_green_circle: ', ':large_yellow_circle: ', ':large_yellow_circle: ', ':large_orange_circle: ', ':large_orange_circle: ', ':red_circle: ',
      ':red_circle: ', ':large_orange_circle: ',
    ])
  })

  it('the OP gains a quota line under the headline: most full first, marked, with headroom', async () => {
    const f = await load()
    const at = (p: Partial<DigestParams>) => opText(f.rows, f.month, f.cfg, links, { ...DEFAULT_PARAMS, ...p }).split('\n')
    const off = at({})
    const on = at({ quotas: 'circles' })
    expect(on).toEqual([off[0], '*Quotas:* :red_circle: hot 99.5% of 100Ti (0.5 Ti free) · :large_orange_circle: main 86.8% of 1P (120.0 Ti free)', ...off.slice(1)])
    expect(at({ quotas: 'circles', alertAt: 100 })[1]).toBe('*Quotas:* :large_orange_circle: hot 99.5% of 100Ti (0.5 Ti free) · :large_yellow_circle: main 86.8% of 1P (120.0 Ti free)')
  })

  it('a zone sums its buckets against its quota; an overage reads "over"; a quiet pool is its share of its quota, no headroom', async () => {
    const f = await load()
    const rows = f.rows as QuotaRows
    const last = { ...rows.rows[rows.rows.length - 1], extra: { 'hot-data': 101, 'more-data': 2.4 } }
    const zoned: DigestCfg = {
      ...f.cfg,
      buckets: {
        ...f.cfg.buckets,
        'main-data': { ...f.cfg.buckets['main-data'], zone: 'z' },
        'more-data': { label: 'more', path: null, zone: 'z', quotas: f.cfg.buckets['main-data'].quotas },
        'cold-data': { label: 'cold', path: null, zone: null, quotas: [{ bytes: 100 * TIB, name: '100 TiB', short: '100Ti', classes: [] }] },
      },
    }
    // z = main 790 + more 2.4 of 910; cold isn't in the scan (no clause)
    expect(quotaLine(last, zoned, 90)).toBe('*Quotas:* :red_circle: hot 101.0% of 100Ti (1.0 Ti over) · :large_orange_circle: z 87.1% of 1P (117.6 Ti free)')
    expect(quotaLine({ ...last, tb: 100 }, zoned, 90)).toBe('*Quotas:* :red_circle: hot 101.0% of 100Ti (1.0 Ti over) · :large_green_circle: z 11% of 1P')
    // a zone goes by its bare name (`z`), unless a bucket's own pool already does (`z zone`)
    const clash: DigestCfg = { ...zoned, buckets: { ...zoned.buckets, 'cold-data': { ...zoned.buckets['cold-data'], label: 'z' } } }
    expect(pools(clash).map(p => p.name)).toEqual(pools(zoned).map(p => (p.name === 'z' ? 'z zone' : p.name === 'cold' ? 'z' : p.name)))
  })

  it('runway: the fastest fill since any scan of the last 7 days, under a day only once it added ¼ of what is free; marks by runway, ≥ 95% never calmer than orange (digest_quota)', async () => {
    const f = await load()
    const D = 86400_000
    const H = 3600_000
    const t = Date.UTC(2026, 8, 23, 12)
    // the rate with the look-back it spans and the point it was measured from; a tie names the longest
    expect(growth([[t - 7 * D, 80], [t - 3 * D, 80], [t - D, 80]], t, 90, 10)).toEqual([10, '1d', t - D])
    expect(growth([[t - 7 * D, 46], [t - 3 * D, 77], [t - D, 83]], t, 85, 15)).toEqual([39 / 7, '7d', t - 7 * D])
    expect(growth([[t - 7 * D, 76], [t - 3 * D, 84], [t - D, 88]], t, 90, 10)).toEqual([2, '7d', t - 7 * D])
    // every scan counts, not just 1, 3 and 7 days back: the steepest is 2 days back, and a missed scan names its span
    expect(growth([[t - 7 * D, 80], [t - 2 * D, 80], [t - D, 87]], t, 90, 10)).toEqual([5, '2d', t - 2 * D])
    expect(growth([[t - 7 * D, 89], [t - D - 6 * H, 80]], t, 90, 10)).toEqual([8, '1d6h', t - D - 6 * H])
    // nothing older than the latest scan at or before 7 days back: a 9-day-old low doesn't count
    expect(growth([[t - 9 * D, 0], [t - 7 * D, 83]], t, 90, 10)).toEqual([1, '7d', t - 7 * D])
    // under a day back, a span counts only once it added a quarter of what's free (here 40): 12 hours that added 10
    // do, 6 that added 9.9 don't; a scan that drifted a minute (23h59m) reads `1d` and counts as one
    expect(growth([[t - D, 58], [t - 12 * H, 50]], t, 60, 40)).toEqual([20, '12h', t - 12 * H])
    expect(growth([[t - D, 58], [t - 6 * H, 50.1]], t, 60, 40)).toEqual([2, '1d', t - D])
    expect(growth([[t - 12 * H, 50.1], [t - 6 * H, 55]], t, 60, 40)).toBe(null)
    expect(growth([[t - 23 * H - 59 * 60_000, 59]], t, 60, 40)).toEqual([1 / (86340_000 / D), '1d', t - 23 * H - 59 * 60_000])
    expect([runway(15, [5, '3d', t]), runway(15, [0, '1d', t]), runway(15, [-2, '7d', t]), runway(15, null), runway(-1.3, [4, '1d', t])]).toEqual([
      { days: 3, growth: 5, span: '3d', since: t }, { days: Infinity, growth: 0, span: '1d', since: t },
      { days: Infinity, growth: -2, span: '7d', since: t }, { days: Infinity, growth: null, span: null, since: null },
      { days: 0, growth: 4, span: '1d', since: t },
    ])
    const [R, O, Y, G] = [':red_circle: ', ':large_orange_circle: ', ':large_yellow_circle: ', ':large_green_circle: ']
    const marks = ([[0, 101], [2.9, 50], [3, 50], [13.9, 50], [14, 50], [14, 95], [29.9, 50], [30, 50], [Infinity, 88.5], [Infinity, 96]] as [number, number][])
      .map(([days, pct]) => runwayMark({ days, growth: 1 }, pct))
    expect(marks).toEqual([R, R, O, O, Y, O, Y, G, G, O])
    expect([{ days: 8.2, growth: 4.1, span: '3d' }, { days: 0.5, growth: 30, span: '12h' }, { days: 59.9, growth: 1, span: '7d' },
      { days: 8.2, growth: 4.1 }, { days: 60, growth: 1, span: '7d' }, { days: Infinity, growth: 0, span: '1d' }, { days: 0, growth: 4, span: '1d' }]
      .map(r => runwayText(r, f.cfg))).toEqual([', +4.1 Ti/d over 3d, ≈8d to full', ', +30.0 Ti/d over 12h, ≈<1d to full',
      ', +1.0 Ti/d over 7d, ≈60d to full', ', +4.1 Ti/d, ≈8d to full', '', '', ''])
    // `runway_text_days` moves the cutoff: under 30 days, the 59.9-day pool's text goes; at 90, the 60-day one's comes
    const [near, far] = [{ ...f.cfg, runway_text_days: 30 }, { ...f.cfg, runway_text_days: 90 }]
    expect(([[29.9, near], [59.9, near], [60, far], [90, far]] as [number, typeof f.cfg][]).map(([days, c]) => runwayText({ days, growth: 1, span: '7d' }, c)))
      .toEqual([', +1.0 Ti/d over 7d, ≈30d to full', '', ', +1.0 Ti/d over 7d, ≈60d to full', ''])
    // given the pool's url over the look-back, `over Nd` links it
    expect(runwayText({ days: 8.2, growth: 4.1, span: '3d' }, f.cfg, 'https://x.test/?d=0914-3d&g=z#over-time'))
      .toEqual(', +4.1 Ti/d [over 3d](https://x.test/?d=0914-3d&g=z#over-time), ≈8d to full')
  })

  it('a look-back of a day or more that reads a fill counts only while the pool’s recent rate is at least trend_share of its own (digest_quota._growth, #114, #122)', () => {
    const D = 86400_000
    const H = 3600_000
    const t = Date.UTC(2026, 8, 23, 12)
    const burst: [number, number][] = [[t - 7 * D, 50], [t - 3 * D, 50], [t - 2 * D, 80], [t - D, 80], [t - 6 * H, 80]]
    // flat for its last day and at its latest scan: it reads flat, from after the burst; with the rule off
    // (`trend_share: null`) the burst 2–3 days back still sets the rate
    expect(growth(burst, t, 80, 20)).toEqual([0, '2d', t - 2 * D])
    expect(growth(burst, t, 80, 20, { ...RUNWAY_RULES, trend_share: null })).toEqual([10, '3d', t - 3 * D])
    // a trickle at its latest scan (0.04 a day, against the burst's 10) reads as the trickle; a real restart (2 a day)
    // brings the burst's look-back back
    expect(growth(burst, t, 80.01, 19.99)).toEqual([80.01 - 80, '1d', t - D])
    expect(growth(burst, t, 80.5, 19.5)).toEqual([30.5 / 3, '3d', t - 3 * D])
    // flat at its latest scan but up over its last day: counting
    expect(growth([[t - 3 * D, 50], [t - D, 70], [t - 6 * H, 80]], t, 80, 20)).toEqual([10, '3d', t - 3 * D])
    // the share is the config's: at half the look-back's rate, that restart isn't enough
    expect(growth(burst, t, 80.5, 19.5, { ...RUNWAY_RULES, trend_share: 0.5 })).toEqual([0.5, '1d', t - D])
    // a draining pool keeps its (negative) rate, so its arrow points down; after a cleanup, the fill before it doesn't count
    expect(growth([[t - 3 * D, 90], [t - D, 85], [t - 6 * H, 82]], t, 80, 20)).toEqual([-10 / 3, '3d', t - 3 * D])
    expect(growth([[t - 3 * D, 50], [t - D, 90], [t - 6 * H, 82]], t, 80, 20)).toEqual([-10, '1d', t - D])
  })

  it('a trickle after a burst reads as the trickle: hf’s private pool, 80 TB on 12/5, then 1.9 GB and 9.3 GB (#122)', () => {
    const at = (day: number, hour: number) => Date.UTC(2026, 11, day, hour)
    const pts: [number, number][] = [[at(4, 8), 0.77], [at(5, 8), 80.77], [at(6, 8), 80.77], [at(7, 8), 80.77], [at(8, 16), 80.7719], [at(9, 8), 80.7812], [at(9, 13), 80.7812]]
    const days = (rules: typeof RUNWAY_RULES) => pts.slice(1).map(([t, v], i) =>
      shownDays(runway(100.1 - v, growth(pts.slice(0, i + 1), t, v, 100.1 - v, rules)).days))
    expect(days(RUNWAY_RULES)).toEqual([0, Infinity, Infinity, 13564, 3450, 3809])
    // with the rule off, the burst says about a day to full for as long as it is in reach
    expect(days({ ...RUNWAY_RULES, trend_share: null })).toEqual([0, 0, 0, 1, 1, 1])
  })

  it('a slow, steady climb counts however small beside the quota (cw’s w04a: half a GiB a day of 100 TiB)', () => {
    const D = 86400_000
    const t = Date.UTC(2026, 8, 23, 12)
    const perDay = 2 ** -11
    const climb: [number, number][] = [...[7, 6, 5, 4, 3, 2, 1].map(d => [t - d * D, 0.25 - d * perDay] as [number, number]), [t - D / 4, 0.25 - perDay / 4]]
    expect(growth(climb, t, 0.25, 99.75)).toEqual([perDay, '7d', t - 7 * D])
  })

  it('a pool that writes 10 of its 100 every 3 days stays on alert between writes, by its bursts’ pattern (repeat_days)', () => {
    const levels = (rules: typeof RUNWAY_RULES): [number, number[]][] => {
      const t0 = Date.UTC(2026, 8, 23, 12)
      const pts: [number, number][] = []
      const out: [number, number[]][] = []
      let v = 20
      for (let s = -28; v < 100; s++) {
        const t = t0 + s * 6 * 3600_000
        const since = ((s % 12) + 12) % 12
        if (since === 0) {
          v += 10
          if (v >= 100) break
          out.push([v, []])
        }
        if (shownDays(runway(100 - v, growth(pts, t, v, 100 - v, rules)).days) <= 3) out[out.length - 1][1].push(6 * since)
        pts.push([t, v])
      }
      return out.filter(([, on]) => on.length)
    }
    expect(levels(RUNWAY_RULES)).toEqual([[60, [0, 6, 12]], [70, [0, 6, 12, 18]], [80, [0, 6, 12, 18]], [90, [0, 6, 12, 18, 24, 30, 36, 42]]])
    // without it, between bursts a pool reads as stopped (`trend_share`'s cost, #122)
    expect(levels({ ...RUNWAY_RULES, repeat_days: null })).toEqual([[60, [0, 6, 12]], [70, [0, 6, 12, 18]], [80, [0, 6, 12, 18]], [90, [0, 6, 12, 18]]])
    expect(levels({ ...RUNWAY_RULES, trend_share: null, repeat_days: null })).toEqual([
      [60, [0, 6, 12]], [70, [0, 6, 12, 18]], [80, [0, 6, 12, 18, 24, 30]], [90, [0, 6, 12, 18, 24, 30, 36, 42, 48, 54, 60, 66]]])
  })

  it('repeated bursts are a trend and one burst is not: repeat_days, repeat_share, repeat_quiet (digest_quota._repeats)', () => {
    const t = Date.UTC(2026, 8, 23, 12)
    const ago = (days: number) => t - days * 86400_000
    /** A pool at 20 of its 100, scanned daily for 14 days, that added each of `writes` ([days ago, size]). */
    const read = (writes: [number, number][], rules: Partial<typeof RUNWAY_RULES> = {}) => {
      const at = (d: number) => writes.reduce((v, [w, x]) => v + (w >= d ? x : 0), 20)
      const pts = [14, 13, 12, 11, 10, 9, 8, 7, 6, 5, 4, 3, 2, 1].map((d): [number, number] => [ago(d), at(d)])
      return growth(pts, t, at(0), 100 - at(0), { ...RUNWAY_RULES, ...rules })
    }
    // 20 every 3 days, the last 2 days ago: 40 since the first one ended, 8 days back (past `reach_days`)
    const three: [number, number][] = [[8, 20], [5, 20], [2, 20]]
    expect(read(three)).toEqual([5, '8d', ago(8)])
    expect(read(three, { repeat_days: null })).toEqual([0, '2d', ago(2)])
    // quiet for up to 1.5 times its longest gap, then it has missed its own next write: stopped
    expect(read([[10, 20], [7, 20], [4, 20]])).toEqual([4, '10d', ago(10)])
    expect(read([[11, 20], [8, 20], [5, 20]])).toEqual([0, '5d', ago(5)])
    expect(read([[10, 20], [7, 20], [4, 20]], { repeat_quiet: 1 })).toEqual([0, '4d', ago(4)])
    // one burst is no pattern, nor is one after a write a tenth its size, unless the config calls that comparable
    expect(read([[2, 60]])).toEqual([0, '2d', ago(2)])
    expect(read([[5, 5], [2, 55]])).toEqual([0, '2d', ago(2)])
    expect(read([[5, 5], [2, 55]], { repeat_share: 0.05 })).toEqual([11, '5d', ago(5)])
    // only writes in reach count, and a cleanup since that undid the fill leaves none to read
    expect(read(three, { repeat_days: 3 })).toEqual([0, '2d', ago(2)])
    expect(read([[8, 20], [5, 20], [3, -45], [2, 20]])).toEqual([0, '2d', ago(2)])
  })

  it('the runway rules are config knobs: reach, the short look-back and its share, the trend share (digest.RunwayRules)', () => {
    const D = 86400_000
    const H = 3600_000
    const t = Date.UTC(2026, 8, 23, 12)
    const climb: [number, number][] = [[t - 7 * D, 0], [t - 3 * D, 50], [t - 2 * D, 60], [t - D, 70]]
    expect(growth(climb, t, 80, 20)).toEqual([80 / 7, '7d', t - 7 * D])
    expect(growth(climb, t, 80, 20, { ...RUNWAY_RULES, reach_days: 2 })).toEqual([10, '2d', t - 2 * D])
    const near: [number, number][] = [[t - D, 76], [t - 12 * H, 76], [t - 6 * H, 79]]
    expect(growth(near, t, 80, 20)).toEqual([4, '1d', t - D])
    expect(growth(near, t, 80, 20, { ...RUNWAY_RULES, short_days: 0.5, short_share: 0.5 })).toEqual([8, '12h', t - 12 * H])
    expect(growth(near, t, 80, 20, { ...RUNWAY_RULES, short_share: 0 })).toEqual([8, '12h', t - 12 * H])
    // a config's `runway` block overlays the defaults; absent, the defaults
    const base = { template: 'quota', title: '', site_url: '', host: '', unit: { name: 'TiB', bytes: 2 ** 40, short: 'Ti' }, primary: null, buckets: {}, prices: {}, icons_base: '' } as DigestCfg
    expect(runwayRules(base)).toEqual({ reach_days: 7, short_days: 1, short_share: 0.25, trend_share: 0.01, repeat_days: 14, repeat_share: 0.5, repeat_quiet: 1.5 })
    expect(runwayRules({ ...base, runway: { reach_days: 3, trend_share: null } })).toEqual({ ...RUNWAY_RULES, reach_days: 3, trend_share: null })
  })

  it('a runway as shown: rounded half to even, 0 under a day, not filling as is (digest_quota.shown_days, what alert_days reads)', () => {
    expect([0.4, 2.5, 3.0, 3.47, 3.5, 3.6, Infinity].map(shownDays)).toEqual([0, 2, 3, 3, 4, 4, Infinity])
  })

  it('runway-hue: :runway-N: one more than the cut points reached; ≥ 95% never calmer than 3 (digest_quota._runway_hue)', () => {
    const days = [0, 1.79, 1.8, 2.9, 3, 5.9, 6, 9.9, 10, 18.9, 19, 32.9, 33, 59.9, 60, Infinity]
    expect(days.map(d => runwayHue({ days: d, growth: 1 }, 50))).toEqual([1, 1, 2, 2, 3, 3, 4, 4, 5, 5, 6, 6, 7, 7, 8, 8].map(n => `:runway-${n}: `))
    expect(([[Infinity, 94.9], [Infinity, 95], [2, 99], [0, 101]] as [number, number][]).map(([d, pct]) => runwayHue({ days: d, growth: 1 }, pct)))
      .toEqual([':runway-8: ', ':runway-3: ', ':runway-2: ', ':runway-1: '])
  })

  it('runway-hue: a shape names its own emoji at each step; a circle or no shape is the plain mark (digest_quota._runway_hue)', () => {
    const days = [0, 1.8, 3, 6, 10, 19, 33, 60]
    for (const s of ['square', 'diamond', 'triangle', 'star'] as const) {
      expect(days.map(d => runwayHue({ days: d, growth: 1 }, 50, s))).toEqual([1, 2, 3, 4, 5, 6, 7, 8].map(n => `:runway-${s}-${n}: `))
      expect(runwayHue({ days: Infinity, growth: 0 }, 95, s)).toBe(`:runway-${s}-3: `)
    }
    expect([runwayHue({ days: 3, growth: 1 }, 50), runwayHue({ days: 3, growth: 1 }, 50, 'circle')]).toEqual([':runway-3: ', ':runway-3: '])
  })

  it('a pool takes its bucket’s shape, a zone its members’; absent is a circle; only runway-hue draws it', async () => {
    const f = await load()
    const rows = f.rows as QuotaRows
    const last = rows.rows[rows.rows.length - 1]
    const q = f.cfg.buckets['main-data'].quotas
    const cfg: DigestCfg = { ...f.cfg, buckets: {
      'main-data': { ...f.cfg.buckets['main-data'] },
      'hot-data': { label: 'hot', path: null, zone: 'z', quotas: q, shape: 'star' },
      'more-data': { label: 'more', path: null, zone: 'z', quotas: q, shape: 'star' },
    } }
    const marks = (m: 'runway' | 'runway-hue') => quotaLine(last, cfg, 90, m, [last]).slice('*Quotas:* '.length).split(' · ').map(c => c.split(' ').slice(0, 2).join(' '))
    expect(marks('runway-hue')).toEqual([':runway-8: main', ':runway-star-8: z'])
    expect(marks('runway')).toEqual([':large_green_circle: main', ':large_green_circle: z'])
  })

  it('the runway quota line looks back into the previous month: day 2 of November sees October’s 7-day fill', async () => {
    const f = await load()
    const s = (scan: string, hot: number): QuotaScan => ({ scan, slug: null, tb: 790, extra: { 'hot-data': hot }, classes: null })
    const m: QuotaRows = { template: 'quota', closed: false, pre: [s('2026-10-26T1201', 42)], lead: [s('2026-10-31T1201', 81.8)], rows: [s('2026-11-01T1201', 81.9), s('2026-11-02T1201', 82)] }
    const line = (rows: QuotaRows) => opText(rows, '2026-11' as typeof f.month, f.cfg, links, { ...DEFAULT_PARAMS, quotas: 'runway' }).split('\n')[1]
    // +0.1 Ti/d within November, but 42 → 82 over the week before: orange by the 7-day rate, 18 Ti free ≈ 3 days
    expect(line(m)).toBe('*Quotas:* :large_green_circle: main 86.8% of 1P (120.0 Ti free) · :large_orange_circle: hot 82.0% of 100Ti (18.0 Ti free), +5.7 Ti/d [over 7d](https://cw.example.org/hot-data?d=2611021201-7d#over-time), ≈3d to full')
    // without the previous month's scans it would read calm
    expect(line({ ...m, pre: [] })).toBe('*Quotas:* :large_green_circle: main 86.8% of 1P (120.0 Ti free) · :large_green_circle: hot 82.0% of 100Ti (18.0 Ti free)')
  })

  it('the runway quota line: the replies’ order, a flat full pool green, a filling one red with its rate', async () => {
    const f = await load()
    const s = (scan: string, hot: number): QuotaScan => ({ scan, slug: null, tb: 790, extra: { 'hot-data': hot }, classes: null })
    const seen = [s('2026-09-01T0001', 50), s('2026-09-05T0001', 80), s('2026-09-07T0001', 90), s('2026-09-08T0001', 99.5)]
    const last = seen[seen.length - 1]
    // main flat at 86.8%: never filling, green; hot +9.5 Ti over the last day with 0.5 Ti free: red, under a day
    expect(quotaLine(last, f.cfg, 90, 'runway', seen)).toBe(
      '*Quotas:* :large_green_circle: main 86.8% of 1P (120.0 Ti free) · :red_circle: hot 99.5% of 100Ti (0.5 Ti free), +9.5 Ti/d [over 1d](https://cw.example.org/hot-data?d=2609080001-1d#over-time), ≈<1d to full')
    // no history: nothing filling; hot ≥ 95% stays orange
    expect(quotaLine(last, f.cfg, 90, 'runway', [last])).toBe(
      '*Quotas:* :large_green_circle: main 86.8% of 1P (120.0 Ti free) · :large_orange_circle: hot 99.5% of 100Ti (0.5 Ti free)')
    // `runway-hue`: the same order and text, as `:runway-N:` steps
    expect(quotaLine(last, f.cfg, 90, 'runway-hue', seen)).toBe(
      '*Quotas:* :runway-8: main 86.8% of 1P (120.0 Ti free) · :runway-1: hot 99.5% of 100Ti (0.5 Ti free), +9.5 Ti/d [over 1d](https://cw.example.org/hot-data?d=2609080001-1d#over-time), ≈<1d to full')
    // `circles` ignores the history: most full first, by share
    expect(quotaLine(last, f.cfg, 90, 'circles', seen)).toBe(
      '*Quotas:* :red_circle: hot 99.5% of 100Ti (0.5 Ti free) · :large_orange_circle: main 86.8% of 1P (120.0 Ti free)')
  })

  it('the pools plot: every pool’s used bytes per scan against its quota, the alert share, the same diff', async () => {
    const f = await load()
    const usage = imageRequest(f.rows, f.month, f.cfg, DEFAULT_PARAMS)
    const req = imageRequest(f.rows, f.month, f.cfg, { ...DEFAULT_PARAMS, plot: 'pools', alertAt: 85 })
    const pools = req.pools as { name: string; quota: number; points: { scan: string; bytes: number }[] }[]
    expect([req.kind, req.alert_pct, req.diff, pools.map(p => [p.name, p.quota, p.points[p.points.length - 1]])]).toEqual([
      'pools', 85, usage.diff,
      [['main', 910 * TIB, { scan: '2026-09-08T0001', bytes: 790 * TIB }], ['hot', 100 * TIB, { scan: '2026-09-08T0001', bytes: 99.5 * TIB }]],
    ])
    expect(pools[0].points.map(p => p.scan)).toEqual((usage.points as { scan: string }[]).map(p => p.scan))
    expect('kind' in usage).toBe(false)
  })
})
