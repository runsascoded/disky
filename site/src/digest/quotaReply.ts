import { compactQuietLines } from './compact'
/** The `quota` digest template's replies (`digest_quota.day_rows` / `reply`, ported byte for byte; goldens:
 * `./replyParity.test.ts`), so `/admin/slack` can show a candidate's replies. The job still renders what it posts in
 * Python. `ArrowMark`s exist only here: a preview of marks with no emoji uploaded. Pure; DOM-free. */
import { scanTime } from '../scanSlug'
import { cfgAt, type DigestCfg, deg, diffUrl, pct, qlabel, quotaNotice, tb as signed, type Quota, stampOf, weekOf } from './common'
import { bucketLink, type QuotaRows, type QuotaScan, dextra, dlink, scoped } from './quota'
import { growth, hueStep, mark, poolMark, type PoolMark, poolUrl, quietPct, runway, type Runway, runwayRules, runwayText, shownDays, shownMembers, weeklyDeg } from './pools'
import { dayOf, fixed, grouped, iso, md, pyRound } from './pyfmt'
import { code } from '@disk-tree/pages-kit/emoji'

export type ReplyMarks = 'warning' | 'circles' | PoolMark

/** What the job renders replies under, beyond the OP's config (`QuotaTemplate.reply_json`). */
export interface ReplyCfg {
  quota_marks: ReplyMarks
  total_headline: boolean
  /** Absent: a bundle from before the option. */
  reply_lines?: boolean
  reply_hour: number
  provisional: boolean
  alert_pct: number | null
  /** A pool within this many days of full raises the alert too (`digest_quota._alerting`); absent: no such trigger. */
  alert_days?: number | null
  op_sender: { icon_url?: string; icon_emoji?: string }
  avatar_rev: number
  /** Each scan's first run's trigger; a scan without one goes by the clock. */
  triggers: Record<string, string>
}

/** One quota pool's tile in a candidate's collage avatar: its `runway-hue` step and the arrow's angle (`poolMark`'s). */
export interface ReplyCell { n: number; deg: number }

export interface RenderedReply {
  key: string
  scan: string
  username: string
  body: string
  icon_url: string | null
  icon_emoji: string | null
  /** A candidate's collage avatar, in the reply's pool order; the job has no such avatar. */
  icon_cells?: ReplyCell[]
}

/** What a candidate overrides; absent: as the bundle was rendered. `lines`: each pool on its own line, its mark leading.
 *  `collage`: the sender avatar is one tile per pool, not the day's trend arrow. */
/** `stamp: false`: no reply ends with its scan's time (a Discord twin's, as `QuotaTemplate.units` for `discord`). */
export interface ReplyOverrides { marks?: ReplyMarks; total?: boolean; lines?: boolean; collage?: boolean; stamp?: boolean }

const HOURS_PER_WEEK = 168
const ALERT_MARK = ':warning:'
export const LINK_ARROW = '↗︎'
const PROVISIONAL_ICON = ':hourglass_flowing_sand:'
const RUNWAY_MARKS: ReplyMarks[] = ['runway', 'runway-hue', 'arrow', 'arrow-disc', 'arrow-chip', 'arrow-circle']
const BRIEF_MARKS: ReplyMarks[] = ['circles', ...RUNWAY_MARKS]

interface DayRow {
  date: string
  s: QuotaScan
  dtb: number | null
  hours: number | null
  since: number | null
  dextra: Record<string, number | null>
  provisional: boolean
  /** The scans up to and including `s`, its runway's history (`growth` keeps those within its look-back). */
  hist: QuotaScan[]
  /** The prior day's reply scan (each pool's change, `poolChange`); null: none. */
  prev: QuotaScan | null
}

const dateOf = (r: QuotaScan): string => r.scan.slice(0, 10)

function row(date: string, s: QuotaScan, prev: QuotaScan | null, seen: QuotaScan[], provisional = false): DayRow {
  const t = scanTime(s.scan)
  return {
    date, s, provisional,
    dtb: prev ? pyRound(s.tb - prev.tb, 1) : null,
    hours: prev ? (t - scanTime(prev.scan)) / 3600_000 : null,
    since: prev ? scanTime(prev.scan) : null,
    dextra: dextra(s, prev),
    hist: seen.filter(x => x.scan <= s.scan),
    prev,
  }
}

