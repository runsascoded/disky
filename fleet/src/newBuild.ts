/**
 * An open tab picks up a new deploy by itself. The page refetches its data for as long as it's open, so without this a
 * tab left open runs last week's code over today's data.
 *
 * The build's identity is the set of hashed assets its HTML names (Vite's `/assets/<name>-<hash>.*`): the page asks for
 * its own HTML again every few minutes and compares. So there is no build id to stamp, what is compared is exactly what a
 * reload would load, and a deploy that leaves the page's code as it was reloads nobody.
 *
 * The reload waits for the tab to be hidden, or left alone (`mayReload`), and happens once per new build per tab
 * (`claim`): if the reloaded page is still the old one, it stays, with the link that says so.
 */
import { useQuery } from '@tanstack/react-query'
import { useEffect } from 'react'

const CHECK_MS = 5 * 60_000
/** How long (s) a visible tab must go without input before it reloads: briefly when nothing on it is in use, longer
 *  while a tooltip or a run list is open (someone may be reading it). */
export const QUIET_S = 30
export const IDLE_S = 300

/** The hashed assets an HTML document names, sorted: its build. Empty for a page that names none (Vite's dev server). */
export const assetsOf = (html: string): string =>
  [...new Set([...html.matchAll(/\b(?:src|href)="[^"]*?(\/assets\/[^"?#]+)/g)].map(m => m[1]))].sort().join(' ')

/** The build being served when it isn't `mine`, else null; also null when either can't be told. */
export const newerBuild = (mine: string, served: string | undefined): string | null =>
  mine && served && served !== mine ? served : null

export interface TabState {
  hidden: boolean
  /** A tooltip or a run list is open. */
  inUse: boolean
  /** Seconds since the last input. */
  idle: number
}
export const mayReload = (t: TabState): boolean => t.hidden || t.idle >= (t.inUse ? IDLE_S : QUIET_S)

const RELOADED_KEY = 'fleet-reloaded-for'
/** Whether this tab may reload for `build`: true once per build (those it has are kept in `store`, the tab's
 *  `sessionStorage`), so neither a reload that still meets the old page nor two edges serving different builds can loop;
 *  never without a store to remember it in. */
export function claim(build: string, store: () => Pick<Storage, 'getItem' | 'setItem'>): boolean {
  try {
    const s = store()
    const had = (s.getItem(RELOADED_KEY) ?? '').split('\n').filter(Boolean)
    if (had.includes(build)) return false
    s.setItem(RELOADED_KEY, [...had, build].join('\n'))
    return true
  } catch {
    return false
  }
}

/** This tab's build, read before anything renders. */
const MINE = typeof document === 'undefined' ? '' : assetsOf(document.head.innerHTML)

let lastInput = Date.now()
if (typeof window !== 'undefined') {
  for (const e of ['pointermove', 'pointerdown', 'wheel', 'scroll', 'keydown', 'touchstart']) {
    window.addEventListener(e, () => { lastInput = Date.now() }, { capture: true, passive: true })
  }
}

const tab = (): TabState => ({
  hidden: document.hidden,
  inUse: document.querySelector('.tk-tip, details[open]') !== null,
  idle: (Date.now() - lastInput) / 1000,
})

/** Watch for a new build, and reload into it when the tab can spare it. True while one is waiting. */
export function useNewBuild(): boolean {
  const { data } = useQuery({
    queryKey: ['build'],
    queryFn: async () => {
      const r = await fetch(location.pathname, { cache: 'no-store', headers: { accept: 'text/html' } })
      if (!r.ok) throw new Error(`HTTP ${r.status}`)
      return assetsOf(await r.text())
    },
    enabled: MINE !== '',
    refetchInterval: CHECK_MS,
    // a hidden tab is the best one to reload
    refetchIntervalInBackground: true,
  })
  const next = newerBuild(MINE, data)
  useEffect(() => {
    if (!next) return
    const go = () => { if (mayReload(tab()) && claim(next, () => sessionStorage)) location.reload() }
    go()
    const timer = setInterval(go, 5_000)
    document.addEventListener('visibilitychange', go)
    return () => { clearInterval(timer); document.removeEventListener('visibilitychange', go) }
  }, [next])
  return next !== null
}
