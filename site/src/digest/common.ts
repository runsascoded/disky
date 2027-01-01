/** The digest renderer's shared pieces: config and params, arrow degrees, the `?d=` link tokens and the OP window
 * (`cloud/src/disky_cloud/digest.py`'s, ported byte for byte: `./parity.test.ts`). Pure; DOM-free. */
import type { ReplyMarks } from './quotaReply'
import { scanTime } from '../scanSlug'
import type { ArrowMark } from './pools'
import type { TemplateName } from './templates'
import { addDays, dayOf, fixed, grouped, hhmm, md, MONTHS, pyRound } from './pyfmt'

export const MINUS = '−'

/** A quota's value from `at` (UTC, ISO 8601) on (`digest.QuotaChange`); `why`: what changed it, named beside the plot's
 *  line at `at`; `known`: when it became known, before which no clause names it in advance (null: always). */
export interface QuotaChange { at: string; bytes: number; name: string; short: string | null; why: string | null; known: string | null }
/** `changes`: its schedule in time order (`digest.Quota.changes`): from each change's `at` on, the quota is that
 *  change's value; `bytes`/`name`/`short` are the value before the first. Absent: none. */
export interface Quota {
  bytes: number; name: string; short: string | null; classes: number[]; changes?: QuotaChange[]
  /** A Slack emoji set before the pool's bucket name in the OP (`digest.Quota.icon`: hf's `:earth_americas:` / `:lock:`); absent: none. */
  icon?: string
}

const DAY_MS = 86400_000
/** `DigestCfg.quota_notice_days`' default (`digest.DigestConfig.quota_notice_days`). */
export const QUOTA_NOTICE_D = 30

/** The quota in force at `t` (ms; `digest.Quota.at`): the last change at or before it, else the first value; its
 *  `changes` the ones still to come within `notice` ms of `t` and already `known` at `t`. Resolve from the configured
 *  quota, never a resolved one. */
export function quotaAt(q: Quota, t: number, notice = Infinity): Quota {
  if (!q.changes?.length) return q
  const cur = [...q.changes].reverse().find(c => Date.parse(c.at) <= t)
  const later = q.changes.filter(c => Date.parse(c.at) > t && (c.known == null || Date.parse(c.known) <= t) && Date.parse(c.at) - t <= notice)
  return cur
    ? { bytes: cur.bytes, name: cur.name, short: cur.short, classes: q.classes, changes: later, ...(q.icon ? { icon: q.icon } : {}) }
    : { ...q, changes: later }
}

/** `cfg` with every quota as in force at `t` (ms), each one's `changes` those due within `quota_notice_days`
 *  (`digest.DigestConfig.quotas_at`): what a reply, the alert or the OP at a scan at `t` measures against. */
export function cfgAt(cfg: DigestCfg, t: number): DigestCfg {
  if (!Object.values(cfg.buckets).some(b => b.quotas.some(q => q.changes?.length))) return cfg
  const notice = (cfg.quota_notice_days ?? QUOTA_NOTICE_D) * DAY_MS
  const buckets = Object.fromEntries(Object.entries(cfg.buckets).map(([n, b]) => [n, { ...b, quotas: b.quotas.map(q => quotaAt(q, t, notice)) }]))
  return { ...cfg, buckets }
}

/** SI quota label (`digest_quota._qlabel`): 1 PB → `1P`, 100 TB → `100T`. */
export const qlabel = (b: number): string => (b >= 10 ** 15 ? `${b / 10 ** 15}P` : `${b / 10 ** 12}T`)

/** A resolved quota's next change (`digest_quota._notice`), as a clause names it: `0.1T private from 2/10`; `''` when
 *  none is due. */
export function quotaNotice(q: Quota): string {
  const c = q.changes?.[0]
  if (!c) return ''
  const d = new Date(Date.parse(c.at))
  return `${c.short || qlabel(c.bytes)} from ${d.getUTCMonth() + 1}/${d.getUTCDate()}`
}
/** A pool's `runway-hue` mark (`digest.QUOTA_SHAPES`). */
export type Shape = 'circle' | 'square' | 'diamond' | 'triangle' | 'star'
/** `shape` absent: a circle (the job omits the default; bundles before it have none). */
export interface BucketCfg { label: string | null; path: string | null; zone: string | null; quotas: Quota[]; shape?: Shape }