/** One row per in-month UTC day that has its reply scan (`day_rows`). */
function dayRows(m: QuotaRows, variant: string, rc: ReplyCfg, provisional = false): DayRow[] {
  const seen = [...m.pre, ...m.lead, ...m.rows]
  const days = new Map<string, QuotaScan[]>()
  for (const r of [...m.lead, ...m.rows]) days.set(dateOf(r), [...(days.get(dateOf(r)) ?? []), r])
  const replyable = (r: QuotaScan) => new Date(scanTime(r.scan)).getUTCHours() >= rc.reply_hour && rc.triggers[r.scan] !== 'manual'
  const first = dateOf(m.rows[0])
  const out: DayRow[] = []
  let prev: QuotaScan | null = null
  ;[...days.entries()].forEach(([date, rs], i) => {
    let s: QuotaScan | undefined
    if (variant === 'body') s = rs[rs.length - 1]
    else {
      const later = i + 1 < days.size || m.closed
      s = rs.find(replyable) ?? (later ? rs[rs.length - 1] : undefined)
      if (!s) {
        if (provisional && date >= first) out.push(row(date, rs[rs.length - 1], prev, seen, true))
        return
      }
    }
    if (date >= first) out.push(row(date, s, prev, seen))
    prev = s
  })
  return out
}

/** `NN.N% of <quota> (<n> Ti free)` (`_quota_clause`); a change due soon (`quotaNotice`) closes the parenthesis, or
 *  opens one after a brief share. */
function quotaClause(v: number, q: Quota, cfg: DigestCfg, brief = false): string {
  const u = cfg.unit
  const qt = q.bytes / u.bytes
  const share = (v / qt) * 100
  const n = quotaNotice(q)
  if (brief && share < quietPct(cfg)) return `${fixed(share, 0)}% of ${q.short || qlabel(q.bytes)}${n ? ` (${n})` : ''}`
  const room = v <= qt ? `${grouped(qt - v, 1)} ${u.short} free` : `${grouped(v - qt, 1)} ${u.short} over`
  return `${fixed(share, 1)}% of ${q.short || qlabel(q.bytes)} (${room}${n ? `; ${n}` : ''})`
}

type Member = [string, number]

/** The day's buckets grouped by quota: a zone's at its first member's position (`_groups`). */
function groups(day: DayRow, cfg: DigestCfg): Member[][] {
  const out = new Map<string, Member[]>()
  for (const [b, v] of [[cfg.primary!, day.s.tb] as Member, ...Object.entries(day.s.extra)]) {
    const z = cfg.buckets[b]?.zone
    const key = z ? `zone:${z}` : `bucket:${b}`
    out.set(key, [...(out.get(key) ?? []), [b, v]])
  }
  return [...out.values()]
}

function fill(g: Member[], day: DayRow, cfg: DigestCfg): number | null {
  const u = cfg.unit.bytes
  if (g.length > 1) {
    const q = cfg.buckets[g[0][0]].quotas[0]
    return q ? (g.reduce((a, [, v]) => a + v, 0) / (q.bytes / u)) * 100 : null
  }
  const [name, v] = g[0]
  const b = cfg.buckets[name]
  if (!b || !b.quotas.length) return null
  const classes = name === cfg.primary ? day.s.classes : null
  return Math.max(...b.quotas.map(q => (scoped(v, classes, q) / (q.bytes / u)) * 100))
}

/** A group's fullest share under its quotas' next changes (`_fill_after`: a resolved config's, due within
 *  `quota_notice_days`); null when none is due. */
function fillAfter(g: Member[], day: DayRow, cfg: DigestCfg): number | null {
  const u = cfg.unit.bytes
  if (g.length > 1) {
    const q = cfg.buckets[g[0][0]].quotas[0]
    return q?.changes?.length ? (g.reduce((a, [, v]) => a + v, 0) / (q.changes[0].bytes / u)) * 100 : null
  }
  const [name, v] = g[0]
  const classes = name === cfg.primary ? day.s.classes : null
  const fs = (cfg.buckets[name]?.quotas ?? []).flatMap(q => (q.changes?.length ? [(scoped(v, classes, q) / (q.changes[0].bytes / u)) * 100] : []))
  return fs.length ? Math.max(...fs) : null
}

function groupUsed(g: string[], s: QuotaScan, q: Quota, cfg: DigestCfg): number {
  const size = (b: string) => (b === cfg.primary ? s.tb : s.extra[b] ?? 0)
  if (g.length > 1) return g.reduce((a, b) => a + size(b), 0)
  return g[0] === cfg.primary ? scoped(s.tb, s.classes, q) : size(g[0])
}

