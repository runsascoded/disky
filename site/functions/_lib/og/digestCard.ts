/** The monthly digest's image (the cw Slack thread's OP): the month's usage
 * line against its quota, over the diff map of the headline interval. Drawn
 * here, not by the job, so the map is the site's own: the same diff tree
 * (`diffRoot`), cell colours (`diffCellStyle`) and treemap layout + paint
 * (`@open-athena/treemap/svg`) as the in-app diff, in the site's dark theme and
 * Inter. Pure and DOM-free; `api/digest-image.ts` reads the diff and
 * rasterizes it. */
import { staticLayout, treemapSvg } from '@open-athena/treemap/svg'
import { diffBorderWidth, diffCellStyle } from '../../../src/diffStyle.js'
import type { DiffNode } from '../../../src/diffModel.js'
import { esc, fmtB, fmtSI, niceTicks, spread, textWidth } from '@disk-tree/pages-kit/og/text'

export { niceTicks, spread }

export const DIGEST_W = 900
const PAD = 24
const CHART_H = 250
const MAP_H = 440

// The site's dark theme (app.scss `:root[data-theme='dark']`).
const BG = '#1a1a19'
const PANEL = '#232322'
const INK = '#ffffff'
const INK2 = '#c3c2b7'
const INK3 = '#aaa89c'
const LINE = '#33332f'
const S1 = '#3987e5'
const DANGER = '#f2635a'
const GREW = '#4ade80'
const VARS = { '--s1': S1, '--panel': PANEL, '--ink': INK, '--dt-treemap-ink': '#d0d0d8', '--dt-treemap-container-bg': PANEL }
/** The image's size unit: bytes per unit and the byte formatter (labels, call-out, map cells). */
const UNITS = { TiB: { bytes: 1024 ** 4, fmt: fmtB }, TB: { bytes: 1e12, fmt: fmtSI }, GB: { bytes: 1e9, fmt: fmtSI } } as const
export type DigestUnits = keyof typeof UNITS
export const DIGEST_UNITS = Object.keys(UNITS) as DigestUnits[]

export interface DigestPoint {
  /** Epoch ms of the scan. */
  t: number
  bytes: number
  /** The scan's object count: drawn under the bytes when every point has it (specs/done/change-metrics.md §10.1). */
  objects?: number
  /** The quota in force at the scan, when not the card's (a quota schedule's earlier value, `digest.Quota.changes`). */
  quota?: number
}

/** A quota change on the x axis (`digest.Quota.changes`): epoch ms, and its label (`5.1T private → 100T private · grant`). */
export interface QuotaMark { t: number; label: string }

export interface DigestCardInput {
  /** e.g. `CoreWeave usage — October 2026`. */
  title: string
  /** Header's right side, e.g. `cw-s3.oa.dev · marin-us-east-02a · TiB`. */
  note: string
  points: DigestPoint[]
  /** The x axis' span, epoch ms (the month, or the OP's window reaching back before it). */
  from: number
  to: number
  /** The month's first instant, epoch ms: when the span starts days before it, the month is shaded from here, a rule
   *  at its start. */
  month?: number
  quota?: { bytes: number; name: string } | null
  /** The quota's changes inside the span, each a labelled rule (`changeLines`); the quota line steps where a point's
   *  `quota` does. */
  changes?: QuotaMark[]
  diff?: { root: DiffNode; title: string } | null
  /** The y axis' unit and every size label's (default `TiB`). */
  units?: DigestUnits
}

const r1 = (n: number) => Math.round(n * 10) / 10

function text(x: number, y: number, s: string, px: number, o: { fill?: string; weight?: 400 | 600; anchor?: 'start' | 'middle' | 'end' } = {}): string {
  return `<text x="${r1(x)}" y="${r1(y)}" font-size="${px}" font-weight="${o.weight ?? 400}" fill="${o.fill ?? INK}"${o.anchor && o.anchor !== 'start' ? ` text-anchor="${o.anchor}"` : ''}>${esc(s)}</text>`
}

const fmtSigned = (n: number, fmt: (n: number) => string) => `${n < 0 ? '−' : '+'}${fmt(Math.abs(n))}`
const md = (t: number) => { const d = new Date(t); return `${d.getUTCMonth() + 1}/${d.getUTCDate()}` }

/** The chart's y range over `vals` (and the quota `q`, when drawn): the data with a margin, never narrower than
 *  `MIN_Y_SPAN` of its top value, centred on the data — a change of a few hundred MiB on hundreds of TiB is not
 *  drawn as a full-height cliff. */
