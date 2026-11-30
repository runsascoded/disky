/** The `cost` digest template's OP: its text and its storage-class plot's `/api/digest-image` request, from the
 * month's per-day rows (the job sends them: `CostTemplate.rows_json`; goldens: `./parity.test.ts`). Pure; DOM-free. */
import { encodeScan, scanTime } from '../scanSlug'
import { deg, diffUrl, type DigestCfg, type DigestParams, type OpLinks, monthLinks, pct, span, tb, usd, weekOf, windowLabel, windowStart } from './common'
import { addDays, dayOf, grouped, hhmm, iso, md, mon3, monthYear, pyRound } from './pyfmt'
import { code } from '@disk-tree/pages-kit/emoji'
import { LINK_ARROW, type RenderedReply } from './quotaReply'

/** One day's sender scan: TiB total and per class, $/mo, deltas vs the previous day's (null: none). */
export interface CostRow {
  /** The scan id (`YYYY-MM-DD[THHMM]`). */
  date: string
  slug: string | null
  tb: number
  cost: number
  dtb: number | null
  dcost: number | null
  std: number
  near: number
  cold: number
  arch: number
  /** The previous day's scan id (the deltas' baseline); null only with no prior scan. */
  prev: string | null
}

/** A month's rows (`rows`, each a reply) and the OP window's days before it (`pre`). */
export interface CostRows { template: 'cost'; pre: CostRow[]; rows: CostRow[] }

const TIB = 1024 ** 4
// the image's tiers, bottom → top (cold → hot)
const TIERS = [['arch', 'Archive'], ['cold', 'Coldline'], ['near', 'Nearline'], ['std', 'Standard']] as const

const day = (r: CostRow): number => dayOf(r.date)
const dlink = (r: CostRow): string => r.slug ?? encodeScan(r.date)!

/** The month's window: its first day, every row held, its baseline `[TiB, scan id]` (`Month.window` / `Month.back`). */
function window(m: CostRows, month: number, p: DigestParams): { start: number; seen: CostRow[]; back: [number, string] } {
  const start = windowStart(month, day(m.rows[m.rows.length - 1]), p.windowDays)
  const seen = [...m.pre, ...m.rows]
  const before = seen.filter(r => day(r) < start)
  const back: [number, string] = before.length
    ? [before[before.length - 1].tb, before[before.length - 1].date]
    : [seen[0].tb - (seen[0].dtb ?? 0), seen[0].prev ?? seen[0].date]
  return { start, seen, back }
}