/** The digest config's display fields, as the job writes them (`digest.cfg_json`). */
export interface DigestCfg {
  template: TemplateName
  title: string
  site_url: string
  host: string
  unit: { name: string; bytes: number; short: string }
  primary: string | null
  buckets: Record<string, BucketCfg>
  prices: Record<string, number>
  icons_base: string
  /** false: the plot is its chart alone, without the "What changed" map, whose cells name buckets and folders
   *  (`digest.DigestConfig.diff_map`); absent: both. */
  diff_map?: boolean
  /** A pool filling within this many days gets its rate and `≈Nd to full` (`digest.DigestConfig.runway_text_days`); absent: `RUNWAY_TEXT_D`. */
  runway_text_days?: number
  /** A quota change this many days out or nearer is named and can raise the alert (`digest.DigestConfig.quota_notice_days`); absent: `QUOTA_NOTICE_D`. */
  quota_notice_days?: number
  /** Under a brief mark style, a pool under this share reads as just `NN% of <quota>` (`digest.DigestConfig.quiet_pct`); absent: `QUIET_PCT`. */
  quiet_pct?: number
  /** The runway's look-back rules that differ from `RUNWAY_RULES` (`digest.RunwayRules`); absent: none. */
  runway?: Partial<RunwayRules>
}

/** Which look-backs a pool's runway is measured over (`digest.RunwayRules`, the quota config's `runway` block; `pools.growth`
 *  applies them): every scan from the latest at or before `reach_days` back; one under `short_days` back only once the pool
 *  filled `short_share` of what is free since it; one `short_days` or more back that reads a fill only while the pool's
 *  recent rate is at least `trend_share` of that look-back's own rate (null: always). When that drops
 *  one, a pool between bursts (two or more scans of the last `repeat_days`, null: off, added at least `repeat_share` of what
 *  the biggest did, and the quiet since the last is at most `repeat_quiet` times the longest gap between them) counts the
 *  scans that ended them. */
export interface RunwayRules {
  reach_days: number
  short_days: number
  short_share: number
  trend_share: number | null
  repeat_days: number | null
  repeat_share: number
  repeat_quiet: number
}

/** What the page can vary (specs/slack-preview-page.md); `DEFAULT_PARAMS` is what the job posts. */
export interface DigestParams {
  /** The window's length in days, inclusive of today. */
  windowDays: number
  /** The latest scan's position across the plot's width on the month's 1st and last day (linear between). */
  todayAt: [number, number]
  /** The "What changed" map's span: the window's, or month-to-date. */
  diff: 'window' | 'mtd'
  /** The headline's figures, in order. */
  headline: ('mtd' | 'window')[]
  /** Which weeks the summaries list: every one overlapping the window, or the month's. */
  weeks: 'window' | 'month'
  /** quota: a quota line under the headline: every pool most full first, marked by pressure
   *  (specs/digest-quota-pressure.md); every pool in the replies' order, marked by runway (specs/digest-runway-marks.md);
   *  or none. */
  quotas: 'off' | 'circles' | 'runway' | 'runway-hue' | ArrowMark
  /** quota: the plot's chart: the primary's usage against its quota, or every pool's % of its quota. */
  plot: 'usage' | 'pools'
  /** The share (%) a pool is marked red at; orange from 10 points below. */
  alertAt: number
  /** quota: the primary's figures with the others alongside, or every bucket's: the headline and weeks over all of them, a
   *  line per pool. */
  layout: 'primary' | 'pools'
  /** quota, the page only (the job's are `quota_marks` / `total_headline`): the candidate's reply marks; absent: as rendered. */
  replyMarks?: ReplyMarks
  /** quota, the page only: its replies' headline over every bucket, or the primary; absent: as rendered. */
  replyTotal?: boolean
  /** quota, the page only: each pool on its own line in a reply. */
  replyLines?: boolean
  /** quota, the page only: a reply's sender avatar is one tile per pool. */
  replyCollage?: boolean
}

export const DEFAULT_PARAMS: DigestParams = {
  windowDays: 30, todayAt: [0.7, 1], diff: 'window', headline: ['mtd', 'window'], weeks: 'window', quotas: 'off', plot: 'usage', alertAt: 90, layout: 'primary',
}

/** What the OP renders around its rows: the hosted plot's URL (null: no image line), the previous month's thread's and
 *  the next month's (a closed month's OP, edited once the next month's is posted; absent or null: none). */
