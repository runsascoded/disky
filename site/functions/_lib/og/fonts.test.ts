/** The card fonts the site serves (`public/_fonts/`, which `fleet/` copies at build) are tk-og's `fonts/`, byte for
 *  byte: `textWidth` measures with tk-og's table, generated from those files, so a font that drifted from it would draw
 *  text wider or narrower than the cards fit it. */
import { describe, expect, it } from 'vitest'
import { FONT_FILES } from './render'

// Node's modules, loaded dynamically: the Functions typecheck has no Node types.
interface Fs { readFile(p: string): Promise<Uint8Array> }
interface NodeModule { createRequire(url: string): { resolve(id: string): string } }
const node = <T>(id: string) => import(/* @vite-ignore */ id as string) as Promise<T>

const sha256 = async (b: Uint8Array) =>
  [...new Uint8Array(await crypto.subtle.digest('SHA-256', b))].map(x => x.toString(16).padStart(2, '0')).join('')

describe('card fonts', () => {
  it.each([...FONT_FILES])("%s is tk-og's", async path => {
    const { readFile } = await node<Fs>('node:fs/promises')
    const { createRequire } = await node<NodeModule>('node:module')
    const tkOg = createRequire(import.meta.url).resolve(`tk-og/fonts/${path.split('/').pop()}`)
    expect(await sha256(await readFile(`public${path}`))).toBe(await sha256(await readFile(tkOg)))
  })
})
