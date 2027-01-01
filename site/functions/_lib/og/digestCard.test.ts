/** The digest image: its chart and map texts, and the PNG it rasterizes to
 * (written to `tmp/digest-sample.png` for a look). */
import { beforeAll, describe, expect, it } from 'vitest'
import { digestSvg, fmtCount, fmtIn, fmtT, mapSvg, niceTicks, poolsSvg, spread, TIER_COLORS, tiersSvg, yRange, type DigestCardInput, type PoolsCardInput, type TiersCardInput } from './digestCard'
import { ensureWasm, svgToPng } from './render'
import { diffRoot } from '../../../src/diffStyle'
import type { DiffData } from '../../../src/diffModel'

interface Fs { mkdir(p: string, o: { recursive: boolean }): Promise<unknown>; readFile(p: string): Promise<Uint8Array>; writeFile(p: string, d: Uint8Array): Promise<void> }
const fsp = () => import(/* @vite-ignore */ 'node:fs/promises' as string) as Promise<Fs>

const T = 2 ** 40
const day = (d: number, h = 0) => Date.UTC(2026, 9, d, h)

const data: DiffData = {
  prev: '2026-09-30T1200', curr: '2026-10-14T1200',
  bytes_before: 800 * T, bytes_after: 830 * T, objects_before: 10, objects_after: 12, expansions: 0,
  truncated: false, threshold: 1, lookups: 0, lookups_capped: false,
  rows: [
    { path: 'checkpoints', depth: 1, kind: 'dir', status: 'changed', bytes_before: 500 * T, bytes_after: 560 * T, objects_before: 5, objects_after: 7 },
    { path: 'checkpoints/run-a', depth: 2, kind: 'dir', status: 'added', bytes_before: 0, bytes_after: 60 * T, objects_before: 0, objects_after: 2 },
    { path: 'scratch', depth: 1, kind: 'dir', status: 'changed', bytes_before: 300 * T, bytes_after: 270 * T, objects_before: 5, objects_after: 5 },
  ],
}

const input = (diff: boolean): DigestCardInput => ({
  title: 'Usage — October 2026', note: 'example.org · bucket · TiB',
  points: [{ t: day(1), bytes: 800 * T }, { t: day(7), bytes: 850 * T }, { t: day(14), bytes: 830 * T }],
  from: day(1) - 16 * 3600_000, to: day(31, 16),
  quota: { bytes: 1000 * T, name: '1 PiB' },
  diff: diff ? { root: diffRoot(data, 'delta', true, false, 'bucket')!.root, title: 'What changed in bucket — 9/30 → 10/14' } : null,
})

const texts = (svg: string) => [...svg.matchAll(/<text [^>]*>([^<]*)<\/text>/g)].map(m => m[1])

describe('niceTicks', () => {
  it('steps by 1, 2, 2.5 or 5 × 10^k', () => {
    expect(niceTicks(720, 920)).toEqual([750, 800, 850, 900])
    expect(niceTicks(0, 1)).toEqual([0, 0.2, 0.4, 0.6, 0.8, 1])
    expect(niceTicks(3, 17)).toEqual([5, 7.5, 10, 12.5, 15])
    expect(Object.is(niceTicks(-1, 10)[0], 0)).toBe(true)  // never -0 (labelled `-0`)
  })
})

describe('yRange', () => {
  it('spans at least 1% of the top value, centred on the data (a +520 MiB change on 262 TiB is no cliff)', () => {
    // 1% of 261.9 = 2.619 around the data's middle 261.87 → [260.5605, 263.1795], then the 8% / 6% margins.
    expect(yRange([261.84, 261.9], null).map(v => +v.toFixed(5))).toEqual([260.35098, 263.33664])
  })
  it('a range wider than 1% is the data plus margins, unchanged', () => {
    expect(yRange([10, 20], null)).toEqual([10 - 0.8, 20 + 0.6])
    expect(yRange([10, 12], 20)).toEqual([10 - 0.8, 20 + 0.6])
  })
})

