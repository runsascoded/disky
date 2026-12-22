import { useQuery } from '@tanstack/react-query'
import type { FleetDeployment, FleetDoc, FleetResponse, FleetRun } from '../functions/_lib/fleetTypes'
import { type Cron, cronOf, cronWords, type Freshness, freshness, freshWords, STALE, usualWords } from '../functions/_lib/freshness'
import { runOutcome } from '../functions/_lib/runOutcome'
import { runWords } from '../functions/_lib/words'
import { useWhoami } from './App'
import { Charts } from './charts'
import { useNewBuild } from './newBuild'
import { Quotas } from './quotas'
import { Accepted, age, bytes, DAY, Delta, Faces, hours, MARK, RunInfo, runHref, Trigger, usd, when } from './runs'
import { Tip } from './Tip'

class Unauthenticated extends Error {}

/** Runs in a deployment's strip: the Slack post's (`slack.ts` `STRIP_RUNS`). */
const STRIP_RUNS = 10
/** Rows in a deployment's run table; the rest are on its own `/scans`. */
const RUNS_SHOWN = 30

const host = (d: FleetDeployment) => new URL(d.url).host

/** The newest `STRIP_RUNS` runs as marks, newest first (left), as the Slack post's line reads (Ryan, 12-08: "rev-cron l→r
 *  is more intuitive"), each linked to its run page with its summary on hover; padded on the right, so every deployment's
 *  newest mark lines up at the left edge. */
function Strip({ d }: { d: FleetDeployment }) {
  const runs = d.runs.slice(0, STRIP_RUNS)
  return (
    <span className="strip">
      {runs.map(r => (
        <Tip key={r.run_id} content={<RunInfo d={d} r={r} />}>
          <a className="mark" href={runHref(d, r)} aria-label={`${r.scan}: ${runWords(r)}`}>{MARK[runOutcome(r)]}</a>
        </Tip>
      ))}
      {Array.from({ length: STRIP_RUNS - runs.length }, (_, i) => <span key={`pad${i}`} className="mark pad" aria-hidden>·</span>)}
    </span>
  )
}

/** The runs' summed cost over the 7 days to `now`: scheduled and hand-started, and how many runs recorded none. */
function weekCost(runs: FleetRun[], now: number) {
  const week = runs.filter(r => r.started !== null && r.started >= now - 7 * DAY && runOutcome(r) !== 'running')
  const sum = (rs: FleetRun[]) => rs.reduce((s, r) => s + (r.cost_usd ?? 0), 0)
  const priced = week.filter(r => r.cost_usd !== null)
  return {
    total: priced.length ? sum(priced) : null,
    manual: sum(priced.filter(r => r.trigger === 'manual')),
    runs: week.length,
    unpriced: week.length - priced.length,
  }
}

/** The newest run in words, what it took, and, when it didn't finish, the newest scan that did. */
function Newest({ d, fresh, now }: { d: FleetDeployment; fresh: Freshness; now: number }) {
  const r = d.last
  if (!r) return <span className="muted">{d.errors.runs ? 'unreachable' : 'no scans'}</span>
  const o = runOutcome(r)
  const ago = r.started === null ? null : `${age(now - r.started)} ago`
  return (
    <>
      <div className="what">
        {r.trigger && <Tip content={<RunInfo d={d} r={r} />}><span tabIndex={0}><Trigger r={r} /></span></Tip>}
        <a href={runHref(d, r)}>{r.scan}</a>{' '}
        <Tip content={<RunInfo d={d} r={r} />}><span tabIndex={0} className={`words o-${o}`}>{runWords(r)}</span></Tip>
      </div>
      <div className="muted">
        {o === 'running' ? `started ${ago ?? '—'}` : [ago, r.secs !== null && hours(r.secs), r.cost_usd !== null && usd(r.cost_usd)].filter(Boolean).join(' · ')}
      </div>
      {fresh.run?.run_id !== r.run_id && fresh.scan && (
        <div>last finished: {fresh.run
          ? <Tip content={<RunInfo d={d} r={fresh.run} />}><a href={runHref(d, fresh.run)}>{fresh.scan}</a></Tip>
          : fresh.scan}</div>
      )}
    </>
  )
}

/** Each freshness state's class (its colour; the words say it too). */
const FRESH_CLASS: Record<Freshness['state'], string> = { normal: 'o-ok', late: 'o-issues', stale: 'o-failed', unknown: 'muted' }

/** How old the newest finished scan is, whether that's normal for this deployment, and an overdue cron (muted when its
 *  pause is accepted, with why on hover). */
