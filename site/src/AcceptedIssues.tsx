// Accepted issues on /scans (specs/accepted-issues.md): an admin's Accept… beside a run's open issue (why, an optional
// ref, and since: prefilled with the contract's default, the start of the issue's current streak), and the store's
// acceptances, open first, each open one with End (admins). Writes go to `POST /api/scan-runs/accepted` and `DELETE
// /api/scan-runs/accepted/<id>`; the runs are then read again past their answer's `max-age` (`reloadScanRuns`), so the
// regraded runs show at once.
import { useEffect, useState } from 'react'
import { type QueryClient, useMutation, useQueryClient } from '@tanstack/react-query'
import { Link } from 'react-router-dom'
import { Tooltip } from './Tooltip'
import { useIsAdmin } from './auth'
import { type Acceptance, defaultSince, issueState, type PhaseIssue, type RunSummary, summaryEntries, utcDay, whoShown } from './scanRunsModel'
import { fmtRunTime, getJson, KNOWN_MARK, type ListResponse, RefLink, scanRunsApi } from './scanRunsUi'
import { type Store, storeUrl } from './stores'

async function send<T>(url: string, method: 'POST' | 'DELETE', body?: unknown): Promise<T> {
  const r = await fetch(url, {
    method, credentials: 'include', ...(body ? { headers: { 'content-type': 'application/json' }, body: JSON.stringify(body) } : {}),
  })
  const data = (await r.json().catch(() => null)) as (T & { error?: string }) | null
  if (!r.ok) throw new Error(data?.error ?? `${r.status} ${r.statusText}`)
  return data as T
}

/** After a write: `store`'s run list, and each of its runs this page has open, read again from the network (their answers
 *  are cached `max-age=15`, so a plain refetch could return the graded-before copy). */
export async function reloadScanRuns(qc: QueryClient, store: Store): Promise<void> {
  const list = await getJson<ListResponse>(scanRunsApi(store), { cache: 'reload' })
  qc.setQueryData(['scan-runs', store.key], list)
  await Promise.all(qc.getQueryCache().findAll({ queryKey: ['scan-run', store.key] }).map(async q => {
    qc.setQueryData(q.queryKey, await getJson(scanRunsApi(store, String(q.queryKey[2])), { cache: 'reload' }))
  }))
}

/** Epoch seconds as a `datetime-local` input's value, in the viewer's zone, to the second. */
export function localInput(ts: number): string {
  const d = new Date(ts * 1000), p = (n: number) => String(n).padStart(2, '0')
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())}T${p(d.getHours())}:${p(d.getMinutes())}:${p(d.getSeconds())}`
}

/** A `datetime-local` value (the viewer's zone) as epoch seconds; null when it isn't one. */
export function fromLocalInput(v: string): number | null {
  const t = new Date(v).getTime()
  return v && Number.isFinite(t) ? Math.floor(t / 1000) : null
}

/** Where `issue` can be accepted from, or null: an open issue (not recovered, passing or already accepted) of a phase
 *  with a current streak (`defaultSince` over the store's runs: its default since) and no open acceptance. */
export function acceptableSince(issue: PhaseIssue, runs: readonly RunSummary[], accepted: readonly Acceptance[]): number | null {
  if (['recovered', 'passing', 'accepted'].includes(issueState(issue))) return null
  if (accepted.some(a => a.phase === issue.phase && a.ended == null)) return null
  return defaultSince(issue.phase, summaryEntries(runs))
}

/** An open issue's Accept…, for an admin (`acceptableSince`). */
export function AcceptButton({ issue, runs, accepted, store }: { issue: PhaseIssue; runs: readonly RunSummary[]; accepted: readonly Acceptance[]; store: Store }) {
  const admin = useIsAdmin()
  const [open, setOpen] = useState(false)
  const since = admin ? acceptableSince(issue, runs, accepted) : null
  if (since == null) return null
  return <>
    <Tooltip content={`Accept ${issue.phase}'s issues as a known gap: runs it covers read ☑️ known, not ⚠️, until the step works again.`}>
      <button type="button" className="sr-accept" onClick={() => setOpen(true)}>Accept…</button>
    </Tooltip>
    {open && <AcceptDialog phase={issue.phase} since={since} store={store} onClose={() => setOpen(false)} />}
  </>
}