describe('digestSvg', () => {
  it('draws the chart: y ticks, Monday x ticks, the quota and the latest call-out', () => {
    expect(texts(digestSvg(input(false)))).toEqual([
      'Usage — October 2026', 'example.org · bucket · TiB',
      '800', '850', '900', '950', '1,000',
      '10/5', '10/12', '10/19', '10/26',
      '1 PiB quota', '830 TiB · 83%',
    ])
  })
  it("over a window reaching back before the month: the month shaded from its start, a rule there, both months named", () => {
    const sep = (d: number) => Date.UTC(2026, 8, d)
    const svg = digestSvg({ ...input(false), from: sep(14) - 16 * 3600_000, month: day(1), points: [{ t: sep(14), bytes: 800 * T }, ...input(false).points] })
    expect(texts(svg)).toEqual([
      'Usage — October 2026', 'example.org · bucket · TiB',
      '← Sep', 'Oct →',
      '800', '850', '900', '950', '1,000',
      '9/14', '9/21', '9/28', '10/5', '10/12', '10/19', '10/26',
      '1 PiB quota', '830 TiB · 83%',
    ])
    expect(svg.match(/fill-opacity="0.045"/g)?.length).toBe(1)
    // a span that is just the month: no shading, no rule
    expect(digestSvg({ ...input(false), month: day(1) })).toEqual(digestSvg(input(false)))
  })
  it('in decimal TB (`units: TB`): the axis, quota share and call-out', () => {
    const TB = 1e12
    expect(texts(digestSvg({
      ...input(false), note: 'example.org · TB', units: 'TB',
      points: [{ t: day(1), bytes: 15 * TB }, { t: day(7), bytes: 15.2 * TB }, { t: day(14), bytes: 15.4 * TB }],
      quota: { bytes: 253 * TB, name: '253 TB public' },
    }))).toEqual([
      'Usage — October 2026', 'example.org · TB',
      '0', '50', '100', '150', '200', '250',
      '10/5', '10/12', '10/19', '10/26',
      '253 TB public quota', '15.4 TB · 6%',
    ])
  })
  it('in GB (`units: GB`, a store of about a terabyte), with no quota and no map: the axis and the call-out', () => {
    const GB = 1e9
    expect(texts(digestSvg({
      ...input(false), title: 'Storage — October 2026', note: 'example.org · GB', units: 'GB', quota: null,
      points: [{ t: day(1), bytes: 942.6 * GB }, { t: day(7), bytes: 944.1 * GB }, { t: day(14), bytes: 951.3 * GB }],
    }))).toEqual([
      'Storage — October 2026', 'example.org · GB',
      '942', '944', '946', '948', '950', '952',
      '10/5', '10/12', '10/19', '10/26',
      '951 GB',
    ])
  })
  it('draws the object count under the chart when every point has one (the dates move under it)', () => {
    const objects = [1_200_000, 1_230_000, 1_250_000]
    const counted = { ...input(false), points: input(false).points.map((p, i) => ({ ...p, objects: objects[i] })) }
    expect(texts(digestSvg(counted))).toEqual([
      'Usage — October 2026', 'example.org · bucket · TiB',
      '800', '850', '900', '950', '1,000',
      '1 PiB quota', '830 TiB · 83%',
      '1.2M', '1.22M', '1.24M',
      '10/5', '10/12', '10/19', '10/26',
      'objects', '1.25M objects',
    ])
    // one point without a count: the bytes chart alone, as before
    expect(digestSvg({ ...counted, points: [{ t: day(1), bytes: 800 * T }, ...counted.points.slice(1)] })).toEqual(digestSvg(input(false)))
  })
  it('adds the diff map: its title, the movement, and the cells labelled with signed changes', () => {
    expect(texts(digestSvg(input(true))).slice(13)).toEqual([
      'What changed in bucket — 9/30 → 10/14', 'grew +60.0 TiB · shrank −30.0 TiB · area = |Δ|',
      'checkpoints/run-a', '+60.0 TiB',
      'scratch', '−30.0 TiB',
    ])
  })
  it("hatches a folder's `(other)` only beside a real sibling: one that is all its folder holds draws plain", () => {
    // `a`'s only child is its `(other)` (collapsed into one `a/(other)` cell); `b` shows `c` beside its `(other)`.
    const row = (path: string, depth: number, before: number, after: number, ob: number, oa: number) =>
      ({ path, depth, kind: 'dir' as const, status: 'changed' as const, bytes_before: before * T, bytes_after: after * T, objects_before: ob, objects_after: oa })
    const rest: DiffData = {
      ...data, bytes_before: 300 * T, bytes_after: 290 * T, objects_before: 30, objects_after: 30,
      rows: [
        row('a', 1, 100, 140, 10, 12), row('a/(other)', 2, 100, 140, 10, 12),
        row('b', 1, 200, 150, 20, 18), row('b/c', 2, 150, 120, 12, 11), row('b/(other)', 2, 50, 30, 8, 7),
      ],
    }
    const title = 'What changed in bucket — 9/30 → 10/14'
    const svg = mapSvg({ title: 'Usage — October 2026', note: 'example.org · bucket · TiB', diff: { root: diffRoot(rest, 'delta', true, false, 'bucket')!.root, title } })
    expect(texts(svg).slice(2)).toEqual([title, 'grew +40.0 TiB · shrank −50.0 TiB · area = |Δ|', 'b', '−50.0 TiB', 'a/(other)', '+40.0 TiB', 'c', '−30.0 TiB', '(other)', '−20.0 TiB'])
    // The map's only paths are dust hatches: one, over `b`'s `(other)` (its left column, under `b`'s title).
    expect([...svg.matchAll(/<path [^>]*\/>/g)].map(m => m[0])).toEqual([
      '<path d="M185 21V437.5M180 21V437.5M173 21V437.5M164 21V437.5M152 21V437.5M136 21V437.5M115 21V437.5M88 21V437.5M51 48V437.5M2.5 429.5H188.63M2.5 417.5H188.63M2.5 402.5H188.63M2.5 381.5H188.63M2.5 354.5H188.63M2.5 319.5H188.63M2.5 272.5H188.63M2.5 210.5H188.63M2.5 129.5H188.63M52.5 21.5H188.63" fill="none" stroke="rgb(255,255,255)" stroke-opacity="0.6" stroke-width="1"/>',
    ])
  })
})