/** Group `g`'s runway against one quota `q` (`_quota_runway`), with what `q` counts at the day's scan. */
function quotaRunway(g: string[], day: DayRow, q: Quota, cfg: DigestCfg): { r: Runway; v: number } {
  const v = groupUsed(g, day.s, q, cfg)
  const hist = day.hist.filter(x => x.scan < day.s.scan).map(x => [scanTime(x.scan), groupUsed(g, x, q, cfg)] as [number, number])
  const free = q.bytes / cfg.unit.bytes - v
  return { r: runway(free, growth(hist, scanTime(day.s.scan), v, free, runwayRules(cfg))), v }
}

/** The group's shortest runway over its quotas (`_group_runway`), with what that quota counts at the day's scan. */
function groupRunway(g: string[], day: DayRow, cfg: DigestCfg): { r: Runway; v: number } | null {
  const qs = g.length > 1 ? cfg.buckets[g[0]].quotas.slice(0, 1) : cfg.buckets[g[0]]?.quotas ?? []
  if (!qs.length) return null
  let best: { r: Runway; v: number } | null = null
  for (const q of qs) {
    const { r, v } = quotaRunway(g, day, q, cfg)
    if (!best || r.days < best.r.days) best = { r, v }
  }
  return best
}

function clause(g: Member[], day: DayRow, cfg: DigestCfg, marks: ReplyMarks): string {
  const brief = BRIEF_MARKS.includes(marks)
  const u = cfg.unit
  if (g.length === 1) {
    const [name, v] = g[0]
    const qs = cfg.buckets[name]?.quotas ?? []
    const link = bucketLink(name, day.s, day.since, cfg)
    if (!qs.length) return `${link}: ${grouped(v, 0)} ${u.short}`
    const classes = name === cfg.primary ? day.s.classes : null
    return `${link}: ${qs.map(q => quotaClause(scoped(v, classes, q), q, cfg, brief)).join(', ')}`
  }
  const q = cfg.buckets[g[0][0]].quotas[0]
  const total = g.reduce((a, [, v]) => a + v, 0)
  const shown = shownMembers(g)
  if (shown.length <= 1) {
    const link = bucketLink((shown.length ? shown : g)[0][0], day.s, day.since, cfg)
    return `${link}: ${q ? quotaClause(total, q, cfg, brief) : `${grouped(total, 0)} ${u.short}`}`
  }
  const parts = shown.map(([b, v]) => `${bucketLink(b, day.s, day.since, cfg)} ${grouped(v, 0)}`).join(' + ')
  return `${parts} ${u.short}` + (q ? `: ${quotaClause(total, q, cfg, brief)}` : '')
}

/** What `q`'s pool gained since the prior day's reply scan (`_pool_change`); null without one, or without its per-class sizes. */
function poolChange(day: DayRow, q: Quota): number | null {
  const p = day.prev
  if (!p || (q.classes.length && !p.classes)) return null
  return scoped(day.s.tb, day.s.classes, q) - scoped(p.tb, p.classes, q)
}

/** ` (+3.7)` (`_change`), as the OP's pool line shows its change; '' for none, or one too small to show. */
const change = (d: number | null): string => (d === null || Math.abs(d) < 0.05 ? '' : ` (${signed(d)})`)