export const MIN_Y_SPAN = 0.01
export function yRange(vals: number[], q: number | null): [number, number] {
  let lo = Math.min(...vals)
  let hi = Math.max(...vals, ...(q != null ? [q] : []))
  const min = hi * MIN_Y_SPAN
  if (hi - lo < min) {
    const mid = (Math.min(...vals) + Math.max(...vals)) / 2
    lo = Math.min(lo, mid - min / 2)
    hi = Math.max(hi, mid + min / 2)
  }
  const span = hi - lo || 1
  return [lo - span * 0.08, hi + span * 0.06]
}

const MONTHS = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec']

/** A panel's current month when the span reaches back before it (the OP's window): the month shaded, a rule at its
 *  start, labelled with both months' names (`label`, the top panel's) — none on a span that is just the month. */
function monthShade(d: { from: number; month?: number }, f: Frame, y0: number, h: number, label = true): string[] {
  if (d.month == null || d.month - d.from < 2 * 86400_000) return []
  const x = f.X(d.month)
  const prev = MONTHS[(new Date(d.month).getUTCMonth() + 11) % 12]
  const cur = MONTHS[new Date(d.month).getUTCMonth()]
  const out = [
    `<rect x="${r1(x)}" y="${r1(y0)}" width="${r1(f.left + f.pw - x)}" height="${r1(h)}" fill="${INK}" fill-opacity="0.045"/>`,
    `<line x1="${r1(x)}" x2="${r1(x)}" y1="${r1(y0)}" y2="${r1(y0 + h)}" stroke="${INK3}" stroke-opacity="0.8" stroke-width="1.5"/>`,
  ]
  if (label) {
    // above the panel (under the header), clear of the quota label and the latest call-out inside it
    out.push(text(x - 6, y0 - 4, `← ${prev}`, 11, { fill: INK3, anchor: 'end' }))
    out.push(text(x + 6, y0 - 4, `${cur} →`, 11, { fill: INK2, weight: 600 }))
  }
  return out
}

/** The x frame shared by a card's panels: the plot's left edge (after the y labels), its width, and time → x. */
interface Frame { left: number; pw: number; X: (t: number) => number }
function frame(d: { from: number; to: number }, x0: number, w: number): Frame {
  const left = x0 + 44
  const pw = x0 + w - left
  return { left, pw, X: (t: number) => left + ((t - d.from) / (d.to - d.from)) * pw }
}

/** Each quota change inside the span (`QuotaMark`): a dashed rule across the panel at its time, its label beside it at
 *  the panel's foot (left of it near the right edge), clear of the quota line and its label at the top; each earlier
 *  one a line higher. */
function changeLines(cs: QuotaMark[] | undefined, d: { from: number; to: number }, f: Frame, y0: number, h: number): string[] {
  const out: string[] = []
  const shown = (cs ?? []).filter(c => c.t >= d.from && c.t <= d.to)
  shown.forEach((c, i) => {
    const x = f.X(c.t)
    out.push(`<line x1="${r1(x)}" x2="${r1(x)}" y1="${r1(y0)}" y2="${r1(y0 + h)}" stroke="${INK2}" stroke-width="1.5" stroke-dasharray="5 4"/>`)
    const right = x + 6 + textWidth(c.label, 11, 600) <= f.left + f.pw
    out.push(text(right ? x + 6 : x - 6, y0 + h - 7 - 14 * (shown.length - 1 - i), c.label, 11, { fill: INK2, weight: 600, anchor: right ? 'start' : 'end' }))
  })
  return out
}

/** A quota over `pts` as a step line's points from `x0` to `x1`: `qv[i]` the quota at point `i`, stepping at the
 *  first point with a new value. */
function stepPoints(pts: DigestPoint[], qv: number[], X: (t: number) => number, Y: (v: number) => number, x0: number, x1: number): string[] {
  const out = [`${r1(x0)},${r1(Y(qv[0]))}`]
  for (let i = 1; i < pts.length; i++) {
    if (qv[i] !== qv[i - 1]) out.push(`${r1(X(pts[i].t))},${r1(Y(qv[i - 1]))}`, `${r1(X(pts[i].t))},${r1(Y(qv[i]))}`)
  }
  out.push(`${r1(x1)},${r1(Y(qv[qv.length - 1]))}`)
  return out
}

/** Weekly ticks below `yb`: every Monday in the span, labelled `M/D` unless `labels` is false. */
function mondays(d: { from: number; to: number }, X: (t: number) => number, yb: number, labels = true): string[] {
  const out: string[] = []
  const day = 86400_000
  for (let t = Math.ceil(d.from / day) * day; t <= d.to; t += day) {
    if (new Date(t).getUTCDay() !== 1) continue
    out.push(`<line x1="${r1(X(t))}" x2="${r1(X(t))}" y1="${r1(yb)}" y2="${r1(yb + 4)}" stroke="${INK3}"/>`)
    if (labels) out.push(text(X(t), yb + 17, md(t), 11, { fill: INK3, anchor: 'middle' }))
  }
  return out
}

