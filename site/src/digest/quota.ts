import { compactQuietLines } from './compact'
/** The `quota` digest template's OP: its text and its plot's `/api/digest-image` request, from the month's scans
 * (the job sends them: `QuotaTemplate.rows_json`; goldens: `./parity.test.ts`). The replies: `./quotaReply.ts`. Pure; DOM-free. */
import { encodeScan, scanTime } from '../scanSlug'
import { type BucketCfg, cfgAt, deg, diffUrl, type DigestCfg, type DigestParams, monthLinks, type OpLinks, qlabel, type Quota, quotaAt, tb, weekOf, windowLabel, windowStart } from './common'
import { type Pool, poolRows, pools, quotaLine, quietPct, shownMembers, used } from './pools'
import { addDays, dayOf, fixed, grouped, hhmm, iso, md, mon3, monthYear, pyRound } from './pyfmt'
import { code } from '@disk-tree/pages-kit/emoji'

export interface QuotaScan {
  scan: string
  /** Its canonical `?d=` slug; null: its minute. */
  slug: string | null
  /** The primary's size, in the config's unit (rounded to 0.1). */
  tb: number
  /** The other buckets' sizes, in meta order. */
  extra: Record<string, number>
  /** The primary's per-storage-class sizes (unrounded); null: the meta has none. */
  classes: Record<string, number> | null
  /** The primary's object count (every class); absent in bundles before 2026-11-27. */
  objs?: number
}

/** A pool's label on the plot: a zone's bare name (`08a`, not the text line's `08a zone`: the card has no per-bucket lines
 *  for it to be told from), unless another pool already goes by it. */
export function plotName(pl: Pool, all: Pool[], cfg: DigestCfg): string {
  const zone = pl.buckets.length > 1 ? cfg.buckets[pl.buckets[0]].zone : null
  return zone && !all.some(o => o !== pl && o.name === zone) ? zone : pl.name
}

/** A month's scans: the OP window's before the lead-in day (`pre`), the lead-in day's (`lead`), the month's (`rows`). */
export interface QuotaRows { template: 'quota'; closed: boolean; pre: QuotaScan[]; lead: QuotaScan[]; rows: QuotaScan[] }

const date = (r: QuotaScan): string => r.scan.slice(0, 10)
const ts = (r: QuotaScan): number => scanTime(r.scan)
export const dlink = (r: QuotaScan): string => r.slug ?? encodeScan(r.scan)!

/** What quota `q` counts of a scan (`_scoped`): its classes' sum, or the total for a quota over every class. */
export function scoped(total: number, classes: Record<string, number> | null, q: Quota): number {
  if (!q.classes.length) return total
  if (!classes) throw new Error(`quota ${q.name} counts storage classes ${q.classes}, but the scan's meta has no class_bytes`)
  let s = 0
  for (const c of q.classes) s += classes[String(c)] ?? 0
  return s
}

const quotas = (total: number, classes: Record<string, number> | null, qs: Quota[], cfg: DigestCfg): string =>
  qs.map(q => ` · ${fixed((scoped(total, classes, q) / (q.bytes / cfg.unit.bytes)) * 100, 1)}% of ${q.name}`).join('')

/** `bucket`'s name (or `text`) linking its diff at `r` since `since`. */
export function bucketLink(bucket: string, r: QuotaScan, since: number | null, cfg: DigestCfg, text?: string): string {
  const b: BucketCfg | undefined = cfg.buckets[bucket]
  const path = b === undefined || b.path === null ? bucket : b.path
  return `[${text ?? (b?.label || bucket)}](${diffUrl(r.scan, dlink(r), since, cfg.site_url, path)})`
}

/** A zone's pool (`label`) linking the diff at `r` since `since` at the store root, showing the zone's bucket group
 *  (a zone's name is its group's: `?g=`). */
export function groupLink(zone: string, label: string, r: QuotaScan, since: number | null, cfg: DigestCfg): string {
  return `[${label}](${diffUrl(r.scan, dlink(r), since, cfg.site_url, '', zone)})`
}