function AcceptDialog({ phase, since, store, onClose }: { phase: string; since: number; store: Store; onClose: () => void }) {
  const qc = useQueryClient()
  const [why, setWhy] = useState('')
  const [ref, setRef] = useState('')
  const prefill = localInput(since)
  const [when, setWhen] = useState(prefill)
  const at = when === prefill ? since : fromLocalInput(when)
  const go = useMutation<Acceptance, Error>({
    mutationFn: () => send(storeUrl('/api/scan-runs/accepted', store), 'POST', { phase, why: why.trim(), since: at, ref: ref.trim() || null }),
    onSuccess: async () => { await reloadScanRuns(qc, store); onClose() },
  })
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => { if (e.key === 'Escape' && !go.isPending) onClose() }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [onClose, go.isPending])
  return (
    <div className="token-backdrop" onClick={() => { if (!go.isPending) onClose() }}>
      <div className="token-modal run-scan-modal sr-accept-modal" role="dialog" aria-label={`Accept ${phase} issues`} onClick={e => e.stopPropagation()}>
        <div className="token-head">
          <strong>Accept <code>{phase}</code> issues as known</strong>
          <button type="button" className="token-x" onClick={onClose} disabled={go.isPending} aria-label="Close">✕</button>
        </div>
        <p>Runs started since then grade ☑️ <b>known</b> rather than ⚠️ for this step's issues, once, as a range. The acceptance ends by itself at the first run whose <code>{phase}</code> step works again, so a later failure reads as new.</p>
        <label className="sr-accept-field">Why<textarea value={why} onChange={e => setWhy(e.target.value)} rows={3} maxLength={1000} placeholder="What's known about it, and why it can wait" autoFocus /></label>
        <label className="sr-accept-field">Ref <span className="token-muted">(optional: a spec path or URL)</span><input type="text" value={ref} onChange={e => setRef(e.target.value)} maxLength={500} placeholder="specs/…md" /></label>
        <label className="sr-accept-field">Since<input type="datetime-local" step={1} value={when} onChange={e => setWhen(e.target.value)} /></label>
        <p className="token-muted token-small">Prefilled with the start of the oldest run in the step's current streak of issues ({fmtRunTime(since)}).</p>
        {go.isError && <p className="token-err">{go.error.message}</p>}
        <div className="token-actions">
          <button type="button" className="run-scan-go" disabled={go.isPending || !why.trim() || at == null} onClick={() => go.mutate()}>{go.isPending ? 'Accepting…' : 'Accept'}</button>
          <button type="button" onClick={onClose} disabled={go.isPending}>Cancel</button>
        </div>
      </div>
    </div>
  )
}

/** How an ended acceptance ended: on its own (its phase worked again in `ended_run`) or by hand. */
function Ended({ a, runHref }: { a: Acceptance; runHref: (id: string) => string }) {
  if (a.ended == null) return null
  const who = whoShown(a.ended_by)
  return a.ended_run
    ? <>working again since <Link to={runHref(a.ended_run)}>{fmtRunTime(a.ended)}</Link></>
    : <>ended {utcDay(a.ended)}{who && <> by {who}</>}</>
}

/** The store's acceptances (`/api/scan-runs`' `accepted`): the open ones, each with End for an admin, then the ended
 *  ones folded, each with how it ended. Nothing when there are none. */
export function AcceptedList({ accepted, store, runHref }: { accepted: readonly Acceptance[]; store: Store; runHref: (id: string) => string }) {
  const admin = useIsAdmin()
  if (!accepted.length) return null
  const open = accepted.filter(a => a.ended == null).sort((a, b) => a.since - b.since || a.id - b.id)
  const ended = accepted.filter(a => a.ended != null).sort((a, b) => b.ended! - a.ended! || b.id - a.id)
  return <section className="sr-accepted" aria-label="Accepted issues">
    <h3>Accepted issues</h3>
    {open.length ? <ul>{open.map(a => <li key={a.id}><Row a={a} />{admin && <> <EndButton a={a} store={store} /></>}</li>)}</ul>
      : <p className="dim">None open.</p>}
    {ended.length > 0 && <details><summary>{ended.length} ended</summary>
      <ul>{ended.map(a => <li key={a.id} className="ended"><Row a={a} /> · <Ended a={a} runHref={runHref} /></li>)}</ul>
    </details>}
  </section>
}

function Row({ a }: { a: Acceptance }) {
  const who = whoShown(a.by)
  return <>{a.ended == null && <>{KNOWN_MARK} </>}<b>{a.phase}</b> since {utcDay(a.since)} · {a.why}{a.ref && <> (<RefLink value={a.ref} />)</>}
    <span className="dim"> · accepted{who && <> by {who}</>} {utcDay(a.created)}</span></>
}

function EndButton({ a, store }: { a: Acceptance; store: Store }) {
  const qc = useQueryClient()
  const [sure, setSure] = useState(false)
  const go = useMutation<Acceptance, Error>({
    mutationFn: () => send(storeUrl(`/api/scan-runs/accepted/${a.id}`, store), 'DELETE'),
    onSuccess: () => reloadScanRuns(qc, store),
  })
  if (go.isError) return <span className="token-err">{go.error.message}</span>
  if (!sure) {
    return <Tooltip content={`End this acceptance now: runs that start from now on read ${a.phase}'s issues as open (⚠️) again.`}>
      <button type="button" className="sr-accept" onClick={() => setSure(true)}>End</button>
    </Tooltip>
  }
  return <>
    <button type="button" className="sr-accept sr-accept-end" disabled={go.isPending} onClick={() => go.mutate()}>{go.isPending ? 'Ending…' : 'End it'}</button>
    {' '}<button type="button" className="sr-accept" disabled={go.isPending} onClick={() => setSure(false)}>Keep</button>
  </>
}
