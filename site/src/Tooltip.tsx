import { AnchorTooltip, Tooltip as TkTooltip, TooltipGroup, type TooltipProps } from 'tk-tooltip'
import { CLASS_COLORS, CLASS_NAMES, CLASS_PRICE_US, fmtUsd } from './types'
import { useUnits } from './units'

/** App-root provider (`main.tsx`): once one tip is open, moving onto another opens it at once and closes the first,
 *  so scanning a column of tips doesn't wait out the delay at each. */
export { TooltipGroup }

/** For other components' `Tip` slots (`tk-multi-select`, `tk-toggle`): tk's own, which puts its ref and handlers on
 *  the slot's element instead of wrapping it in a span. */
export { TkTooltip as SlotTip }

/**
 * disky's tips, over tk's (`tk-tooltip`). Every one is `interactive` (copy buttons, links and pickers inside tips), and
 * the target is always a focusable `<span class="tt-ref">`, so any child works (text, several nodes, a component that
 * doesn't pass a ref on) and keyboard focus reaches every tip.
 *
 * **In a table cell, pass `cell`.** The hover target is then the enclosing `<td>`/`<th>`, so a column of tips has
 * flush targets and the whole cell responds, and the tip goes to the `right`, where it doesn't cover the row the
 * pointer moves to next. `pinnable`: a click pins the tip open; Esc, another click or a click elsewhere lets go.
 */
export function Tooltip({ children, pinnable, ...props }: Omit<TooltipProps, 'interactive'>) {
  return (
    <TkTooltip interactive pinnable={pinnable} {...props}>
      <span className={pinnable ? 'tt-ref pinnable' : 'tt-ref'} tabIndex={0}>{children}</span>
    </TkTooltip>
  )
}

/** use-kbd `SpeedDial`'s `TooltipRenderer`: placed to the dial's left, following the button under the pointer. */
export const SpeedDialTip = AnchorTooltip

/** Per-class bytes/rate/$ breakdown table for a class-byte mix. */
export function ClassMixTip({ mix, note }: { mix: Record<string, number>; note?: string }) {
  const { fmtBytes } = useUnits()
  const rows = Object.entries(mix)
    .filter(([, b]) => b > 0)
    .sort((a, b) => b[1] - a[1])
  const total = rows.reduce((s, [c, b]) => s + (b / 1024 ** 3) * (CLASS_PRICE_US[c] ?? 0.02), 0)
  return (
    <div className="classmix">
      <table>
        <tbody>
          {rows.map(([c, b]) => (
            <tr key={c}>
              <td><i className="sw" style={{ background: CLASS_COLORS[c] ?? 'var(--other)' }} />{CLASS_NAMES[c] ?? c}</td>
              <td className="num">{fmtBytes(b)}</td>
              <td className="num">${CLASS_PRICE_US[c] ?? 0.02}/GiB</td>
              <td className="num">{fmtUsd((b / 1024 ** 3) * (CLASS_PRICE_US[c] ?? 0.02))}/mo</td>
            </tr>
          ))}
          {rows.length > 1 && (
            <tr className="tot">
              <td>total</td>
              <td className="num">{fmtBytes(rows.reduce((s, [, b]) => s + b, 0))}</td>
              <td />
              <td className="num">{fmtUsd(total)}/mo</td>
            </tr>
          )}
        </tbody>
      </table>
      {note && <div className="note">{note}</div>}
    </div>
  )
}