/** A pool's name linking its diff: a zone's as its bucket group (`groupLink`), a bucket's under its path
 *  (`bucketLink`, its label unless `text`). */
function poolLink(pl: Pool, r: QuotaScan, since: number | null, cfg: DigestCfg, text?: string): string {
  const zone = pl.buckets.length > 1 ? cfg.buckets[pl.buckets[0]]?.zone : null
  return zone ? groupLink(zone, pl.name, r, since, cfg) : bucketLink(pl.buckets[0], r, since, cfg, text)
}

export function dextra(cur: QuotaScan, prev: QuotaScan | null): Record<string, number | null> {
  return Object.fromEntries(Object.entries(cur.extra).map(([b, t]) => [b, prev && b in prev.extra ? pyRound(t - prev.extra[b], 1) : null]))
}

function extras(r: QuotaScan, d: Record<string, number | null>, since: number | null, cfg: DigestCfg): string {
  return Object.entries(r.extra).map(([b, t]) => ` · ${bucketLink(b, r, since, cfg)} ${grouped(t, 0)} ${cfg.unit.name}` + (d[b] != null ? ` (${tb(d[b]!)})` : '')).join('')
}

/** The month's window: its first day, every scan held, its baseline (`Month.window` / `Month.back`). */
function window(m: QuotaRows, month: number, p: DigestParams): { start: number; seen: QuotaScan[]; back: QuotaScan } {
  const start = windowStart(month, dayOf(date(m.rows[m.rows.length - 1])), p.windowDays)
  const seen = [...m.pre, ...m.lead, ...m.rows]
  const before = seen.filter(r => date(r) < iso(start))
  return { start, seen, back: before.length ? before[before.length - 1] : seen[0] }
}

const base = (m: QuotaRows): QuotaScan => (m.lead.length ? m.lead[m.lead.length - 1] : m.rows[0])
const primaryQuotas = (cfg: DigestCfg): Quota[] => (cfg.primary ? cfg.buckets[cfg.primary]?.quotas ?? [] : [])

/** A bucket's size at a scan; undefined when the scan doesn't have it. */
const sizeOf = (b: string, r: QuotaScan, cfg: DigestCfg): number | undefined => (b === cfg.primary ? r.tb : r.extra[b])

/** A bucket's size at a scan as pool `pl` counts it: the primary's under the quota's classes (undefined when the scan
 *  has no class sizes), the others' as listed (`used`). */
function sizeIn(pl: Pool, b: string, r: QuotaScan, cfg: DigestCfg): number | undefined {
  const cs = pl.quota.classes
  if (b !== cfg.primary || !cs.length) return sizeOf(b, r, cfg)
  return r.classes ? cs.reduce((t, c) => t + (r.classes![String(c)] ?? 0), 0) : undefined
}

/** The change in `buckets` from `a` to `b`, over those both scans have: a bucket's first scan isn't growth. `size`:
 *  what a bucket holds at a scan (default its whole size; a pool's, `poolMoved`). */
function moved(buckets: string[], a: QuotaScan, b: QuotaScan, cfg: DigestCfg,
  size: (x: string, r: QuotaScan) => number | undefined = (x, r) => sizeOf(x, r, cfg)): number {
  let d = 0
  for (const x of buckets) {
    const [v0, v1] = [size(x, a), size(x, b)]
    if (v0 !== undefined && v1 !== undefined) d += v1 - v0
  }
  return d
}

/** Pool `pl`'s change from `a` to `b`: a bucket's quota over storage classes (hf's public / private) moves by those classes alone. */
const poolMoved = (pl: Pool, a: QuotaScan, b: QuotaScan, cfg: DigestCfg): number => moved(pl.buckets, a, b, cfg, (x, r) => sizeIn(pl, x, r, cfg))

const allBuckets = (r: QuotaScan, cfg: DigestCfg): string[] => [...(cfg.primary ? [cfg.primary] : []), ...Object.keys(r.extra)]
const sum = (buckets: string[], r: QuotaScan, cfg: DigestCfg): number => buckets.reduce((t, b) => t + (sizeOf(b, r, cfg) ?? 0), 0)