export interface OpLinks { plotUrl: string | null; prevUrl: string | null; nextUrl?: string | null }

// Weekly-halving arrow buckets: |dpct| >= THRESH[i] -> deg (i+1)*10 (capped 80).
const THRESH = [0.39, 0.78, 1.5, 3.1, 6.25, 12.5, 25, 50]

/** The signed arrow degree for a percent change, time-normalized by `mult` (`digest.deg`). */
export function deg(pct: number, mult = 1): number {
  const a = Math.abs(pct) * mult
  let d = 0
  THRESH.forEach((t, i) => { if (a >= t) d = (i + 1) * 10 })
  d = Math.min(80, d)
  return pct < 0 ? -d : d
}

/** A signed size change: `+1.5`, `−0.3`, and `−0.0` for a decrease too small to show (a delta already rounded to one
 *  place carries it as `-0`); only no change at all reads `+0.0` (`digest._tb`). */
export const tb = (v: number): string => {
  const s = fixed(Math.abs(v), 1)
  return v < 0 || Object.is(v, -0) ? `${MINUS}${s}` : `+${s}`
}

/** A change's percent of its baseline, unsigned (`digest._pct`). */
export function pct(dtb: number, total: number): string {
  const prev = total - dtb
  return fixed(prev ? Math.abs((dtb / prev) * 100) : 0, 1)
}

/** `$` + an integer, comma-grouped, signed (`digest_cost._usd`). */
export const usd = (v: number): string => (v >= 0 ? '+$' : `${MINUS}$`) + grouped(Math.abs(v), 0)

/** The `?d=` look-back token for a → b (epoch ms): `1d12h`, `7d`, `12h` (`digest._span`). */
export function span(a: number, b: number): string {
  const h = pyRound((b - a) / 3600_000)
  const [days, hours] = [Math.floor(h / 24), h % 24]
  return (days ? `${days}d` : '') + (hours ? `${hours}h` : '') || '0h'
}

/** A diff link: the map at `scan` (its `?d=` slug) looking back to `since` (epoch ms; null: no look-back), under
 *  `bucket`'s path (`''`: the root), showing only the named bucket group `g` (`?g=`) when given. */
export function diffUrl(scan: string, slug: string, since: number | null, site: string, bucket = '', g?: string): string {
  const s = since !== null ? `-${span(since, scanTime(scan))}` : ''
  return `${site}/${bucket}?d=${slug}${s}${g ? `&g=${encodeURIComponent(g)}` : ''}#over-time`
}

/** The window's first day (epoch ms): the longer of `days` days to `today`, inclusive, and the month to date
 *  (`digest.window_start`). */
export const windowStart = (month: number, today: number, days: number): number => Math.min(month, addDays(today, -(days - 1)))

/** A day's ISO week's Monday (`digest.week_of`). */
export const weekOf = (t: number): number => addDays(t, -((new Date(t).getUTCDay() + 6) % 7))

/** When `scan` ran, as a message says it: `11/29 12:03Z` (`day` false: `12:03Z`), or its date alone when that is all its id
 *  holds (`11/29`): a date-only scan ran at some time that day, not at its midnight (`digest_quota._stamp`). */
export function stampOf(scan: string, day = true): string {
  const on = md(dayOf(scan.slice(0, 10)))
  return scan.length === 10 ? on : `${day ? `${on} ` : ''}${hhmm(scanTime(scan))}Z`
}

/** The look-back figure's label (`digest.window_label`): `last 30d` from a scan before the window, else `since M/D`. */
export const windowLabel = (start: number, since: string, days: number): string =>
  dayOf(since) < start ? `last ${days}d` : `since ${md(dayOf(since))}`

/** The OP's links to the previous and next months' threads, as lines: `← October · December →`, either alone, or none. */
export function monthLinks(month: number, links: OpLinks): string[] {
  const m = new Date(month).getUTCMonth()
  const parts = [
    ...(links.prevUrl ? [`[← ${MONTHS[(m + 11) % 12]}](${links.prevUrl})`] : []),
    ...(links.nextUrl ? [`[${MONTHS[(m + 1) % 12]} →](${links.nextUrl})`] : []),
  ]
  return parts.length ? ['', parts.join(' · ')] : []
}

/** A month id (`YYYY-MM`) as its 1st's UTC midnight. */
export const monthOf = (m: string): number => dayOf(`${m}-01`)
