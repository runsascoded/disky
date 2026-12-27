# Card drawing on `tk-og`

**Status: done** (tk dist `274915c`). See "As built" below.

## Context

`packages/pages-kit/src/og/` is where path's and crashes' card code began; each copied it and drifted. The generic parts are now [`tk-og`][tk-og] (tk `33f7b45`, dist `274915c`), so a fix lands once for all three:

- `textWidth`, `clip`, `esc`, `r1` and `charWidth`. The widths cover every character Inter has (2,849), generated from the font files tk-og ships. A character Inter lacks gets `.notdef`'s width, the box resvg draws.
- `text` (`halo`, `rotate`), `rect`, `line`, `polyline` and `circle`.
- `niceTicks` and `spread`.
- `ensureWasm`, `FONT_FILES` and `svgToPng(svg, fonts, zoom)`: the same API as pages-kit's `render.ts`.
- `assetFonts`, the per-isolate fonts loader, and `serveCard`, the plain card route (colo cache per version, static fallback).

disky's cards, `frame.ts`, `deployCard.ts`, `sign.ts`, `runOutcome.ts`, `fmtB` and `fmtSI` stay in pages-kit.

## Requirements

1. **Pin** `"tk-og": "https://github.com/hudcostreets/tk#274915c&path:/js/packages/tk-og"` where pages-kit's og code resolves it: pages-kit's `package.json`, plus `site/` and `fleet/` if their bundles need it listed. Edit `package.json` and run `pnpm install` rather than `pnpm add <url>`: in hbt, `pnpm add` re-resolved about 20 unrelated packages. Move the other tk pins (tk-toggle's, tk-tooltip's, tk-multi-select's at `7792415`) to `274915c` in the same commit, so the repo has one tk SHA; nothing in them changed incompatibly. `@resvg/resvg-wasm` stays a direct dependency (tk-og has it as a peer).
2. **`interMetrics.ts`:** delete it. `interWidth(text, px, weight)` is `textWidth(text, px, weight)`, with the arguments in the same order; re-export it under the old name from pages-kit's `og/text`, or rename the callers (`site/functions/_lib/og/interMetrics.ts`, `digestCard.ts`).
3. **`text.ts`:** `esc`, `niceTicks` and `spread` come from tk-og; `fmtB` and `fmtSI` stay.
   - **`niceTicks(lo, hi, n)` becomes `niceTicks(lo, hi, { n })`:** four calls, in `digestCard.ts` (lines 175, 250, 396) and `fleet/functions/_lib/card.ts` (145). `digestCard.test.ts`'s expectations hold as written; tk ran them.
   - **An empty range differs:** for `hi <= lo` pages-kit's returned `[]`, and tk-og's returns ticks over `[lo, lo + 1]`. Check whether `digestCard.ts:175` (`niceTicks(lo, hi)`) can see a flat series, and guard it there if `[]` was relied on.
   - **Otherwise** tk compared the two on 165,000 random ranges: identical on every range wider than 0.001. On finer ranges pages-kit's rounded ticks to 6 decimals (`0.000087` for `0.0000875`, sometimes repeating a tick), and tk-og rounds to the step.
   - `spread` is the same algorithm.
4. **`render.ts`:** tk-og's `ensureWasm`, `FONT_FILES` and `svgToPng`. Delete it, or reduce it to a re-export so `site/` and `fleet/` imports don't change.
5. **Fonts loaders:** `fleet/functions/_lib/png.ts`'s `fonts` can be `assetFonts(path => env.ASSETS.fetch(new Request(origin + path)))`. It also treats a missing font served as the SPA's `index.html` (200 `text/html`) as missing. `site/functions/_lib/og/serve.ts`'s `fonts` can be too, unless its `Memo` (`reqOf(env)`) does something tk-og's per-isolate promise doesn't.
6. **Don't adopt `serveCard`:** site's `/og/<kind>.png` has tiers, signed image URLs and per-run cache ages, and fleet's has signed views, `private, no-store` and 404s for an unknown view. `serveCard` is the plain pattern path and crashes use.
7. **Fonts files:** `site/public/_fonts/Inter-{400,600}.ttf` (which `fleet/vite.config.ts` also copies) are byte-identical to tk-og's `fonts/` (md5 `a32ace5d…` and `84cf795e…`). Keep them, and add a unit test comparing their bytes with tk-og's, so the widths and the served fonts can't drift apart: `fileURLToPath(import.meta.resolve('tk-og/fonts/Inter-400.ttf'))`. Alternatively point `fleet/vite.config.ts`'s `FONT_DIR` at tk-og's `fonts/`. That leaves `site/` with its own copy, though, so the test is still needed.
8. **After repinning,** run `rm -rf node_modules/.vite` in `site/` and `fleet/` and restart their dev servers. Vite keeps its old pre-bundle of a dependency it already has, and njt's dev server kept serving the previous tk build until the folder was removed.

## What can change

- **Widths:** the characters pages-kit's table had (ASCII and `…−→·±Δ⊕`) measure the same, apart from its rounding to a thousandth of an em; tk checked all 102. Others (`×`, `≈`, `←`, accented letters, …) were the average lowercase width and are now measured, so a `clip` or a fitted label with them can come out different.
- **SVG bytes:** `esc` from tk-og also escapes `'` as `&#39;`. If disky uses tk-og's `text`, it leaves out `text-anchor="start"`, and without a `fill` it takes the `<svg>`'s.

## Acceptance Criteria

- pages-kit's `og/` has no width table and no resvg setup of its own; `interMetrics.ts` is gone.
- The site suite and fleet's pass, with the new font-bytes test.
- The digest, deploy, scans and fleet cards look the same before and after, compared on a few URLs (`wrangler pages dev` or the r2 demo).

## As built

- **Pins:** all four tk packages at dist `274915c` (tk `33f7b45`), one SHA: `tk-og` in pages-kit's, site's and fleet's `package.json` (fleet imports `assetFonts` itself; site resolves `tk-og/fonts/*` in its font test), plus tk-toggle, tk-tooltip and tk-multi-select. The lock changes only by those pins and `tk-og`'s entries (`pnpm install` re-resolved pyrmts' dist pin to a newer sha, which was put back by hand).
- **Widths:** pages-kit's `interMetrics.ts` is gone, and so is site's `functions/_lib/og/interMetrics.ts`, a re-export nothing imported. The callers use `textWidth` under its own name (no `interWidth` alias); pages-kit's `og/text` re-exports `esc`, `niceTicks`, `spread` and `textWidth` from tk-og and keeps `fmtB` / `fmtSI`.
- **`niceTicks`:** five calls passed `n`, not four: `digestCard.ts` 250 and 396, `fleet/functions/_lib/card.ts` 145, and two in `fleet/src/charts.tsx` (131, 253). The empty range can't reach any call: `digestCard.ts:175`'s range comes from `yRange`, whose span falls back to 1, so `lo < hi`; fleet's calls take `max(…) * k || 1` or return early on 0. No guard added.
- **`render.ts`:** a re-export of tk-og's `ensureWasm`, `FONT_FILES` and `svgToPng`, so `site/`, `fleet/` and their scripts keep `@disk-tree/pages-kit/og/render`.
- **Fonts loaders:** fleet's `png.ts` is `assetFonts`. Site's keeps its `Memo`: a request joins another's pending fetch through `inFlight` / `Req`, which evicts it if the owning request dies, and a fetch started ahead of the gate lands only when the gate passes. tk-og's isolate-wide promise does neither. Site's fonts are in `public/`, so the SPA-fallback case doesn't arise there.
- **Font bytes:** `site/functions/_lib/og/fonts.test.ts` compares each `FONT_FILES` file's SHA-256 with `tk-og/fonts/<name>`, resolved through tk-og's exports map.
- **Looks the same:** every difference is a coordinate moved by 0.1 px, from the old table's rounding to a thousandth of an em; no fitted label is clipped or wrapped differently.
  - Fleet's goldens: two x's in each of the three (117.1 → 117.2, 126.1 → 126.2), regenerated.
  - The site og tests' 23 sample PNGs, before (1be270dcd) and after: 20 byte-identical; 3 digest cards differ in one label each (≤ 44 antialiased pixels).
  - The deploy cards (`fleet/scripts/deploy-cards.mjs` over saved reads of the four deployments, 19 outputs): cw's identical; gcs's, hf's and r2's legend keys moved 0.1 px.
- **Cost:** fleet's client measures its charts' labels with `textWidth`, so tk-og's full table (2,849 characters per weight) now ships to the browser: fleet's main chunk went from 375.6 to 402.7 KB (gzip 123.1 → 131.6 KB, +8.5 KB). Site's client doesn't import it.
- **Same repin, toggles:** `--tk-tg-on-border` (dist `51c62ca`) replaces disky's `--pill-on-border` workaround; the computed borders are unchanged. Dist `274915c` puts a tk tooltip's `aria-describedby` on the option's radio. disky's `ExplainTip` did the same wrong thing on its own `Explain` wrapper, so `Explain` now takes `describe="child"`, which `ExplainTip` uses (`site/src/Toggle.test.ts`).

[tk-og]: https://github.com/hudcostreets/tk/tree/main/js/packages/tk-og