// Four quota pools over 10/1 → 10/14: 02a near three quarters, 06a steady in the amber band, the rno2a zone over its
// quota mid-month then cleaned up, 04a all but empty (faint).
const poolsInput = (): PoolsCardInput => ({
  title: 'Usage — October 2026', note: 'example.org · TiB',
  pools: [
    { name: '02a', quota: 910 * T, points: [700, 680, 678].map((v, i) => ({ t: day(1 + 6 * i), bytes: v * T })) },
    { name: '06a', quota: 100 * T, points: [88.5, 88.5, 88.5].map((v, i) => ({ t: day(1 + 6 * i), bytes: v * T })) },
    { name: 'rno2a zone', quota: 100 * T, points: [93, 100.5, 68].map((v, i) => ({ t: day(1 + 6 * i), bytes: v * T })) },
    { name: '04a', quota: 100 * T, points: [0.2, 0.2, 0.2].map((v, i) => ({ t: day(1 + 6 * i), bytes: v * T })) },
  ],
  from: day(1) - 16 * 3600_000, to: day(31, 16), alertPct: 90,
})

describe('poolsSvg', () => {
  it('draws every pool on one % axis: the quota at 100%, loud pools labelled at their latest share, quiet ones listed', () => {
    expect(texts(poolsSvg(poolsInput()))).toEqual([
      'Usage — October 2026', 'example.org · TiB',
      '0%', '25%', '50%', '75%', '100%',
      'quota (each pool’s own)',
      '10/5', '10/12', '10/19', '10/26',
      '02a 75%', '(678 / 910)', '06a 89%', '(88.5 / 100)', 'rno2a zone 68%', '(68 / 100)',
      'also: 04a 0%',
    ])
  })
  it('a quota schedule: each point\'s share of the quota then in force, a labelled rule at each change in the span', () => {
    // private: 4 of 5 Ti (80%), 6 of 5 (120%), then 80 of the 100 Ti granted on 10/10; the change's rule and label
    // sit under the Monday ticks' labels, and the pool's label gives the latest quota
    const d: PoolsCardInput = {
      ...poolsInput(),
      pools: [{ name: 'private', quota: 100 * T, points: [{ t: day(1), bytes: 4 * T, quota: 5 * T }, { t: day(7), bytes: 6 * T, quota: 5 * T }, { t: day(13), bytes: 80 * T }] }],
      changes: [{ t: day(10), label: '5Ti → 100Ti · a grant' }, { t: day(31, 20), label: 'past the span' }],
    }
    const svg = poolsSvg(d)
    expect(texts(svg)).toEqual([
      'Usage — October 2026', 'example.org · TiB',
      '0%', '25%', '50%', '75%', '100%',
      'quota (each pool’s own)',
      '10/5', '10/12', '10/19', '10/26',
      '5Ti → 100Ti · a grant',
      'private 80%', '(80 / 100)',
    ])
    // one rule, the in-span change's, across the panel (its x normalized)
    expect([...svg.matchAll(/<line [^>]*stroke-dasharray="5 4"\/>/g)].map(m => m[0].replace(/x[12]="[\d.]+"/g, 'x="<x>"'))).toEqual([
      '<line x="<x>" x="<x>" y1="60" y2="310" stroke="#c3c2b7" stroke-width="1.5" stroke-dasharray="5 4"/>',
    ])
  })
  it('a TB card gives its sizes in TB (the header names the unit; the labels don\'t repeat it)', () => {
    expect(texts(poolsSvg({ ...poolsInput(), units: 'TB' })).filter(s => s.startsWith('('))).toEqual(['(745 / 1,001)', '(97.3 / 110)', '(74.8 / 110)'])
  })
})

