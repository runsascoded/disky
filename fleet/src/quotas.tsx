import { useState } from 'react'
import type { FleetDeployment, FleetDoc, QuotaPool } from '../functions/_lib/fleetTypes'
import { age } from './runs'
import { Tip } from './Tip'

/** The table's unit: one across every deployment's pools (CoreWeave states TiB, Hugging Face TB), the reader's choice. */
const UNITS = { TiB: 2 ** 40, TB: 10 ** 12 } as const
type UnitName = keyof typeof UNITS
const UNIT_KEY = 'fleet.quotas.unit'

/** The digest's runway marks (`digest_quota.RUNWAY_*`): under 3 days red, under 14 days or 95 % full orange, under 30
 *  yellow, else green. */
const RED_D = 3
const ORANGE_D = 14
const YELLOW_D = 30
const FULL_PCT = 95

/** The runway's words take the alarm colours only. */
const RUNWAY_TEXT: Record<string, string> = { 'q-red': 'o-failed', 'q-orange': 'o-issues' }

/** The pool marks the deployments' digest configs use (`icon`), as the characters Slack draws for them. */
const ICONS: Record<string, string> = { ':earth_americas:': '🌎', ':lock:': '🔒' }

interface Row {
  d: FleetDeployment
  p: QuotaPool
  /** Epoch s of the scan it was measured at. */
  t: number | null
  free: number
  fill: number
}

type Key = 'dep' | 'pool' | 'used' | 'quota' | 'free' | 'fill' | 'growth' | 'runway' | 'next' | 'age'

/** What each column sorts by (a missing value last, whichever way). */
const SORT: Record<Key, (r: Row) => number | string | null> = {
  dep: r => r.d.name,
  pool: r => r.p.name,
  used: r => r.p.used,
  quota: r => r.p.quota.bytes,
  free: r => r.free,
  fill: r => r.fill,
  growth: r => r.p.growth_per_day,
  runway: r => r.p.runway_days,
  next: r => r.p.next?.at ?? null,
  age: r => r.t === null ? null : -r.t,
}

/** The columns whose first click sorts ascending: names A→Z, the shortest runway and the soonest change first. */
const ASC_FIRST = new Set<Key>(['dep', 'pool', 'runway', 'next'])

const COLUMNS: [Key, string, string][] = [
  ['dep', 'deployment', ''], ['pool', 'pool', ''], ['used', 'used', 'num'], ['quota', 'quota', 'num'], ['free', 'free', 'num'],
  ['fill', 'full', 'fill'], ['growth', 'growth / day', 'num'], ['runway', 'runway', 'num'], ['next', 'next change', ''], ['age', 'measured', 'num'],
]

function storedUnit(): UnitName {
  try {
    const u = localStorage.getItem(UNIT_KEY)
    return u === 'TB' || u === 'TiB' ? u : 'TiB'
  } catch {
    return 'TiB'
  }
}

/** A size in the table's unit: a decimal under 100, whole from there. */
function inUnit(b: number, unit: UnitName): string {
  const v = b / UNITS[unit]
  const digits = Math.abs(v) >= 100 ? 0 : 1
  return v.toLocaleString('en-US', { minimumFractionDigits: digits, maximumFractionDigits: digits })
}

/** A pool's runway class, as the digest marks it. */
function runwayClass(p: QuotaPool, fill: number): string {
  const days = p.runway_days ?? Infinity
  if (days < RED_D) return 'q-red'
  if (days < ORANGE_D || fill >= FULL_PCT) return 'q-orange'
  return days < YELLOW_D ? 'q-yellow' : 'q-green'
}

function runwayWords(p: QuotaPool): string {
  if (p.runway_days === null) return '—'
  if (p.runway_days === 0) return 'full'
  return p.runway_days < 1 ? '<1 d' : `≈${Math.round(p.runway_days)} d`
}

function Header({ k, label, cls, sort, setSort }: { k: Key; label: string; cls: string; sort: [Key, boolean]; setSort: (s: [Key, boolean]) => void }) {
  const [key, desc] = sort
  const on = key === k
  return (
    <th className={cls} aria-sort={on ? (desc ? 'descending' : 'ascending') : 'none'}>
      <button type="button" className="link sort" onClick={() => setSort([k, on ? !desc : !ASC_FIRST.has(k)])}>
        {label}{on ? (desc ? ' ↓' : ' ↑') : ''}
      </button>
    </th>
  )
}

/** Every deployment's storage quota pools side by side, free space first (specs/fleet-quotas.md): where data could go
 *  when one store fills. Each deployment measures its own at its newest scan (its `/api/quotas`), as its digest does. */
