/** How the page shows a scan run, wherever it shows one (the strip, the charts' readouts, the run tables): its mark, its
 *  outcome in words, what started it, its link, and the tooltip that sums it up. The outcome rule and its words are the
 *  Slack post's (`functions/_lib/runOutcome.ts`, `words.ts`). */
import { fmtSI } from '@disk-tree/pages-kit/og/text'
import { createContext, useContext, useState } from 'react'
import { fmtHours, fmtUsd } from '../functions/_lib/card'
import type { Acceptance, FleetDeployment, FleetRun } from '../functions/_lib/fleetTypes'
import { type Outcome, runOutcome } from '../functions/_lib/runOutcome'
import { acceptedGroups, day, fmtAge, runWords, triggerWords } from '../functions/_lib/words'

export const DAY = 86400

/** Each outcome's mark: the Slack post's emoji, as text. */
export const MARK: Record<Outcome, string> = { running: '⏳', cancelled: '🚫', failed: '❌', issues: '⚠️', known: '☑️', ok: '✅' }

/** Each hand starter's image, by their emoji (`FleetResponse.faces`). */
export const Faces = createContext<Record<string, string>>({})

/** What started a run: ⏰ its cron, or the person who did, by their own emoji's image (👤 without one). */
export function Trigger({ r }: { r: FleetRun }) {
  const faces = useContext(Faces)
  const [broken, setBroken] = useState(false)
  const label = triggerWords(r)
  if (!label) return null
  const face = r.trigger === 'manual' && r.trigger_emoji && !broken ? faces[r.trigger_emoji] : undefined
  return face
    ? <span className="trigger"><img src={face} alt={label} referrerPolicy="no-referrer" onError={() => setBroken(true)} /></span>
    : <span className="trigger" role="img" aria-label={label}>{r.trigger === 'schedule' ? '⏰' : '👤'}</span>
}

export const runHref = (d: FleetDeployment, r: FleetRun): string => `${d.url}/scans/${encodeURIComponent(r.run_id)}`

/** `11-07 14:00` (UTC). */
export const when = (t: number | null): string => (t === null ? '—' : new Date(t * 1000).toISOString().slice(5, 16).replace('T', ' '))
export const age = (s: number | null): string => (s === null ? '—' : fmtAge(s))
export const bytes = (b: number | null | undefined): string => (b == null ? '—' : fmtSI(b))
export const usd = (c: number | null | undefined): string => (c == null ? '—' : fmtUsd(c))
export const hours = (s: number | null | undefined): string => (s == null ? '—' : fmtHours(s))

/** A signed change, coloured by polarity (green grew, red shrank), or nothing when either end is missing. */
export function Delta({ now, then, fmt = fmtSI, suffix }: { now: number | null | undefined; then: number | null | undefined; fmt?: (n: number) => string; suffix?: string }) {
  if (now == null || then == null) return null
  const d = now - then
  return <span className={d > 0 ? 'grew' : d < 0 ? 'shrank' : 'muted'}>{d < 0 ? '−' : '+'}{fmt(Math.abs(d))}{suffix ? ` ${suffix}` : ''}</span>
}

/** A tooltip's first line: whose, and which scan. */
export const TipHead = ({ d, children }: { d: FleetDeployment; children?: React.ReactNode }) => (
  <div className="tip-head"><span className="dot" style={{ background: d.color }} /> <b>{d.name}</b> {children}</div>
)

/** Accepted gaps (specs/accepted-issues.md), a line per `acceptedGroups` group: ☑️ its phases, since when, why, its ref
 *  and who accepted it. */
export function Accepted({ rows }: { rows: readonly Acceptance[] }) {
  return (
    <div className="accepted">
      {acceptedGroups(rows).map(({ phases, a }) => (
        <div key={a.id} className="o-known">
          {MARK.known} <b>{phases.join(', ')}</b> known since {day(a.since)}: <span className="why">{a.why}</span>
          {a.ref && <> · <code>{a.ref}</code></>}
          {a.by && <span className="muted"> · accepted by {a.by}</span>}
        </div>
      ))}
    </div>
  )
}

/** The tooltip's summary of one run. */
export function RunInfo({ d, r, extra }: { d: FleetDeployment; r: FleetRun; extra?: React.ReactNode }) {
  const o = runOutcome(r)
  const trigger = triggerWords(r)
  return (
    <div className="run-info">
      <TipHead d={d}>{r.scan}</TipHead>
      <div className={`words o-${o}`}>{MARK[o]} {runWords(r)}</div>
      {r.known?.length ? <Accepted rows={r.known} /> : null}
      <div className="muted">
        {trigger && <><Trigger r={r} />{trigger} · </>}started {when(r.started)} UTC
      </div>
      <div>
        {o === 'running' ? 'running' : hours(r.secs)} · {r.cost_usd === null ? 'cost n/a' : fmtUsd(r.cost_usd)}
      </div>
      {extra}
    </div>
  )
}