function Fresh({ d, fresh, cron, now, days }: { d: FleetDeployment; fresh: Freshness; cron: Cron | null; now: number; days: number }) {
  const overdue = cronWords(cron, now)
  return (
    <>
      <Tip content={<div className="run-info wrap">
        <div><b>{fresh.scan ?? 'none finished'}</b>{fresh.age !== null ? `, ${age(fresh.age)} old counting from its start` : ''}</div>
        {fresh.usual !== null && <div>{usualWords(fresh.usual)} (its usual gap + a scan’s duration); past that it’s late</div>}
        <div>past {age(STALE)} it’s stale, whatever’s usual</div>
        {cron
          ? <div>last scheduled run {when(cron.last)} UTC{cron.gap !== null ? `, usually every ${age(cron.gap)}` : ''}</div>
          : <div className="muted">no scheduled run on record</div>}
        {cron?.known && <Accepted rows={[cron.known]} />}
      </div>}>
        <span tabIndex={0}>
          <b className={FRESH_CLASS[fresh.state]}>{freshWords(fresh, days) ?? (d.errors.runs ? 'unknown' : '—')}</b>
          {fresh.usual !== null && <span className="muted usual">{usualWords(fresh.usual)}</span>}
        </span>
      </Tip>
      {overdue && (cron?.known
        ? <Tip content={<div className="run-info wrap"><Accepted rows={[cron.known]} /></div>}><div tabIndex={0} className="o-known">{overdue}</div></Tip>
        : <div className="o-issues">{overdue}</div>)}
    </>
  )
}

function SummaryRow({ d, now, days }: { d: FleetDeployment; now: number; days: number }) {
  const r = d.last
  const fresh = freshness(d, now)
  const cost = weekCost(d.runs, now)
  const errors = Object.entries(d.errors)
  const m = d.meta
  return (
    <>
      <tr className="sum">
        <td className="dep">
          <Tip content={<div className="run-info">
            <div><b>{host(d)}</b></div>
            <div>newest scan {d.health?.newest_scan ?? '—'}</div>
            <div>coverage gaps: {d.health ? d.health.gaps : '—'}</div>
          </div>}>
            <a href={d.url}><i className="dot" style={{ background: d.color }} />{d.name}</a>
          </Tip>
        </td>
        <td className="runs"><Strip d={d} /></td>
        <td className="newest"><Newest d={d} fresh={fresh} now={now} /></td>
        <td className="fresh" data-label="scan"><Fresh d={d} fresh={fresh} cron={cronOf(d, now)} now={now} days={days} /></td>
        <td className="num cost" data-label="7d">
          <Tip content={<div className="run-info">
            <div>{cost.runs} run{cost.runs === 1 ? '' : 's'} in the last 7 days{cost.unpriced ? `, ${cost.unpriced} with no cost recorded` : ''}</div>
            {cost.total !== null && <div>scheduled {usd(cost.total - cost.manual)} · by hand {usd(cost.manual)}</div>}
          </div>}>
            <span tabIndex={0}>{usd(cost.total)}</span>
          </Tip>
        </td>
        <td className="num meta" data-label="/meta">
          <Tip content={<div className="run-info">
            <div>/meta store {bytes(m?.now)}</div>
            {m ? <div>1d <Delta now={m.now} then={m.d1} /> · 7d <Delta now={m.now} then={m.d7} /></div> : <div className="muted">{d.errors.meta ?? 'n/a'}</div>}
          </div>}>
            <span tabIndex={0}>{bytes(m?.now)} <Delta now={m?.now} then={m?.d7} /></span>
          </Tip>
        </td>
        <td className="links">
          <a href={`${d.url}/scans`}>scans</a>
          <a href={d.url}>map</a>
          {r?.thread_url && <a href={r.thread_url}>thread</a>}
        </td>
      </tr>
      {errors.length > 0 && (
        <tr className="sum-err"><td colSpan={7}>{d.name}: {errors.map(([k, v]) => `${k} ${v}`).join(' · ')}</td></tr>
      )}
    </>
  )
}

function Summary({ doc }: { doc: FleetDoc }) {
  return (
    <table className="summary">
      <thead>
        <tr>
          <th>deployment</th>
          <th>last {STRIP_RUNS} runs</th>
          <th>newest run</th>
          <th>newest finished scan</th>
          <th className="num">7d cost</th>
          <th className="num">/meta · 7d</th>
          <th />
        </tr>
      </thead>
      <tbody>{doc.deployments.map(d => <SummaryRow key={d.name} d={d} now={doc.now} days={doc.days} />)}</tbody>
    </table>
  )
}

