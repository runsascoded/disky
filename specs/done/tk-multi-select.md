# Adopt `tk-multi-select` for the storage-class picker

**Done (2026-12-27)**, steps 1–5, at tk `dist` `7792415`, the same pin as `tk-tooltip`. tk's later changes answered questions 1 and 2: the button sets `background-color`, so `.tb-select`'s chevron stays on hover, and `renderItem` tints each row's name in its class's color, as disky's did (the swatch is tk's, round). Step 6 (the bucket cut) followed on Ryan's go, with tk's answer to question 3: each bucket's prefixes and bytes as its `detail`, its name in `<code>` through `renderItem`, and the list widened to 40em (`panelProps`) so a row stays on one line.

From the tk session (`~/c/hccs/tk`), 2026-12-27. Second of three: do [`tk-tooltip.md`] first, since this passes its `SlotTip` as `Tip`.

## Context

[`tk-multi-select`][readme] is the checkbox dropdown HCCS's sites share, lifted from path's, with ctbk's and hbt's fixes, and disky's tip per item. disky's own, `site/src/MultiSelect.tsx` (about 100 lines), has one user: the map bar's storage-class filter (`App.tsx:1459`).

What disky gains:
- **Semantics.** The list is a non-modal dialog of checkboxes, and its button reads "storage classes: all". disky's list has `role="listbox"`, which screen readers expect to hold options, not checkboxes.
- **"All storage classes" is a tri-state checkbox**, and any checkbox whose click would change nothing is disabled. disky's disables only the "all" row, while all are on.
- **The swatch solos** its class, as "only" does.
- **It fits the viewport:** width capped and labels wrapping, height capped and scrolling.
- `panelProps`, `defaults`, group sections, nested groups and links per item, should a later picker want them.
- Fixes made for path, ctbk and hbt reach disky.

Kept from disky's: Escape and a click outside close it, focus moves in and back (`useDismiss`, `FloatingFocusManager`), it flips near the foot of the page, and it's in a portal.

## Where disky has multi-selects

| Where | What | Plan |
|---|---|---|
| `App.tsx:1459–1464` | Storage classes: `MultiSelect`, 4 items with a color and a tip each | Steps 1–5 |
| `StagedPage.tsx:680–694` | "limit this run to some buckets": a `<details>` of checkboxes, a bucket each, with its prefix count and bytes. Admins only | Optional, step 6 |
| `ScansPage.tsx:532–539` | Job types: a fieldset of checkboxes, each with "only", plus "All" and "Upkeep" buttons | Leave (below) |

The job types stay as they are. They aren't a dropdown but the run chart's legend, always visible, colored by kind, with counts. And their `?kind=` value is either a list of kinds or a list of exclusions (`!fold`), so that kinds not loaded yet stay included (`runChart.ts:65–84`). The package's `onChange` returns only the items it lists.

fleet has none.

## Steps

1. **Pin**, in `site/`, at the same commit as `tk-tooltip`:
   ```bash
   pnpm add "github:hudcostreets/tk#77924152a428a713bfb8d811630938d6c5316c7b&path:/js/packages/tk-multi-select"
   ```