/** `layout: 'pools'`'s OP: the headline and weeks over every bucket, and a line per pool, its mark leading; each
 *  quota as in force at the latest scan (`cfgAt`). */
function poolsText(m: QuotaRows, month: number, cfg0: DigestCfg, p: DigestParams, links: OpLinks): string {
  const last = m.rows[m.rows.length - 1]
  const cfg = cfgAt(cfg0, ts(last))
  const site = cfg.site_url
  const u = cfg.unit
  const b0 = base(m)
  const all = allBuckets(last, cfg)
  const mtdSince = b0 !== last ? ts(b0) : null
  const { start, seen, back } = window(m, month, p)
  const mdtb = moved(all, b0, last, cfg)
  const days = (ts(last) - ts(b0)) / 86400_000 || 1
  const held = sum(all, b0, cfg)
  const figures: Record<'mtd' | 'window', string> = {
    mtd: `**${tb(mdtb)} ${u.name}** [month-to-date](${diffUrl(last.scan, dlink(last), mtdSince, site)}) · `,
    window: back !== b0 ? `**${tb(moved(all, back, last, cfg))} ${u.name}** [${windowLabel(start, back.scan, p.windowDays)}](${diffUrl(last.scan, dlink(last), back !== last ? ts(back) : null, site)}) · ` : '',
  }
  // a zone's members as the replies list them (`shownMembers`: none that round to 0); one left reads as that bucket
  const shown = (pl: Pool): [string, number][] =>
    shownMembers(pl.buckets.filter(b => sizeOf(b, last, cfg) !== undefined).map(b => [b, sizeOf(b, last, cfg)!] as [string, number]))
  const members = (pl: Pool): string => {
    const ms = pl.buckets.length > 1 ? shown(pl) : []
    return ms.length > 1 ? `: ${ms.map(([b, v]) => `${bucketLink(b, last, mtdSince, cfg)} ${grouped(v, 0)}`).join(', ')}` : ''
  }
  // a quota's icon (`Quota.icon`: 🌎 public, 🔒 private) before its bucket's linked name
  const icon = (pl: Pool): string => (pl.quota.icon ? `${pl.quota.icon} ` : '')
  const name = (pl: Pool): string => {
    const ms = pl.buckets.length > 1 ? shown(pl) : []
    return icon(pl) + (ms.length === 1 ? bucketLink(ms[0][0], last, mtdSince, cfg) : poolLink(pl, last, mtdSince, cfg))
  }
  // a quota of exactly 100 of the unit, shown so (`of 100Ti`): its share already says the size (Ryan, 2026-11-30)
  const size = (pl: Pool, v: number): string =>
    (pl.quota.bytes === 100 * u.bytes && (pl.quota.short ?? pl.quota.name) === `100${u.short}` ? '' : ` ${grouped(v, 0)} ${u.short}`)
  const rows = p.quotas === 'off'
    ? poolRows(last, cfg, p.alertAt, 'runway', seen).map(r => ({ ...r, mark: '' }))
    : poolRows(last, cfg, p.alertAt, p.quotas, seen)
  const inPool = new Set(pools(cfg).flatMap(pl => pl.buckets))
  const delta = (d: number): string => (Math.abs(d) < 0.05 ? '' : ` (${tb(d)})`)
  const change = (buckets: string[]): string => delta(moved(buckets, b0, last, cfg))
  const poolChange = (pl: Pool): string => delta(poolMoved(pl, b0, last, cfg))
  const lines = [
    `${code(`trend.${deg(held ? (((mdtb / held) * 100) * 7) / days : 0)}`)} ${p.headline.map(f => figures[f]).join('')}${grouped(sum(all, last, cfg), 0)} ${u.name} total · [dashboard](${site}/)`,
    `_as of ${md(dayOf(date(last)))} ${hhmm(ts(last))}Z_`,
    '',
    '*Buckets* (Δ month-to-date)',
    ...(p.quotas === 'arrow-chip' ? [CHIP_KEY] : []),
    ...compactQuietLines([
      ...rows.map(({ p: pl, v, mark, text, pct, tail }) => ({
        text: `${mark}${name(pl)}${size(pl, v)}${poolChange(pl)}${members(pl)}${size(pl, v) || members(pl) ? ' · ' : ': '}${text}`,
        quiet: !poolChange(pl) && pct < quietPct(cfg) && !tail,
      })),
      ...Object.keys(last.extra).filter(b => !inPool.has(b)).map(b => ({
        text: `${bucketLink(b, last, mtdSince, cfg)} ${grouped(last.extra[b], 0)} ${u.short}${change([b])}`,
        quiet: !change([b]),
      })),
    ]),
    '',
    '*Weekly changes*',
  ]
  const mon0 = iso(weekOf(p.weeks === 'month' ? month : start))
  const older = seen.filter(r => date(r) < mon0)
  const weeks = new Map<number, QuotaScan>()
  for (const r of seen) if (date(r) >= mon0) weeks.set(weekOf(dayOf(date(r))), r)
  const lastMon = [...weeks.keys()].pop()
  let prevEnd = older.length ? older[older.length - 1] : seen[0]
  for (const [mon, end] of weeks) {
    if (end === prevEnd) continue
    const wdtb = moved(all, prevEnd, end, cfg)
    const wheld = sum(all, prevEnd, cfg)
    const partial = mon === lastMon && dayOf(date(end)) < addDays(mon, 6) ? ' _(partial)_' : ''
    const earlier = addDays(mon, 6) < month ? ` (${mon3(dayOf(date(end)))})` : ''
    const link = diffUrl(end.scan, dlink(end), ts(prevEnd), site)
    // each pool's name links its own diff over the week (a zone's, its bucket group's)
    const movers = rows.flatMap(({ p: pl }) => {
      const d = poolMoved(pl, prevEnd, end, cfg)
      const text = pl.quota.icon ? cfg.buckets[pl.buckets[0]]?.label || pl.buckets[0] : pl.name
      return Math.abs(d) >= WEEK_MOVER ? [`${icon(pl)}${poolLink(pl, end, ts(prevEnd), cfg, text)} ${tb(d)}`] : []
    })
    const first = all.filter(b => (sizeOf(b, end, cfg) ?? 0) >= WEEK_MOVER && sizeOf(b, prevEnd, cfg) === undefined)
      .map(b => `new: ${bucketLink(b, end, ts(prevEnd), cfg)} ${grouped(sizeOf(b, end, cfg)!, 0)}`)
    lines.push(`${code(`trend.${deg(wheld ? (wdtb / wheld) * 100 : 0)}`)} [wk of ${md(mon)}](${link})${earlier}${partial}: ${[`**${tb(wdtb)} ${u.name}**`, ...movers, ...first].join(' · ')}`)
    prevEnd = end
  }
  lines.push(...monthLinks(month, links))
  if (links.plotUrl !== null) lines.push('', `![${cfg.title} — ${monthYear(month)}](${links.plotUrl})`)
  return lines.join('\n')
}

