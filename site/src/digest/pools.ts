/** Quota pools for the `quota` template's quota-pressure variants (specs/digest-quota-pressure.md): each quota's used
 * share per scan, buckets sharing a `zone` summed against the zone's quota (as `digest_quota._groups`), sorted by
 * pressure; and the OP's quota line. Pure; DOM-free. */
import type { QuotaScan } from './quota'
import { deg, diffUrl, type DigestCfg, type Quota, quotaNotice, type RunwayRules, type Shape, span } from './common'
import { encodeScan, scanTime } from '../scanSlug'
import { fixed, grouped, pyRound } from './pyfmt'
import { code } from '@disk-tree/pages-kit/emoji'

export interface Pool {
  /** The bucket's label, or the zone's name for buckets sharing one. */
  name: string
  /** The member buckets (config order). */
  buckets: string[]
  quota: Quota
  /** Its `runway-hue` mark; a zone's members all state the same one (`digest._check_zones`). */
  shape: Shape
}

/** A pool as the OP's text names it: its quota's icon (`Quota.icon`) and its bucket's label (the icon says which of a
 *  bucket's quotas it is: `🌎 open-athena`), else its `name` (`open-athena (252T public)`). The plot keeps `name`: its
 *  font draws no emoji. */
export const poolText = (p: Pool, cfg: DigestCfg): string =>
  (p.quota.icon ? `${p.quota.icon} ${cfg.buckets[p.buckets[0]]?.label || p.buckets[0]}` : p.name)

/** The config's pools: one per quota of each bucket without a zone, one per zone (its first member's quotas and shape),
 *  named by the zone (`08a`; `08a zone` only where a bucket's pool already goes by the bare name). */
export function pools(cfg: DigestCfg): Pool[] {
  const out: Pool[] = []
  const zones = new Map<string, string[]>()
  for (const [b, c] of Object.entries(cfg.buckets)) {
    if (!c.quotas.length) continue
    if (c.zone) zones.set(c.zone, [...(zones.get(c.zone) ?? []), b])
    else for (const q of c.quotas) out.push({ name: c.quotas.length > 1 ? `${c.label || b} (${q.short ?? q.name})` : c.label || b, buckets: [b], quota: q, shape: c.shape ?? 'circle' })
  }
  const solo = new Set(out.map(p => p.name))
  for (const [z, bs] of zones) for (const q of cfg.buckets[bs[0]].quotas) out.push({ name: bs.length > 1 ? (solo.has(z) ? `${z} zone` : z) : cfg.buckets[bs[0]].label || bs[0], buckets: bs, quota: q, shape: cfg.buckets[bs[0]].shape ?? 'circle' })
  return out
}

/** A zone's members a line lists: those holding what rounds to at least 1 of the unit (`digest_quota.shown_members`;
 *  Ryan, 2026-11-30: cw's `marinfold 0` beside `rno2a 54`). One that grows past it is listed again. */
export function shownMembers<T extends [string, number]>(g: T[]): T[] {
  return g.filter(([, v]) => grouped(v, 0) !== '0' && grouped(v, 0) !== '-0')
}

/** A pool's used size at a scan, in the config's unit: the primary's size under the quota's classes, the others'
 *  sizes as listed (a bucket the scan lacks counts 0); null when the scan has none of its buckets. */
export function used(p: Pool, r: QuotaScan, cfg: DigestCfg): number | null {
  let s = 0
  let any = false
  for (const b of p.buckets) {
    if (b === cfg.primary) {
      any = true
      if (!p.quota.classes.length) s += r.tb
      else for (const c of p.quota.classes) s += r.classes?.[String(c)] ?? 0
    } else if (b in r.extra) {
      any = true
      s += r.extra[b]
    }
  }
  return any ? s : null
}

/** Used share of the quota, percent. */
export const pctOf = (p: Pool, v: number, cfg: DigestCfg): number => (v / (p.quota.bytes / cfg.unit.bytes)) * 100

