/** SVG → PNG with resvg-wasm: tk-og's `ensureWasm`, `FONT_FILES` and `svgToPng`, re-exported so `site/` and `fleet/`
 *  keep one import path. A Worker can't compile wasm from bytes at runtime, so the Function imports the wasm as a
 *  build-time module (`site/`: its vendored `vendor/resvg.wasm`; `fleet/`: `@resvg/resvg-wasm/index_bg.wasm`, the same
 *  bytes) and passes it to `ensureWasm`; Node (tests) passes the raw bytes. Fonts are TTF buffers (no system fonts on
 *  the edge): each app serves them at `FONT_FILES` (`site/` from `public/_fonts/`, `fleet/` the same files copied at
 *  build), byte-identical to tk-og's `fonts/`, which `textWidth`'s widths come from (site's `og/fonts.test.ts`). */
export { ensureWasm, FONT_FILES, svgToPng } from 'tk-og'