/** What `arrow-chip`'s two channels say (`digest_quota._pool_chip`). */
const CHIP_KEY = '_Color: days until full. Arrow: growth rate, the fastest over the last 7 days (a span under a day only once it added ¼ of the free space)._'

/** A week's line names the pools that moved at least this much, in the config's unit. */
export const WEEK_MOVER = 1

/** The OP's markdown (`digest_quota.op_body`): the headline against each quota as in force at the latest scan, a week's
 *  line against those at its last scan (`cfgAt`). */
export function opText(m: QuotaRows, month: number, cfg0: DigestCfg, p: DigestParams, links: OpLinks): string {
  if (p.layout === 'pools') return poolsText(m, month, cfg0, p, links)
  const rows = m.rows
  const last = rows[rows.length - 1]
  const cfg = cfgAt(cfg0, ts(last))
  const site = cfg.site_url
  const u = cfg.unit
  const qs = primaryQuotas(cfg)
  const b0 = base(m)
  const mdtb = last.tb - b0.tb
  const days = (ts(last) - ts(b0)) / 86400_000 || 1
  const mweekly = b0.tb ? ((((mdtb / b0.tb) * 100) * 7) / days) : 0
  const mtdSince = b0 !== last ? ts(b0) : null
  const mtdUrl = diffUrl(last.scan, dlink(last), mtdSince, site)
  const primary = cfg.primary && Object.keys(last.extra).length ? `${bucketLink(cfg.primary, last, mtdSince, cfg)} ` : ''
  const { start, seen, back } = window(m, month, p)
  const backUrl = diffUrl(last.scan, dlink(last), back !== last ? ts(back) : null, site)
  const figures: Record<'mtd' | 'window', string> = {
    mtd: `**${tb(mdtb)} ${u.name}** [month-to-date](${mtdUrl}) · `,
    // (none when it starts where month-to-date does: a store whose first scan is this month's)
    window: back !== b0 ? `**${tb(last.tb - back.tb)} ${u.name}** [${windowLabel(start, back.scan, p.windowDays)}](${backUrl}) · ` : '',
  }
  const lines = [
    `${code(`trend.${deg(mweekly)}`)} ${p.headline.map(f => figures[f]).join('')}${primary}${grouped(last.tb, 0)} ${u.name}${quotas(last.tb, last.classes, qs, cfg)}` +
      `${extras(last, dextra(last, b0 !== last ? b0 : null), mtdSince, cfg)} · [dashboard](${site}/)`,
    ...(p.quotas === 'off' ? [] : [quotaLine(last, cfg, p.alertAt, p.quotas, seen)].filter(Boolean)),
    `_as of ${md(dayOf(date(last)))} ${hhmm(ts(last))}Z_`,
    '',
    '*Weekly summaries*',
  ]
  const mon0 = iso(weekOf(p.weeks === 'month' ? month : start))
  const older = seen.filter(r => date(r) < mon0)
  const weeks = new Map<number, QuotaScan[]>()
  for (const r of seen) {
    if (date(r) < mon0) continue
    const k = weekOf(dayOf(date(r)))
    weeks.set(k, [...(weeks.get(k) ?? []), r])
  }
  const lastMon = [...weeks.keys()].pop()
  let prevEnd = older.length ? older[older.length - 1] : seen[0]
  for (const [mon, ws] of weeks) {
    const end = ws[ws.length - 1]
    if (end === prevEnd) continue
    const wdtb = end.tb - prevEnd.tb
    const wpct = prevEnd.tb ? (wdtb / prevEnd.tb) * 100 : 0
    const partial = mon === lastMon && dayOf(date(end)) < addDays(mon, 6) ? ' _(partial)_' : ''
    const earlier = addDays(mon, 6) < month ? ` (${mon3(dayOf(date(end)))})` : ''
    const link = diffUrl(end.scan, dlink(end), prevEnd !== end ? ts(prevEnd) : null, site)
    lines.push(
      `${code(`trend.${deg(wpct)}`)} [wk of ${md(mon)}](${link})${earlier}${partial}: ` +
        `**${tb(wdtb)} ${u.name}** → ${grouped(end.tb, 0)} ${u.name}${quotas(end.tb, end.classes, primaryQuotas(cfgAt(cfg0, ts(end))), cfg)}`,
    )
    prevEnd = end
  }
  lines.push(...monthLinks(month, links))
  if (links.plotUrl !== null) lines.push('', `![${cfg.title} — ${monthYear(month)}](${links.plotUrl})`)
  return lines.join('\n')
}

