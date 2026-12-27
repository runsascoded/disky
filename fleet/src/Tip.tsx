/** The page's tooltips (`tk-tooltip`): `Tip` on an element (hover or keyboard focus opens it), and `PointTip` at a point
 *  inside an SVG chart (the chart says which point is hovered). Both portal to the body, so a scroll container never clips
 *  them, and flip / shift to stay on screen at phone width. */
import type { ReactNode } from 'react'
import { AnchorTooltip, pointAt } from 'tk-tooltip'

export { Tooltip as Tip } from 'tk-tooltip'

/** A tooltip just above `(x, y)` in `svg`'s own units, while `at` is set. */
export function PointTip({ svg, at, children }: { svg: SVGSVGElement | null; at: { x: number; y: number } | null; children: ReactNode }) {
  if (!svg || !at) return null
  return <AnchorTooltip title={children} anchor={pointAt(at.x, at.y - 4, svg)} placement="top" />
}