/** The reply's per-bucket tail (`_tail`), against each quota as in force at the day's scan (`cfgAt`). */
function tail(day: DayRow, cfg0: DigestCfg, rc: ReplyCfg, marks: ReplyMarks, sep: string): string {
  const cfg = cfgAt(cfg0, scanTime(day.s.scan))
  if (Object.keys(cfg.buckets).length <= 1 && !Object.keys(day.s.extra).length) {
    const b = cfg.buckets[cfg.primary!]
    const qs = b?.quotas ?? []
    const link = diffUrl(day.s.scan, dlink(day.s), day.since, cfg.site_url, !b || b.path === null ? cfg.primary ?? '' : b.path)
    if (qs.length && b && RUNWAY_MARKS.includes(marks)) {
      // under runway marks each quota is a pool of its own (hf: public, private), as the OP's pool line reads: its mark,
      // size and change since the prior reply scan, brief clause and runway
      const rows = qs.map(q => {
        const { r, v } = quotaRunway([cfg.primary!], day, q, cfg)
        const f = (v / (q.bytes / cfg.unit.bytes)) * 100
        const t = runwayText(r, cfg, r.since != null ? poolUrl([cfg.primary!], day.s, r.since, cfg) : undefined)
        const c = change(poolChange(day, q))
        const lead = `${grouped(v, 0)} ${cfg.unit.short}${c} · `
        return { text: `${poolMark(marks as PoolMark, r, f, v, b.shape ?? 'circle')}${lead}${quotaClause(v, q, cfg, true)}${t}`, quiet: f < quietPct(cfg) && !t && !c }
      })
      return `${(sep === '\n' ? compactQuietLines(rows) : rows.map(x => x.text)).join(sep)} [${LINK_ARROW}](${link})`
    }
    const body = qs.length ? qs.map(q => quotaClause(scoped(day.s.tb, day.s.classes, q), q, cfg)).join(', ') : cfg.primary == null ? '' : `${grouped(day.s.tb, 0)} ${cfg.unit.short}`
    // no primary: nothing to add to the headline, which has the whole store's size
    return `${body} [${LINK_ARROW}](${link})`.trimStart()
  }
  const cs = groups(day, cfg).map(g => {
    const f = fill(g, day, cfg)
    const rw = RUNWAY_MARKS.includes(marks) ? groupRunway(g.map(([b]) => b), day, cfg) : null
    return { g, c: clause(g, day, cfg, marks), f, over: rc.alert_pct !== null && f !== null && f >= rc.alert_pct, rw }
  })
  if (marks === 'circles') cs.sort((a, b) => (b.f ?? -1) - (a.f ?? -1))
  const lines = cs.map(({ g, c, f, rw, over }) => {
    let text = c
    if (RUNWAY_MARKS.includes(marks) && f !== null && rw) {
      const url = rw.r.since != null ? poolUrl(g.map(([b]) => b), day.s, rw.r.since, cfg) : undefined
      text = `${poolMark(marks as PoolMark, rw.r, f, rw.v, cfg.buckets[g[0][0]]?.shape ?? 'circle')}${c}${runwayText(rw.r, cfg, url)}`
    } else if (marks === 'circles' && f !== null) text = `${mark(f, rc.alert_pct ?? 90)}${c}`
    else if (!RUNWAY_MARKS.includes(marks) && marks !== 'circles' && over) text = `${ALERT_MARK} ${c}`
    // low-info: the line says only a size or a brief `NN%` (no headroom, no runway), whatever the bytes behind it
    return { text, quiet: !over && (f === null || f < quietPct(cfg)) && !(rw && runwayText(rw.r, cfg)) }
  })
  return (sep === '\n' ? compactQuietLines(lines) : lines.map(x => x.text)).join(sep)

}

/** The day's tile per pool that has a quota, in the reply's order. */
function cells(day: DayRow, cfg0: DigestCfg): ReplyCell[] {
  const cfg = cfgAt(cfg0, scanTime(day.s.scan))
  return groups(day, cfg).flatMap(g => {
    const [f, rw] = [fill(g, day, cfg), groupRunway(g.map(([b]) => b), day, cfg)]
    return f === null || !rw ? [] : [{ n: hueStep(rw.r, f), deg: weeklyDeg(rw.r, rw.v) }]
  })
}

function headline(day: DayRow, total: boolean): [number, number] {
  if (!total) return [day.s.tb, day.dtb ?? 0]
  const sum = (xs: (number | null)[]) => xs.reduce<number>((a, x) => (x === null ? a : a + x), 0)
  return [pyRound(day.s.tb + sum(Object.values(day.s.extra)), 1), pyRound((day.dtb ?? 0) + sum(Object.values(day.dextra)), 1)]
}

/** A day's reply's last line: the scan its numbers are from (`digest_quota.as_of`). */
function asOf(day: DayRow): string {
  return `\n_as of ${stampOf(day.s.scan)}_`
}

