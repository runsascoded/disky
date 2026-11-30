// An agent's tab: an agent checking the site in someone's own browser (Claude in Chrome, which can't set a user agent)
// opens it with `?via=agent`. The tab keeps the mark in `sessionStorage` (other tabs never see it, a reload keeps it),
// the param leaves the address bar, and the tab's same-origin `/api/` requests carry `x-disky-via: agent` and its
// session-log posts `?via=agent` (`sessionLogBoot.ts`; beacons can't carry a header), so the server logs its session
// and posts its activity as the agent's, apart from the person's own (`functions/_lib/activityHook.ts` `viaOf`).
// `?via=` with anything else clears it: a person taking over an agent's tab.

export const VIA_PARAM = 'via'
/** The header, as `functions/_lib/activityHook.ts` `AGENT_HEADER` reads it. */
export const AGENT_HEADER = 'x-disky-via'
const KEY = 'disky-via'

/** Whether the tab is an agent's after this load: `?via=agent` marks it, any other `via` clears it, none keeps what
 *  the tab stored. */
export function agentMark(search: string, stored: string | null): boolean {
  const v = new URLSearchParams(search).get(VIA_PARAM)
  return v === null ? stored === 'agent' : v === 'agent'
}

/** `search` without `via` (null when it has none). */
export function withoutVia(search: string): string | null {
  const q = new URLSearchParams(search)
  if (!q.has(VIA_PARAM)) return null
  q.delete(VIA_PARAM)
  return q.size ? `?${q}` : ''
}

/** `init` with the agent header added, for a same-`origin` `/api/` request; null for any other. */
export function agentInit(input: RequestInfo | URL, init: RequestInit | undefined, origin: string): RequestInit | null {
  const url = new URL(typeof input === 'string' ? input : input instanceof URL ? input.toString() : input.url, origin)
  if (url.origin !== origin || !url.pathname.startsWith('/api/')) return null
  const headers = new Headers(init?.headers ?? (input instanceof Request ? input.headers : undefined))
  headers.set(AGENT_HEADER, 'agent')
  return { ...init, headers }
}

type Win = Pick<Window, 'fetch' | 'location' | 'history' | 'sessionStorage'>

/** Read the tab's mark from the URL (storing or clearing it) and drop `via` from the address bar, before the router
 *  reads it; on an agent's tab, add the header to the page's same-origin `/api/` requests. Returns whether the tab is an
 *  agent's. Storage that throws (a sandboxed frame) leaves only this load marked. */
export function markAgentTab(win: Win): boolean {
  let stored: string | null = null
  try { stored = win.sessionStorage.getItem(KEY) } catch { /* unreadable: unmarked */ }
  const agent = agentMark(win.location.search, stored)
  try {
    if (agent) win.sessionStorage.setItem(KEY, 'agent')
    else win.sessionStorage.removeItem(KEY)
  } catch { /* unwritable: this load only */ }
  const rest = withoutVia(win.location.search)
  if (rest !== null) win.history.replaceState(win.history.state, '', `${win.location.pathname}${rest}${win.location.hash}`)
  if (agent) {
    const origin = win.location.origin
    const inner = win.fetch.bind(win)
    win.fetch = (input, init) => inner(input, agentInit(input, init, origin) ?? init)
  }
  return agent
}