/** The usage line over `d.points` (with `d.quota`'s line and headroom, when given): y ticks, Monday ticks, the
 *  month-start reference, and the latest point's call-out (`o.call`, default the unit's byte formatter). */
function chartSvg(d: DigestCardInput, x0: number, y0: number, w: number, h: number, o: { xLabels?: boolean; call?: (bytes: number) => string } = {}): string {
  const out: string[] = []
  const pts = d.points
  const u = UNITS[d.units ?? 'TiB']
  const tib = (b: number) => b / u.bytes
  const vals = pts.map(p => tib(p.bytes))
  const q = d.quota ? tib(d.quota.bytes) : null
  // each point's quota when a schedule changed it inside the span (`DigestPoint.quota`): the quota line steps
  const qv = d.quota ? pts.map(p => tib(p.quota ?? d.quota!.bytes)) : []
  const stepped = qv.some(v => v !== qv[0])
  let [lo, hi] = yRange(vals, q == null ? null : Math.max(q, ...qv))
  const ticks = niceTicks(lo, hi)
  lo = Math.min(lo, ticks[0])
  const f = frame(d, x0, w)
  const { left, pw, X } = f
  const Y = (v: number) => y0 + h - ((v - lo) / (hi - lo)) * h
  out.push(`<rect x="${r1(left)}" y="${r1(y0)}" width="${r1(pw)}" height="${r1(h)}" fill="${PANEL}"/>`)
  out.push(...monthShade(d, f, y0, h))
  for (const v of ticks) {
    if (v < lo || v > hi) continue
    out.push(`<line x1="${r1(left)}" x2="${r1(left + pw)}" y1="${r1(Y(v))}" y2="${r1(Y(v))}" stroke="${LINE}" stroke-width="1"/>`)
    out.push(text(left - 6, Y(v) + 4, v.toLocaleString('en-US'), 11, { fill: INK3, anchor: 'end' }))
  }
  out.push(...mondays(d, X, y0 + h, o.xLabels ?? true))
  out.push(...changeLines(d.changes, d, f, y0, h))
  if (!pts.length) return out.join('')
  const line = pts.map(p => `${r1(X(p.t))},${r1(Y(tib(p.bytes)))}`).join(' ')
  const first = pts[0]
  const last = pts[pts.length - 1]
  // Headroom: hatched between the usage line and the quota (a stepped quota: along its steps).
  if (q != null) {
    out.push(`<defs><pattern id="hatch" width="7" height="7" patternUnits="userSpaceOnUse" patternTransform="rotate(45)"><line x1="0" y1="0" x2="0" y2="7" stroke="${GREW}" stroke-opacity="0.22" stroke-width="2"/></pattern></defs>`)
    const edge = stepped ? `${line} ${stepPoints(pts, qv, X, Y, X(first.t), X(last.t)).reverse().join(' ')}` : `${r1(X(first.t))},${r1(Y(q))} ${line} ${r1(X(last.t))},${r1(Y(q))}`
    out.push(`<polygon points="${edge}" fill="url(#hatch)"/>`)
  }
  out.push(`<polygon points="${r1(X(first.t))},${r1(y0 + h)} ${line} ${r1(X(last.t))},${r1(y0 + h)}" fill="${S1}" fill-opacity="0.18"/>`)
  out.push(`<line x1="${r1(left)}" x2="${r1(left + pw)}" y1="${r1(Y(tib(first.bytes)))}" y2="${r1(Y(tib(first.bytes)))}" stroke="${INK3}" stroke-opacity="0.6" stroke-dasharray="4 4"/>`)
  if (q != null) {
    if (stepped) out.push(`<polyline points="${stepPoints(pts, qv, X, Y, left, left + pw).join(' ')}" fill="none" stroke="${DANGER}" stroke-width="2"/>`)
    else out.push(`<line x1="${r1(left)}" x2="${r1(left + pw)}" y1="${r1(Y(q))}" y2="${r1(Y(q))}" stroke="${DANGER}" stroke-width="2"/>`)
    out.push(text(left + pw - 4, Y(q) - 6, `${d.quota!.name} quota`, 12, { fill: DANGER, weight: 600, anchor: 'end' }))
  }
  out.push(`<polyline points="${line}" fill="none" stroke="${S1}" stroke-width="2.2" stroke-linejoin="round"/>`)
  const lx = X(last.t)
  const ly = Y(tib(last.bytes))
  out.push(`<circle cx="${r1(lx)}" cy="${r1(ly)}" r="4" fill="${S1}"/>`)
  const call = `${(o.call ?? u.fmt)(last.bytes)}${q != null ? ` · ${Math.round((100 * tib(last.bytes)) / q)}%` : ''}`
  const cw = textWidth(call, 15, 600)
  const right = lx + 10 + cw <= left + pw
  out.push(text(right ? lx + 10 : lx - 10, ly + 5, call, 15, { weight: 600, anchor: right ? 'start' : 'end' }))
  return out.join('')
}