describe('fmtCount', () => {
  it('on an axis whose ticks three significant figures can\'t tell apart, takes the digits that do', () => {
    const axis = (objects: number[]) => {
      const t = texts(digestSvg({ ...input(false), points: input(false).points.map((p, i) => ({ ...p, objects: objects[i] })) }))
      return t.slice(t.indexOf('objects') - 7, t.indexOf('objects')).filter(s => /^[\d.,]+[KMBT]?$/.test(s))
    }
    expect(axis([1_360_537, 1_364_200, 1_372_900])).toEqual(['1.36M', '1.365M', '1.37M'])
    expect(axis([1_200_000, 1_230_000, 1_250_000])).toEqual(['1.2M', '1.22M', '1.24M'])
  })
  it('whole below 10,000, else three significant figures and a suffix (the next one up past 999.5)', () => {
    expect([0, 9_120, 12_345, 812_000, 999_999, 1_240_000, 3_100_000_000].map(n => fmtCount(n))).toEqual(['0', '9,120', '12.3K', '812K', '1M', '1.24M', '3.1B'])
  })
})

describe('fmtT', () => {
  it('whole with commas from 100, else three significant figures', () => {
    expect([1367.4, 1480, 100, 99.94, 88.5, 68, 0.2, 0].map(fmtT)).toEqual(['1,367', '1,480', '100', '99.9', '88.5', '68', '0.2', '0'])
  })
})

describe('spread', () => {
  it('pushes labels at least `gap` apart, order kept, inside the bounds', () => {
    expect([spread([50, 52, 100], 15, 0, 200), spread([195, 198], 15, 0, 200), spread([], 15, 0, 200)]).toEqual([[50, 65, 100], [185, 200], []])
  })
})

