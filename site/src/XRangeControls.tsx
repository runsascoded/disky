import { MdFitScreen, MdZoomOut } from 'react-icons/md'
import { Explain } from './Help'
import { ExplainTip, Toggle } from './Toggle'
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
    <span className="gran x-range">
      {/* The default or a zoomed range is no preset: an option of its own while shown, lit, and picking it does nothing */}
      <Toggle<string> look="pills" aria-label="X-axis range" Tip={ExplainTip}
        value={own && shown && !whole ? 'own' : on}
        onChange={v => { if (v !== 'own') set(parseXr(v)) }}
        options={[
          ...own && shown && !whole ? [{
            value: 'own',
            label: `${shown.n} ${shown.unit}`,
            className: 'current',
            tip: domain.kind === 'auto'
              ? `The default range: the newest ${shown.n} of ${shown.of} ${shown.unit}, as many as this chart's width holds (stretched to keep the diff window in view). 1w / 1m / all pick a fixed range.`
              : `A zoomed range: ${shown.n} of ${shown.of} ${shown.unit}`,
          }] : [],
          ...X_PRESETS.map(([r, days]) => ({ value: r, label: r, tip: days ? `Only the last ${days === 7 ? 'week' : '30 days'} of scans` : 'Every scan' })),
        ]}
      />
      {fit && <Explain text={fit.description}>
        <button type="button" className="icon" aria-label={fit.label} onClick={fit.onClick}><MdFitScreen /></button>
      </Explain>}
      {domain.kind === 'span' && <Explain text="Show every scan again (or double-click the strip under the chart)">
        <button type="button" className="icon" aria-label="reset zoom" onClick={() => set({ kind: 'all' })}><MdZoomOut /></button>
      </Explain>}
    </span>
  )
}
