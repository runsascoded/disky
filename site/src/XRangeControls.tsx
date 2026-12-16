import { MdFitScreen, MdZoomOut } from 'react-icons/md'
import { Explain } from './Help'
import { parseXr, presetOf, X_PRESETS, type XDomain } from './xDomain'

/** Shared by size-over-time and scan durations. The displayed range stays separate from a chart's selection. */
export function XRangeControls({ domain, set, fit, shown }: {
  domain: XDomain
  set: (domain: XDomain) => void
  fit?: { onClick: () => void; label: string; description: string }
  /** What the chart shows: `n` of `of` points (`unit`: scans, runs). The default range and a brushed one are no preset,
   *  so it is stated as a lit chip of its own (Ryan, 2026-11-28: "is this the default last 100(?) scans?"); a default
   *  that already holds every point lights `all`. */
  shown?: { n: number; of: number; unit: string }
}) {
  const own = domain.kind === 'auto' || domain.kind === 'span'
  const whole = !!shown && shown.n >= shown.of
  const on = own && whole ? 'all' : presetOf(domain)
  return (
    <span className="gran x-range" role="group" aria-label="X-axis range">
      {own && shown && !whole && (
        <Explain text={domain.kind === 'auto'
          ? `The default range: the newest ${shown.n} of ${shown.of} ${shown.unit}, as many as this chart's width holds (stretched to keep the diff window in view). 1w / 1m / all pick a fixed range.`
          : `A zoomed range: ${shown.n} of ${shown.of} ${shown.unit}`}>
          <button type="button" role="radio" aria-checked className="on current">{shown.n} {shown.unit}</button>
        </Explain>
      )}
      {X_PRESETS.map(([r, days]) => (
        <Explain key={r} text={days ? `Only the last ${days === 7 ? 'week' : '30 days'} of scans` : 'Every scan'}>
          <button type="button" role="radio" aria-checked={on === r} className={on === r ? 'on' : ''} onClick={() => set(parseXr(r))}>{r}</button>
        </Explain>
      ))}
      {fit && <Explain text={fit.description}>
        <button type="button" className="icon" aria-label={fit.label} onClick={fit.onClick}><MdFitScreen /></button>
      </Explain>}
      {domain.kind === 'span' && <Explain text="Show every scan again (or double-click the strip under the chart)">
        <button type="button" className="icon" aria-label="reset zoom" onClick={() => set({ kind: 'all' })}><MdZoomOut /></button>
      </Explain>}
    </span>
  )
}