describe('digest PNG', () => {
  beforeAll(async () => {
    const { readFile } = await fsp()
    await ensureWasm(await readFile('functions/_lib/og/vendor/resvg.wasm'))
  })
  it('rasterizes at 1.5×', async () => {
    const { mkdir, readFile, writeFile } = await fsp()
    const fonts = await Promise.all(['public/_fonts/Inter-400.ttf', 'public/_fonts/Inter-600.ttf'].map(async f => new Uint8Array(await readFile(f))))
    const png = svgToPng(digestSvg(input(true)), fonts, 1.5)
    const v = new DataView(png.buffer, png.byteOffset)
    expect([v.getUint32(16), v.getUint32(20)]).toEqual([1350, 1251])
    await mkdir('tmp', { recursive: true })
    await writeFile('tmp/digest-sample.png', png)
  })
  it('rasterizes the storage-class card at 1.5×', async () => {
    const { mkdir, readFile, writeFile } = await fsp()
    const fonts = await Promise.all(['public/_fonts/Inter-400.ttf', 'public/_fonts/Inter-600.ttf'].map(async f => new Uint8Array(await readFile(f))))
    const png = svgToPng(tiersSvg(tiersInput()), fonts, 1.5)
    const v = new DataView(png.buffer, png.byteOffset)
    expect([v.getUint32(16), v.getUint32(20)]).toEqual([1350, 813])
    await mkdir('tmp', { recursive: true })
    await writeFile('tmp/digest-tiers-sample.png', png)
    await writeFile('tmp/digest-tiers-sample-1.png', svgToPng(tiersSvg(tiersInput(1)), fonts, 1.5))  // a month's first scan
    await writeFile('tmp/digest-pools-sample.png', svgToPng(poolsSvg({ ...poolsInput(), diff: { root: diffRoot(data, 'delta', true, false, 'bucket')!.root, title: 'What changed in bucket — 9/30 → 10/14' } }), fonts, 1.5))
    // a quota raised mid-span (a grant), its rule labelled: for a look at the annotation
    await writeFile('tmp/digest-pools-change-sample.png', svgToPng(poolsSvg({
      ...poolsInput(),
      pools: [
        { name: 'public', quota: 252 * T, points: [97, 97.2, 97.3].map((v, i) => ({ t: day(1 + 6 * i), bytes: v * T })) },
        {
          name: 'private', quota: 100 * T, points: [
            { t: day(1), bytes: 0.8 * T, quota: 5.1 * T }, { t: day(2), bytes: 5.05 * T, quota: 5.1 * T }, { t: day(3), bytes: 0.77 * T, quota: 5.1 * T },
            { t: day(4), bytes: 0.77 * T, quota: 5.1 * T }, { t: day(5), bytes: 80.8 * T }, { t: day(6), bytes: 80.8 * T },
          ],
        },
      ],
      changes: [{ t: day(4, 13), label: '5.1T private → 100T private · HF’s 100 TB grant' }],
    }), fonts, 1.5))
    await writeFile('tmp/digest-tiers-diff-sample.png', svgToPng(tiersSvg({ ...tiersInput(), diff: { root: diffRoot(data, 'delta', true, false, 'all')!.root, title: 'What changed — 10/1 → 10/17' } }), fonts, 1.5))
  })
})

// A storage-class month: 10/1 → 10/17 daily, Coldline shrinking by a 280 TiB cleanup on 10/9, Standard growing.
const tierNames = ['Archive', 'Coldline', 'Nearline', 'Standard']
const tiersInput = (n = 17): TiersCardInput => ({
  title: 'marin GCS — October 2026', note: 'gcs.oa.dev · TiB',
  tiers: tierNames.map((name, i) => ({ name, color: TIER_COLORS[i] })),
  points: Array.from({ length: n }, (_, i) => ({
    t: day(i + 1, 7),
    bytes: [120, i < 8 ? 2700 + 6 * i : 2420 + 6 * i, 15, 280 + 4 * i].map(v => v * T),
  })),
  from: day(1) - 16 * 3600_000, to: day(31, 16),
})