export function Quotas({ doc }: { doc: FleetDoc }) {
  const [unit, setUnitState] = useState<UnitName>(storedUnit)
  const [sort, setSort] = useState<[Key, boolean]>(['free', true])
  const setUnit = (u: UnitName) => {
    setUnitState(u)
    try { localStorage.setItem(UNIT_KEY, u) } catch { /* private mode: this visit only */ }
  }
  const rows: Row[] = doc.deployments.flatMap(d => (d.quotas?.pools ?? []).map(p => ({
    d, p, t: d.quotas!.t, free: p.quota.bytes - p.used, fill: p.quota.bytes ? p.used / p.quota.bytes * 100 : 0,
  })))
  const [key, desc] = sort
  const sorted = [...rows].sort((a, b) => {
    const [x, y] = [SORT[key](a), SORT[key](b)]
    if (x === y) return 0
    if (x === null) return 1
    if (y === null) return -1
    return (x < y ? -1 : 1) * (desc ? -1 : 1)
  })
  // a deployment's pools that share a name (hf's public and private quotas on one org) also show their quota's own label
  const names = rows.map(r => `${r.d.name}/${r.p.name}`)
  const twins = new Set(names.filter((n, i) => names.indexOf(n) !== i))
  const noQuotas = doc.deployments.filter(d => d.quotas?.configured && !d.quotas.pools.length).map(d => d.name)
  const noTable = doc.deployments.filter(d => d.quotas && !d.quotas.configured).map(d => d.name)
  const unread = doc.deployments.filter(d => d.errors.quotas).map(d => d.name)
  const withPools = doc.deployments.filter(d => d.quotas?.pools.length)
  return (
    <section className="quotas">
      <h2 className="runs-head">
        Quotas
        <span className="unit-toggle" role="group" aria-label="unit">
          {(Object.keys(UNITS) as UnitName[]).map(u => (
            <button key={u} type="button" className={u === unit ? 'on' : ''} aria-pressed={u === unit} onClick={() => setUnit(u)}>{u}</button>
          ))}
        </span>
      </h2>
      {rows.length > 0 && (
        <div className="scroll">
          <table className="quota-table">
            <thead>
              <tr>{COLUMNS.map(([k, label, cls]) => <Header key={k} k={k} label={k === 'used' || k === 'quota' || k === 'free' || k === 'growth' ? `${label} (${unit})` : label} cls={cls} sort={sort} setSort={setSort} />)}</tr>
            </thead>
            <tbody>
              {sorted.map(({ d, p, t, free, fill }) => (
                <tr key={`${d.name}/${p.id}`}>
                  <td className="dep"><a href={d.url}><i className="dot" style={{ background: d.color }} />{d.name}</a></td>
                  <td>
                    <Tip content={<div className="run-info wrap">
                      <div><b>{p.buckets.join(', ')}</b></div>
                      {p.classes.length > 0 && <div>storage class{p.classes.length === 1 ? '' : 'es'} {p.classes.join(', ')}</div>}
                      <div>measured at {d.quotas!.scan ?? '—'}</div>
                    </div>}>
                      <span tabIndex={0}>
                        {p.icon && ICONS[p.icon] ? `${ICONS[p.icon]} ` : ''}{p.name}
                        {twins.has(`${d.name}/${p.name}`) && <span className="muted"> · {p.quota.name}</span>}
                      </span>
                    </Tip>
                  </td>
                  <td className="num">{inUnit(p.used, unit)}</td>
                  <td className="num">
                    <Tip content={<div className="run-info">as stated: <b>{p.quota.name}</b></div>}>
                      <span tabIndex={0}>{inUnit(p.quota.bytes, unit)}</span>
                    </Tip>
                  </td>
                  <td className={`num${free < 0 ? ' o-failed' : ''}`}><b>{inUnit(free, unit)}</b></td>
                  <td className="fill">
                    <span className={`qbar ${runwayClass(p, fill)}`} aria-hidden><i style={{ width: `${Math.min(fill, 100)}%` }} /></span>
                    <span className="pct">{fill.toFixed(0)}%</span>
                  </td>
                  <td className="num">
                    {p.growth_per_day === null ? '—' : (
                      <Tip content={<div className="run-info">the fastest net fill over the last {p.runway_span ?? '—'}, as the digest reads it</div>}>
                        <span tabIndex={0}>{p.growth_per_day >= 0 ? '+' : '−'}{inUnit(Math.abs(p.growth_per_day), unit)}</span>
                      </Tip>
                    )}
                  </td>
                  <td className={`num ${RUNWAY_TEXT[runwayClass(p, fill)] ?? ''}`}>{runwayWords(p)}</td>
                  <td>
                    {p.next ? (
                      <Tip content={<div className="run-info wrap"><b>{p.next.name}</b> from {p.next.at.slice(0, 10)}{p.next.why ? `: ${p.next.why}` : ''}</div>}>
                        <span tabIndex={0}>{inUnit(p.next.bytes, unit)} {unit} from {p.next.at.slice(0, 10)}</span>
                      </Tip>
                    ) : <span className="muted">—</span>}
                  </td>
                  <td className="num muted">{t === null ? '—' : `${age(doc.now - t)} ago`}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
      {withPools.length > 0 && (
        <p className="quota-totals">
          free: {withPools.map(d => (
            <span key={d.name}><i className="dot" style={{ background: d.color }} /> {d.name} <b>{inUnit(d.quotas!.pools.reduce((s, p) => s + Math.max(p.quota.bytes - p.used, 0), 0), unit)} {unit}</b></span>
          ))}
        </p>
      )}
      {(noQuotas.length > 0 || noTable.length > 0 || unread.length > 0 || rows.length === 0) && (
        <p className="muted quota-none">
          {[
            noQuotas.length > 0 && `${noQuotas.join(', ')}: no storage quotas`,
            noTable.length > 0 && `${noTable.join(', ')}: no quota table yet`,
            unread.length > 0 && `${unread.join(', ')}: quotas unreadable`,
            rows.length === 0 && !noQuotas.length && !noTable.length && !unread.length && 'no quotas',
          ].filter(Boolean).join(' · ')}
        </p>
      )}
    </section>
  )
}
