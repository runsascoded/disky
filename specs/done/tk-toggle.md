# Adopt `tk-toggle` for disky's segmented toggles

**Done (2026-12-27)**, at tk `dist` `7792415`, the same pin as `tk-tooltip` and `tk-multi-select`. Phase 1 (`cf63207b9`): steps 1–3 (pins in `site/` and `fleet/`, the wrapper, the six joined toggles) and their half of step 5. Phase 2: steps 4–6, the 18 pill toggles, their styles, the tests. What changed on the way is under "As built". tk answered all four questions below at that pin: `look="pills"`, dividers drawn on each option's own edges (no sibling selector), `value={null}` (or a value no option has) for none on, and a `className` and `data-value` per option. Disabled options are `aria-disabled`: still focusable, so their tips open on keyboard focus.

From the tk session (`~/c/hccs/tk`), 2026-12-27. Third of three: do [`tk-tooltip.md`] first, since the wrapper here passes its `SlotTip` as `Tip`.

## Context

[`tk-toggle`][readme] is a row of options, exactly one on: a `<fieldset>` of native radios, each laid over its label. disky has 24 such rows, all made by hand, in three ways:
- 12 are buttons with `role="radio"` and `aria-checked`. Screen readers hear a radio group, but arrow keys don't move between the options and each one is a tab stop.
- 5 use `aria-pressed`, so they're heard as separate on/off buttons.
- 7 have no roles and are heard as plain buttons.

What disky gains:
- **Keyboard and screen readers from the browser:** one tab stop per row, arrow keys move and pick, "2 of 3, selected".
- **`legend`** names the row: the dim "y-axis", "roots", "color by" labels become the group's name.
- **Disabled options keep their tips** (the table's flat modes, when a scan can't list them).
- **One set of CSS variables** instead of seven hand-written rule sets.

Not needed: `showSetting` and `show` (icons or text, site-wide). disky's toggles are all text, and an option without an `icon` always shows its label. Add the setting if toggles ever get icons.

## Where disky has toggles

**Joined buttons** (one border around the row), which tk's default look matches with variables alone:

| # | Where | Options | Tips | Today's look |
|---|---|---|---|---|
| 1 | `App.tsx:1434` | Color mode, when a scan has exactly two (else a `<select>`) | `Explain` around the control | `.tb-seg` |
| 2 | `prefs.tsx:108` | Renderer: DOM, canvas | `Explain` around the row | `.map-settings .seg` |
| 3 | `Treemap.tsx:620` | Date scale: `DATE_SCALES` | `Explain` around the row | `.legend .date-scale` |
| 4 | `Treemap.tsx:653` | Read tint: `READ_TINTS` | `Explain` around the row | `.legend .read-tint` |
| 5 | `fleet/src/quotas.tsx:130` | Unit: `UNITS` | | `.unit-toggle` |
| 6 | `fleet/src/charts.tsx:555` | Range: `{n}d` | | `.seg` |

**Separate pills** (a gap between options, each with its own border), which tk has no look for (question 1):

| # | Where | Options | Tips | Notes |
|---|---|---|---|---|
| 7 | `SizeOverTime.tsx:141` `MetricToggle` | bytes, objects | `Explain` each | No label: `aria-label` |
| 8 | `SizeOverTime.tsx:120` `ValuesToggle` | abs, Δ, % | `Explain` each | `legend="values"` |
| 9 | `SizeOverTime.tsx:103` `YFromToggle` | from 0, fit | `Explain` each | `legend="y-axis"` |
| 10 | `SizeOverTime.tsx:86` `LayoutToggle` | stacked, lines | `Explain` each | `legend="roots"` |
| 11 | `SizeOverTime.tsx:70` `ManualMarkToggle` | tick, hollow, off | `Explain` each | `legend="manual scans"` |
| 12 | `AgeChart.tsx:265` | snapshot, diff | | |
| 13 | `AgeChart.tsx:271` | Color by: the modes | | None on while the bars are neutral (question 3) |
| 14 | `AgeChart.tsx:280` | month, week, day | | |
| 15 | `XRangeControls.tsx:19`, used at `SizeOverTime.tsx:522` and `ScansPage.tsx:348` | A "100 scans" chip while the range is the default or zoomed, then 1w, 1m, all | `Explain` each | The fit and reset icon buttons stay outside the fieldset |
| 16 | `App.tsx:1796` | Diff span: `durationPicks`, one maybe `current` (not a preset) | `Explain` each | |
| 17 | `ChildrenTable.tsx:307` | Table rows: children, folders, files | `Tooltip` each | Flat modes disabled without `flatOk` |
| 18 | `ScansPage.tsx:349` | y-axis: auto break, full | `Tooltip` each | `aria-pressed` today |
| 19 | `HealthPage.tsx:328` | Timeline window: `WINDOWS` | | `.hl-win`, `aria-pressed`; its legend swatches stay outside |
| 20 | `QueryHelp.tsx:18` | Filter syntax | | Inside a pinned tip; `aria-pressed` |
| 21 | `RunProgress.tsx:123` | Metric | `Tooltip` each (its hotkeys) | `.run-progress button` |
| 22 | `RunBucketProgress.tsx:66` | area: bytes, objects | | `legend="area"` |
| 23 | `StagedRuns.tsx:329` | Per page: `PAGE_SIZES` | | `Infinity` shows as "all" |
| 24 | `DiffTreemap.tsx:197` | Area mode: max, Δ | `Explain` each | Inside the map: stops clicks propagating |