describe('fmtIn', () => {
  it('formats in the one unit, never rescaling', () => {
    expect([3030.4 * T, 15.25 * T, 0].map(fmtIn('TiB'))).toEqual(['3,030 TiB', '15.3 TiB', '0 TiB'])
    expect([1.5e15, 15.4e12].map(fmtIn('TB'))).toEqual(['1,500 TB', '15.4 TB'])
  })
})

describe('tiersSvg', () => {
  it('draws the total line, the stack and the legend (latest sizes, top tier first)', () => {
    expect(texts(tiersSvg(tiersInput()))).toEqual([
      'marin GCS — October 2026', 'gcs.oa.dev · TiB',
      // the total line: autofit y ticks, no x labels, the latest total called out in the axis' unit
      '2,900', '3,000', '3,100', '3,200', '2,995 TiB',
      // the stack: y from 0, Monday x ticks
      '0', '1,000', '2,000', '3,000',
      '10/5', '10/12', '10/19', '10/26',
      'Standard 344 TiB', 'Nearline 15 TiB', 'Coldline 2,516 TiB', 'Archive 120 TiB',
    ])
  })
  it('stacks one band per tier, bottom → top, each between its cumulative edges', () => {
    const svg = tiersSvg(tiersInput(2))
    expect([...svg.matchAll(/<polygon points="([^"]*)" fill="(#[0-9a-f]+)" fill-opacity="0.92"\/>/g)].map(m => [m[2], m[1]])).toEqual([
      ['#8a897f', '92.7,462.8 118.5,462.8 118.5,472 92.7,472'],
      ['#3987e5', '92.7,255.1 118.5,254.6 118.5,462.8 92.7,462.8'],
      ['#e3b341', '92.7,253.9 118.5,253.5 118.5,254.6 92.7,255.1'],
      ['#f2635a', '92.7,232.4 118.5,231.6 118.5,253.5 92.7,253.9'],
    ])
  })
  it('adds the diff map under the legend: the page grows by its section, and its texts follow the legend\'s', () => {
    const svg = tiersSvg({ ...tiersInput(), diff: { root: diffRoot(data, 'delta', true, false, 'all')!.root, title: 'What changed — 10/1 → 10/17' } })
    const layout = (svg: string) => ({
      height: /<svg [^>]*height="(\d+)"/.exec(svg)![1],
      maps: [...svg.matchAll(/<g transform="translate\(([^)]*)\)">/g)].map(m => m[1]),
    })
    expect([layout(tiersSvg(tiersInput())), layout(svg)]).toEqual([
      // the legend ends the card at 542; with a diff, its title row then the 440px map from y 562
      { height: '542', maps: [] },
      { height: '1026', maps: ['24,562'] },
    ])
    expect(texts(svg).slice(texts(tiersSvg(tiersInput())).length)).toEqual([
      'What changed — 10/1 → 10/17', 'grew +60.0 TiB · shrank −30.0 TiB · area = |Δ|',
      'checkpoints/run-a', '+60.0 TiB',
      'scratch', '−30.0 TiB',
    ])
  })
  it('a lone scan is a stacked bar', () => {
    const svg = tiersSvg(tiersInput(1))
    expect([...svg.matchAll(/<rect x="([^"]*)" y="([^"]*)" width="([^"]*)" height="([^"]*)" fill="(#[0-9a-f]+)" fill-opacity="0.92"\/>/g)].map(m => m.slice(1))).toEqual([
      ['82.4', '462.7', '20.6', '9.3', '#8a897f'],
      ['82.4', '254.4', '20.6', '208.4', '#3987e5'],
      ['82.4', '253.2', '20.6', '1.2', '#e3b341'],
      ['82.4', '231.6', '20.6', '21.6', '#f2635a'],
    ])
    expect([...svg.matchAll(/<polygon [^>]*fill-opacity="0.92"\/>/g)]).toEqual([])  // no zero-width bands
  })
})
