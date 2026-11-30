// A sender's badged face (a staged-deletion post's, an activity post's): which badge each verb carries, the SVG drawn, and the PNG
// published as a public avatar (rendered by the vendored resvg, as on Workers), or the plain face when it can't be made.
import { afterEach, describe, expect, it, vi } from 'vitest'
import { badgedAvatarUrl, badgedSvg, badgeOf, resetBadgedAvatars } from './badgedAvatar'
import { identiconPng, readAvatar } from './publicAvatar'
import { sqliteD1 } from './testD1'

const ORIGIN = 'https://site.example.org'
const FACE = 'https://img/ann.png'

afterEach(() => { vi.unstubAllGlobals(); resetBadgedAvatars() })

it('each verb carries its badge; a dispatch that isn\'t real is a dry run; other verbs none', () => {
  expect(['staged', 'added', 'dispatched', 'finished', 'failed', 'unstaged', 'rejected', 'undone', 'noted'].map(v => badgeOf(v, 'real')))
    .toEqual(['staged', 'staged', 'dispatched', 'finished', 'failed', 'undone', 'undone', 'undone', null])
  expect([badgeOf('dispatched', 'dry'), badgeOf('dispatched'), badgeOf('dispatched', null)]).toEqual(['dry', 'dispatched', 'dispatched'])
})

describe('badgedSvg', () => {
  /** The layout every badge shares: the face cropped round in the upper left, cut away around the corner disc. */
  const face = (href: string) =>
    '<defs><clipPath id="face"><circle cx="41" cy="41" r="41"/></clipPath>' +
    '<mask id="cut"><rect width="100" height="100" fill="#fff"/><circle cx="73" cy="73" r="31" fill="#000"/></mask></defs>' +
    `<g mask="url(#cut)"><image href="${href}" width="82" height="82" preserveAspectRatio="xMidYMid slice" clip-path="url(#face)"/></g>`
  const STROKE = 'fill="none" stroke="#fff" stroke-width="2.9" stroke-linecap="round" stroke-linejoin="round"'
  const glyph = (d: string, attrs: string) => `<g transform="translate(55.5 55.5) scale(1.4583333333333333)"><path d="${d}" ${attrs}/></g>`

  it('the face round, a disc in the corner in the badge\'s color, its glyph (white) on it', () => {
    expect(badgedSvg('data:image/png;base64,AA', 'finished')).toBe(
      '<svg xmlns="http://www.w3.org/2000/svg" width="256" height="256" viewBox="0 0 100 100">' + face('data:image/png;base64,AA') +
      `<circle cx="73" cy="73" r="27" fill="#2e9e62"/>${glyph('M5 12.5l4.5 4.5L19 7', STROKE)}</svg>`,
    )
  })
  it('a filled glyph, at another size', () => {
    expect(badgedSvg('data:image/png;base64,AA', 'dispatched', 128)).toBe(
      '<svg xmlns="http://www.w3.org/2000/svg" width="128" height="128" viewBox="0 0 100 100">' + face('data:image/png;base64,AA') +
      `<circle cx="73" cy="73" r="27" fill="#ec6a1f"/>${glyph('M13.5 2.5L5.5 13.5h6l-1 8 8-11h-6z', 'fill="#fff" stroke="none"')}</svg>`,
    )
  })
  it('activity: a person\'s activity post, an eye on blue; agent: one from an agent\'s tab, a robot on orange', () => {
    expect(['activity', 'agent'].map(b => badgedSvg('data:image/png;base64,AA', b as 'activity' | 'agent'))).toEqual([
      '<svg xmlns="http://www.w3.org/2000/svg" width="256" height="256" viewBox="0 0 100 100">' + face('data:image/png;base64,AA') +
      `<circle cx="73" cy="73" r="27" fill="#2f7fd6"/>${glyph('M2 12s3.6-6.5 10-6.5S22 12 22 12s-3.6 6.5-10 6.5S2 12 2 12zM12 9.25a2.75 2.75 0 1 0 0 5.5 2.75 2.75 0 1 0 0-5.5z', STROKE)}</svg>`,
      '<svg xmlns="http://www.w3.org/2000/svg" width="256" height="256" viewBox="0 0 100 100">' + face('data:image/png;base64,AA') +
      `<circle cx="73" cy="73" r="27" fill="#c2410c"/>${glyph('M7 9h10a3 3 0 0 1 3 3v4a3 3 0 0 1-3 3H7a3 3 0 0 1-3-3v-4a3 3 0 0 1 3-3zM12 4.5V9M9.5 13.5v1.5M14.5 13.5v1.5', STROKE)}</svg>`,
    ])
  })
})

describe('D1', () => {
  /** A fetch that serves `bytes` at the face's URL (and counts the gets), 404 elsewhere. */
  function serve(bytes: Uint8Array | null) {
    const gets: string[] = []
    vi.stubGlobal('fetch', vi.fn(async (input: string) => {
      gets.push(input)
      return input === FACE && bytes ? new Response(bytes, { headers: { 'content-type': 'image/png' } }) : new Response('', { status: 404 })
    }))
    return gets
  }
  /** A PNG's width and height (its IHDR). */
  const size = (png: Uint8Array) => { const v = new DataView(png.buffer, png.byteOffset); return [v.getUint32(16), v.getUint32(20)] }

  it('renders the badged face once, publishes it at /a/<sha256>.png, and reuses it', async () => {
    const { db } = await sqliteD1()
    const gets = serve(identiconPng(new Uint8Array([1, 2, 3, 4]), 96))
    const who = { email: 'ann@example.org', image: FACE }
    const url = await badgedAvatarUrl({}, db, ORIGIN, who, 'staged')
    const again = await badgedAvatarUrl({}, db, ORIGIN, who, 'staged')
    const m = /^https:\/\/site\.example\.org(\/a\/[0-9a-f]{64}\.png)$/.exec(url ?? '')
    const stored = m ? await readAvatar(db, m[1]) : null
    expect([!!m, again, gets, stored?.type, stored ? size(stored.bytes) : null]).toEqual([true, url, [FACE], 'image/png', [256, 256]])
  })

  it('no photo: the actor\'s identicon is badged when there is a SESSION_SECRET; without one, or on http, nothing', async () => {
    const { db } = await sqliteD1()
    const gets = serve(null)
    const who = { email: 'kai@example.org', image: null }
    const [withSecret, noSecret, http] = await Promise.all([
      badgedAvatarUrl({ SESSION_SECRET: 's' }, db, ORIGIN, who, 'failed'),
      badgedAvatarUrl({}, db, ORIGIN, { ...who, email: 'bo@example.org' }, 'failed'),
      badgedAvatarUrl({ SESSION_SECRET: 's' }, db, 'http://localhost:3253', who, 'failed'),
    ])
    expect([/\/a\/[0-9a-f]{64}\.png$/.test(withSecret ?? ''), noSecret, http, gets]).toEqual([true, null, null, []])
  })

  it('a face that won\'t load or decode leaves the plain face (null), never a throw', async () => {
    const { db } = await sqliteD1()
    const log = vi.spyOn(console, 'log').mockImplementation(() => {})
    serve(null)
    const missing = await badgedAvatarUrl({}, db, ORIGIN, { email: 'ann@example.org', image: FACE }, 'staged')
    serve(new TextEncoder().encode('{"ok":true}'))
    const notImage = await badgedAvatarUrl({}, db, ORIGIN, { email: 'ann@example.org', image: FACE }, 'staged')
    log.mockRestore()
    expect([missing, notImage]).toEqual([null, null])
  })
})