function leaves(n: DiffNode, out: DiffNode[] = []): DiffNode[] {
  if (!n.children?.length) out.push(n)
  else for (const k of n.children) leaves(k, out)
  return out
}

/** The objects panel's height, under the bytes chart. */
const COUNT_H = 110
const COUNT = '#e3b341'

/** A count in a few characters: whole below 10,000 (`9,120`), else `sf` significant figures (three) and a suffix (`812K`,
 *  `1.24M`, `3.1B`). */
export function fmtCount(n: number, sf = 3): string {
  const a = Math.abs(n)
  if (a < 10_000) return Math.round(n).toLocaleString('en-US')
  const units = [[1e3, 'K'], [1e6, 'M'], [1e9, 'B'], [1e12, 'T']] as const
  for (let i = units.length - 1; i >= 0; i--) {
    const [div, s] = units[i]
    if (a < div) continue
    const v = Number((n / div).toPrecision(sf))
    // 999,999 rounds to 1,000K: the next unit up says it
    return Math.abs(v) >= 1000 && i + 1 < units.length ? `${Number((n / units[i + 1][0]).toPrecision(sf))}${units[i + 1][1]}` : `${v}${s}`
  }
  return String(n)
}

/** The object count over `d.points` (each has `objects`), on its own autofit axis under the bytes chart: whole-number
 *  ticks, Monday ticks, the month shading (unlabelled: the chart above names the months) and the latest call-out. */
function countSvg(d: DigestCardInput, x0: number, y0: number, w: number, h: number): string {
  const out: string[] = []
  const pts = d.points
  const vals = pts.map(p => p.objects!)
  let [lo, hi] = yRange(vals, null)
  const ticks = niceTicks(lo, hi, { n: 4 }).filter(v => Number.isInteger(v))
  if (ticks.length) lo = Math.min(lo, ticks[0])
  const f = frame(d, x0, w)
  const { left, pw, X } = f
  const Y = (v: number) => y0 + h - ((v - lo) / (hi - lo)) * h
  out.push(`<rect x="${r1(left)}" y="${r1(y0)}" width="${r1(pw)}" height="${r1(h)}" fill="${PANEL}"/>`)
  out.push(...monthShade(d, f, y0, h, false))
  const shown = ticks.filter(v => v >= lo && v <= hi)
  // the fewest digits (from three) that tell the ticks apart: 1.36M, 1.365M, 1.37M
  const sf = [3, 4, 5, 6].find(n => new Set(shown.map(v => fmtCount(v, n))).size === shown.length)
  for (const v of shown) {
    out.push(`<line x1="${r1(left)}" x2="${r1(left + pw)}" y1="${r1(Y(v))}" y2="${r1(Y(v))}" stroke="${LINE}" stroke-width="1"/>`)
    out.push(text(left - 6, Y(v) + 4, fmtCount(v, sf), 11, { fill: INK3, anchor: 'end' }))
  }
  out.push(...mondays(d, X, y0 + h))
  out.push(text(left + 6, y0 + 14, 'objects', 11, { fill: INK3 }))
  if (!pts.length) return out.join('')
  const line = pts.map(p => `${r1(X(p.t))},${r1(Y(p.objects!))}`).join(' ')
  const first = pts[0]
  const last = pts[pts.length - 1]
  out.push(`<polygon points="${r1(X(first.t))},${r1(y0 + h)} ${line} ${r1(X(last.t))},${r1(y0 + h)}" fill="${COUNT}" fill-opacity="0.12"/>`)
  out.push(`<line x1="${r1(left)}" x2="${r1(left + pw)}" y1="${r1(Y(first.objects!))}" y2="${r1(Y(first.objects!))}" stroke="${INK3}" stroke-opacity="0.6" stroke-dasharray="4 4"/>`)
  out.push(`<polyline points="${line}" fill="none" stroke="${COUNT}" stroke-width="2" stroke-linejoin="round"/>`)
  const lx = X(last.t)
  const ly = Y(last.objects!)
  out.push(`<circle cx="${r1(lx)}" cy="${r1(ly)}" r="3.5" fill="${COUNT}"/>`)
  const call = `${fmtCount(last.objects!)} objects`
  const right = lx + 10 + textWidth(call, 13, 600) <= left + pw
  out.push(text(right ? lx + 10 : lx - 10, ly + 5, call, 13, { weight: 600, anchor: right ? 'start' : 'end' }))
  return out.join('')
}

