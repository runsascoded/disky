// An agent's tab (`?via=agent`): the mark kept for the tab, the param dropped from the address bar, the header on the
// page's own `/api/` requests and nowhere else.
import { describe, expect, it } from 'vitest'
import { AGENT_HEADER, agentInit, agentMark, markAgentTab, withoutVia } from './agentTab'

const ORIGIN = 'https://dev.example.test'

it('`?via=agent` marks the tab, any other `via` clears it, none keeps what the tab stored', () => {
  expect([
    agentMark('?via=agent', null),
    agentMark('?d=x&via=agent', 'agent'),
    agentMark('?via=me', 'agent'),
    agentMark('?via=', 'agent'),
    agentMark('', 'agent'),
    agentMark('?d=x', null),
    agentMark('', 'junk'),
  ]).toEqual([true, true, false, false, true, false, false])
  expect([withoutVia('?via=agent'), withoutVia('?d=x&via=agent&p=1'), withoutVia('?d=x'), withoutVia('')]).toEqual(['', '?d=x&p=1', null, null])
})

it("the header goes on the page's same-origin `/api/` requests, whatever their form, and nowhere else", () => {
  const sent = (input: RequestInfo | URL, init?: RequestInit) => {
    const i = agentInit(input, init, ORIGIN)
    return i ? Object.fromEntries(new Headers(i.headers)) : null
  }
  expect([
    sent('/api/subtree?path=a'),
    sent(`${ORIGIN}/api/series`, { headers: { accept: 'application/json' } }),
    sent(new URL(`${ORIGIN}/api/me`)),
    sent(new Request(`${ORIGIN}/api/actions`, { method: 'POST', headers: { 'content-type': 'application/json' } })),
    sent('/assets/index.js'),
    sent('https://other.example.test/api/subtree'),
  ]).toEqual([
    { [AGENT_HEADER]: 'agent' },
    { accept: 'application/json', [AGENT_HEADER]: 'agent' },
    { [AGENT_HEADER]: 'agent' },
    { 'content-type': 'application/json', [AGENT_HEADER]: 'agent' },
    null,
    null,
  ])
})

describe('markAgentTab', () => {
  /** A tab at `href` whose `sessionStorage` holds `stored`: what it stores, the address bar's rewrites, and each
   *  request's URL with the header it carried. */
  function tab(href: string, stored: Record<string, string> = {}) {
    const u = new URL(href)
    const store = new Map(Object.entries(stored))
    const replaced: string[] = []
    const sent: [string, string | null][] = []
    const fetch = async (input: RequestInfo | URL, init?: RequestInit) => {
      sent.push([String(input), new Headers(init?.headers).get(AGENT_HEADER)])
      return new Response('')
    }
    const win = {
      location: { search: u.search, pathname: u.pathname, hash: u.hash, origin: u.origin },
      history: { state: null, replaceState: (_s: unknown, _t: string, to: string) => { replaced.push(to) } },
      sessionStorage: {
        getItem: (k: string) => store.get(k) ?? null,
        setItem: (k: string, v: string) => { store.set(k, v) },
        removeItem: (k: string) => { store.delete(k) },
      },
      fetch,
    }
    return { win: win as never as Parameters<typeof markAgentTab>[0], store, replaced, sent, fetch }
  }

  it('marks and keeps the tab, drops the param, and sends the header', async () => {
    const t = tab(`${ORIGIN}/open-athena?d=x&via=agent#time`)
    const agent = markAgentTab(t.win)
    await t.win.fetch('/api/subtree?path=open-athena')
    await t.win.fetch('/assets/index.js')
    expect([agent, Object.fromEntries(t.store), t.replaced, t.sent]).toEqual([
      true, { 'disky-via': 'agent' }, ['/open-athena?d=x#time'], [['/api/subtree?path=open-athena', 'agent'], ['/assets/index.js', null]],
    ])
  })

  it('a reload stays marked; `?via=me` unmarks it; an unmarked tab is left as it was', () => {
    const reload = tab(`${ORIGIN}/`, { 'disky-via': 'agent' })
    const taken = tab(`${ORIGIN}/?via=me`, { 'disky-via': 'agent' })
    const person = tab(`${ORIGIN}/users?o=bob`)
    expect([
      [markAgentTab(reload.win), reload.replaced, reload.win.fetch === reload.fetch],
      [markAgentTab(taken.win), Object.fromEntries(taken.store), taken.replaced, taken.win.fetch === taken.fetch],
      [markAgentTab(person.win), Object.fromEntries(person.store), person.replaced, person.win.fetch === person.fetch],
    ]).toEqual([
      [true, [], false],
      [false, {}, ['/'], true],
      [false, {}, [], true],
    ])
  })
})