/** The pressure mark for a share, every pool one: red at or over `alertAt` (or the quota), orange within
 *  `ORANGE_PTS` below it, yellow within `YELLOW_PTS`, green under that (`digest_quota._mark`'s scale). */
export const ORANGE_PTS = 10
export const YELLOW_PTS = 40
export function mark(pct: number, alertAt: number): string {
  if (pct >= Math.min(alertAt, 100)) return ':red_circle: '
  if (pct >= alertAt - ORANGE_PTS) return ':large_orange_circle: '
  if (pct >= alertAt - YELLOW_PTS) return ':large_yellow_circle: '
  return ':large_green_circle: '
}

/** Below this share, a pool's clause is just its name and whole percent (the config's default `quiet_pct`). */
export const QUIET_PCT = 25
/** The share under which a pool's clause is brief: the config's `quiet_pct` (`digest_quota._brief`), else `QUIET_PCT`. */
export const quietPct = (cfg: DigestCfg): number => cfg.quiet_pct ?? QUIET_PCT

/** `quotas: 'runway'` (specs/digest-runway-marks.md §2; `digest_quota.RUNWAY_*` / `_growth` / `_runway_mark` /
 *  `_runway_text`, the replies' rule — keep both identical): growth is the fastest net fill per day over the look-backs
 *  the config's rules admit (`growth`); these are the defaults (`digest.RunwayRules`). */
export const RUNWAY_RULES: RunwayRules = {
  reach_days: 7, short_days: 1, short_share: 0.25, trend_share: 0.01, repeat_days: 14, repeat_share: 0.5, repeat_quiet: 1.5,
}

/** The config's runway rules: `RUNWAY_RULES` under its `runway` block. */
export const runwayRules = (cfg: DigestCfg): RunwayRules => ({ ...RUNWAY_RULES, ...cfg.runway })
/** 🔴 under `RUNWAY_RED_D` days to full (or over quota), 🟠 under `RUNWAY_ORANGE_D` (or at least `RUNWAY_FULL_PCT`
 *  full), 🟡 under `RUNWAY_YELLOW_D`, 🟢 otherwise; a clause under `DigestCfg.runway_text_days` (default `RUNWAY_TEXT_D`) days also shows its rate and runway. */
export const RUNWAY_RED_D = 3
export const RUNWAY_ORANGE_D = 14
export const RUNWAY_YELLOW_D = 30
export const RUNWAY_TEXT_D = 60
export const RUNWAY_FULL_PCT = 95

/** Days to full at `growth` (unit/day; null: no earlier scan in reach): Infinity when not growing, 0 at or over quota.
 *  `span`: the look-back `growth` was measured over (`span`: `12h`, `3d`, `1d6h`), `since` the scan (ms) it was
 *  measured from (the `over …` link's start); null (or absent) with no growth. */
export interface Runway { days: number; growth: number | null; span?: string | null; since?: number | null }

/** The look-back a→b (ms) in whole hours, rounded as `span` rounds it (`digest_quota._hours`). */
const hours = (a: number, b: number): number => pyRound((b - a) / 3600_000)

/** The `hist` points, `short_days` or more before `t` (ms), that ended a write of a pool between bursts
 *  (`RunwayRules.repeat_days`); none when the rule is off, the pool made fewer than two comparable writes, or it has been
 *  quiet past its own pace (`digest_quota._bursts`). */
function bursts(hist: [number, number][], t: number, v: number, rules: RunwayRules): [number, number][] {
  const days = rules.repeat_days
  if (days === null) return []
  const near = hist.filter(([x]) => x >= t - (days + 1) * 86400_000 && x < t)
  const old = near.filter(([x]) => x <= t - days * 86400_000)
  const pts: [number, number][] = [...near.filter(([x]) => !old.length || x >= old[old.length - 1][0]), [t, v]]
  const added = pts.slice(1).map((p, i) => ({ p, by: p[1] - pts[i][1] }))
  const biggest = Math.max(0, ...added.map(a => a.by))
  const ends = added.filter(a => a.by > 0 && a.by >= rules.repeat_share * biggest).map(a => a.p)
  const gaps = ends.slice(1).map((p, i) => hours(ends[i][0], p[0]))
  const shortH = 24 * rules.short_days
  if (!gaps.length || hours(ends[ends.length - 1][0], t) > Math.max(shortH, rules.repeat_quiet * Math.max(...gaps))) return []
  return ends.filter(([x]) => hours(x, t) >= shortH)
}