/** The digest image's SVG, `DIGEST_W` wide (its height in the `height` attribute): the usage chart, the object count
 *  under it when every point has one (the chart's dates then under the count), and the diff map. */
export function digestSvg(d: DigestCardInput): string {
  const w = DIGEST_W - 2 * PAD
  const { fmt } = UNITS[d.units ?? 'TiB']
  const out = [header(d.title, d.note)]
  let y = PAD + 36
  const counts = d.points.length > 0 && d.points.every(p => p.objects !== undefined)
  out.push(chartSvg(d, PAD, y, w, CHART_H, { xLabels: !counts }))
  y += CHART_H + (counts ? 12 : 30)
  if (counts) {
    out.push(countSvg(d, PAD, y, w, COUNT_H))
    y += COUNT_H + 30
  }
  if (d.diff) y = diffSection(d.diff, fmt, y, out)
  return page(y, out)
}

/** The headline interval's diff map under a card's charts, from `y`: its title and grew/shrank totals, then the
 *  treemap (the in-app diff's tree, `MAP_H` tall). Returns the y below it. */
function diffSection({ root, title }: { root: DiffNode; title: string }, fmt: (b: number) => string, y: number, out: string[]): number {
  const w = DIGEST_W - 2 * PAD
  const ls = leaves(root)
  const grew = ls.reduce((s, n) => s + n.added, 0)
  const shrank = ls.reduce((s, n) => s + n.removed, 0)
  y += 16
  out.push(text(PAD, y + 4, title, 17, { weight: 600 }))
  out.push(text(DIGEST_W - PAD, y + 4, `grew ${fmtSigned(grew, fmt)} · shrank ${fmtSigned(-shrank, fmt)} · area = |Δ|`, 12, { fill: INK3, anchor: 'end' }))
  y += 14
  const label = (n: DiffNode) => (n.first ? `${n.label} (first scanned)` : n.label)
  const cells = staticLayout(root, {
    width: w, height: MAP_H,
    getSize: n => n.weight, getLabel: label, getChildren: n => n.children,
    collapseChains: true, tiling: 'shared', borderWidth: diffBorderWidth,
  })
  out.push(`<g transform="translate(${PAD},${y})">`)
  out.push(treemapSvg(cells, {
    width: w, height: MAP_H,
    getSize: n => n.weight, getLabel: label, formatSize: fmt, formatCell: n => fmtSigned(n.delta, fmt),
    colorForCell: n => diffCellStyle(n, 'delta'),
    measure: (s, px) => textWidth(s, px), vars: VARS, fontFamily: 'Inter',
    labelPx: 11.5, labelPxSm: 9.5, depthFade: 1, rootFade: 1,
  }))
  out.push('</g>')
  return y + MAP_H
}

/** The headline interval's diff map alone, under the card's header: the map part of a card a post attaches as two
 *  images (`part: 'map'`). */
export function mapSvg(d: { title: string; note: string; units?: DigestUnits; diff: { root: DiffNode; title: string } }): string {
  const out = [header(d.title, d.note)]
  return page(diffSection(d.diff, UNITS[d.units ?? 'TiB'].fmt, PAD + 20, out), out)
}

/** The card's `<svg>`: `DIGEST_W` wide, its content ending at `y` (+ the bottom pad), on the theme's background. */
function page(y: number, out: string[]): string {
  const H = Math.ceil(y + PAD)
  return `<svg xmlns="http://www.w3.org/2000/svg" width="${DIGEST_W}" height="${H}" viewBox="0 0 ${DIGEST_W} ${H}" font-family="Inter"><rect width="${DIGEST_W}" height="${H}" fill="${BG}"/>${out.join('')}</svg>`
}

/** The card's header: the title, and the note right-aligned. */
function header(title: string, note: string): string {
  return text(PAD, PAD + 18, title, 20, { weight: 600 }) + text(DIGEST_W - PAD, PAD + 18, note, 12, { fill: INK3, anchor: 'end' })
}

// ---- the storage-class card -------------------------------------------------------------------------------------

const TOTAL_H = 150
const STACK_H = 250
/** The tiers' default colours, bottom → top (cold → hot: a stable archive tier at the bottom, the active one on top,
 *  so the total's wiggle lives at the stack's readable top edge). */
