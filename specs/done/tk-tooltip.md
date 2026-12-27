# Adopt `tk-tooltip` in `site/` and `fleet/`

**Done (2026-12-27).** Pinned at tk `dist` `7792415` (built from tk `14e97e6`), which also answers this spec's questions 1 and 2 (`pointAt`, `closeDelay`), so fleet's `PointTip`, the run chart's tip and `UserChip`'s card moved too. Nothing renders `.tooltip-content` any more. Question 3 is still tk's. `--tk-tip-z` now defaults to 10000, the same as `--z-float`; disky keeps `var(--z-float)`.

From the tk session (`~/c/hccs/tk`), 2026-12-27. First of three: [`tk-multi-select.md`] and [`tk-toggle.md`] pass this spec's `SlotTip` as their `Tip`, so do this one first.

## Context

[`tk-tooltip`][readme] is the tooltip HCCS's sites share, built from six copies (ctbk, disky, path, hbt, njt, awair). `site/src/Tooltip.tsx` was one of its two main sources: `pinnable`, `cell`, `TooltipGroup`, the width cap, and "keyboard focus opens it, a click's focus doesn't" all came from it, with the same 80 ms delay, placements and dismissal. For `site/` this is mostly a swap that keeps today's behavior. The point is that fixes made for any of the sites reach disky, and disky's reach them.

What disky gains:
- **The SpeedDial's tip follows the button under the pointer.** use-kbd keeps one `TooltipRenderer` mounted while the pointer moves along the dial. `SpeedDialTip` passes `elements: { reference: anchor }` to `useFloating`, and `@floating-ui/react` keeps the first reference it's given in state. tk's `AnchorTooltip` sets the reference on each render (path's `621345b`).
- **No empty boxes:** a tip whose `content` is `null`, `undefined`, `false` or `''` renders its target alone.
- **fleet's tips** (`fleet/src/Tip.tsx`) become the same component: the viewport width cap, keyboard focus without a click's focus, and `TooltipGroup` if fleet wants it.
- **Tips in use-kbd's `ShortcutsModal`** (`TitleTooltip`), which shows native `title`s today.
- Options disky doesn't have yet: `arrow`, `mouseOnly`, `tipProps` (attributes on the tip, e.g. a `data-*` an outside-click handler looks for), and tips the pointer passes through (`pointer-events: none`) where there's nothing to click.

## What differs, and what the wrapper keeps

| | disky's `Tooltip` | tk's `Tooltip` | disky's wrapper |
|---|---|---|---|
| The pointer can move into the tip | Every tip (`safePolygon`) | With `interactive`, or once pinned | Passes `interactive` |
| Target | Always `<span class="tt-ref" tabindex="0">` around `children` | One element child takes the ref and handlers itself; anything else is wrapped in `<span class="tk-tip-ref">`, focusable only with `cell` or `pinnable` | Keeps disky's span |
| Width cap | 420px, or the room left in the viewport | `--tk-tip-max-width` (24em), or the room left | `--tk-tip-max-width: 420px` |
| Pin hint | A `.pin-hint` div: "pinned · Esc or click away to close" | `::after`: "pinned · Esc or click elsewhere to close" (`--tk-tip-unpin-hint`) | tk's text, or set the variable |
| Delay, `TooltipGroup` (300 ms grace), `top` (`right` with `cell`), Escape and outside click unpin, `visibleOnly` focus | | The same | |

Keeping the span means none of the 194 call sites change, and every target stays keyboard-focusable, as now. Children that are components not passing a `ref` on keep working: on React 19 `ref` is a prop, and a component that ignores it would leave a tk tip with nothing to position against. It also keeps the `tt-ref` markup three unit tests assert (step 6).

## Where disky has tooltips

| Where | What | Uses | Becomes |
|---|---|---|---|
| `site/src/Tooltip.tsx` `Tooltip` | Hover / focus tips | 194 in 53 files. 16 `pinnable` (`RunUndo` 5, `OwnerBar` 2, `PageFacts` 2, `App` 2, `QueryHelp`, `DiskSpace`, `SizeOverTime`, `StagedPage`, `scanRunsUi`); 11 `cell` (`scanRunsUi` 5, `ActionLog`, `CostPage`, `RunBucketProgress`, `RunTaskLogs`, `StagedRuns`, `UsagePage`); 14 `placement` | The wrapper (step 2) |
| `TooltipGroup` | `main.tsx:65` | 1 | tk's `TooltipGroup` |
| `SpeedDialTip` | `SiteKbd.tsx:176` | 1 | `AnchorTooltip` |
| `ShortcutsModal` | `SiteKbd.tsx:189`, no tooltip given | 1 | `TitleTooltip` (step 3) |
| file-tree's `elide.tooltip` | `RunArtifacts.tsx:43`, `RunBands.tsx:19`, `ObjectPanel.tsx:108` | 3 | Unchanged: they render the wrapper |
| `MultiSelect.tsx:98` | A tip per item | 1 | [`tk-multi-select.md`] |
| `UserChip.tsx` | A hover card with links: `right-start`, 120 ms open / 80 ms close, `safePolygon`, role `label` | 14 `<UserChip>`s | `SlotTip` with `closeDelay` (step 7) |
| `ScansPage.tsx:131` | The run chart's SVG tip, which the chart places at the pointer (`.sr-svgtip.tooltip-content`) | 1 | `AnchorTooltip` at `pointAt(x, y, wrapper)` |
| `fleet/src/Tip.tsx` `Tip` | Element tips, 60 ms, not interactive | 13 (`Fleet.tsx`, `quotas.tsx`, `charts.tsx`) | tk's `Tooltip` (step 5) |
| `fleet/src/Tip.tsx` `PointTip` | A tip at a point in an SVG chart | 3 (`charts.tsx`) | `AnchorTooltip` at `pointAt(x, y, svg)` |