/** The fastest net fill per day reaching `v` at `t` (ms) from an earlier `hist` point ([ms, value], in order), the
 *  look-back it spans (`span`) and the point (ms) (`digest_quota._growth`). Of the points in the `rules.reach_days + 1`
 *  days before `t`, every one from the latest at or before `reach_days` back on counts (all of them when none is that
 *  old), except that one under `short_days` back (`hours`) counts only when the fill since it is at least `short_share`
 *  of `free` (what the quota has left at `t`), and one `short_days` or more back that reads a fill only while the
 *  pool's recent rate, the larger of its rate since the latest such point and since its latest scan, is at least
 *  `trend_share` of that point's own rate (null: always); one that reads none (flat, or draining: its arrow points
 *  down) counts as ever. When that last rule drops a point, the pool has stopped or is between bursts: if its earlier
 *  ones make a pattern, the points that ended them (`bursts`) count too, where they read a fill. null when no point
 *  counts. A tie names the longest look-back. */
export function growth(hist0: [number, number][], t: number, v: number, free: number, rules: RunwayRules = RUNWAY_RULES): [number, string, number] | null {
  const hist = hist0.filter(([x]) => x >= t - (rules.reach_days + 1) * 86400_000 && x < t)
  const old = hist.filter(([x]) => x <= t - rules.reach_days * 86400_000)
  const from = old.length ? old[old.length - 1][0] : -Infinity
  const shortH = 24 * rules.short_days
  const longs = hist.filter(([x]) => hours(x, t) >= shortH)
  const perDay = ([t0, v0]: [number, number]): number => (v - v0) / ((t - t0) / 86400_000)
  const recent = longs.length ? Math.max(perDay(longs[longs.length - 1]), perDay(hist[hist.length - 1])) : 0
  let best: [number, string, number] | null = null
  let dropped = false
  for (const [t0, v0] of hist) {
    if (t0 < from) continue
    const rate = perDay([t0, v0])
    if (hours(t0, t) < shortH) {
      if (v - v0 < rules.short_share * free) continue
    } else if (v > v0 && rules.trend_share !== null && recent < rules.trend_share * rate) {
      dropped = true
      continue
    }
    if (!best || rate > best[0]) best = [rate, span(t0, t), t0]
  }
  for (const [t0, v0] of dropped ? bursts(hist0, t, v, rules) : []) {
    const rate = perDay([t0, v0])
    if (v > v0 && (!best || rate > best[0])) best = [rate, span(t0, t), t0]
  }
  return best
}

export function runway(free: number, g: [number, string, number] | null): Runway {
  const [rate, sp, since] = g ?? [null, null, null]
  if (free <= 0) return { days: 0, growth: rate, span: sp, since }
  return { days: rate != null && rate > 0 ? free / rate : Infinity, growth: rate, span: sp, since }
}

/** A pool's over-time view at scan `r` since `since` (ms; `digest_quota._pool_url`): a zone's (buckets `g` sharing a
 *  `zone`) at the root as its bucket group (`?g=`), a lone bucket's under its path. */
export function poolUrl(g: string[], r: QuotaScan, since: number | null, cfg: DigestCfg): string {
  const b = cfg.buckets[g[0]]
  const slug = r.slug ?? encodeScan(r.scan)!
  if (g.length > 1 && b?.zone) return diffUrl(r.scan, slug, since, cfg.site_url, '', b.zone)
  return diffUrl(r.scan, slug, since, cfg.site_url, !b || b.path === null ? g[0] : b.path)
}