2. **`main.tsx`**: `import 'tk-multi-select/style.css'` beside `tk-tooltip/style.css`, before `./app.scss`.
3. **`App.tsx`**: import `MultiSelect` from `tk-multi-select` (line 76), add `SlotTip` to the `./Tooltip` import (line 40), and replace lines 1459–1464:
   ```tsx
   <MultiSelect<ClassAxis>
     label="storage classes"
     items={CLASS_AXES.map(c => ({ value: c, label: CLASS_NAMES[CLASS_OF[c]], color: CLASS_COLORS[CLASS_OF[c]], tip: `Only bytes in ${CLASS_NAMES[CLASS_OF[c]]} storage — every size on the page shrinks to that share (objects pro-rated).` }))}
     selected={classSet ? [...classSet] : CLASS_AXES}
     onChange={setClasses}
     Tip={SlotTip}
     renderItem={({ item, defaultNode }) => <span className="ms-kind" style={{ color: item.color }}>{defaultNode}</span>}
     className="tb-select ms-btn"
     summary={s => s.length === CLASS_AXES.length
       ? <span className="ms-all">all</span>
       : s.map(c => <span key={c} className="ms-sel" style={{ color: CLASS_COLORS[CLASS_OF[c]] }}><span className="ms-glyph" aria-hidden>●</span>{CLASS_NAMES[CLASS_OF[c]]}</span>)}
   />
   ```
   - `options` → `items`, `key` → `value`. `glyph` goes: `color` draws a swatch. `renderItem` wraps the stock label in the class's color.
   - `empty`: the default, `'all'`. Unchecking the last class selects them all again, as disky's did. `setClasses` already maps an empty or a full selection to no `?cl=`. No `defaults`: the default is all.
   - `Tip={SlotTip}`, not the `Tooltip` wrapper: the wrapper's span would come between the row and its `<label>`, and `.tk-ms-panel label { flex: 1 }` would then no longer push "only" to the row's end.
   - `className` goes on the button, so it keeps `.tb-select`'s look and `.ms-btn`'s rules. `summary` keeps the button's colored class names; tk's default would say "All storage classes", "Standard" or "2 storage classes".
   - Delete `src/MultiSelect.tsx`. Nothing else imports it or `MsOption`.