/** The OP's markdown (`digest_cost.op_body`). */
export function opText(m: CostRows, month: number, cfg: DigestCfg, p: DigestParams, links: OpLinks): string {
  const site = cfg.site_url
  const rows = m.rows
  const baseTb = rows[0].tb - (rows[0].dtb ?? 0)
  const mdtb = rows[rows.length - 1].tb - baseTb
  const mweekly = baseTb ? ((((mdtb / baseTb) * 100) * 7) / rows.length) : 0
  const { start, seen, back: [backTb, backAt] } = window(m, month, p)
  const last = rows[rows.length - 1]
  const backUrl = `${site}/?d=${dlink(last)}-${span(scanTime(backAt), scanTime(last.date))}#over-time`
  // month-to-date's baseline: the first row's delta baseline; absent one, the first row itself
  const mtdSince = rows[0].prev ? scanTime(rows[0].prev) : rows[0] !== last ? scanTime(rows[0].date) : null
  const figures: Record<'mtd' | 'window', string> = {
    mtd: `**${tb(mdtb)} TiB** [month-to-date](${diffUrl(last.date, dlink(last), mtdSince, site)}) · `,
    // (none when it starts where month-to-date does: a store whose first scan is this month's)
    window: backAt !== (rows[0].prev ?? rows[0].date) ? `**${tb(last.tb - backTb)} TiB** [${windowLabel(start, backAt, p.windowDays)}](${backUrl}) · ` : '',
  }
  const lines = [`${code(`trend.${deg(mweekly)}`)} ${p.headline.map(f => figures[f]).join('')}[dashboard](${site}/)`, '', '*Weekly summaries*']
  const mon0 = weekOf(p.weeks === 'month' ? month : start)
  const weeks = new Map<number, CostRow[]>()
  for (const r of seen) {
    if (day(r) < mon0) continue
    const k = weekOf(day(r))
    weeks.set(k, [...(weeks.get(k) ?? []), r])
  }
  const lastMon = [...weeks.keys()].pop()
  const first = weeks.values().next().value![0]
  // the first week's baseline: its first row's delta baseline; absent one, a day before that row
  const base0 = first.prev ? scanTime(first.prev) : addDays(scanTime(first.date), -1)
  const [wTb, wCost] = [first.tb - (first.dtb ?? 0), first.cost - (first.dcost ?? 0)]
  let prevEnd: CostRow | null = null
  for (const [mon, ws] of weeks) {
    const end = ws[ws.length - 1]
    if (end === first && first.dtb === null) continue
    const [bTb, bCost] = prevEnd !== null ? [prevEnd.tb, prevEnd.cost] : [wTb, wCost]
    const bAt = prevEnd !== null ? scanTime(prevEnd.date) : base0
    const wdtb = end.tb - bTb
    const wpct = bTb ? (wdtb / bTb) * 100 : 0
    const partial = new Set(ws.map(day)).size < 7 && mon === lastMon ? ' _(partial)_' : ''
    const earlier = addDays(mon, 6) < month ? ` (${mon3(day(end))})` : ''
    lines.push(
      `${code(`trend.${deg(wpct)}`)} [wk of ${md(mon)}](${site}/?d=${dlink(end)}-${span(bAt, scanTime(end.date))}#over-time)${earlier}${partial} — ` +
        `**${grouped(end.tb, 0)} TiB** (${tb(wdtb)}, ${pct(wdtb, end.tb)}%) · $${grouped(end.cost, 0)}/mo (${usd(end.cost - bCost)})`,
    )
    prevEnd = end
  }
  lines.push(...monthLinks(month, links))
  if (links.plotUrl !== null) lines.push('', `![${cfg.title} — ${monthYear(month)}](${links.plotUrl})`)
  return lines.join('\n')
}

/** The plot's `/api/digest-image` request (`digest_cost.image_body`, `kind: tiers`). */
export function imageRequest(m: CostRows, month: number, cfg: DigestCfg, p: DigestParams): Record<string, unknown> {
  const rows = m.rows
  const { start, seen, back } = window(m, month, p)
  const before = seen.filter(r => day(r) < start)
  const byDay = new Map<string, CostRow>()
  for (const r of [...before.slice(-1), ...seen.filter(r => day(r) >= start)]) byDay.set(r.date.slice(0, 10), r)
  const body: Record<string, unknown> = {
    kind: 'tiers',
    title: `${cfg.title} — ${monthYear(month)}`,
    note: `${cfg.host} · TiB`,
    month: iso(month).slice(0, 7),
    from: iso(start),
    units: 'TiB',
    tiers: TIERS.map(([, name]) => name),
    points: [...byDay.values()].map(r => ({ scan: r.date, bytes: TIERS.map(([k]) => pyRound(r[k] * TIB)) })),
  }
  const from = p.diff === 'mtd' ? rows[0].prev ?? rows[0].date : back[1]
  const to = rows[rows.length - 1].date
  if (from < to) {
    const [a, z] = [scanTime(from), scanTime(to)]
    body.diff = { from, to, path: '', title: `What changed — ${md(a)} → ${md(z)}` }
  }
  return body
}

// ---- the replies (`digest_cost.reply` / `day_line` / `week_summary`, `CostTemplate.units`) ---------------------------

/** ``r``'s interval from the scan before it, in hours (24 when either id has no time: a daily scan keeps the fixed day
 *  even across a missed one). */
const hours = (r: CostRow): number => (r.prev && (r.date + r.prev).includes('T') ? (scanTime(r.date) - scanTime(r.prev)) / 3_600_000 : 24)
/** A signed Δ% (`digest._pct_val`). */
const pctVal = (dtb: number, total: number): number => { const prev = total - dtb; return prev ? (dtb / prev) * 100 : 0 }
/** ``r``'s trend arrow: its Δ% projected over its real interval to a weekly rate (a day: ×7). */
const rowDeg = (r: CostRow): number => { const h = hours(r); return deg(pctVal(r.dtb ?? 0, r.tb), h > 0 ? 168 / h : 7) }
const diffAt = (r: CostRow, cfg: DigestCfg): string => `${cfg.site_url}/?d=${dlink(r)}#diff`
const dollars = (v: number): string => `$${grouped(v, 0)}`