function reply(day: DayRow, variant: string, cfg: DigestCfg, rc: ReplyCfg, marks: ReplyMarks, total: boolean, lines: boolean, collage: boolean, stamp = true): RenderedReply {
  const [v, dv] = headline(day, total)
  const prev = v - dv
  const d = deg(prev ? (dv / prev) * 100 : 0, day.hours ? HOURS_PER_WEEK / day.hours : 7)
  const size = `${grouped(v, 0)} ${cfg.unit.name} (${signed(dv)}, ${pct(dv, v)}%)`
  const sep = lines ? '\n' : ' · '
  const t = tail(day, cfg, rc, marks, sep)
  const when = md(dayOf(day.date))
  const url = diffUrl(day.s.scan, dlink(day.s), day.since, cfg.site_url)
  const base = { key: day.date, scan: day.s.scan }
  if (day.provisional) {
    return { ...base, username: `${when} · so far`, body: `${code(`trend.${d}`)} **${size}** · [as of ${stampOf(day.s.scan, false)}](${url})${sep}${t}`, icon_url: null, icon_emoji: PROVISIONAL_ICON }
  }
  const foot = stamp ? asOf(day) : ''
  if (variant === 'sender') {
    const sender = { ...base, username: `${when} — ${size}`, body: t + foot, icon_url: `${cfg.icons_base}/arrows/av_deg${d}.png?v=${rc.avatar_rev}`, icon_emoji: null }
    return collage ? { ...sender, icon_url: null, icon_cells: cells(day, cfg) } : sender
  }
  return { ...base, username: cfg.title, body: `${code(`trend.${d}`)} [${when}](${url}) — **${size}**${sep}${t}${foot}`, icon_url: rc.op_sender.icon_url ?? null, icon_emoji: rc.op_sender.icon_emoji ?? null }
}

/** A weekly reply's first line: the week so far over ``days``, its arrow at the week's rate (`week_summary`). */
function weekSummary(days: DayRow[], cfg: DigestCfg, total: boolean): string {
  const v = headline(days[days.length - 1], total)[0]
  const dv = pyRound(days.reduce((a, d) => a + headline(d, total)[1], 0), 1)
  const hours = days.reduce((a, d) => a + (d.hours || 24), 0)
  const prev = v - dv
  const d = deg(prev ? (dv / prev) * 100 : 0, HOURS_PER_WEEK / hours)
  return `${code(`trend.${d}`)} *week:* **${signed(dv)} ${cfg.unit.name} (${pct(dv, v)}%)**`
}

/** The `weekly` style's replies (`digest.weekly_units` over `day_line` / `week_summary`), newest first: one per ISO
 *  week (a week split by the month's ends is the part in it), keyed `wk-<its Monday>`, sent as `wk of <M/D>` under the
 *  OP's sender, its body the week so far (from its second day) then each day's `body`-style line over the `sender`
 *  style's day (its morning scan). Its scan is its newest day's, so a converge edits it as each day lands. */
function weekly(rows: QuotaRows, cfg: DigestCfg, rc: ReplyCfg, marks: ReplyMarks, total: boolean, lines: boolean): RenderedReply[] {
  const days = dayRows(rows, 'sender', rc)
  const weeks = new Map<number, number[]>()
  days.forEach((d, i) => {
    const wk = weekOf(dayOf(d.date))
    weeks.set(wk, [...(weeks.get(wk) ?? []), i])
  })
  const out: RenderedReply[] = []
  for (const [wk, idx] of weeks) {
    const first = idx[0], last = idx[idx.length - 1]
    const body = [
      ...(idx.length > 1 ? [weekSummary(days.slice(first, last + 1), cfg, total)] : []),
      ...idx.map(i => reply(days[i], 'body', cfg, rc, marks, total, lines, false, false).body),
    ].join('\n')
    out.push({ key: `wk-${iso(wk)}`, scan: days[last].s.scan, username: `wk of ${md(wk)}`, body, icon_url: rc.op_sender.icon_url ?? null, icon_emoji: rc.op_sender.icon_emoji ?? null })
  }
  return out.reverse()
}

/** Whether a pool raises the quota alert (`digest_quota._alerting`): at or over ``rc.alert_pct``, or within
 *  ``rc.alert_days`` of full as the replies show its runway (`shownDays`: `≈3d` alerts at 3; over quota is 0 days, not
 *  filling never), or `after` (`fillAfter`: its share under a quota change due soon) at or over ``rc.alert_pct`` (unset: 100). */
function alerting(f: number | null, r: Runway | undefined, rc: ReplyCfg, after: number | null = null): boolean {
  return (rc.alert_pct !== null && f !== null && f >= rc.alert_pct) || (rc.alert_days != null && r !== undefined && shownDays(r.days) <= rc.alert_days) ||
    (after !== null && after >= (rc.alert_pct ?? 100))
}

/** The quota alert reply's body (`digest_quota.alert_body`): every pool at or over ``rc.alert_pct`` or within
 *  ``rc.alert_days`` of full (`alerting`) as of the month's latest scan, once each, with its runway as the replies show
 *  it (`runwayText`: rate, look-back window, days to full; none when flat, far off or already over, which its clause
 *  says), else null (no threshold, none raising it, or a closed month: the next month's thread carries it). */