4. **Styles.** On `:root`, one block for both themes, since disky's tokens switch on `:root` itself:
   ```scss
   :root {
     --tk-ms-bg: var(--panel);
     --tk-ms-fg: var(--ink);
     --tk-ms-border: var(--line);
     --tk-ms-radius: 8px;
     --tk-ms-shadow: 0 8px 28px rgb(0 0 0 / 0.3);
     --tk-ms-hover: color-mix(in oklab, var(--ink) 8%, transparent);
     --tk-ms-only-bg: color-mix(in oklab, var(--ink) 10%, transparent);
     --tk-ms-muted: var(--ink-2);
     --tk-ms-divider: var(--line);
     --tk-ms-font-size: 13.5px;
     --tk-ms-swatch-radius: 50%;
     --tk-ms-filtered: var(--s1);
     --tk-ms-z: var(--z-float);
   }
   ```
   - `--tk-ms-radius` is the button's too, but `.tb-select`'s 6px wins: same specificity, later in the cascade.
   - `--tk-ms-z`: tk's default, 1000, is disky's `--z-modal`, under its other popovers.
   - `--tk-ms-font-size` is the list's (disky's menus are 13.5px); `.tb-select`'s 12.5px wins on the button.
   - In `.topbar .ms-btn` (`app.scss:253–261`): delete `&.narrowed`, since `--tk-ms-filtered` draws that border now; `.ms-caret` becomes `.tk-ms-caret` (at full opacity: tk's is 0.7); `.ms-all`, `.ms-sel`, `.ms-glyph` and `&:disabled` stay.
   - Delete `.ms-pop` and its comment (`app.scss:263–283`).
   - `.tk-ms-button:hover` sets `background-color` only, so `.tb-select`'s chevron (a `background-image`) stays.
5. **Looks that change:** each row has a round swatch in place of a tinted ●, always at full strength (disky's dimmed it while unchecked). Row padding, the divider under "All storage classes" and the "only" pill are tk's, and "only" shows on every row at 600px wide and under.
6. **Optional: the bucket cut** (`StagedPage.tsx:680–694`). Its `<details>` becomes:
   ```tsx
   <MultiSelect
     label="buckets"
     empty="lock"
     items={planBuckets.map(b => ({ value: b, label: `${b} · ${perBucket.get(b)!.n} prefixes` }))}
     selected={onBuckets}
     onChange={next => { setArmed(false); setBucketsOff(new Set(planBuckets.filter(b => !next.includes(b)))) }}
     summary={s => s.length === planBuckets.length ? 'all buckets' : `${s.length} of ${planBuckets.length} buckets`}
     Tip={SlotTip}
   />
   ```
   - `empty="lock"`: today every bucket can be unchecked, which leaves nothing to run (the run buttons turn disabled, "(check rows)"). `'lock'` keeps at least one.
   - Labels are strings, so `<code>` and the dim counts become plain text (question 3). Bytes could go in each item's `tip`.
   - Done (2026-12-27): `detail` keeps each bucket's count and bytes, `renderItem` its `<code>`; a `.bucket-cut` panel class widens the list (`--tk-ms-max-width: 40em`, still capped to the viewport). Checked on a throwaway fixture with three buckets: the summary ("all buckets", "1 of 3 buckets"), the tri-state "All buckets", the last bucket locked, the note under it while cut.
7. **Tests:** no unit or e2e test refers to this picker's markup (`ms-` classes, `listbox`), so nothing to update. tk's own tests cover the selection rules.

## Checks

- `pnpm build`, `pnpm test`.
- In Chrome, light and dark, on a map page with storage classes:
  - the button's colored summary, and its filtered border when not all are on;
  - the list's look, and a row's tip;
  - "only" and the swatch;
  - unchecking the last class selects all again;
  - Escape and a click outside close it and return focus to the button; Tab reaches every checkbox and "only";
  - at 390px wide, the list stays on screen.

## Verified (2026-12-27, a scratch worktree of `cloud` at `27487c12b`)

- Step 3's swap: `tsc -b` and `vite build` pass, and so does the full `site/` unit suite (5,186 tests).
- On a scratch fixture page (vite + headless Chromium, light and dark), with step 4's variables: the button's summary, the list in disky's colors, a row's tip from `SlotTip` with "only" at the row's end, and the disabled "All storage classes" row while all are on.
- With the three specs' trial swaps together, the main bundle grew by 7 KB of JS and 7 KB of CSS, minified.
- Not checked: the real map page, keyboard use, phones.

Then the change itself (2026-12-27, at tk `7792415`): `tsc -b` and `tsc -p functions`, and the full `site/` suite, on mgu. In Chrome, on a throwaway fixture page that renders the map bar's exact picker under `.topbar` with disky's styles (the r2 demo has no storage classes, so its map has no picker), dark and light:
- the button keeps `.tb-select`'s look (6px radius, chevron, 12.5px), reads "all", and with one class on reads it in its color, with the filtered border (`--s1`);
- the list is in disky's panel colors at z 10000, each name in its class's color, a row's tip from `SlotTip`, "All storage classes" disabled while all are on;
- "only" and a swatch click each select just that class; unchecking the last one selects all again;
- Enter opens it with focus on the first enabled checkbox, Tab walks checkbox, "only", next row; Escape closes it and returns focus to the button; a click outside closes it, focus staying where the click put it (as disky's did);
- in a 390px-wide frame, opened at its right edge, the list stays inside (right edge 372 of 386);
- a click opens neither picker's first-row tip; opened from the keyboard, the first row's tip shows, as it did for disky's.

## Open questions for tk

1. **`background` on the button.** `.tk-ms-button`'s rules set the `background` shorthand, which resets a `background-image` an app puts on its buttons; disky's `.tb-select` draws its chevron that way. Could they set `background-color`?
2. **A color per row.** disky tints each row's text in its class's color, and tk shows a swatch. Could each row expose its item's `color` as a CSS variable (as `--tk-ms-accent` is for groups), or carry a `data-value`?
3. **Richer labels.** Item labels are strings. disky's bucket list shows each bucket in `<code>` with a dim count beside it. A `detail` per item, or `ReactNode` labels with a string kept for the button and "only"?

[readme]: https://github.com/hudcostreets/tk/tree/main/js/packages/tk-multi-select
[`tk-tooltip.md`]: tk-tooltip.md