/** What a cost reply needs beyond the config: the avatars' cache-buster (`digest.AVATAR_REV`), the OP's sender (a
 *  `weekly` reply's), the platform (Discord's link reads `view →`). */
export interface CostReplyOpts { avatarRev: number; opSender: { icon_url?: string | null; icon_emoji?: string | null }; platform?: 'slack' | 'discord' }

/** One day's reply over its sender scan (`digest_cost.reply`): the size headline as its sender, the $/mo and a link to
 *  the day's diff as its body, then its scan's time (none for a scan id with no time), its trend arrow as its avatar. */
function costReply(r: CostRow, cfg: DigestCfg, o: CostReplyOpts): RenderedReply {
  const dtb = r.dtb ?? 0
  const url = diffAt(r, cfg)
  const link = o.platform === 'discord' ? `· [view →](${url})` : `[${LINK_ARROW}](${url})`
  return {
    key: r.date.slice(0, 10), scan: r.date,
    username: `${md(day(r))} — ${grouped(r.tb, 0)} TiB (${tb(dtb)}, ${pct(dtb, r.tb)}%)`,
    body: `${dollars(r.cost)}/mo (${usd(r.dcost ?? 0)}) ${link}${r.date.includes('T') ? `\n_as of ${md(day(r))} ${hhmm(scanTime(r.date))}Z_` : ''}`,
    icon_url: `${cfg.icons_base}/arrows/av_deg${rowDeg(r)}.png?v=${o.avatarRev}`, icon_emoji: null,
  }
}

/** ``r``'s line in a weekly reply (`digest_cost.day_line`). */
function dayLine(r: CostRow, cfg: DigestCfg): string {
  const dtb = r.dtb ?? 0
  return `${code(`trend.${rowDeg(r)}`)} [${md(day(r))}](${diffAt(r, cfg)}) — **${grouped(r.tb, 0)} TiB** (${tb(dtb)}, ${pct(dtb, r.tb)}%) · ${dollars(r.cost)}/mo (${usd(r.dcost ?? 0)})`
}

/** A weekly reply's first line: the week so far over ``rows`` (its days), its arrow at the week's rate
 *  (`digest_cost.week_summary`). */
function weekSummary(rows: CostRow[]): string {
  const total = rows[rows.length - 1].tb
  const dtb = pyRound(rows.reduce((a, r) => a + (r.dtb ?? 0), 0), 1)
  const dcost = rows.reduce((a, r) => a + (r.dcost ?? 0), 0)
  const h = rows.reduce((a, r) => a + hours(r), 0)
  const d = deg(pctVal(dtb, total), h > 0 ? 168 / h : 1)
  return `${code(`trend.${d}`)} *week:* **${tb(dtb)} TiB (${pct(dtb, total)}%)** · ${usd(dcost)}/mo`
}

/** The month's replies as the converge posts them, newest first (`digest.replies_json` over `CostTemplate.units`): a
 *  reply a day (`sender`), or a reply a week (`weekly`, `digest.weekly_units`: `wk-<Monday>`, sent as `wk of M/D` with
 *  the OP's sender, the week so far then each day's line). Never a provisional reply: a day's is posted once its sender
 *  is known. */
export function costReplies(m: CostRows, cfg: DigestCfg, variant: string, o: CostReplyOpts): RenderedReply[] {
  if (variant !== 'weekly') return m.rows.map(r => costReply(r, cfg, o)).reverse()
  const weeks = new Map<number, number[]>()
  m.rows.forEach((r, i) => {
    const wk = weekOf(day(r))
    weeks.set(wk, [...(weeks.get(wk) ?? []), i])
  })
  const out: RenderedReply[] = []
  for (const [wk, idx] of weeks) {
    const days = idx.map(i => m.rows[i])
    const body = [...(days.length > 1 ? [weekSummary(days)] : []), ...days.map(r => dayLine(r, cfg))].join('\n')
    out.push({ key: `wk-${iso(wk)}`, scan: days[days.length - 1].date, username: `wk of ${md(wk)}`, body, icon_url: o.opSender.icon_url ?? null, icon_emoji: o.opSender.icon_emoji ?? null })
  }
  return out.reverse()
}