Not toggles:
- Lone on/off buttons: "not" (`App.tsx:1318`), the diff ends' pins (`App.tsx:1763`, `:1779`), notes (`SizeOverTime.tsx:542`).
- Several at once: the legend's row metrics (`Treemap.tsx:576`), the run chart's legend pin (`ScansPage.tsx:388`).
- Pickers over a changing list of scans: the `?d=` disambiguation chips (`App.tsx:1521`, `ScanPicker.tsx:22`), `FederatedScanPicker`'s chips.
- `RunProgress.tsx:129–135`: "last hour" and "all time" sit among a duration form, and both can be off.
- Already native radios, with a description each, in forms: `HistoryAdmin.tsx:222–230`, `ShareDialog.tsx:45–53`.
- `@open-athena/treemap`'s own switches (`TitleSpaceToggle`, `BorderStepToggle`) are on/off, and in a package that can't take a `github:` pin.

## Steps

1. **Pin**, in `site/` and `fleet/`, at the same commit as `tk-tooltip`:
   ```bash
   pnpm add "github:hudcostreets/tk#77924152a428a713bfb8d811630938d6c5316c7b&path:/js/packages/tk-toggle"
   ```
   Import `tk-toggle/style.css` beside the other tk styles, before `./app.scss` (and before fleet's `./styles.css`).
2. **`site/src/Toggle.tsx`**, once:
   ```tsx
   import type { ReactElement, ReactNode } from 'react'
   import { Toggle as TkToggle, type ToggleProps } from 'tk-toggle'
   import { Explain } from './Help'
   import { SlotTip } from './Tooltip'

   /** An option's explanation in the help card, as most of disky's toggles have: `Toggle`'s `Tip`. */
   export function ExplainTip({ content, children }: { content: ReactNode; children: ReactElement }) {
     return <Explain text={content}>{children}</Explain>
   }

   /** disky's toggles: tips from `tk-tooltip` unless a call passes `Tip={ExplainTip}`. */
   export function Toggle<V extends string>(props: ToggleProps<V>) {
     return <TkToggle Tip={SlotTip} {...props} />
   }
   ```
   `SlotTip`, not the `Tooltip` wrapper, whose span would come between the row and each option (see `tk-tooltip.md`). fleet's two toggles have no tips, so fleet uses tk's `Toggle` directly.
3. **The joined toggles (1–6).** Each keeps its class on the `<Toggle>` (it goes on the `<fieldset>`). Replace each old rule set with variables. For `.tb-seg` (`app.scss:317–325`):
   ```scss
   .tb-seg {
     --tk-tg-font-size: 12.5px; --tk-tg-padding: 2px 7px; --tk-tg-radius: 6px; --tk-tg-border: var(--line);
     --tk-tg-bg: var(--panel); --tk-tg-fg: var(--ink-3); --tk-tg-on-bg: var(--line); --tk-tg-on-fg: var(--ink);
     .tk-tg-option { font-weight: 600; }
   }
   ```
   The others, from their rules: `.legend :is(.date-scale, .read-tint)` (`app.scss:1164–1171`): 10px, `0 5px`, radius 4px, off `--ink-3` on transparent, on `--ink` on `--line`. `.map-settings .seg` (`app.scss:2582–2589`): the same at 11px, `1px 7px`, keeping `margin-left: auto`. fleet's `.unit-toggle` (`styles.css:193–196`): 12px, `2px 8px`, radius 6px, off `--ink3`, on `--ink` on `--panel` and weight 600, `--tk-tg-focus: var(--accent)`. fleet's `.seg` (`styles.css:144–146`): 12px, `2px 10px`, radius 6px, off `--ink2`, on `#fff` on `--accent` and weight 600. tk adds a hover tint (`--tk-tg-hover-bg`) and a focus ring that these had none of.
   - **The color mode is inside `<label className="tb-ctl">`** (`App.tsx:1420`). Radios in a fieldset inside a `<label>` is invalid HTML, and a click on the "color" text would pick the first radio. Make it a `<span>` while the toggle shows (the `<select>` branch can keep the label), and give the toggle `aria-label="Color plots by"`.
   - **Renderer:** the "renderer" text stays outside the fieldset; `aria-label="Renderer"`. The menu's handlers that stop pointer events (`prefs.tsx:92`) are unaffected.
   - **Date scale, read tint:** the `Explain` stays around the whole toggle; `aria-label="Date scale"`, `"Read color"`.
4. **The pill toggles (7–24), once tk answers question 1.** If tk adds a separate-pill look, set it from `.gran`'s values: off `--ink-2` on `--panel`, border `--line`, radius 5px, 11.5px, `1px 8px`, line height 1.4, gap 4px; on `#fff` on `--s1`, border `--ink-3`; legend `--ink-2` at 11.5px. If it doesn't, the choice is the user's: joined, like 1–6, or keep these as they are. Per toggle:
   - **7–11** (`SizeOverTime`): `Tip={ExplainTip}`, each option's text as its `tip`, the `.lbl` as `legend`. Tried for 11:
     ```tsx
     <Toggle className="gran" legend="manual scans" Tip={ExplainTip}
       options={MANUAL_MARKS.map(([m, text]) => ({ value: m, label: m, tip: text }))}
       value={v} onChange={set} />
     ```
   - **13** (color by): `<Toggle<ColorMode | ''> … value={fill !== 'neutral' ? mode : ''} onChange={m => m && onMode(m)} />`. A value that matches no option checks no radio, which is what "neutral" needs (question 3).
   - **15** (x-range): the chip becomes an option, `{ value: 'own', label: `${shown.n} ${shown.unit}` }`, present only while `own && shown && !whole`. `value` is `'own'` then, else `on`; `onChange={v => v !== 'own' && set(parseXr(v))}`. The fit and reset buttons move beside the fieldset, in a `<span className="gran x-range">`.
   - **16** (diff span): `value` is the label of the pick whose `scan === diffPrev`, and `onChange` looks the pick up by label, then does what its `onClick` did. tk has no class per option, so `.spans button.current` (`app.scss:2818`) becomes `.spans .tk-tg-option { font-variant-numeric: tabular-nums }` (question 4).
   - **17** (table rows): `disabled: m !== 'children' && !flatOk` and each mode's `tip`. Arrow keys skip disabled radios. Each flat mode fetches its list when picked, so arrowing across them starts those queries in turn; react-query caches them.
   - **18, 19, 22, 23**: `legend` from the visible label ("y-axis", "window", "area", "per page"). 23's values are strings: `String(n)`, labelled "all" for `Infinity`, parsed back in `onChange` before `firstPage()`.
   - **20** (filter syntax): `legend="Filter syntax:"`. Without `onPick` it stays the bold name.
   - **21** (metric): each `tip` is today's "Left: … · right: Shift+…". The metric hotkeys keep working while a radio has focus (use-kbd ≥ 0.4; disky pins 0.13).
   - **24** (area mode): `Tip={ExplainTip}`, and `onClick={e => e.stopPropagation()}` on the `<Toggle>`, which passes it to the fieldset. A click on a label also dispatches one on its radio, and both bubble through the fieldset, as the old buttons' clicks were stopped from reaching the map.
5. **Styles to delete** once nothing renders them: `.tb-seg button` (`app.scss:317–325`), `.legend :is(.date-scale, .read-tint) button` (1164–1171), `.map-settings .seg button` (2582–2589), and fleet's (`styles.css:144–146`, `193–196`). After step 4: `.gran`'s `button` block (`app.scss:1507–1524`, and 2912–2913), `.tbl-modes button` (2189–2193), `.diff-mode` (1247–1256), `.hl-win button` (`health.scss:18–24`), `.qhelp-head button` (`app.scss:2294+`), `.sr-chart-head .gran button` (`scans.scss:122`), and the `button` in `.run-buckets .graph-controls` (`app.scss:3121`). Two of these style other buttons too, so keep or narrow them:
   - `.gran button` also styles the x-range's fit and reset buttons (`button.icon`): move what they need into `.x-range button.icon` (`app.scss:2641`) first.
   - `.run-progress button` (`app.scss:3109`) also styles its pan and zoom buttons, and the pager's `button` rule its ‹ › buttons: they stay.
6. **Tests.**
   - `AgeChart.test.ts:19–26`: `controls()` parses `<span class="gran" role="radiogroup">` and `<button role="radio" aria-checked>`. For the fieldsets:
     ```ts
     const controls = (html: string) =>
       [...html.matchAll(/<fieldset aria-label="([^"]+)" class="tk-tg gran"[^>]*>(?:<legend[^>]*>[^<]*<\/legend>)?<div class="tk-tg-options">((?:<label[^>]*><input[^>]*\/>[^<]*<\/label>)*)<\/div><\/fieldset>/g)].map(([, label, body]) => ({
         label,
         choices: [...body.matchAll(/<input type="radio" name="[^"]*"( checked="")? value="[^"]*"\/>([^<]*)<\/label>/g)].map(([, checked, text]) => ({
           label: text,
           selected: !!checked,
         })),
       }))
     ```
     It needs each toggle's `aria-label` (as today's `aria-label`s), with "Color by" keeping one beside its `legend`. All 11 tests pass with it, "selects no axis while the bars are neutral" included.
   - `e2e/scan-durations.spec.ts`: `getByRole('radio', { name: '1w', exact: true })` (lines 26, 32, 34) still finds the radios by their labels. Line 65's `toHaveAttribute('aria-checked', 'true')` becomes `toBeChecked()`.
   - Add one e2e test: Tab reaches a toggle once, an arrow key moves and picks, and the page follows (e.g. the size chart's values row and `?ym=`).

## Checks

- `pnpm build`, `pnpm test`, the e2e suite.
- In Chrome, light and dark, each row: the look (as before, or as chosen in step 4); Tab reaches it once and arrow keys pick; hovering or focusing an option shows its tip or lights the help card; a disabled table mode still shows its tip; the map's area mode doesn't drill or pin the map; at 390px, rows wrap without overflowing.

## Verified (2026-12-27, a scratch worktree of `cloud` at `27487c12b`)

- Step 2's wrapper, toggles 12–14 (`AgeChart`) and 11 (`ManualMarkToggle`): `tsc -b` and `vite build` pass. The full `site/` unit suite (5,186 tests) passes with step 6's parser; without it, 5 `AgeChart` tests fail, as expected.
- `AgeChart`'s server markup: fieldsets named by their `aria-label`s, "color by" as the legend, and no radio checked while the bars are neutral.
- On a scratch fixture page (vite + headless Chromium, light and dark): step 3's `.tb-seg` variables reproduce the old `.tb-seg` beside it; arrow keys moved the pick, and keyboard focus opened that option's `SlotTip`. The old `.gran` pills beside a tk toggle show the difference question 1 is about.
- Not checked: the real pages, the help card as `Tip`, fleet's toggles, phones.

Phase 1 (2026-12-27, at tk `7792415`): `tsc -b` and `tsc -p functions` in `site/`, `tsc -p .` in `fleet/`, the site suite (5,186) and fleet's (105), on mgu. In Chrome:
- **fleet** (over `FLEET_MOCK`): the unit and range toggles look as before (range on in `--accent`, unit on on `--panel`, weight 600); clicks pick (`?range=30d`), and an arrow key moves the pick, with the focus ring in `--accent`.
- **the site**, on the r2 demo (two color modes there), dark and light: the color mode reads as before and switches (`?c=w`), the date scale picks (`?ts=rank`) with its help card lit on hover, and the renderer picks inside the ⚙ menu without the click reaching the map. The read color has the date scale's markup and styles, but the demo has no read logs to show it.

Phase 2 (2026-12-27): `tsc -b` and `tsc -p functions`, and the site suite (5,186, with the two tests below rewritten), on mgu. In Chrome, on the r2 demo and `/dev/scan-durations`, dark and light:
- **The pills** read as `.gran` did (11.5px, `1px 8px`, radius 5px, `--panel` / `--ink-2`, picked in `--s1` with an `--ink-3` border, legends 11.5px `--ink-2`): the size chart's x-range, counts, values, y-axis and roots rows, the diff spans, the table rows (`?tm=f`, a mode's tip on hover).
- **Keyboard**, the new e2e's steps by hand on `/dev/scan-durations`: focus on "auto break", ArrowRight picks "full" (`?yb=0`, no axis break) and keeps focus; Shift+Tab leaves the group in one step, to the x-range's picked option; Tab comes back to "full"; ArrowLeft restores "auto break" (no `yb`). An option's tip opens on keyboard focus.
- **Their own looks**, kept by variables: the health page's window (13px, `--surface`, picked on `--panel`; a click picks `7d`), the diff map's area mode (`max | Δ`, transparent, picked on `--panel`), and, on a throwaway fixture in their real wrappers, the run page's metric and area (outlined like its "last hour" buttons) and runs per page (the pager's buttons, picked bold).
- Not checked in a browser: the age chart (the demo has no ages; `AgeChart.test.ts` parses its three fieldsets), the filter-syntax picker (the demo offers one syntax; `queryHelp.test.ts` asserts its markup), the manual-scan marks (no manual scans on the demo), phones, and the e2e specs themselves (`SCAN_DURATIONS_PREVIEW=1` against a dev server; not run).