export const TIER_COLORS = ['#8a897f', S1, '#e3b341', DANGER, '#a78bfa', '#2dd4bf']

export interface TierPoint {
  /** Epoch ms of the scan. */
  t: number
  /** Bytes per tier, in `TiersCardInput.tiers` order. */
  bytes: number[]
}

export interface TiersCardInput {
  /** e.g. `marin GCS — October 2026`. */
  title: string
  /** Header's right side, e.g. `gcs.oa.dev · TiB`. */
  note: string
  /** The stack's tiers, bottom → top. */
  tiers: { name: string; color: string }[]
  points: TierPoint[]
  /** The x axis' span, epoch ms (the month, or the OP's window reaching back before it). */
  from: number
  to: number
  /** The month's first instant, epoch ms (as `DigestCardInput.month`). */
  month?: number
  /** The y axes' unit and every size label's (default `TiB`). */
  units?: DigestUnits
  /** The headline interval's diff map, under the legend (as `DigestCardInput.diff`). */
  diff?: { root: DiffNode; title: string } | null
}

/** Bytes in a fixed unit, as the y axes read: `3,030 TiB`, `15.4 TB` (never rescaled to the next unit up). */
export function fmtIn(units: DigestUnits): (bytes: number) => string {
  const per = UNITS[units].bytes
  return b => {
    const v = b / per
    return `${v.toLocaleString('en-US', { maximumFractionDigits: v >= 100 ? 0 : 1 })} ${units}`
  }
}

const sum = (xs: number[]) => xs.reduce((s, x) => s + x, 0)

/** The stacked tiers: one band per tier over the scans (a lone scan: a stacked bar), y from 0. */
function stackSvg(d: TiersCardInput, x0: number, y0: number, w: number, h: number): string {
  const out: string[] = []
  const per = UNITS[d.units ?? 'TiB'].bytes
  const pts = d.points
  const top = Math.max(...pts.map(p => sum(p.bytes) / per), 1) * 1.04
  const ticks = niceTicks(0, top, { n: 4 })
  const hi = Math.max(ticks[ticks.length - 1], top)
  const f = frame(d, x0, w)
  const { left, pw, X } = f
  const Y = (v: number) => y0 + h - (v / hi) * h
  out.push(`<rect x="${r1(left)}" y="${r1(y0)}" width="${r1(pw)}" height="${r1(h)}" fill="${PANEL}"/>`)
  out.push(...monthShade(d, f, y0, h, false))
  for (const v of ticks) {
    out.push(`<line x1="${r1(left)}" x2="${r1(left + pw)}" y1="${r1(Y(v))}" y2="${r1(Y(v))}" stroke="${LINE}" stroke-width="1"/>`)
    out.push(text(left - 6, Y(v) + 4, v.toLocaleString('en-US'), 11, { fill: INK3, anchor: 'end' }))
  }
  out.push(...mondays(d, X, y0 + h))
  if (!pts.length) return out.join('')
  // cum[k][i]: the top of tier k at scan i
  const cum: number[][] = []
  d.tiers.forEach((_, k) => cum.push(pts.map((p, i) => (k ? cum[k - 1][i] : 0) + p.bytes[k] / per)))
  const half = 0.4 * 86400_000
  d.tiers.forEach(({ color }, k) => {
    const lo = (i: number) => (k ? cum[k - 1][i] : 0)
    if (pts.length === 1) {
      const [xl, xr] = [X(pts[0].t - half), X(pts[0].t + half)]
      out.push(`<rect x="${r1(xl)}" y="${r1(Y(cum[k][0]))}" width="${r1(xr - xl)}" height="${r1(Y(lo(0)) - Y(cum[k][0]))}" fill="${color}" fill-opacity="0.92"/>`)
      return
    }
    const upper = pts.map((p, i) => `${r1(X(p.t))},${r1(Y(cum[k][i]))}`)
    const lower = pts.map((p, i) => `${r1(X(p.t))},${r1(Y(lo(i)))}`).reverse()
    out.push(`<polygon points="${[...upper, ...lower].join(' ')}" fill="${color}" fill-opacity="0.92"/>`)
  })
  return out.join('')
}

/** The storage-class digest image's SVG, `DIGEST_W` wide: the month's total line (autofit, dashed at its first scan,
 *  the latest called out) over its stacked tiers, then a legend of each tier's latest size, top tier first, then the
 *  headline interval's diff map when given. */