Not tooltips: `PathPopover`, `FederatedScanPicker`, `SiteNav`'s menus and `ShareDialog` open on a click. The help card (`Explain`, `HelpCard`) isn't shared yet (tk's `specs/initial.md`). The 49 native `title=`s in `site/src` are out of scope.

## Steps

1. **Pin**, in `site/` and in `fleet/`:
   ```bash
   pnpm add "github:hudcostreets/tk#77924152a428a713bfb8d811630938d6c5316c7b&path:/js/packages/tk-tooltip"
   ```
   Pin `tk-multi-select` and `tk-toggle` at the same commit, and keep `site/` and `fleet/` on one SHA. A non-frozen `pnpm install` also re-resolves the `pyrmts` that `pyrmts-cfw` / `pyrmts-react` depend on (a branch ref) to a newer commit; put the lock's old one back, then `pnpm install --frozen-lockfile` to confirm. `pnpm add` re-sorts `site/package.json`'s lists (`@rdub/file-tree`, and `esbuild` / `miniflare` / `wrangler`), which is harmless; or add the line by hand and `pnpm install`. `@floating-ui/react` stays a direct dependency of both (popovers, menus, `PointTip`); pnpm resolves one copy (0.27.20) for both.

   **Not `packages/pages-kit`:** it's the Functions' side (cards drawn with resvg, OIDC, the admin thread's post), consumed as TS source with no React or DOM. Each front end pins its own UI packages, as each already pins `@floating-ui/react`.
2. **`site/src/Tooltip.tsx`**: replace the imports, `OPEN_DELAY`, `TooltipGroup`, `Tooltip` and `SpeedDialTip` (lines 1–126) with the wrapper, and keep `ClassMixTip`:
   ```tsx
   import { AnchorTooltip, Tooltip as TkTooltip, TooltipGroup, type TooltipProps } from 'tk-tooltip'
   import { CLASS_COLORS, CLASS_NAMES, CLASS_PRICE_US, fmtUsd } from './types'
   import { useUnits } from './units'

   export { TooltipGroup }

   /** For other components' `Tip` slots (`tk-multi-select`, `tk-toggle`): tk's own, which puts its ref and handlers on
    *  the slot's element instead of wrapping it in a span. */
   export { TkTooltip as SlotTip }

   /** disky's tips over tk's: every one is `interactive` (copy buttons, links and pickers inside tips), and the target is
    *  always a focusable `<span class="tt-ref">`, so any child (text, several nodes, a component that doesn't pass a ref
    *  on) works, and keyboard focus reaches every tip. */
   export function Tooltip({ children, pinnable, ...props }: Omit<TooltipProps, 'interactive'>) {
     return (
       <TkTooltip interactive pinnable={pinnable} {...props}>
         <span className={pinnable ? 'tt-ref pinnable' : 'tt-ref'} tabIndex={0}>{children}</span>
       </TkTooltip>
     )
   }

   /** use-kbd `SpeedDial`'s `TooltipRenderer`. */
   export const SpeedDialTip = AnchorTooltip
   ```
   `SlotTip` exists because a slot's element has to stay the direct child of what the package draws around it: `tk-multi-select`'s rows rely on `.tk-ms-panel label { flex: 1 }` to push "only" to the end, and `tk-toggle`'s joined buttons draw dividers with `.tk-tg-option + .tk-tg-option`. The wrapper's span would break both.
3. **`SiteKbd.tsx`**: `SpeedDialTip` needs no change. Give `ShortcutsModal` (line 189) `TooltipComponent={TitleTooltip}`, importing `TitleTooltip` from `tk-tooltip`; disky's use-kbd pin (0.13) takes it.
4. **Styles.** In `main.tsx`, `import 'tk-tooltip/style.css'` between `use-kbd/styles.css` and `./app.scss` (lines 20–21), so disky's rules win ties. Then in `app.scss`:
   - On `:root`. disky's tokens already switch per theme on `:root` itself, so one block covers both themes:
     ```scss
     :root {
       --tk-tip-bg: var(--panel);
       --tk-tip-fg: var(--ink);
       --tk-tip-border: color-mix(in oklab, var(--ink-3) 55%, var(--line));
       --tk-tip-pinned-border: var(--ink-3);
       --tk-tip-radius: 6px;
       --tk-tip-padding: 7px 10px;
       --tk-tip-font-size: 12px;
       --tk-tip-shadow: 0 4px 14px rgb(0 0 0 / 0.22);
       --tk-tip-max-width: 420px;
       --tk-tip-z: var(--z-float);
     }
     .tk-tip[data-pinnable]::after { color: var(--ink-3); opacity: 1; font-size: 10.5px; margin-top: 5px; }
     ```
     `--tk-tip-z` matters: tk's default, 1100, is under disky's popovers and menus (`--z-float`, 10000), so a tip inside the scan picker or a path popover would open behind it. The `::after` rule keeps `.pin-hint`'s look.
   - Rules for what's inside tips start with `.tooltip-content`: `.bb-tip`, `.search-off-tip p`, `.be-tip`, `.copy-hint`, `code.elide-full` (lines 1298–1327), and `.classmix`, nested in the `.tooltip-content` block (1340–1359). Make each `:is(.tk-tip, .tooltip-content) …`: the run chart's SVG tip and `UserChip`'s card keep `.tooltip-content`.
   - Done: those two moved to tk as well (the run chart's tip to `AnchorTooltip`, `UserChip` to `SlotTip`), so the `.tooltip-content` box rule went, and the rules for what's inside tips are `.tk-tip …` alone.
   - Delete `.tooltip-content .pin-hint` and `.tooltip-content.pinned` (1299–1300).
   - The `.tt-ref` rules stay, since the wrapper's span keeps the class: lines 237, 241, 1258, 1321, 2626 and 3112, and `usage.scss:26`.
5. **fleet.** `fleet/src/Tip.tsx`'s `Tip` becomes `export { Tooltip as Tip } from 'tk-tooltip'`, and `PointTip` an `AnchorTooltip` at `pointAt(x, y - 4, svg)` (the charts' SVGs have no `viewBox`, so their units are pixels, as before). `newBuild.ts`'s "a tip is open, don't reload" check looks for `.tk-tip`. `fleet/src/main.tsx` imports `tk-tooltip/style.css` before `./styles.css`. In `styles.css`, on `:root`, from `.tip` (lines 83–87): `--tk-tip-bg: var(--tip-bg)`, `--tk-tip-fg: var(--ink)`, `--tk-tip-border: var(--line)`, `--tk-tip-radius: 6px`, `--tk-tip-padding: 6px 9px`, `--tk-tip-font-size: 12.5px`, `--tk-tip-shadow: 0 4px 14px rgb(0 0 0 / 0.18)`, `--tk-tip-max-width: 320px`. `.tip .tip-head` and the `.tip .run-info …` rules (88–90) become `.tk-tip …`, and `.tip` goes. The delay goes from 60 ms to 80 ms. A `TooltipGroup` around fleet's root is optional.
6. **Tests.**
   - `filterNote.test.ts:21`, `refusedView.test.ts:17` and `RunUndo.test.ts:26`, `:98–100` assert `<span class="tt-ref" tabindex="0">` and `tt-ref pinnable`. The wrapper renders the same markup: they pass unchanged.
   - The `BulkBar`, `MatchActions` and `childrenTableFilter` tests mock `./Tooltip`: unchanged.
   - `e2e/renders.spec.ts` lists the components each commit renders. tk's component is also named `Tooltip` and holds the Floating UI state, so `FIVE_TOOLTIPS`, `TABLE_ONLY` and `BAR_TOOLTIPS_*` should hold. Run it.
7. **`UserChip`'s card** (done, with `delay={120}` and tk's `closeDelay={80}`; inside the root `TooltipGroup` the open delay is the group's 80 ms) (`UserChip.tsx:100–145`) as `<TkTooltip interactive placement="right-start" tipProps={{ className: 'user-card-pop', onClick: e => e.stopPropagation() }} content={<UserCard … />}>` around the `span.user-chip`. Its own delays (120 ms open, 80 ms close) would give way to the group's 80 / 0, and the close delay is what keeps a flush list of chips from flickering as the pointer scans down it. `e2e/user-card-navigation.spec.ts` covers it.

## Checks

- `pnpm build` and `pnpm test` in `site/` and `fleet/`; e2e `renders.spec.ts`.
- In Chrome, light and dark:
  - tips look as before;
  - a `cell` column (the Scans table) swaps tips at once, with no gaps between rows;
  - a `pinnable` tip (undo on `/staged`, the filter box's `?`) pins, takes clicks, and lets go on Esc, a second click, or a click elsewhere;
  - the SpeedDial's tip follows the pointer from button to button;
  - a tip inside the scan picker opens above it;
  - at 390px wide, a long tip stays on screen.

## Verified (2026-12-27, a scratch worktree of `cloud` at `27487c12b`)

- With step 2's wrapper, step 3's `TitleTooltip` and step 5's fleet swap, `tsc -b` and `tsc -p functions` pass in `site/`, as do `tsc -p .` in `fleet/` and `vite build` in both.
- The full unit suites pass: `site/` (5,186 tests, with the other two specs' trial swaps) and `fleet/` (105).
- On a scratch fixture page (vite + headless Chromium, light and dark): a plain tip, a pinned `ClassMixTip` with the hint, and `cell` tips swapping by row all render with step 4's variables.
- Not checked: the real pages, the SpeedDial, z-order over popovers, phones, and the e2e suite.

Then the change itself, at tk `7792415` (2026-12-27): `tsc -b` and `tsc -p functions` in `site/`, `tsc -p .` in `fleet/`, the site suite (5,186) and fleet's (105), on mgu. In Chrome (the site over the public r2 demo, fleet over `FLEET_MOCK`), dark and light: tips render in disky's look from the variables (z 10000, `--panel`, 12px, 420px cap); the filter box's `?` pins (hint, pinned border) and lets go on Esc; the SpeedDial's tip follows the pointer from button to button; a header tip at the right edge stays inside the viewport; a column of `cell` tips swaps at once and takes the whole cell (a throwaway fixture page: the demo has no rows in those tables); the user card's two e2e behaviors by hand on its fixture (focus opens it, its link navigates without filtering; a click on the chip filters); fleet's run-mark tips in fleet's look, and its chart tip just above the hovered point. Not checked: the run chart's tip and a tip inside the scan picker (the demo has no runs, and its picker no tips), phones, and `e2e/renders.spec.ts` (it runs against gcs's data with gcs's token).

## Open questions for tk

1. **A tip at a point.** Answered by tk `a8db40e`: `pointAt`. fleet's `PointTip` (3 uses) and the run chart's tip (`ScansPage.tsx:131`) place a tip at an (x, y) inside an SVG, much as `@open-athena/treemap`'s float tip follows the pointer. `AnchorTooltip` takes only an `Element`. Could it take a virtual element (`{ getBoundingClientRect, contextElement }`, as Floating UI's `setPositionReference` does)?
2. **A close delay.** Answered by tk `a8db40e`: `closeDelay`. `UserChip` closes its card after 80 ms, so scanning down a flush list of chips doesn't flicker. Does `TooltipGroup`'s instant swap already prevent that, or should `Tooltip` take a close delay?
3. **Focusable text targets.** Still open (tk's list). tk's own span takes focus only with `cell` or `pinnable`, so a tip on plain text (a number, an ⓘ) can't be reached by keyboard. disky makes every target focusable. Should tk's span always have `tabIndex={0}`, or should there be an option?

## How this relates to `treemap-tooltip-transformed-ancestor.md`

tk-tooltip doesn't fix it. That spec is about `@open-athena/treemap`'s own float tip (`packages/treemap/src/Treemap.tsx:1733`): a `position: fixed` div rendered inside the treemap, 14px from the pointer, which a transformed ancestor (a Slidev slide's `scale()`) moves and scales. tk-tooltip has no part in it:
- `site/` never shows that tip: its three treemaps all pass `tipMode="dock"` (`Treemap.tsx:818`, `DiffTreemap.tsx:259`, `RunBucketProgress.tsx:77`). Only the deck uses `float`.
- The treemap is published on npm and keeps its core free of dependencies (see its `renderTip` prop), so it can't take a `github:` dist pin; `treemap-pin-model.md` says the same of pltly.
- tk-tooltip anchors to an element, and the float tip follows the pointer (question 1).

What carries over is the approach. tk-tooltip renders into a `FloatingPortal` under `<body>` and places the tip from the target's `getBoundingClientRect()`, which already includes any ancestor's transform. Its tips would land in the right place in a scaled slide, drawn at the page's scale rather than the slide's. That is the fix the treemap spec asks for, done with React's `createPortal` in the treemap. The treemap's `renderTip` slot (its export and fullscreen buttons) could take tk-tooltip's `Tooltip`, but `site/` doesn't turn those buttons on.

[readme]: https://github.com/hudcostreets/tk/tree/main/js/packages/tk-tooltip
[`tk-multi-select.md`]: ../tk-multi-select.md
[`tk-toggle.md`]: ../tk-toggle.md
