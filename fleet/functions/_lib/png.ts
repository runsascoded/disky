/** A card's SVG → PNG (tk-og through `@disk-tree/pages-kit/og/render`, as `site/`'s cards), with the Inter faces the
 *  build copies to `FONT_FILES` (`vite.config.ts`). */
import RESVG from '@resvg/resvg-wasm/index_bg.wasm'
import { assetFonts } from 'tk-og'
import { ensureWasm, svgToPng } from '@disk-tree/pages-kit/og/render'
import { ZOOM } from './card.js'
import type { Env } from './env.js'

/** The card fonts, fetched from the app's own assets once per isolate (again after a failure; a font missing from the
 *  build, served as the SPA's `index.html`, counts as missing). */
export function fonts(env: Env, origin: string): Promise<Uint8Array[]> {
  return assetFonts(path => env.ASSETS.fetch(new Request(origin + path)))
}

/** `svg` as a PNG at `zoom` (default the fleet card's `ZOOM`). */
export async function renderPng(env: Env, origin: string, svg: string, zoom = ZOOM): Promise<Uint8Array> {
  await ensureWasm(RESVG)
  return svgToPng(svg, await fonts(env, origin), zoom)
}