/** A quota change moving it less than this share isn't marked on the plot (hf's public 253 → 251.9 TB): its line barely
 *  moves, and the replies already measure against it. */
export const MARK_MIN_CHANGE = 0.05

/** A quota schedule's changes within `[from, to)` (ms) as the plot's annotations (`/api/digest-image` `changes`): each
 *  `at`, labelled `<before> → <after>` by the quotas' short labels, then its `why`; one under `MARK_MIN_CHANGE`, none. */
function changeMarks(qs: Quota[], from: number, to: number): { at: string; label: string }[] {
  const lab = (q: { short: string | null; bytes: number }) => q.short || qlabel(q.bytes)
  const out = new Map<string, { at: string; label: string }>()
  for (const q of qs) {
    for (const c of q.changes ?? []) {
      const t = Date.parse(c.at)
      const before = quotaAt(q, t - 1)
      if (t < from || t >= to || Math.abs(c.bytes / before.bytes - 1) < MARK_MIN_CHANGE) continue
      const label = `${lab(before)} → ${lab(c)}${c.why ? ` · ${c.why}` : ''}`
      out.set(`${c.at} ${label}`, { at: c.at, label })
    }
  }
  return [...out.values()].sort((a, b) => Date.parse(a.at) - Date.parse(b.at))
}