export function tiersSvg(d: TiersCardInput): string {
  const w = DIGEST_W - 2 * PAD
  const units = d.units ?? 'TiB'
  const fmt = fmtIn(units)
  const out = [header(d.title, d.note)]
  let y = PAD + 36
  const totals = d.points.map(p => ({ t: p.t, bytes: sum(p.bytes) }))
  out.push(chartSvg({ title: d.title, note: d.note, points: totals, from: d.from, to: d.to, month: d.month, units }, PAD, y, w, TOTAL_H, { xLabels: false, call: fmt }))
  y += TOTAL_H + 12
  out.push(stackSvg(d, PAD, y, w, STACK_H))
  y += STACK_H + 30
  const last = d.points[d.points.length - 1]
  let x = frame(d, PAD, w).left
  for (let k = d.tiers.length - 1; k >= 0; k--) {
    const { name, color } = d.tiers[k]
    const label = last ? `${name} ${fmt(last.bytes[k])}` : name
    out.push(`<rect x="${r1(x)}" y="${r1(y + 2)}" width="12" height="12" rx="2" fill="${color}"/>`)
    out.push(text(x + 18, y + 13, label, 13, { fill: INK2 }))
    x += 18 + textWidth(label, 13) + 22
  }
  y += 16
  if (d.diff) y = diffSection(d.diff, UNITS[units].fmt, y + 14, out)
  return page(y, out)
}

// ---- the quota-pools card ---------------------------------------------------------------------------------------

/** The gap between a pool label's % and its sizes (px). */
const SIZE_GAP = 4

/** An amount in the card's unit, short: whole above 100 with thousands commas (`1,367`), else three significant figures
 *  (`88.5`, `68`, `0.2`). */
export const fmtT = (v: number): string =>
  v >= 100 ? String(Math.round(v)).replace(/\B(?=(\d{3})+(?!\d))/g, ',') : String(Number(v.toPrecision(3)))

/** One quota pool's series: its name, quota (bytes; the latest scan's) and used bytes per scan (each point's own
 *  `quota` where a schedule changed it). */
export interface PoolSeries { name: string; quota: number; points: DigestPoint[] }

/** The pools' line colours, in request order. */
export const POOL_COLORS = [S1, '#e3b341', '#2dd4bf', '#a78bfa', '#f472b6', '#4ade80', '#fb923c', '#94a3b8']
/** The most pools a card draws. */
export const MAX_POOLS = POOL_COLORS.length
/** A pool that stayed under this share (%) across the span is drawn faint, unlabelled, and listed under the chart. */
export const FAINT_PCT = 20
const AMBER = '#e3b341'

export interface PoolsCardInput {
  title: string
  note: string
  pools: PoolSeries[]
  from: number
  to: number
  month?: number
  /** Where the amber band ends and the marks turn red (%); the band starts 10 points below. */
  alertPct: number
  /** The pools' quota changes inside the span, each a labelled rule (`changeLines`). */
  changes?: QuotaMark[]
  diff?: { root: DiffNode; title: string } | null
  units?: DigestUnits
}

/** The quota-pools digest image's SVG, `DIGEST_W` wide (specs/digest-quota-pressure.md): every pool's share of its
 *  own quota on one % axis, the quota a rule at 100% (amber from `alertPct` − 10, red above 100), each line labelled
 *  at its latest point; quiet pools faint and listed under the chart; then the diff map when given. */
