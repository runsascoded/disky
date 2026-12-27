import type { ReactElement, ReactNode } from 'react'
import { Toggle as TkToggle, type ToggleProps } from 'tk-toggle'
import { Explain } from './Help'
import { SlotTip } from './Tooltip'

/** An option's explanation in the help card, as most of disky's toggles have: `Toggle`'s `Tip`. The description goes on
 *  the option, which hands it to its radio (what a screen reader announces), not on `Explain`'s wrapper. */
export function ExplainTip({ content, children }: { content: ReactNode; children: ReactElement }) {
  return <Explain text={content} describe="child">{children}</Explain>
}

/** disky's toggles (tk's: a fieldset of native radios): tips from `tk-tooltip` unless a call passes `Tip={ExplainTip}`.
 *  `SlotTip`, not the `Tooltip` wrapper, whose span would come between the row and each option. */
export function Toggle<V extends string>(props: ToggleProps<V>) {
  return <TkToggle Tip={SlotTip} {...props} />
}