export function alertBody(rows: QuotaRows, cfg0: DigestCfg, rc: ReplyCfg): string | null {
  if ((rc.alert_pct === null && rc.alert_days == null) || rows.closed || !rows.rows.length) return null
  const last = rows.rows[rows.rows.length - 1]
  const day = row(dateOf(last), last, null, [...rows.pre, ...rows.lead, ...rows.rows])
  const cfg = cfgAt(cfg0, scanTime(last.scan))
  const over = groups(day, cfg).flatMap(g => {
    const f = fill(g, day, cfg)
    const bs = g.map(([b]) => b)
    const rw = groupRunway(bs, day, cfg)
    if (!alerting(f, rw?.r, rc, fillAfter(g, day, cfg))) return []
    const t = rw ? runwayText(rw.r, cfg, rw.r.since != null ? poolUrl(bs, day.s, rw.r.since, cfg) : undefined) : ''
    return [{ c: clause(g, day, cfg, rc.quota_marks) + t, f: f ?? 0 }]
  })
  if (rc.quota_marks === 'circles') over.sort((a, b) => b.f - a.f)
  if (!over.length) return null
  return `**Quota alert**: ${over.map(o => o.c).join(' · ')} · _as of ${stampOf(last.scan)}_`
}

const daysText = (n: number): string => `${n} day${n === 1 ? '' : 's'}`

/** The line a resolved quota alert gains (`digest_quota.resolved_note`): why (every quota back under ``rc.alert_pct``
 *  and more than ``rc.alert_days`` from full, whichever are set; or the month closed: its next thread carries any
 *  alert), then the scan it resolved at, as the alert's own line ends. Never a colon after the time (Slack reads
 *  `12:03Z: …`'s `:03Z:` as an emoji shortcode). */
export function resolvedNote(rows: QuotaRows, rc: Pick<ReplyCfg, 'alert_pct' | 'alert_days'>): string {
  const last = rows.rows.length ? rows.rows[rows.rows.length - 1] : null
  const when = last ? ` · _as of ${stampOf(last.scan)}_` : ''
  const under = [
    ...(rc.alert_pct !== null ? [`back under ${rc.alert_pct}%`] : []),
    ...(rc.alert_days != null ? [`more than ${daysText(rc.alert_days)} from full`] : []),
  ]
  const why = rows.closed ? 'the month closed; its next thread carries any alert' : `every quota is ${under.join(' and ')}`
  return when ? `:white_check_mark: Resolved: ${why}${when}` : `:white_check_mark: Resolved: ${why}.`
}

/** The still-open day's provisional reply (`QuotaTemplate.provisional`: `sender` only; `10/3 · so far`, numbers in the
 *  body), else null. Whether a config posts one is ``rc.provisional``'s, not this. */
export function provisionalReply(rows: QuotaRows, cfg: DigestCfg, rc: ReplyCfg, variant: string): RenderedReply | null {
  if (variant !== 'sender') return null
  const open = dayRows(rows, variant, rc, true).at(-1)
  return open?.provisional ? reply(open, variant, cfg, rc, rc.quota_marks, rc.total_headline, rc.reply_lines ?? false, false) : null
}

/** The one day reply that ends with its scan's time (`digest_quota.QuotaTemplate.stamp_key`): the newest scan's day's,
 *  while the month is open; none for the weekly replies. */
export function stampDay(rows: QuotaRows, variant: string): string | null {
  return variant === 'weekly' || rows.closed || !rows.rows.length ? null : rows.rows[rows.rows.length - 1].scan.slice(0, 10)
}

/** The month's replies as the converge posts them, newest first (`digest.replies_json`); only `stampDay`'s ends with its
 *  scan's time. */
export function replies(rows: QuotaRows, cfg: DigestCfg, rc: ReplyCfg, variant: string, over: ReplyOverrides = {}): RenderedReply[] {
  const marks = over.marks ?? rc.quota_marks
  const total = over.total ?? rc.total_headline
  if (variant === 'weekly') return weekly(rows, cfg, rc, marks, total, over.lines ?? rc.reply_lines ?? false)
  const days = dayRows(rows, variant, rc)
  if (rc.provisional && variant === 'sender') {
    const open = dayRows(rows, variant, rc, true).at(-1)
    if (open?.provisional) days.push(open)
  }
  const stamp = over.stamp === false ? null : stampDay(rows, variant)
  return days.map(d => reply(d, variant, cfg, rc, marks, total, over.lines ?? rc.reply_lines ?? false, over.collage ?? false, d.date === stamp)).reverse()
}