## As built

- **One pill look**, `:where(.tk-tg[data-look="pills"])` in `app.scss`: `.gran`'s values as tk's variables, at zero specificity, so a context's own variables win when set on the fieldset (they are set on the `.tk-tg`, since a variable on an ancestor would be shadowed by this rule's). The picked option's border is `--pill-on-border` (default `--ink-3`), a disky variable, since tk's pills take the picked border from `--tk-tg-on-bg`.
- **Five toggles keep their own looks** rather than taking `.gran`'s, each a set of variables in its context: the health window (`.hl-win .tk-tg`), the filter-syntax picker (`.qhelp-head .tk-tg`: outlined, the card's colors, picked bold), the run page's metric and area (`:is(.run-progress, .run-buckets) .graph-controls .tk-tg`), runs per page (`.runs-pg .tk-tg`), and the diff map's area mode (`.diff-head .dh-modes`). The table rows' picked border stays `--s1`.
- **13** (color by) uses `value={null}` while the bars are neutral (tk's answer to question 3), not `''`.
- **15** (x-range): the fit and reset buttons kept `.gran button`'s look in a new `.x-range` rule (the strip's flex, and the icons' panel, border and radius).
- **16** (diff span): `className: 'current'` on the window's own option (question 4), so `.spans .tk-tg-option.current` keeps its tabular digits and default cursor.
- **18–23**: `legend`s as planned; 22's options read `bytes` / `objects` under the legend "area" (they were "area: bytes"). 20 without `onPick` keeps today's `<span>Filter syntax:</span><b>…</b>`.
- **Styles deleted**: `.gran`'s block and its `.lbl` and `button` rules, `.tbl-modes button`, `.diff-mode`, `.hl-win button`, `.qhelp-head button`, the `button` in `.run-buckets .graph-controls`, and `scans.scss`'s `.gran button` rules (`.run-filters`' matched nothing). `.run-progress .graph-controls label` is now `> label`, since the toggle's options are labels too.
- **Tests**: `AgeChart.test.ts`'s parser (the spec's, attribute order as React renders `checked` before `value`), `queryHelp.test.ts`'s picker markup (the radios' `useId` names normalized), `childrenTableFilter.test.ts`'s `./Tooltip` mock gains `SlotTip`, `scan-durations.spec.ts` finds the y-axis options as radios and asserts `toBeChecked()`, plus the keyboard test.

## Open questions for tk (answered at `7792415`)

1. **Separate pills.** 18 of disky's 24 toggles are separate pills with a gap between them (`.gran` and its look-alikes), not joined buttons. A third `look`, or variables for the gap and each option's own border and radius?
2. **Dividers when `Tip` wraps.** disky's help card (`Explain`) adds two spans around whatever it explains, so as a `Tip` it separates the labels, and the joined look's `.tk-tg-option + .tk-tg-option` divider no longer matches. None of disky's joined toggles explain each option today, but could the divider be drawn on `.tk-tg-options > * + *`, or should `Tip` be required not to wrap?
3. **None on.** `AgeChart`'s "color by" has no option on while the bars are neutral, which a `value` matching no option already renders. The README says "exactly one on": is that state supported?
4. **A class per option** (minor): disky marks the diff span's `current` option, one that isn't a preset. A `className` or `data-*` per option?

[readme]: https://github.com/hudcostreets/tk/tree/main/js/packages/tk-toggle
[`tk-tooltip.md`]: tk-tooltip.md