export function poolsSvg(d: PoolsCardInput): string {
  const w = DIGEST_W - 2 * PAD
  const { fmt } = UNITS[d.units ?? 'TiB']
  const out = [header(d.title, d.note)]
  const y0 = PAD + 36
  const h = CHART_H
  const series = d.pools.map((p, i) => {
    const pcts = p.points.map(q => (100 * q.bytes) / (q.quota ?? p.quota))
    return { ...p, color: POOL_COLORS[i % POOL_COLORS.length], pcts, faint: Math.max(...pcts) < FAINT_PCT }
  })
  const peak = Math.max(100, ...series.flatMap(s => s.pcts))
  const hi = Math.ceil(peak / 10) * 10 + 5
  // the loud pools' labels sit in a gutter right of the plot, never over the lines (the latest scan is often at the
  // plot's right edge)
  const loud = series.filter(s => !s.faint && s.points.length)
  const labelOf = (s: (typeof series)[number]) => `${s.name} ${Math.round(s.pcts[s.pcts.length - 1])}%`
  // each label's latest size and quota in the card's unit, lighter, after its %: `(1,367 / 1,480)`; the unit is the
  // header's (`· TiB`), not repeated per label
  const unit = UNITS[d.units ?? 'TiB']
  const sizeOf = (s: (typeof series)[number]) => {
    const p = s.points[s.points.length - 1]
    return `(${fmtT(p.bytes / unit.bytes)} / ${fmtT((p.quota ?? s.quota) / unit.bytes)})`
  }
  const labelW = (s: (typeof series)[number]) => textWidth(labelOf(s), 12, 600) + SIZE_GAP + textWidth(sizeOf(s), 11)
  const gutter = loud.length ? Math.max(...loud.map(labelW)) + 14 : 0
  const f = frame(d, PAD, w - gutter)
  const { left, pw, X } = f
  const Y = (v: number) => y0 + h - (v / hi) * h
  out.push(`<rect x="${r1(left)}" y="${r1(y0)}" width="${r1(pw)}" height="${r1(h)}" fill="${PANEL}"/>`)
  // the pressure bands: amber up to the quota, red past it
  const amber = Math.max(0, d.alertPct - 10)
  out.push(`<rect x="${r1(left)}" y="${r1(Y(100))}" width="${r1(pw)}" height="${r1(Y(amber) - Y(100))}" fill="${AMBER}" fill-opacity="0.10"/>`)
  out.push(`<rect x="${r1(left)}" y="${r1(Y(hi))}" width="${r1(pw)}" height="${r1(Y(100) - Y(hi))}" fill="${DANGER}" fill-opacity="0.12"/>`)
  out.push(...monthShade(d, f, y0, h))
  for (const v of [0, 25, 50, 75, 100, ...(hi > 125 ? [125, 150, 175, 200].filter(t => t < hi) : [])]) {
    out.push(`<line x1="${r1(left)}" x2="${r1(left + pw)}" y1="${r1(Y(v))}" y2="${r1(Y(v))}" stroke="${LINE}" stroke-width="1"/>`)
    out.push(text(left - 6, Y(v) + 4, `${v}%`, 11, { fill: INK3, anchor: 'end' }))
  }
  out.push(`<line x1="${r1(left)}" x2="${r1(left + pw)}" y1="${r1(Y(100))}" y2="${r1(Y(100))}" stroke="${DANGER}" stroke-width="2"/>`)
  out.push(text(left + 6, Y(100) - 6, 'quota (each pool’s own)', 12, { fill: DANGER, weight: 600 }))
  out.push(...mondays(d, X, y0 + h))
  out.push(...changeLines(d.changes, d, f, y0, h))
  // faint pools first, so the pressing ones draw over them
  const order = [...series].sort((a, b) => Number(b.faint) - Number(a.faint))
  for (const s of order) {
    if (!s.points.length) continue
    const line = s.points.map((p, i) => `${r1(X(p.t))},${r1(Y(s.pcts[i]))}`).join(' ')
    if (s.points.length === 1) out.push(`<circle cx="${r1(X(s.points[0].t))}" cy="${r1(Y(s.pcts[0]))}" r="3" fill="${s.faint ? INK3 : s.color}"/>`)
    else out.push(`<polyline points="${line}" fill="none" stroke="${s.faint ? INK3 : s.color}" stroke-opacity="${s.faint ? 0.45 : 1}" stroke-width="${s.faint ? 1.5 : 2.2}" stroke-linejoin="round"/>`)
  }
  // each loud pool's latest point, its label in the gutter (pushed apart vertically, a leader when moved off its line)
  const labels = loud.map(s => {
    const i = s.points.length - 1
    return { s, x: X(s.points[i].t), y: Y(s.pcts[i]), label: labelOf(s), size: sizeOf(s) }
  })
  const ys = spread(labels.map(l => l.y + 4), 15, y0 + 12, y0 + h - 2)
  const gx = left + pw + 8
  labels.forEach((l, k) => {
    out.push(`<circle cx="${r1(l.x)}" cy="${r1(l.y)}" r="3.5" fill="${l.s.color}"/>`)
    if (Math.abs(ys[k] - 4 - l.y) > 2 || gx - l.x > 12) {
      out.push(`<polyline points="${r1(l.x + 4)},${r1(l.y)} ${r1(gx - 6)},${r1(l.y)} ${r1(gx - 2)},${r1(ys[k] - 4)}" fill="none" stroke="${l.s.color}" stroke-opacity="0.6"/>`)
    }
    out.push(text(gx, ys[k], l.label, 12, { fill: l.s.color, weight: 600 }))
    out.push(text(gx + textWidth(l.label, 12, 600) + SIZE_GAP, ys[k], l.size, 11, { fill: INK3 }))
  })
  let y = y0 + h + 30
  const quiet = series.filter(s => s.faint && s.points.length)
  if (quiet.length) {
    const s = `also: ${quiet.map(q => `${q.name} ${Math.round(q.pcts[q.pcts.length - 1])}%`).join(' · ')}`
    out.push(text(left, y, s, 12, { fill: INK3 }))
    y += 16
  }
  if (d.diff) y = diffSection(d.diff, fmt, y, out)
  return page(y, out)
}