/** The plot's `/api/digest-image` request (`digest_quota.image_body`). A point measured against a quota other than the
 *  latest scan's (`Quota.changes`) carries its own `quota`; the changes inside the plot's span are its `changes`. */
export function imageRequest(m: QuotaRows, month: number, cfg0: DigestCfg, p: DigestParams): Record<string, unknown> {
  const last = m.rows[m.rows.length - 1]
  const cfg = cfgAt(cfg0, ts(last))
  const u = cfg.unit
  const { start, seen, back } = window(m, month, p)
  const scans = [back, ...seen.filter(r => date(r) >= iso(start) && r !== back)]
  const q = primaryQuotas(cfg)[0]
  const q0 = primaryQuotas(cfg0)[0]
  // the span the card draws: from the window's first scan to the month's end
  const mo = new Date(month)
  const [spanFrom, spanTo] = [ts(scans[0]), Date.UTC(mo.getUTCFullYear(), mo.getUTCMonth() + 1, 1)]
  // the per-pool layout's map is every bucket's, as its headline is
  const scope = p.layout === 'pools' ? null : cfg.primary
  const body: Record<string, unknown> = {
    title: `${cfg.title} — ${monthYear(month)}`,
    note: [cfg.host, ...(scope && Object.keys(last.extra).length ? [scope] : []), u.name].join(' · '),
    month: iso(month).slice(0, 7),
    from: iso(start),
    // each scan's object count too, when every one has it: the card draws it under the bytes (specs/done/change-metrics.md §10.1)
    points: scans.map(r => {
      const qr = q0 && quotaAt(q0, ts(r)).bytes
      return {
        scan: r.scan, bytes: pyRound((q ? scoped(r.tb, r.classes, q) : r.tb) * u.bytes),
        ...(scans.every(x => x.objs !== undefined) ? { objects: r.objs } : {}),
        ...(q && qr !== q.bytes ? { quota: qr } : {}),
      }
    }),
    units: u.name,
  }
  if (q) body.quota = { bytes: q.bytes, name: q.name }
  let marks = changeMarks(q0 ? [q0] : [], spanFrom, spanTo)
  if (p.plot === 'pools') {
    // every pool's share of its quota over the same scans (a scan without the pool's buckets: no point), each scan's
    // against the quota then in force (the configured pools, `pools(cfg0)`, align with the resolved ones)
    body.kind = 'pools'
    body.alert_pct = p.alertAt
    const all = pools(cfg)
    const configured = pools(cfg0)
    body.pools = all.map((pl, i) => ({
      name: plotName(pl, all, cfg),
      quota: pl.quota.bytes,
      points: scans.flatMap(r => {
        const v = used(pl, r, cfg)
        const qr = quotaAt(configured[i].quota, ts(r)).bytes
        return v == null ? [] : [{ scan: r.scan, bytes: pyRound(v * u.bytes), ...(qr !== pl.quota.bytes ? { quota: qr } : {}) }]
      }),
    })).filter(pl => pl.points.length)
    marks = changeMarks(configured.map(pl => pl.quota), spanFrom, spanTo)
  }
  if (marks.length) body.changes = marks
  const from = p.diff === 'mtd' ? base(m) : back
  if (from !== last) {
    const s = `${md(dayOf(date(from)))} → ${md(dayOf(date(last)))}`
    body.diff = { from: from.scan, to: last.scan, path: scope ?? '', title: scope ? `What changed in ${scope} — ${s}` : `What changed — ${s}` }
  }
  return body
}