/** A deployment's runs, collapsed: its health and its newest runs, each linked to its run page and its thread. */
function Runs({ d, now, days }: { d: FleetDeployment; now: number; days: number }) {
  const errors = Object.entries(d.errors)
  const fresh = freshness(d, now)
  const cron = cronOf(d, now)
  return (
    <details className="deployment">
      <summary>
        <i className="dot" style={{ background: d.color }} /> <b>{d.name}</b> <span className="host">{host(d)}</span>
        <span className="muted"> {d.runs.length} run{d.runs.length === 1 ? '' : 's'} over {days}d</span>
      </summary>
      <dl>
        <dt>newest finished scan</dt><dd>{fresh.scan ?? '—'} <span className={FRESH_CLASS[fresh.state]}>{freshWords(fresh, days)}</span> <span className="muted">{usualWords(fresh.usual)}</span></dd>
        <dt>last scheduled run</dt><dd>{cron ? <>{when(cron.last)} UTC <span className="muted">{cron.gap !== null ? `usually every ${age(cron.gap)}` : ''}</span> {cron.overdue && (cron.known ? <span className="o-known">paused (known)</span> : <span className="o-issues">overdue</span>)}</> : '—'}</dd>
        <dt>coverage gaps</dt><dd>{d.health ? d.health.gaps : '—'}</dd>
        <dt>/meta size</dt><dd>{bytes(d.meta?.now)} <span className="muted">1d</span> <Delta now={d.meta?.now} then={d.meta?.d1} /> <span className="muted">7d</span> <Delta now={d.meta?.now} then={d.meta?.d7} /></dd>
      </dl>
      {errors.length > 0 && <p className="error">{errors.map(([k, v]) => `${k}: ${v}`).join(' · ')}</p>}
      {d.runs.length > 0 && (
        <div className="scroll">
          <table className="runs-table">
            <thead><tr><th>scan</th><th>status</th><th>started (UTC)</th><th className="num">duration</th><th className="num">cost</th><th>thread</th></tr></thead>
            <tbody>
              {d.runs.slice(0, RUNS_SHOWN).map(r => {
                const o = runOutcome(r)
                return (
                  <tr key={r.run_id}>
                    <td>
                      <Trigger r={r} />
                      <a href={runHref(d, r)}>{r.scan}</a>
                    </td>
                    <td className={`o-${o}`}>{MARK[o]} {runWords(r)}</td>
                    <td>{when(r.started)}</td>
                    <td className="num">{hours(r.secs)}</td>
                    <td className="num">{usd(r.cost_usd)}</td>
                    <td>{r.thread_url ? <a href={r.thread_url}>thread</a> : <span className="muted">—</span>}</td>
                  </tr>
                )
              })}
            </tbody>
          </table>
        </div>
      )}
      <p className="more"><a href={`${d.url}/scans`}>All scans on {host(d)} →</a></p>
    </details>
  )
}

function Wall({ signIn }: { signIn: boolean }) {
  return (
    <main>
      <h1>Fleet</h1>
      <p>Each deployment’s newest scans, its storage quotas and its <code>/meta</code> store’s size, for staff.</p>
      {signIn ? <p><a className="button" href="/auth/oa?next=%2Ffleet">Sign in with OA</a></p> : <p className="error">Sign-in isn’t configured here.</p>}
    </main>
  )
}

export function Fleet() {
  const who = useWhoami()
  const newBuild = useNewBuild()
  const q = useQuery({
    queryKey: ['fleet'],
    queryFn: async (): Promise<FleetResponse> => {
      const r = await fetch('/api/fleet')
      if (r.status === 401) throw new Unauthenticated()
      if (!r.ok) throw new Error(`HTTP ${r.status}`)
      return r.json()
    },
    refetchInterval: 5 * 60_000,
  })
  if (q.error instanceof Unauthenticated) return <Wall signIn={who.data?.signIn ?? false} />
  if (q.error) return <main><h1>Fleet</h1><p className="error">{q.error.message}</p></main>
  if (!q.data) return <main><h1>Fleet</h1><p className="muted">Reading each deployment…</p></main>
  const doc = q.data
  return (
    <Faces.Provider value={doc.faces}>
      <main className="fleet">
        <h1>
          Fleet <span className="muted">read {when(doc.now)} UTC</span>
          {doc.card && <a className="card-link" href={doc.card.dark}>Slack card</a>}
          {newBuild && <button type="button" className="link card-link" onClick={() => location.reload()}>new version of this page: reload</button>}
        </h1>
        <div className="scroll"><Summary doc={doc} /></div>
        <Quotas doc={doc} />
        <Charts doc={doc} />
        <h2 className="runs-head">Runs</h2>
        {doc.deployments.map(d => <Runs key={d.name} d={d} now={doc.now} days={doc.days} />)}
      </main>
    </Faces.Provider>
  )
}
