/** When an open tab reloads into a new deploy: what a build is, when it may, and that it can't loop. */
import { describe, expect, it } from 'vitest'
import { assetsOf, claim, IDLE_S, mayReload, newerBuild, QUIET_S } from './newBuild'

const html = (js: string, css: string) => `<!doctype html><html><head>
  <link rel="icon" href="/favicon.svg">
  <script type="module" crossorigin src="/assets/${js}"></script>
  <link rel="modulepreload" crossorigin href="/assets/react-Xy_1.js">
  <link rel="stylesheet" crossorigin href="/assets/${css}">
</head><body><div id="root"></div></body></html>`

describe('newBuild', () => {
  it('a build is its HTML\'s hashed assets, in whatever order and however the URLs are spelled; a page with none has no build', () => {
    const want = '/assets/fleet-aB1.css /assets/fleet-c_D2.js /assets/react-Xy_1.js'
    expect([
      assetsOf(html('fleet-c_D2.js', 'fleet-aB1.css')),
      assetsOf('<link href="https://disky.test/assets/fleet-aB1.css"><link href="/assets/react-Xy_1.js"><script src="/assets/fleet-c_D2.js"></script>'),
      assetsOf('<script type="module" src="/@vite/client"></script><script type="module" src="/src/main.tsx"></script>'),
    ]).toEqual([want, want, ''])
  })

  it('is new when both are known and differ: never on a dev server, a failed read, or a page without assets (a sign-in wall)', () => {
    expect([newerBuild('a', 'b'), newerBuild('a', 'a'), newerBuild('', 'b'), newerBuild('a', undefined), newerBuild('a', '')]).toEqual(['b', null, null, null, null])
  })

  it('reloads a hidden tab at once, a visible one after 30 s without input, one with a tooltip or run list open after 5 min', () => {
    const at = (hidden: boolean, inUse: boolean) => [0, QUIET_S - 1, QUIET_S, IDLE_S - 1, IDLE_S].map(idle => mayReload({ hidden, inUse, idle }))
    expect([at(true, true), at(false, false), at(false, true)]).toEqual([
      [true, true, true, true, true],
      [false, false, true, true, true],
      [false, false, false, false, true],
    ])
  })

  it('reloads once per build per tab, even when two builds alternate; never when the tab can\'t remember it', () => {
    const kept = new Map<string, string>()
    const store = () => ({ getItem: (k: string) => kept.get(k) ?? null, setItem: (k: string, v: string) => { kept.set(k, v) } })
    expect(['b', 'b', 'c', 'b', 'c', 'd'].map(b => claim(b, store))).toEqual([true, false, true, false, false, true])
    expect(claim('b', () => { throw new Error('storage is off') })).toBe(false)
  })
})