export function runwayMark(r: Runway, pct: number): string {
  if (r.days < RUNWAY_RED_D) return ':red_circle: '
  if (r.days < RUNWAY_ORANGE_D || pct >= RUNWAY_FULL_PCT) return ':large_orange_circle: '
  return r.days < RUNWAY_YELLOW_D ? ':large_yellow_circle: ' : ':large_green_circle: '
}

/** `quotas: 'runway-hue'` (specs/digest-runway-marks.md §3; `digest_quota.RUNWAY_HUE_*` / `_runway_hue`): the workspace
 *  emoji `:runway-1:` (red) … `:runway-8:` (green), one more than the cut points (days to full) the runway reaches;
 *  a pool ≥ `RUNWAY_FULL_PCT` full is never calmer than `RUNWAY_HUE_FULL_N`. A pool with a shape gets
 *  `:runway-<shape>-N:`, the same step in the same color; a circle keeps the plain `:runway-N:`. */
export const RUNWAY_HUE_D = [1.8, 3, 6, 10, 19, 33, 60]
export const RUNWAY_HUE_FULL_N = 3

export function hueStep(r: Runway, pct: number): number {
  const n = 1 + RUNWAY_HUE_D.filter(c => r.days >= c).length
  return pct >= RUNWAY_FULL_PCT ? Math.min(n, RUNWAY_HUE_FULL_N) : n
}

export function runwayHue(r: Runway, pct: number, shape: Shape = 'circle'): string {
  return `${code(shape === 'circle' ? `runway.${hueStep(r, pct)}` : `runway.${shape}.${hueStep(r, pct)}`)} `
}

/** Arrow marks, previewed on `/admin/slack`; only `arrow-chip` has its emoji uploaded and is one the job renders: the angle
 *  is the weekly-normalized rate driving the runway, as the trend arrows' scale reads a percent; the color its
 *  `runway-hue` step. `arrow`: a bare arrow in that color; `arrow-disc` / `arrow-chip`: white on a colored disc / rounded
 *  square; `arrow-circle`: today's trend arrow beside a `:runway-N:` circle. */
export type ArrowMark = 'arrow' | 'arrow-disc' | 'arrow-chip' | 'arrow-circle'
export const ARROW_MARKS: ArrowMark[] = ['arrow', 'arrow-disc', 'arrow-chip', 'arrow-circle']
/** Every mark over a pool's runway. */
export type PoolMark = 'runway' | 'runway-hue' | ArrowMark

export const weeklyDeg = (r: Runway, v: number): number => deg(r.growth != null && v > 0 ? (r.growth / v) * 100 : 0, 7)

/** A pool's mark, with its trailing space; `v`: what its quota counts now. */
export function poolMark(mode: PoolMark, r: Runway, pct: number, v: number, shape: Shape = 'circle'): string {
  if (mode === 'runway') return runwayMark(r, pct)
  if (mode === 'runway-hue') return runwayHue(r, pct, shape)
  const [d, n] = [weeklyDeg(r, v), hueStep(r, pct)]
  if (mode === 'arrow-circle') return `${code(`trend.${d}`)} ${code(`runway.${n}`)} `
  if (mode === 'arrow-chip') return `${code(`pool.${n}.${d}`)} `
  return `:pool-${mode === 'arrow' ? 'bare' : 'disc'}-${n}-${d}: `
}

/** A runway's days as the replies show them (`runwayText`'s `≈Nd`, `digest_quota.shown_days`): rounded half to even,
 *  0 under a day (`<1d`); not filling (`Infinity`) as is. */
export function shownDays(days: number): number {
  return !Number.isFinite(days) ? days : days < 1 ? 0 : pyRound(days)
}

/** `, +4.1 Ti/d over 3d, ≈8d to full` (`digest_quota._runway_text`): `[over 3d](url)` given the pool's `url` over
 *  that look-back. */
