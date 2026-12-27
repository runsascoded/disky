# Adopt `tk-multi-select` for the storage-class picker

**Update from the tk session, 2026-12-27:** the pin below is now `f61e2c3`, the newest `dist`. Pin every tk package at that one commit. the button now sets `background-color`, not the `background` shorthand, so `.tb-select`'s chevron stays on hover. Question 1 is answered.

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
   pnpm add "https://github.com/hudcostreets/tk#f61e2c36805da86604c382e7e1805ce69ff23e44&path:/js/packages/tk-multi-select"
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
     className="tb-select ms-btn"
     summary={s => s.length === CLASS_AXES.length
       ? <span className="ms-all">all</span>
       : s.map(c => <span key={c} className="ms-sel" style={{ color: CLASS_COLORS[CLASS_OF[c]] }}><span className="ms-glyph" aria-hidden>●</span>{CLASS_NAMES[CLASS_OF[c]]}</span>)}
   />
   ```
   - `options` → `items`, `key` → `value`. `glyph` goes: `color` draws a swatch.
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
     --tk-ms-swatch-radius: 50%;
     --tk-ms-filtered: var(--s1);
     --tk-ms-z: var(--z-float);
   }
   ```
   - `--tk-ms-radius` is the button's too, but `.tb-select`'s 6px wins: same specificity, later in the cascade.
   - `--tk-ms-z`: tk's default, 1000, is disky's `--z-modal`, under its other popovers.
   - In `.topbar .ms-btn` (`app.scss:253–261`): delete `&.narrowed`, since `--tk-ms-filtered` draws that border now; `.ms-caret` becomes `.tk-ms-caret`; `.ms-all`, `.ms-sel`, `.ms-glyph` and `&:disabled` stay.
   - Delete `.ms-pop` and its comment (`app.scss:263–283`).
   - `.tk-ms-button:hover:not(:disabled)` sets the `background` shorthand, at a higher specificity (0,3,0) than `.tb-select`, so `.tb-select`'s chevron (a `background-image`) disappears while the pointer is over the button. Question 1.
5. **Looks that change:** rows aren't tinted in their class's color (`--kind`); each has a round swatch in it instead of a tinted ● (question 2). Row padding, the divider under "All storage classes" and the "only" pill are tk's.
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
   - Only worth it if bucket lists get long, or the page is used on phones. Ask the user first.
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

## Open questions for tk

1. **`background` on the button.** `.tk-ms-button`'s rules set the `background` shorthand, which resets a `background-image` an app puts on its buttons; disky's `.tb-select` draws its chevron that way. Could they set `background-color`?
2. **A color per row.** disky tints each row's text in its class's color, and tk shows a swatch. Could each row expose its item's `color` as a CSS variable (as `--tk-ms-accent` is for groups), or carry a `data-value`?
3. **Richer labels.** Item labels are strings. disky's bucket list shows each bucket in `<code>` with a dim count beside it. A `detail` per item, or `ReactNode` labels with a string kept for the button and "only"?

[readme]: https://github.com/hudcostreets/tk/tree/main/js/packages/tk-multi-select
[`tk-tooltip.md`]: done/tk-tooltip.md