export function runwayText(r: Runway, cfg: DigestCfg, url?: string): string {
  if (!(r.days > 0 && r.days < (cfg.runway_text_days ?? RUNWAY_TEXT_D)) || r.growth == null) return ''
  const days = r.days < 1 ? '<1d' : `${shownDays(r.days)}d`
  const over = r.span == null ? '' : url ? ` [over ${r.span}](${url})` : ` over ${r.span}`
  return `, +${fixed(r.growth, 1)} ${cfg.unit.short}/d${over}, ≈${days} to full`
}

/** The pools in the reply order (`digest_quota._groups`): the primary's, then each other bucket's in the scan's meta
 *  order, a zone at its first member's position. */
function ordered(r: QuotaScan, cfg: DigestCfg): Pool[] {
  const all = pools(cfg)
  const out: Pool[] = []
  for (const b of [...(cfg.primary ? [cfg.primary] : []), ...Object.keys(r.extra)]) {
    for (const p of all) if (p.buckets.includes(b) && !out.includes(p)) out.push(p)
  }
  return out
}

export interface PoolRow { p: Pool; v: number; pct: number; mark: string; tail: string; text: string }

/** Every pool the scan `r` has, marked and with its headroom. `circles`: most full first, marked by share; `runway`:
 *  the replies' order, marked by runway over `seen` (every scan, in order); `runway-hue`: the same, as `:runway-N:`
 *  steps in each pool's shape. `text`: its share (below `quietPct`, a whole percent of the quota, no headroom) and runway. */
export function poolRows(r: QuotaScan, cfg: DigestCfg, alertAt: number, mode: 'circles' | PoolMark = 'circles', seen: QuotaScan[] = []): PoolRow[] {
  const u = cfg.unit
  const rows = (mode === 'circles' ? pools(cfg) : ordered(r, cfg)).flatMap(p => {
    const v = used(p, r, cfg)
    return v == null ? [] : [{ p, v, pct: pctOf(p, v, cfg) }]
  })
  if (mode === 'circles') rows.sort((a, b) => b.pct - a.pct)
  const t = scanTime(r.scan)
  const rules = runwayRules(cfg)
  return rows.map(({ p, v, pct }) => {
    let m = mark(pct, alertAt)
    let tail = ''
    if (mode !== 'circles') {
      const hist = seen.filter(x => x.scan < r.scan)
        .flatMap(x => { const y = used(p, x, cfg); return y == null ? [] : [[scanTime(x.scan), y] as [number, number]] })
      const free = p.quota.bytes / u.bytes - v
      const rw = runway(free, growth(hist, t, v, free, rules))
      m = poolMark(mode, rw, pct, v, p.shape)
      tail = runwayText(rw, cfg, rw.since != null ? poolUrl(p.buckets, r, rw.since, cfg) : undefined)
    }
    // a quota change due soon (`quotaNotice`; `cfg` resolved at `r`, `cfgAt`) as the replies name it
    const n = quotaNotice(p.quota)
    if (pct < quietPct(cfg)) return { p, v, pct, mark: m, tail, text: `${fixed(pct, 0)}% of ${p.quota.short ?? p.quota.name}${n ? ` (${n})` : ''}${tail}` }
    const free = p.quota.bytes / u.bytes - v
    const room = free >= 0 ? `${fixed(free, 1)} ${u.short} free` : `${fixed(-free, 1)} ${u.short} over`
    return { p, v, pct, mark: m, tail, text: `${fixed(pct, 1)}% of ${p.quota.short ?? p.quota.name} (${room}${n ? `; ${n}` : ''})${tail}` }
  })
}

/** The OP's quota line at scan `r`: `poolRows`, one clause each. */
export function quotaLine(r: QuotaScan, cfg: DigestCfg, alertAt: number, mode: 'circles' | PoolMark = 'circles', seen: QuotaScan[] = []): string {
  const clauses = poolRows(r, cfg, alertAt, mode, seen).map(({ p, mark: m, text }) => `${m}${poolText(p, cfg)} ${text}`)
  return clauses.length ? `*Quotas:* ${clauses.join(' · ')}` : ''
}
