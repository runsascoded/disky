// /scans and /scans/<run id> (specs/done/scan-runs-ui.md): what each scan job did —
// when it ran, its phases, what it wrote and how that compares to the
// previous scan — from the D1 rows `dt-cloud scan-run record | backfill`
// writes, and the stores' maintenance jobs (compactions, merges: `dt_cloud.maint_runs`)
// in the same table. DIY SVG: a duration strip over all runs, a phase bar per row,
// and a phase timeline per run.
import { useCallback, useEffect, useMemo, useRef, useState, type CSSProperties, type PointerEvent as ReactPointerEvent, type ReactNode } from 'react'
import { useQuery } from '@tanstack/react-query'
import { Link, Navigate, useLocation, useNavigate, useParams } from 'react-router-dom'
import { stringParam, useUrlState } from 'use-prms'
import { useActions } from 'use-kbd'
import { TS_PAD, XOverview } from '@disk-tree/react'
import { SiteNav } from './SiteNav'
import { useDocTitle } from './title'
import { SiteKbd } from './SiteKbd'
import { AnchorTooltip, pointAt } from 'tk-tooltip'
import { Tooltip } from './Tooltip'
import { Explain } from './Help'
import { RunScanButton } from './RunScan'
import { CancelScanButton } from './CancelScan'
import { AcceptButton, AcceptedList } from './AcceptedIssues'
import { axisTicks, includeRunKind, inSpan, runFilterKinds, runKindLabel, runKindMatches, type RunSpan, runKindParam, runSpanParam, runStatusParam } from './runChart'
import { fmtBytesPrecise, fmtN, type Meta } from './types'
import { readThrough } from './readLens'
import { useUnits } from './units'
import { useIsAdmin, useStores } from './auth'
import { HistoryAdmin, useHistoryConfigured } from './HistoryAdmin'
import { retentionLabel, retentionRunSelectable, retentionScans, retentionSpanScans, toggleRetentionScan, type RetentionPlan, type RetentionScan, type RetentionSource } from './scanRetention'
import { DEFAULT_STORE, type Store } from './stores'
import { upkeepAnchor } from './healthModel'
import { ScansUpkeepStrip } from './UpkeepStrip'
import { useStore } from './store'
import { useMinSlug } from './scan'
import {
  batchHref, isLost, isMaintenance, isScanProducer, liveness, logsHref, maintStore, mapHref, metaHref, type OutputDelta, phaseOrder, processingSecs, type PhaseSpan, type RunSummary, type ScanRun,
  type ScanRunPhase, type PhaseIssue, type PhaseRecovery, BEHIND, DEFERRED, issueLeaves, issueState, issueWhat, jobTarget, overlappingFailures, phaseFill, phaseOutcome, runOutcome, runOutcomeLine, runTasks,
  type RunTask, STATUS_FILTERS, statusMatches, taskLogsHref, compactSpans, coveredSecs, phaseFamilies, phaseMatches, phaseOf,
} from './scanRunsModel'
import { agoLong, colorer, fmtDur, fmtRunTime, getJson, IssueStanding, type JobLinks, type Links, PhaseBar, QUIET_TIP, ReasonText, runDay, RunWhen, scanRunsApi, scansHref, scansStore, Status, useScanRuns } from './scanRunsUi'
import { brushRole, dagNodes, processOf, type DagNode, type Hl, type RunDagRow } from './runDag'
import { DEFAULT_SIZES, pageParam, Pager, usePaged } from './Pager'
import { durationAxis, durationSegments } from './durationAxis'
import { useWidth } from './useWidth'
import { XRangeControls } from './XRangeControls'
import { autoScans, brushDomain, fitToWindow, fmtXr, inXDomain, parseXr, resolveXDomain, spanDomain, type XDomain } from './xDomain'
import { scanTime } from './scanSlug'
import { StickyTable } from './stickyHead'
import { costStages, type CostStage, type RunCostReport } from './runCost'
import './scans.scss'

type DetailResponse = Links & {
  run: ScanRun; secs: number | null; failed_at: string | null; phases: ScanRunPhase[]; spans: PhaseSpan[]
  outputs: OutputDelta[]; downstream: ScanRun[]; siblings: ScanRun[]; prev_scan: string | null; next_scan: string | null
  phase_issues: PhaseIssue[]; recoveries: PhaseRecovery[]; dag?: RunDagRow | null
  /** The run's compute report by job (the `run-cost` step's), or null where none was written. */
  cost?: RunCostReport | null
}

const useScanRun = (id: string, store: Store) => useQuery<DetailResponse, Error>({
  queryKey: ['scan-run', store.key, id], queryFn: () => getJson(scanRunsApi(store, id)),
  refetchInterval: q => (q.state.data?.run.status === 'running' || q.state.data?.phase_issues?.some(i => !i.recovery) ? 30_000 : false), staleTime: 15_000,
})

function ScanAccessInput({ scan, store }: { scan: string; store: Store }) {
  const q = useQuery<Meta, Error>({
    queryKey: ['meta', store.key, scan], queryFn: () => getJson(`${store.base}/${scan}/meta.json`), staleTime: Infinity,
  })
  const through = q.data && readThrough(q.data.access)
  return <p className="sub">Access-log input: {q.isLoading ? 'loading…' : q.error ? 'metadata unavailable' : through
    ? <Tooltip content="The newest access timestamp observed in this scan’s input. It does not establish complete log delivery through that hour. Subsequent ingests do not rewrite this scan’s read data."><span>newest observed access {through.label}</span></Tooltip>
    : 'not recorded in this scan'}{' · '}<Link to={`${scansHref(store)}?k=access-ingest`}>hourly ingest runs</Link></p>
}

/** The store this page shows (the route's: `/scans` the primary's, `<store path>/scans` a secondary's) and its run links. */
function useScansStore(): { store: Store; scanHref: (id?: string) => string } {
  const store = useStore()
  return { store, scanHref: (id?: string) => scansHref(store, id) }
}

/** The primary's `/scans` routes: a link from before secondary stores had their own (`/scans?store=meta`) lands on
 *  that store's page (`/meta/scans`); else the page. */
export function ScansRoute({ run }: { run?: boolean }) {
  const { search } = useLocation()
  const id = useParams()['*']
  const params = new URLSearchParams(search)
  const legacy = params.has('store') ? scansStore(search) : null
  if (legacy && legacy !== DEFAULT_STORE) return <Navigate to={scansHref(legacy, run ? id : undefined)} replace />
  const job = run ? null : params.get('job')
  if (job) return <JobRun job={job} region={params.get('region')} />
  return run ? <ScanRunPage /> : <ScansPage />
}

/** `/scans?job=<name>[&region=<region>]` (`dt_cloud.scan_runs.job_scans_url`: a Slack alert's link to the job holding a
 *  store's lease): once the list loads, the run that job recorded (`jobTarget`), else its Batch console page. */
function JobRun({ job, region }: { job: string; region: string | null }) {
  const { store, scanHref } = useScansStore()
  const q = useScanRuns(store)
  useDocTitle(job, 'Scans')
  const to = q.data ? jobTarget(job, region, q.data.runs.map(s => s.run), q.data.project) : null
  const away = to && 'href' in to ? to.href : null
  useEffect(() => { if (away) window.location.replace(away) }, [away])
  if (to && 'run' in to) return <Navigate to={scanHref(to.run)} replace />
  return <main className="staged-page scans-page">
    <SiteNav />
    <p className="sr-crumbs"><Link to={scanHref()}>Scan runs</Link></p>
    {q.isLoading ? <p>Finding the run of job <code>{job}</code>…</p>
      : q.error ? <p className="err">{q.error.message}</p>
        : away ? <p>No run of job <code>{job}</code> is on record here: opening <a href={away}>its Batch job</a>…</p>
          : <p>No run of job <code>{job}</code> is on record here{region ? ', and this deployment names no GCP project to find its Batch job in' : ', and the link names no region to find its Batch job in'}.</p>}
  </main>
}

function useBytes(alwaysSuffix = false) {
  const { units, suffixB } = useUnits()
  return {
    bytes: (b: number | null | undefined) => (b == null ? '—' : fmtBytesPrecise(b, units, alwaysSuffix || suffixB)),
    delta: (b: number | null | undefined) => (b == null ? '—' : b === 0 ? '±0' : `${b > 0 ? '+' : '−'}${fmtBytesPrecise(Math.abs(b), units, alwaysSuffix || suffixB)}`),
  }
}

/** A tip for SVG marks (the HTML `Tooltip` wraps its reference in a span,
 * which SVG can't hold): marks set it on pointer move, at the pointer, and the chart renders `el`. The point is kept
 * from the chart's wrapper, so the tip stays with the mark as the page scrolls. */
function useSvgTip() {
  const [tip, setTip] = useState<{ x: number; y: number; within: Element; content: ReactNode } | null>(null)
  const on = (content: ReactNode) => ({
    onPointerMove: (e: ReactPointerEvent<SVGElement>) => {
      const within = (e.currentTarget.ownerSVGElement ?? e.currentTarget).parentElement!
      const box = within.getBoundingClientRect()
      setTip({ x: e.clientX - box.left, y: e.clientY - box.top, within, content })
    },
    onPointerLeave: () => setTip(null),
  })
  const el = tip && <AnchorTooltip title={tip.content} anchor={pointAt(tip.x, tip.y - 6, tip.within)} placement="top" />
  return { on, el }
}

const usd = (x: number | null | undefined) => (x == null ? '—' : `$${x < 10 ? x.toFixed(2) : Math.round(x).toLocaleString('en-US')}`)

const deltaClass = (d: number | null | undefined) => (d == null || d === 0 ? 'dim' : d > 0 ? 'grew' : 'shrank')

/** A clause closed with a full stop (unless it ends in one), and as a sentence of its own: its first letter capitalized too. */
const stop = (s: string): string => (!s || /[.!?]$/.test(s) ? s : `${s}.`)
const sentence = (s: string): string => stop(s && `${s[0].toUpperCase()}${s.slice(1)}`)

/** Brushing between the strip's bars and the table's rows: the hovered run, kept `LINGER_MS` past the pointer leaving
 * its mark (the gaps between bars don't flash every other bar back on). */
function useHoverRun() {
  const [id, setId] = useState<string | null>(null)
  const timer = useRef<number | undefined>(undefined)
  const cancel = () => { window.clearTimeout(timer.current); timer.current = undefined }
  useEffect(() => cancel, [])
  return {
    id,
    enter: (run: string) => { cancel(); setId(run) },
    leave: () => { cancel(); timer.current = window.setTimeout(() => { timer.current = undefined; setId(null) }, LINGER_MS) },
  }
}
type HoverRun = ReturnType<typeof useHoverRun>

/** A table row's brushing handlers: a mouse or pen brushes it on entering and lets go on leaving; a touch brushes it
 *  only on a tap (`pointerup`; a drag to scroll ends in `pointercancel` instead, so scrolling past rows brushes none,
 *  where entering would light each row a finger lands on) and keeps it until another row's tap. */
function rowBrush(on: () => void, off: () => void) {
  return {
    onPointerEnter: (e: ReactPointerEvent) => { if (e.pointerType !== 'touch') on() },
    onPointerLeave: (e: ReactPointerEvent) => { if (e.pointerType !== 'touch') off() },
    onPointerUp: (e: ReactPointerEvent) => { if (e.pointerType === 'touch') on() },
  }
}

/** The legend item isolating its phases on the chart and the table's bars: the hovered one, else the pinned one
 *  (clicked; a second click unpins). `key`: a phase, or a family (`phaseFamily`) for all its members. */
interface Isolation { key: string | null; pinned: string | null; hover: (key: string | null) => void; pin: (key: string) => void }
function useIsolation(): Isolation {
  const [hovered, setHovered] = useState<string | null>(null)
  const [pinned, setPinned] = useState<string | null>(null)
  return { key: hovered ?? pinned, pinned, hover: setHovered, pin: key => setPinned(p => (p === key ? null : key)) }
}

/** Below this many px a press is a click (opens the run), not a drag. */
const DRAG_PX = 4

interface RetentionBrush {
  scans: ReadonlyMap<string, RetentionScan>
  selected: ReadonlySet<string>
  hoverScan: string | null
  manual: boolean
  ready: boolean
  toggle: (scan: string) => void
  hover: (scan: string | null) => void
}

/** Duration per run over time, stacked by phase; a failed run in the danger ink. Dragging across it picks a window
 * (`win`; the runs outside it dim); hovering a bar brushes its table row (`hover`). */
interface DurationProps {
  runs: RunSummary[]; color: (p: string) => string; onPick: (id: string) => void
  win: RunSpan | null; onWin: (w: RunSpan | null) => void; hover: HoverRun
  retention?: RetentionBrush
  /** A legend item hovered or pinned: its phases' spans (every lane's) stay lit, the rest dim. */
  isolate?: ((phase: string) => boolean) | null
}

// Match the minute precision of the shared range URL, including retries of the same capture.
const runX = (ts: number) => Math.floor(ts / 60) * 60
const rangeId = (x: number) => new Date(x).toISOString().slice(0, 16).replace(':', '')

function DurationStrip({ runs, color, onPick, win, onWin, hover, retention, range, autoBreak, isolate }: DurationProps & {
  range: readonly [number, number] | null; autoBreak: boolean
}) {
  const [ref, W] = useWidth<HTMLDivElement>()
  const [drag, setDrag] = useState<[number, number] | null>(null)
  const dragged = useRef(false)
  const pts = runs.filter(r => r.secs != null && r.run.started_ts != null && inXDomain(range, runX(r.run.started_ts) * 1000))
  if (!pts.length) return <p className="dim">No runs in this range.</p>
  const now = Math.floor(Date.now() / 1000)
  const H = W < 500 ? 180 : 220, L = TS_PAD.left, R = TS_PAD.right, T = 8, B = 20
  const t0 = Math.min(...pts.map(p => runX(p.run.started_ts!))), t1 = Math.max(...pts.map(p => runX(p.run.started_ts!)))
  const span = Math.max(3600, t1 - t0)
  const { ticks, top, cut } = durationAxis(pts.map(p => p.secs! / 3600), autoBreak, pts.flatMap(p => p.spans.flatMap(s => [s.start / 3600, s.end / 3600])))
  const gap = cut ? 16 : 0
  const visible = top - (cut ? cut[1] - cut[0] : 0)
  const unit = (H - T - B - gap) / visible
  const x = (t: number) => L + ((t - t0) / span) * (W - L - R)
  const y = (h: number) => H - B - (h - (cut && h >= cut[1] ? cut[1] - cut[0] : 0)) * unit - (cut && h >= cut[1] ? gap : 0)
  const gapY = cut ? y(cut[0]) - gap / 2 : 0
  const bw = Math.max(1.5, Math.min(14, ((W - L - R) / pts.length) * 0.7))
  // Runs aren't evenly spaced (a daily cadence, then 6-hourly, plus hand submits), so each bar narrows to fit between
  // its neighbors, and its hover target runs from the midpoint with the one before to the midpoint with the one after:
  // fixed-width targets overlapped where runs are dense, and the later-drawn bar took its neighbor's edge.
  const byX = [...pts].sort((a, b) => a.run.started_ts! - b.run.started_ts!), xs = byX.map(p => x(runX(p.run.started_ts!)))
  const cols = new Map(byX.map((p, i) => {
    const c = xs[i]
    const prev = i > 0 ? xs[i - 1] : -Infinity, next = i < xs.length - 1 ? xs[i + 1] : Infinity
    const w = Math.max(1.5, Math.min(bw, 0.8 * Math.min(c - prev, next - c)))
    const lo = Math.max(c - bw / 2 - 2, (prev + c) / 2), hi = Math.min(c + bw / 2 + 2, (c + next) / 2)
    return [p.run.run_id, { cx: c - w / 2, w, lo, hi }]
  }))
  const days = [...new Set(pts.map(p => runDay(p.run.started_ts!)))]
  const labelEvery = Math.max(1, Math.ceil(days.length / Math.max(2, Math.floor(W / 90))))
  const px = (e: { clientX: number }, svg: SVGSVGElement) => Math.min(W - R, Math.max(L, e.clientX - svg.getBoundingClientRect().left))
  // a window's ends are whole minutes, as `?w=` holds them
  const ts = (v: number) => Math.floor((t0 + ((v - L) / (W - L - R)) * span) / 60) * 60
  // Pointer events, so a finger drags like a mouse (`touch-action: pan-y` leaves vertical swipes to the page). The
  // release commits wherever it lands; a press that never moved `DRAG_PX` falls through to the bar's click.
  const onDown = (e: ReactPointerEvent<SVGSVGElement>) => {
    if (e.button !== 0) return
    const svg = e.currentTarget, a = px(e, svg)
    dragged.current = false
    const move = (ev: PointerEvent) => {
      const b = px(ev, svg)
      if (!dragged.current && Math.abs(b - a) < DRAG_PX) return
      dragged.current = true
      setDrag([a, b])
    }
    const up = (ev: PointerEvent) => {
      off()
      setDrag(null)
      if (!dragged.current) return
      const b = px(ev, svg)
      onWin([ts(Math.min(a, b)), ts(Math.max(a, b))])
      // the click this release fires (on a bar it ended over) is the drag's, not a pick
      window.setTimeout(() => { dragged.current = false })
    }
    const cancel = () => { off(); setDrag(null); dragged.current = false }
    const off = () => { window.removeEventListener('pointermove', move); window.removeEventListener('pointerup', up); window.removeEventListener('pointercancel', cancel) }
    window.addEventListener('pointermove', move)
    window.addEventListener('pointerup', up)
    window.addEventListener('pointercancel', cancel)
  }
  const band = drag ? [Math.min(...drag), Math.max(...drag)] : win ? [x(win[0]), x(win[1])] : null
  return (
    <div className="sr-svgwrap" ref={ref}>
      <svg className={`sr-strip${drag ? ' dragging' : ''}`} width={W} height={H} viewBox={`0 0 ${W} ${H}`} role="group" aria-label={`Run duration over time, by phase; drag to pick a window${cut ? `; y-axis break omits ${cut[0]} to ${cut[1]} hours` : ''}`}
        onPointerDown={onDown} style={{ touchAction: 'pan-y', userSelect: 'none' }}>
        {band && band[1] >= L && band[0] <= W - R && <rect className="sr-band" x={Math.max(L, band[0])} y={T} width={Math.max(1, Math.min(W - R, band[1]) - Math.max(L, band[0]))} height={H - T - B} />}
        {ticks.map(h => <g key={h}><line className="grid" x1={L} x2={W - R} y1={y(h)} y2={y(h)} /><text className="tick sr-y-tick" x={L - 6} y={y(h) + 4} textAnchor="end">{h}h</text></g>)}
        {days.filter((_, i) => i % labelEvery === 0).map(d => {
          const t = Date.parse(`${d}T00:00:00`) / 1000
          return <text key={d} className="tick" x={Math.min(W - R - 16, Math.max(L + 16, x(t)))} y={H - 6} textAnchor="middle">{d.slice(5)}</text>
        })}
        {pts.map(p => {
          const { cx, w: bw, lo, hi } = cols.get(p.run.run_id)!
          const failed = p.run.status === 'failed', lost = isLost(p.run, now)
          const main = compactSpans(p.spans)
          const lit = isolate ? p.spans.filter(s => isolate(s.phase)) : []
          const id = p.run.run_id
          const out = !drag && !inSpan(win, p.run.started_ts)
          const decision = retention && p.run.kind === 'scan' && !p.run.parent ? retention.scans.get(p.run.scan) : undefined
          const selected = !!decision && !!retention?.selected.has(p.run.scan)
          const brushed = hover.id === id || (!!decision && retention?.hoverScan === p.run.scan)
          const selecting = !!retention?.manual && !!decision
          const selectable = !!retention?.ready && retentionRunSelectable(p.run, retention.scans)
          const pick = () => {
            if (dragged.current) return
            if (selecting) { if (selectable) retention!.toggle(p.run.scan) }
            else onPick(id)
          }
          const marked = selected || decision?.proposal === 'remove'
          const top = Math.max(T + 5, y(p.secs! / 3600) - 4)
          return (
            <g key={id} className={`sr-col${failed ? ' failed' : ''}${lost ? ' lost' : ''}${brushed ? ' brushed' : hover.id || retention?.hoverScan || out ? ' dimmed' : ''}${selected ? ' retention-selected' : ''}${decision?.proposal ? ` retention-${decision.proposal}` : ''}${decision?.protected ? ' retention-protected' : ''}`}
              onClick={pick} role={selecting ? 'checkbox' : 'link'} tabIndex={0}
              aria-checked={selecting ? selected : undefined} aria-disabled={selecting && !selectable ? true : undefined}
              aria-label={`${p.run.scan} ${p.run.kind} run${decision ? ` · ${retentionLabel(decision, selected)}` : ''}`}
              onKeyDown={e => { if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); pick() } }}
              onFocus={() => { hover.enter(id); if (decision) retention?.hover(p.run.scan) }}
              onBlur={() => { hover.leave(); retention?.hover(null) }}
              onPointerMove={() => { if (!drag) { hover.enter(id); if (decision) retention?.hover(p.run.scan) } }}
              onPointerLeave={() => { hover.leave(); retention?.hover(null) }}>
              <rect className="sr-col-hit" x={lo} y={T} width={Math.max(0, hi - lo)} height={H - T - B} />
              {durationSegments(0, p.secs! / 3600, cut).map(([a, b], i) => <rect key={`total-${i}`} className="sr-col-total" x={cx} y={y(b)} width={bw} height={Math.max(1, y(a) - y(b))} />)}
              {!failed && main.flatMap((s, j) => durationSegments(s.start / 3600, s.end / 3600, cut).map(([a, b], i) => (
                <rect key={`${s.phase}-${j}-${i}`} className={isolate ? 'sr-iso-dim' : undefined} x={cx} y={y(b)} width={bw} height={Math.max(0.5, y(a) - y(b))} style={{ fill: phaseFill(s, color) }} />
              )))}
              {lit.flatMap((s, j) => durationSegments(s.start / 3600, s.end / 3600, cut).map(([a, b], i) => (
                <rect key={`lit-${s.phase}-${j}-${i}`} x={cx} y={y(b)} width={bw} height={Math.max(0.5, y(a) - y(b))} style={{ fill: phaseFill(s, color) }} />
              )))}
              {!failed && overlappingFailures(p.spans).flatMap(s => durationSegments(s.start / 3600, s.end / 3600, cut).map(([a, b], i) => <rect key={`failed-${s.phase}-${i}`} x={cx + bw * 0.6} y={y(b)} width={Math.max(1, bw * 0.4)} height={Math.max(0.5, y(a) - y(b))} style={{ fill: 'var(--danger)' }} />))}
              {cut && p.secs! / 3600 >= cut[1] && <path className="sr-break-mark" d={`M${cx - 1},${gapY + 5} l${bw + 2},-4 M${cx - 1},${gapY - 1} l${bw + 2},-4`} />}
              {decision?.proposal === 'retain' && <rect className="sr-retention-outline" x={cx - 1} y={y(p.secs! / 3600) - 1} width={bw + 2} height={Math.max(2, y(0) - y(p.secs! / 3600) + 2)} />}
              {marked && <path className="sr-retention-cross" d={`M${cx + bw / 2 - 3},${top - 3}l6,6m0,-6l-6,6`} />}
              {selected && <rect className="sr-retention-selection" x={cx - 1.5} y={H - B - 3} width={bw + 3} height={3} />}
            </g>
          )
        })}
        <line className="axis" x1={L} x2={W - R} y1={y(0)} y2={y(0)} />
        {cut && <path className="sr-break-mark" d={`M${L - 4},${gapY + 5} l8,-4 M${L - 4},${gapY - 1} l8,-4`} />}
      </svg>
      {cut && <p className="sr-cut-note">Y-axis break: {cut[0]}–{cut[1]}h omitted. Bar heights use the same scale on both sides.</p>}
    </div>
  )
}

/** The homepage's range controls and overview over the run chart; zoom never changes the row-selection window. */
export function ScanDurationChart(props: DurationProps) {
  const [xr, setXr] = useUrlState('xr', stringParam())
  const [yb, setYb] = useUrlState('yb', stringParam())
  const domain = parseXr(xr)
  const setDomain = (d: XDomain) => setXr(fmtXr(d))
  const points = props.runs.filter(r => r.run.started_ts != null && r.secs != null).map(r => ({ x: runX(r.run.started_ts!) * 1000, y: r.secs! }))
  const xs = [...new Set(points.map(p => p.x))]
  const window = props.win ? [props.win[0] * 1000, props.win[1] * 1000] as const : undefined
  // the default range: the newest runs the plot's width holds, keeping the selected runs in view
  const [headRef, headW] = useWidth<HTMLDivElement>()
  const range = resolveXDomain(domain, xs, scanTime, { n: autoScans(headW - TS_PAD.left - TS_PAD.right), win: window })
  const fit = window ? { onClick: () => setDomain(spanDomain(fitToWindow(window, xs), rangeId)), label: 'zoom to selected runs', description: 'Zoom to the selected runs, with one run of context on each side' } : undefined
  return <>
    <div className="sr-chart-head" ref={headRef}>
      <h3>End-to-end duration by run</h3>
      <XRangeControls domain={domain} set={setDomain} fit={fit} shown={{ n: range ? xs.filter(x => x >= range[0] && x <= range[1]).length : xs.length, of: xs.length, unit: 'runs' }} />
      <span className="gran" role="group" aria-label="Y-axis scale">
        <span className="lbl">y-axis</span>
        <Tooltip content="Collapse a large empty interval automatically, with a visible axis break. Run ends and phase transitions stay visible."><button type="button" aria-pressed={yb !== '0'} className={yb !== '0' ? 'on' : ''} onClick={() => setYb(undefined)}>auto break</button></Tooltip>
        <Tooltip content="Show the full linear scale, including empty ranges."><button type="button" aria-pressed={yb === '0'} className={yb === '0' ? 'on' : ''} onClick={() => setYb('0')}>full</button></Tooltip>
      </span>
    </div>
    <p className="dim">Includes capture and queue wait. The table shows processing time separately when the queue timing is recorded.</p>
    <DurationStrip {...props} range={range} autoBreak={yb !== '0'} />
    {xs.length > 2 && <Explain className="overview-help" text="Every run: drag this strip to zoom the chart; double-click to show all dates. Dragging the chart above selects table rows.">
      <XOverview points={points} domain={range} window={window} label="Scan runs: drag to zoom, double-click for all dates"
        onDomain={(a, b) => { const d = brushDomain(a, b, xs, rangeId); if (d) setDomain(d) }} onReset={() => setDomain({ kind: 'all' })} />
    </Explain>}
  </>
}

/** The phase legend, and the hovered run's readout (a bar's or a table row's): each phase's time in it, beside its
 * swatch (the phases it didn't run fade), with the run's summary on the line above. The grid's cells are fixed, so a
 * hover never reflows the page. */
function Legend({ order, color, run, iso, filter }: { order: string[]; color: (p: string) => string; run?: RunSummary; iso: Isolation; filter: string }) {
  const [open, setOpen] = useState<ReadonlySet<string>>(new Set())
  if (!order.length) return null
  const spans = (run?.spans ?? []).filter(s => phaseMatches(filter, s.phase))
  // a legend key's time in the run: its phases' wall time (a family's parallel members counted once)
  const time = (key: string): { secs: number; beside: boolean; failed: boolean } | undefined => {
    const of = spans.filter(s => phaseOf(key, s.phase))
    return of.length ? { secs: coveredSecs(of), beside: of.some(s => s.lane !== 0), failed: of.some(s => s.status === 'failed') } : undefined
  }
  // the run's time no phase a compact bar draws accounts for
  const other = run?.secs == null ? null : run.secs - compactSpans(spans).reduce((t, s) => t + s.end - s.start, 0)
  const where = run?.failed_at ? ` · failed ${run.failed_at.startsWith('after') ? run.failed_at : `in ${run.failed_at}`}` : ''
  // a cell's fill: its phase's share of the run's duration
  const fill = (fill: string, secs: number | null | undefined) =>
    run?.secs && secs ? { '--fill': fill, '--pct': `${Math.min(100, (100 * secs) / run.secs).toFixed(1)}%` } as CSSProperties : undefined
  const cell = (key: string, sw: ReactNode, label: ReactNode, dur: ReactNode, cls = '', style?: CSSProperties) =>
    <span key={key} className={cls || undefined} style={style}>{sw}<span className="lbl">{label}</span><span className="dur">{dur}</span></span>
  // A phase or family item: hovering isolates it on the chart and the table's bars, a click pins it (again: unpins).
  const item = (key: string, label: ReactNode, sw: ReactNode, extra = '') => {
    const e = time(key)
    const on = iso.key === key
    return <span key={key} role="button" tabIndex={0} aria-pressed={iso.pinned === key}
      className={[run ? (e ? (e.failed ? 'failed' : '') : 'absent') : '', 'sr-iso-item', on && 'isolated', iso.pinned === key && 'pinned', extra].filter(Boolean).join(' ') || undefined}
      style={fill(color(key), e?.secs)}
      onPointerEnter={() => iso.hover(key)} onPointerLeave={() => iso.hover(null)} onFocus={() => iso.hover(key)} onBlur={() => iso.hover(null)}
      onClick={() => iso.pin(key)} onKeyDown={ev => { if (ev.key === 'Enter' || ev.key === ' ') { ev.preventDefault(); iso.pin(key) } }}>
      {sw}<span className="lbl">{label}</span><span className="dur">{e && <>{e.beside && '∥ '}{fmtDur(e.secs)}</>}</span>
    </span>
  }
  const toggle = (f: string) => setOpen(o => { const n = new Set(o); if (n.has(f)) n.delete(f); else n.add(f); return n })
  return <div className={`sr-phases${run ? ' readout' : ''}`}>
    <div className="sr-phases-head">{run
      ? <><b>{fmtRunTime(run.run.started_ts!)}</b> · {run.run.kind} · {runOutcomeLine(run.run, run.phase_issues)}{run.secs != null && <> · {fmtDur(run.secs)}</>}{where}{spans.some(s => s.lane !== 0) && <span className="dim"> · ∥ beside the main sequence</span>}</>
      : <span className="dim">Hover a bar or a row for its phases; hover a phase to isolate it, click to pin.</span>}</div>
    <div className="sr-phases-grid">
      {phaseFamilies(order).flatMap(({ family, members }) => members.length === 1 && members[0] === family
        ? [item(family, family, <i className="sw" style={{ background: color(family) }} />)]
        : [
          item(family, <>{family} <button type="button" className="sr-fam-toggle" aria-expanded={open.has(family)} aria-label={`${open.has(family) ? 'Collapse' : 'Expand'} ${family}'s ${members.length} phases`}
            onClick={ev => { ev.stopPropagation(); toggle(family) }}>{open.has(family) ? '▾' : '▸'} {members.length}</button></>,
            <i className="sw sw-fam" style={{ background: `linear-gradient(to right, ${members.map(m => color(m)).join(', ')})` }} />),
          ...(open.has(family) ? members.map(m => item(m, m, <i className="sw" style={{ background: color(m) }} />, 'sr-fam-member')) : []),
        ])}
      {cell('other', <i className="sw" style={{ background: 'var(--other)' }} />, 'unrecorded work (not necessarily idle)', other != null && other >= 1 && fmtDur(other), run && !(other != null && other >= 1) ? 'absent' : '', fill('var(--other)', other))}
      {cell('failed', <i className="sw failed" />, 'failed', null, run && run.run.status !== 'failed' ? 'absent' : '')}
    </div>
  </div>
}

function Links({ run, links }: { run: ScanRun; links: Links }) {
  return <>
    {links.project && run.job_name && run.region && <a href={batchHref(links.project, run.region, run.job_name)} target="_blank" rel="noreferrer">Batch ↗</a>}
    {links.project && <> · <a href={logsHref(links.project, run)} target="_blank" rel="noreferrer">logs ↗</a></>}
  </>
}

export function ScansPage() {
  const { store, scanHref } = useScansStore()
  const { hash } = useLocation()
  const q = useScanRuns(store)
  const admin = useIsAdmin(), canRetention = useHistoryConfigured(admin && store.key === DEFAULT_STORE.key)
  const [retentionOpen, setRetentionOpen] = useState(hash === '#history')
  const [reviewedPlan, setReviewedPlan] = useState<RetentionPlan | null>(null)
  const [jobsTarget, setJobsTarget] = useState<HTMLDivElement | null>(null)
  const [sourceRoster, setSourceRoster] = useState<RetentionSource | null>(null)
  const [manualScans, setManualScans] = useState<string[]>([])
  const [selectionMode, setSelectionMode] = useState(false)
  const [hoverScan, setHoverScan] = useState<string | null>(null)
  const onSourceChange = useCallback((scans: string[], pins: string[]) => {
    const next = { scans: [...new Set(scans)].sort(), pinned: [...new Set(pins)].sort() }
    setSourceRoster(previous => previous && previous.scans.length === next.scans.length && previous.pinned.length === next.pinned.length
      && previous.scans.every((scan, i) => scan === next.scans[i]) && previous.pinned.every((scan, i) => scan === next.pinned[i]) ? previous : next)
  }, [])
  const onPlanChange = useCallback((plan: RetentionPlan | null) => {
    setReviewedPlan(plan)
    if (plan) window.requestAnimationFrame(() => document.getElementById('sr-retention-chart')?.scrollIntoView({ block: 'nearest' }))
  }, [])
  const slug = useMinSlug(store)
  const nav = useNavigate()
  const { bytes, delta } = useBytes(true)
  // The view's state is the URL's (defaults absent), so a filtered list can be linked and survives a reload. A filter
  // or a window is a history entry (Back undoes it, to the page it was picked on) and starts on the first page;
  // turning a page is not one.
  const [kind, setKindP] = useUrlState('k', runKindParam, true)
  const [status, setStatusP] = useUrlState('st', runStatusParam, true)
  const [span, setSpanP] = useUrlState('w', runSpanParam, true)
  const [page, setPage] = useUrlState('pg', pageParam)
  // `?ph=`: only the phases matching it drawn and listed (`phaseMatches`); typing replaces the entry.
  const [phaseFilter, setPhaseFilter] = useUrlState('ph', stringParam())
  const iso = useIsolation()
  const isolate = useMemo(() => (iso.key ? (p: string) => phaseOf(iso.key!, p) : null), [iso.key])
  const first = useCallback(<T,>(set: (v: T) => void) => (v: T) => { set(v); if (page) setPage(0) }, [page, setPage])
  const setKind = first(setKindP), setStatus = first(setStatusP)
  const setSpan = useMemo(() => first(setSpanP), [first, setSpanP])
  const hover = useHoverRun()
  const stores = useStores()
  useEffect(() => {
    if (!span) return
    const onKey = (e: KeyboardEvent) => { if (e.key === 'Escape') setSpan(null) }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [span, setSpan])
  useDocTitle('Scans')
  const runs = q.data?.runs ?? []
  const retentionOn = canRetention && retentionOpen
  const retentionReady = sourceRoster !== null || reviewedPlan !== null
  const retention = useMemo(() => retentionScans(runs, retentionOn ? reviewedPlan : null, sourceRoster), [runs, retentionOn, reviewedPlan, sourceRoster])
  const selectedScans = useMemo(() => new Set(manualScans), [manualScans])
  const activeScan = retentionOn ? hoverScan ?? runs.find(r => r.run.run_id === hover.id)?.run.scan ?? null : null
  const toggleScan = (scan: string) => { if (retentionReady) setManualScans(ids => toggleRetentionScan(ids, scan, retention)) }
  const closeRetention = () => { setRetentionOpen(false); setSelectionMode(false); setHoverScan(null); setReviewedPlan(null); setManualScans([]) }
  useEffect(() => { if (canRetention && hash === '#history') setRetentionOpen(true) }, [canRetention, hash])
  useEffect(() => {
    if (!retentionOpen || hash !== '#history') return
    const frame = window.requestAnimationFrame(() => document.getElementById('history')?.scrollIntoView({ block: 'start' }))
    return () => window.cancelAnimationFrame(frame)
  }, [retentionOpen, hash])
  useEffect(() => {
    if (!retentionOn || !retentionReady) return
    setManualScans(ids => {
      const next = ids.filter(scan => { const state = retention.get(scan); return state?.available && !state.protected })
      return next.length === ids.length ? ids : next
    })
  }, [retention, retentionOn, retentionReady])
  const now = Math.floor(Date.now() / 1000)
  const order = useMemo(() => phaseOrder(runs.flatMap(r => r.spans.map((s, i) => ({ phase: s.phase, seq: i })))), [runs])
  const color = colorer(order)
  // where a busy skip's holder links (`ReasonText`): its recorded run among these, else its Batch job
  const jobs = useMemo((): JobLinks => ({ runs: runs.map(s => s.run), project: q.data?.project ?? null }), [runs, q.data?.project])
  // the runs' kinds, and the URL's own when no run has it (a stale link shows what it filters by)
  const kinds = [...new Set([...runs.map(r => r.run.kind), ...runFilterKinds(kind)])].sort()
  useActions({
    'runs:all-types': { label: 'Show all job types', group: 'Job types', keywords: ['scans', 'AL', 'access logs', 'filter'], handler: () => setKind('') },
    'runs:upkeep': { label: 'Show only upkeep (folds and carries)', group: 'Job types', keywords: ['filter', 'compact', 'merge', 'race', 'maintenance', 'upkeep'], handler: () => setKind('upkeep') },
    ...Object.fromEntries(kinds.flatMap(k => [
      [`runs:only:${k}`, { label: `Show only ${runKindLabel(k)}`, group: 'Job types', keywords: ['filter', k], handler: () => setKind(k) }],
      [`runs:include:${k}`, { label: `Include ${runKindLabel(k)}`, group: 'Job types', keywords: ['show', 'filter', k], handler: () => setKind(includeRunKind(kind, k, true)) }],
      [`runs:exclude:${k}`, { label: `Exclude ${runKindLabel(k)}`, group: 'Job types', keywords: ['hide', 'filter', k], handler: () => setKind(includeRunKind(kind, k, false)) }],
    ])),
  })
  const filtered = runs.filter(r => runKindMatches(kind, r.run.kind) && statusMatches(status, runOutcome(r.run, r.phase_issues)))
    .map(r => (phaseFilter ? { ...r, spans: r.spans.filter(s => phaseMatches(phaseFilter, s.phase)) } : r))
  const visiblePhases = new Set(filtered.flatMap(r => r.spans.map(s => s.phase)))
  const shown = filtered.filter(r => inSpan(span, r.run.started_ts))
  const spanScans = retentionReady ? retentionSpanScans(filtered, span, retention) : []
  const availableCount = [...retention.values()].filter(s => s.available).length
  const protectedCount = [...retention.values()].filter(s => s.protected).length
  const paged = usePaged(shown, DEFAULT_SIZES, [page, setPage])
  return (
    <main className="staged-page scans-page">
      <SiteNav />
      <div className="staged-head sr-head">
        <h1>Scan runs</h1>
        <RunScanButton block={q.data?.dispatch} runs={runs} queryKey={['scan-runs', store.key]} />
      </div>
      <p className="sub">Scans, access-log ingests and maintenance jobs: timing, status and compute estimates. Output size measures the generated scan files (listings, indexes, snapshots); its change compares those files with earlier scans. The stores they append to are on <Link to="/health">Health</Link>.</p>
      {store.key === DEFAULT_STORE.key && <ScansUpkeepStrip />}
      {canRetention && <div className="sr-retention-toggle"><button type="button" aria-expanded={retentionOpen} aria-controls="history" onClick={() => retentionOpen ? closeRetention() : setRetentionOpen(true)}>{retentionOpen ? 'Close retention controls' : 'Manage retained scans'}</button><span className="dim">{retentionOpen ? 'Review a proposal or choose scans on the existing chart and table.' : 'Preview policies and build new history versions.'}</span></div>}
      {retentionOn && <HistoryAdmin onPlanChange={onPlanChange} manualScans={manualScans} onManualScansChange={setManualScans}
        spanScans={spanScans} onHoverScan={setHoverScan} onSelectionModeChange={setSelectionMode} onSourceChange={onSourceChange} jobsTarget={jobsTarget} />}
      {q.isLoading ? <p>Loading runs…</p> : q.error ? <p className="err">{q.error.message}</p> : !q.data?.configured ? (
        <p className="dim">Scan runs aren't recorded on this deployment yet (its D1 has no <code>scan_runs</code> table: migration <code>scan_runs</code>, then <code>dt-cloud scan-run backfill</code>).</p>
      ) : (<>
        <AcceptedList accepted={q.data.accepted ?? []} store={store} runHref={scanHref} />
        <div className="run-filters">
          <fieldset className="sr-type-filters"><legend>Job types</legend>
            <button type="button" className="sr-all-types" disabled={!kind} onClick={() => setKind('')}>All</button>
            <Tooltip content="The stores' upkeep jobs: compactions (folds), their races, and merges (carries)."><button type="button" className="sr-all-types" disabled={kind === 'upkeep'} onClick={() => setKind('upkeep')}>Upkeep</button></Tooltip>
            {kinds.map(k => <span key={k} className={`sr-type-filter ${kindClass(k)}${runKindMatches(kind, k) ? '' : ' excluded'}`}>
              <label><input type="checkbox" checked={runKindMatches(kind, k)} onChange={e => setKind(includeRunKind(kind, k, e.target.checked))} />{runKindLabel(k)} <span className="dim">{runs.filter(r => r.run.kind === k).length}</span></label>
              <Tooltip content={`Show only ${runKindLabel(k)}`}><button type="button" aria-label={`Show only ${runKindLabel(k)}`} onClick={() => setKind(k)}>only</button></Tooltip>
            </span>)}
          </fieldset>
          <select aria-label="Filter by status" value={status} onChange={e => setStatus(e.target.value)}><option value="">all statuses</option>{STATUS_FILTERS.map(f => <option key={f.key} value={f.key}>{f.label}</option>)}</select>
          <Tooltip content="Draw and list only the phases whose name (or family: list, import) contains this text."><input type="search" className="sr-phase-filter" aria-label="Filter phases" placeholder="phases…" value={phaseFilter ?? ''} onChange={e => setPhaseFilter(e.target.value || undefined)} /></Tooltip>
          <span className="dim">{shown.length} / {runs.length} runs</span>
          {span
            ? <Tooltip content="The runs that started in the window dragged on the chart. Esc clears it."><button type="button" className="sr-span" onClick={() => setSpan(null)}>{fmtRunTime(span[0])} → {fmtRunTime(span[1])} ✕</button></Tooltip>
            : <span className="dim hide-md">Drag across the chart to pick a window.</span>}
        </div>
        <section className="sr-chart" id="sr-retention-chart">
          <ScanDurationChart runs={filtered} color={color} onPick={id => nav(scanHref(id))} win={span} onWin={setSpan} hover={hover} isolate={isolate}
            retention={retentionOn ? { scans: retention, selected: selectedScans, hoverScan: activeScan, manual: selectionMode, ready: retentionReady, toggle: toggleScan, hover: setHoverScan } : undefined} />
          <Legend order={order.filter(p => visiblePhases.has(p))} color={color} run={hover.id ? runs.find(r => r.run.run_id === hover.id) : undefined} iso={iso} filter={phaseFilter ?? ''} />
          {retentionOn && <div className="sr-retention-legend" aria-live="polite">
            <span><i className="sr-retention-key remove">×</i> proposed removal</span><span><i className="sr-retention-key retain" /> retained</span><span><i className="sr-retention-key selected" /> manual selection ({manualScans.length})</span>
            <span>{availableCount} {reviewedPlan ? 'reviewed' : sourceRoster ? 'current source' : 'published in loaded history'} scans · {protectedCount} protected</span>
            <p>{selectionMode ? 'Click a bar or check a row to choose a scan for removal. Retries share one selection. Dragging still filters the time window; “Use brushed scans” explicitly selects its eligible scans.' : 'Choose Manual selection above to enable the checkboxes and select scans on this chart. Bars otherwise open their run.'}</p>
            {!retentionReady && <p>Selection requires the current writer roster or a reviewed preview. Policy controls remain editable while that metadata loads.</p>}
            <p>First/latest scans and known pins are protected. Eligibility follows stored source history, independently of the run’s outcome; maintenance jobs are excluded. The preview checks the full source roster and operational pins; the chart and table show loaded run history.</p>
            {reviewedPlan && <button type="button" onClick={() => setReviewedPlan(null)}>Clear proposal markings</button>}
          </div>}
        </section>
        <div className="runs-wrap">
          <StickyTable className="runs sr-runs">
            <thead><tr>
              {retentionOn && <><th className="sr-retention-cell">History</th><th className="sr-retention-loss"><Tooltip content="Maximum object-state changes in either neighboring interval: a heuristic for information loss. Read and owner metadata changes are excluded.">Change score</Tooltip></th></>}
              <th><Tooltip content="When the run started, in your time zone; hover for its id.">run</Tooltip></th><th><Tooltip content={<>{['scan', 'compact', 'race', 'merge', 'access-ingest'].map(k => <div key={k}><b>{runKindLabel(k)}</b>: {kindTip(k)}</div>)}</>}>job type</Tooltip></th><th>status</th>
              <th className="num"><Tooltip content="Processing time after the queue, with total elapsed time below. Without queue timing, the total is shown.">duration</Tooltip></th><th className="hide-md">phases</th>
              <th className="num"><Tooltip content="Total recorded size of generated scan files: listings, indexes, snapshots, etc. Open the run for the breakdown. This is not the size of the storage being scanned, bytes transferred, or all retained indexes.">output files</Tooltip></th>
              <th className="num"><Tooltip content="Change in those generated files' recorded sizes, each compared with the newest earlier scan recording the same structure. This is not a change in the storage being scanned or additional storage retained.">output Δ</Tooltip></th>
              <th className="num"><Tooltip content="Compute estimate: the machine's list $/h × run hours × tasks, including the run's downstream jobs (listing fan-out).">cost</Tooltip></th>
              <th className="hide-md">links</th>
            </tr></thead>
            <tbody>
              {paged.rows.map(s => {
                const r = s.run
                const maint = isMaintenance(r.kind)
                const decision = r.kind === 'scan' && !r.parent ? retention.get(r.scan) : undefined
                const selected = !!decision && selectedScans.has(r.scan)
                const historyLabel = retentionLabel(decision, selected)
                const brushed = hover.id === r.run_id || (retentionOn && !!decision && activeScan === r.scan)
                const map = r.status === 'succeeded' && isScanProducer(r.kind) ? mapHref(r.scan, store.path, slug) : null
                const live = liveness(r, s.spans, now)
                const processing = processingSecs(s.secs, s.spans)
                return (
                  <tr key={r.run_id} data-scan={r.scan} className={[kindClass(r.kind), r.status === 'failed' && 'failed', brushed && 'brushed', retentionOn && selected && 'retention-selected', retentionOn && decision?.proposal === 'remove' && 'retention-remove', retentionOn && decision?.proposal === 'retain' && 'retention-retain'].filter(Boolean).join(' ') || undefined}
                    {...rowBrush(() => { hover.enter(r.run_id); if (retentionOn && decision) setHoverScan(r.scan) }, () => { hover.leave(); if (retentionOn) setHoverScan(null) })}>
                    {retentionOn && <td className="sr-retention-cell"><Tooltip content={<>{historyLabel}{decision?.score != null && <><br />Removal score: {decision.score.toLocaleString()} changed objects (before {decision.left?.toLocaleString() ?? '—'}, after {decision.right?.toLocaleString() ?? '—'}).</>}{!selectionMode && <><br />Choose Manual selection above to edit.</>}</>}>
                      <label><input type="checkbox" aria-label={`Select scan ${r.scan} for removal`} checked={selected} disabled={!selectionMode || !retentionReady || !retentionRunSelectable(r, retention)} onChange={() => toggleScan(r.scan)} onFocus={() => setHoverScan(r.scan)} onBlur={() => setHoverScan(null)} />
                        <span className={`sr-retention-label${decision?.proposal === 'remove' ? ' remove' : ''}`}>{maint ? 'Maintenance' : !decision?.available ? 'Not in source history' : historyLabel}</span>
                      </label></Tooltip></td>}
                    {retentionOn && <td className="sr-retention-loss">{decision?.score != null ? <><strong>{decision.score.toLocaleString()} changes</strong><small>{decision.left?.toLocaleString() ?? '—'} before / {decision.right?.toLocaleString() ?? '—'} after</small></> : <span className="dim">{decision?.protected ? 'Protected' : decision?.available ? 'Awaiting preview' : '—'}</span>}{decision?.protected && <small>{decision.reasons.join(' · ')}</small>}</td>}
                    <td className="nb"><RunWhen ts={r.started_ts} scan={r.scan} href={scanHref(r.run_id)} />
                      {r.trigger === 'manual' && <> <Tooltip content={r.trigger_by ? `Started by hand by ${r.trigger_by}, not by the schedule.` : 'Started by hand (a submit or a resume), not by the schedule.'}><span className="dim">manual</span></Tooltip></>}
                    </td>
                    <td className="nb"><Tooltip content={kindTip(r.kind)}><span className={`sr-job-type ${kindClass(r.kind)}`}><KindLabel run={r} /></span></Tooltip>{s.downstream > 0 && <Tooltip content={`${s.downstream} downstream jobs (listing fan-out, etc.)`}><span className="dim"> +{s.downstream}</span></Tooltip>}</td>
                    <td><Status cell run={r} failedAt={s.failed_at} issues={s.phase_issues} lost={live?.lost} runHref={scanHref} jobs={jobs} />{live && <Live live={live} />}</td>
                    <td className="num nb">{s.secs == null ? <span className="dim">—</span> : processing == null ? fmtDur(s.secs) : <>
                      <span>{fmtDur(processing)} processing</span>
                      <div className="sr-kind dim">{fmtDur(s.secs)} incl. wait</div>
                    </>}</td>
                    <td className="hide-md"><PhaseBar cell spans={s.spans} secs={s.secs} color={color} width={130} isolate={isolate} /></td>
                    <td className="num nb">{s.out_bytes == null ? '—' : <Link className="sr-output-link" to={scanHref(r.run_id)}>{bytes(s.out_bytes)}</Link>}</td>
                    <td className={`num nb ${deltaClass(s.delta_bytes)}`}>{delta(s.delta_bytes)}</td>
                    <td className="num nb">{s.cost_usd == null ? <span className="dim">—</span> : usd(s.cost_usd)}</td>
                    <td className="nb links hide-md">{map && <><Link to={map}>map</Link> · </>}<Links run={r} links={q.data!} /></td>
                  </tr>
                )
              })}
            </tbody>
          </StickyTable>
        </div>
        <Pager paged={paged} label="Scan runs" />
      </>)}
      {retentionOn && <div className="sr-history-jobs" ref={setJobsTarget} />}
      <SiteKbd />
    </main>
  )
}

/** How long a highlight outlives the pointer leaving its mark: crossing from one phase row to the next, or the gap
 * between two DAG nodes, keeps it instead of flashing everything back on. */
const LINGER_MS = 160

/** Brushing between the pipeline DAG and the phase timeline: `hl` is the hovered step or arrow, else the pinned
 * step (clicked: its drawer is open under the DAG; Esc or a second click closes it). */
interface Brush { hl: Hl | null; pinned: string | null; hover: (h: Hl) => void; leave: () => void; toggle: (node: string) => void }

function useBrush(): Brush {
  const [hov, setHov] = useState<Hl | null>(null)
  const [pinned, setPinned] = useState<string | null>(null)
  const timer = useRef<number | undefined>(undefined)
  const cancel = () => { window.clearTimeout(timer.current); timer.current = undefined }
  useEffect(() => cancel, [])
  useEffect(() => {
    if (!pinned) return
    const onKey = (e: KeyboardEvent) => { if (e.key === 'Escape') setPinned(null) }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [pinned])
  return {
    hl: hov ?? (pinned ? { from: pinned } : null),
    pinned,
    hover: h => { cancel(); setHov(p => (p && p.from === h.from && p.to === h.to ? p : h)) },
    leave: () => { cancel(); timer.current = window.setTimeout(() => { timer.current = undefined; setHov(null) }, LINGER_MS) },
    toggle: node => { cancel(); setHov(null); setPinned(p => (p === node ? null : node)) },
  }
}

/** A tooltip's pointer handlers, plus the brush: entering an element highlights `h`, leaving clears it (after
 * `LINGER_MS`), and clicking a step pins it. */
function brushed(tipOn: ReturnType<ReturnType<typeof useSvgTip>['on']>, brush: Brush | undefined, h: Hl | null) {
  if (!brush || !h) return tipOn
  return {
    onPointerMove: (e: ReactPointerEvent<SVGElement>) => { tipOn.onPointerMove(e); brush.hover(h) },
    onPointerLeave: () => { tipOn.onPointerLeave(); brush.leave() },
    ...(h.to ? {} : { onClick: () => brush.toggle(h.from) }),
  }
}
const brushClass = (brush: Brush | undefined, node: string | null): string => {
  const role = brushRole(brush?.hl ?? null, node)
  return role === 'dimmed' ? ' dimmed' : role ? ` brushed ${role}` : ''
}

/** The run's phases on its clock: one row per phase. */
function PhaseTimeline({ spans, secs, color, brush }: { spans: PhaseSpan[]; secs: number | null; color: (p: string) => string; brush?: Brush }) {
  const tip = useSvgTip()
  const [ref, W] = useWidth<HTMLDivElement>()
  if (!spans.length || !secs) return <p className="dim">No phase markers for this run (the job records its phases; the backfill recovers them from the last 30 days of logs).</p>
  const last = Math.max(...spans.map(s => s.end))
  const tail = secs - last > 30 ? [{ phase: 'unrecorded work', start: last, end: secs, status: 'done' as const, note: 'No phase timing recorded for this interval. Work may be running here; this is not evidence of idle time.', lane: 0, tail: true }] : []
  const rows: (PhaseSpan & { tail?: boolean })[] = [...spans, ...tail]
  const narrow = W < 500
  const rowH = 24, L = narrow ? 112 : 160, R = rows.some(s => s.status !== 'done') ? (narrow ? 116 : 145) : (narrow ? 40 : 56)
  const H = rows.length * rowH + 24
  const x = (t: number) => L + (t / secs) * (W - L - R)
  const maxTicks = Math.max(3, Math.floor((W - L - R) / 60))
  const step = [60, 300, 600, 900, 1800, 3600, 7200, 14400].find(s => secs / s <= maxTicks) ?? 28800
  const cut = narrow ? 15 : 22
  const ticks = Array.from({ length: Math.floor(secs / step) + 1 }, (_, i) => i * step)
  return (
    <div className="sr-svgwrap" ref={ref}>
      <svg className="sr-gantt" width={W} height={H} viewBox={`0 0 ${W} ${H}`} role="img" aria-label="Phase timeline">
        {ticks.map(t => <g key={t}><line className="grid" x1={x(t)} x2={x(t)} y1={0} y2={H - 20} /><text className="tick" x={x(t)} y={H - 5} textAnchor="middle">{t ? fmtDur(t).replace(' 00m', '') : '0'}</text></g>)}
        {rows.map((s, i) => (
          <g key={s.phase} className={`${s.tail ? 'tail' : s.status === 'running' ? 'active' : ''}${brushClass(brush, s.task ? processOf(s.task) : null)}` || undefined} {...brushed(tip.on(<><div><b>{s.phase}</b>{s.lane ? ' — beside the main sequence' : ''}</div><div>{fmtDur(s.start)} → {s.status === 'running' ? 'now' : fmtDur(s.end)} · {fmtDur(s.end - s.start)}{s.status === 'running' ? ' elapsed · running' : ''}</div>{s.task ? <div className="dim">in pipeline step <b>{s.task}</b>{s.machine ? ` · ${s.machine}` : ''}</div> : s.machine && <div className="dim">its own Batch task · {s.machine}</div>}{s.note && <div className="dim">{s.note}</div>}{s.task && brush && <div className="dim">{brush.pinned === processOf(s.task) ? 'Click to close its step\u2019s tasks.' : 'Click for its step\u2019s tasks and logs.'}</div>}</>), brush, s.task ? { from: processOf(s.task) } : null)}>
            <rect className="sr-row-hit" x={0} y={i * rowH} width={W} height={rowH} />
            <text className={`lbl${s.status === 'failed' ? ' failed-label' : ''}`} x={L - 8} y={i * rowH + 16} textAnchor="end">{s.phase.length > cut ? `${s.phase.slice(0, cut - 1)}…` : s.phase}</text>
            <rect x={x(s.start)} y={i * rowH + 5} width={Math.max(2, x(s.end) - x(s.start))} height={rowH - 10} rx={2} style={{ fill: s.tail ? 'var(--other)' : phaseFill(s, color), stroke: s.status === 'running' ? color(s.phase) : undefined }} className={s.status === 'failed' ? 'failed' : undefined} />
            <text className="dur" x={x(s.end) + 5} y={i * rowH + 16}>{s.status === 'failed' || s.status === 'cancelled' ? `${phaseOutcome(s)} · ` : s.status === 'running' ? 'running · ' : ''}{fmtDur(s.end - s.start)}</text>
          </g>
        ))}
      </svg>
      {tip.el}
    </div>
  )
}

/** A DAG node's second line: its task count, duration and state. */
function nodeSub(n: DagNode, now: number): string {
  if (n.status === 'cached') return n.cachedTasks.length > 1 ? `${n.cachedTasks.length} tasks · reused` : 'reused from cache'
  if (n.status === 'pending' || n.status === 'unrecorded') return n.status === 'pending' ? 'waiting' : 'no phases recorded'
  const k = n.tasks.length > 1 ? `${n.tasks.length} tasks · ` : ''
  return `${k}${n.start != null ? fmtDur((n.end ?? now) - n.start) : ''}${n.status === 'running' ? ' · running' : n.status === 'failed' || n.status === 'cancelled' ? ` · ${n.status}` : ''}`
}

/** The run's pipeline DAG: its processes in dependency columns, each coloured by its tasks' phases. Hovering a step
 * or an arrow brushes the phase timeline; clicking a step opens its drawer (tasks, machines, logs). */
function RunDag({ nodes, edges, brush }: { nodes: DagNode[]; edges: [string, string][]; brush?: Brush }) {
  const tip = useSvgTip()
  if (!nodes.length) return null
  const w = 168, h = 46, gx = 44, gy = 14, pad = 4
  const cols = Math.max(...nodes.map(n => n.layer)) + 1, rows = Math.max(...nodes.map(n => n.row)) + 1
  const W = cols * w + (cols - 1) * gx + 2 * pad, H = rows * h + (rows - 1) * gy + 2 * pad
  const at = new Map(nodes.map(n => [n.id, { x: pad + n.layer * (w + gx), y: pad + n.row * (h + gy) }]))
  const now = Math.floor(Date.now() / 1000)
  const label = new Map(nodes.map(n => [n.id, n.label]))
  const hl = brush?.hl ?? null
  const edgeClass = (f: string, t: string) =>
    !hl ? '' : (hl.to ? hl.from === f && hl.to === t : f === hl.from || t === hl.from) ? ' brushed' : ' dimmed'
  const tipOf = (n: DagNode) => <>
    <div><b>{n.label}</b></div>
    <div>{nodeSub(n, now)}{n.tasks.length === 1 && n.tasks[0].machine ? ` · ${n.tasks[0].machine}` : ''}</div>
    {!!n.cachedTasks.length && <div className="dim">{n.cachedTasks.length} task{n.cachedTasks.length === 1 ? '' : 's'} reused from an earlier attempt; no execution time added to this attempt.</div>}
    {n.tasks.length
      ? <div className="dim">{brush?.pinned === n.id ? 'Click to close its tasks.' : 'Click for its tasks, machines and logs.'}</div>
      : n.status !== 'cached' && <div className="dim">{n.status === 'pending' ? 'Not started yet.' : 'This process recorded no phases (a run before phases named their task, or it ran nothing).'}</div>}
  </>
  return (
    <div className="sr-svgwrap sr-dagwrap"><div className="runs-wrap">
      <svg className="sr-dag" width={W} height={H} viewBox={`0 0 ${W} ${H}`} role="img" aria-label="Pipeline DAG">
        <defs><marker id="sr-dag-arrow" viewBox="0 0 8 8" refX="8" refY="4" markerWidth="7" markerHeight="7" orient="auto"><path d="M0,0 L8,4 L0,8 z" className="arrow" /></marker></defs>
        {edges.map(([f, t]) => {
          const a = at.get(f), b = at.get(t)
          if (!a || !b) return null
          const x1 = a.x + w, y1 = a.y + h / 2, x2 = b.x, y2 = b.y + h / 2, mx = (x1 + x2) / 2
          const d = `M${x1},${y1} C${mx},${y1} ${mx},${y2} ${x2},${y2}`
          return <g key={`${f}>${t}`} className={`edge-g${edgeClass(f, t)}`} {...brushed(tip.on(<><b>{label.get(f)}</b> → <b>{label.get(t)}</b></>), brush, { from: f, to: t })}>
            <path className="edge-hit" d={d} />
            <path className="edge" d={d} markerEnd="url(#sr-dag-arrow)" />
          </g>
        })}
        {nodes.map(n => {
          const { x, y } = at.get(n.id)!
          return <g key={n.id} className={`node ${n.status}${brushClass(brush, n.id)}${brush?.pinned === n.id ? ' pinned' : ''}`} {...brushed(tip.on(tipOf(n)), brush, n.tasks.length ? { from: n.id } : null)}>
            <rect x={x} y={y} width={w} height={h} rx={6} />
            <text className="name" x={x + 10} y={y + 19}>{n.label}</text>
            <text className="sub" x={x + 10} y={y + 36}>{nodeSub(n, now)}</text>
          </g>
        })}
      </svg>
    </div>{tip.el}</div>
  )
}

/** The pinned step's drawer: each of its tasks (a fan-out's member by its tag), the machine it ran on, its phases,
 * timing and logs. */
function StepDrawer({ node, run, project, onClose }: { node: DagNode; run: ScanRun; project: string | null; onClose: () => void }) {
  const paged = usePaged(node.tasks)
  const t0 = run.started_ts
  const now = Math.floor(Date.now() / 1000)
  return (
    <div className="sr-drawer">
      <div className="sr-drawer-head">
        <b><code>{node.label}</code></b><span className="dim">{nodeSub(node, now)}</span>
        <button type="button" className="sr-drawer-close" onClick={onClose} aria-label="Close the step's tasks">close</button>
      </div>
      <div className="runs-wrap">
        <StickyTable className="runs sr-tasks">
          <thead><tr>
            {node.tasks.some(t => t.tag) && <th>task</th>}<th>phases</th><th>machine</th><th className="num">start</th><th className="num">duration</th><th>logs</th>
          </tr></thead>
          <tbody>{paged.rows.map(t => {
            const end = t.end ?? (t.status === 'running' ? now : null)
            return (
              <tr key={t.task}>
                {node.tasks.some(t => t.tag) && <td className="nb"><code>{t.tag}</code></td>}
                <td className={t.status === 'failed' ? 'failed-label' : undefined}>{t.phases.join(', ')}{(t.status === 'running' || t.status === 'cancelled') && <span className="dim"> · {t.status}</span>}</td>
                <td className="nb">{t.machine ?? <span className="dim">—</span>}</td>
                <td className="num nb">{t.start != null && t0 != null ? `+${fmtDur(t.start - t0)}` : '—'}</td>
                <td className="num nb">{t.start != null && end != null ? fmtDur(end - t.start) : '—'}</td>
                <td className="nb">{project && t.job_name ? <a href={taskLogsHref(project, t.job_name, t.start)} target="_blank" rel="noreferrer">logs ↗</a> : <span className="dim">—</span>}</td>
              </tr>
            )
          })}</tbody>
        </StickyTable>
      </div>
      <Pager paged={paged} label="Step tasks" />
    </div>
  )
}

/** A Nextflow run's step tasks: each its own Batch job, with its machine, phases and logs. */
function TasksTable({ tasks, run, project }: { tasks: RunTask[]; run: ScanRun; project: string | null }) {
  const paged = usePaged(tasks)
  const t0 = run.started_ts
  return (<>
    <div className="runs-wrap">
      <StickyTable className="runs sr-tasks">
        <thead><tr>
          <th>phases</th><th>machine</th><th className="num">start</th><th className="num">duration</th>
          <th><Tooltip content="Nextflow deletes a task's Batch job when it finishes (its logs stay), so the job links only while it runs.">Batch job</Tooltip></th><th>logs</th>
        </tr></thead>
        <tbody>{paged.rows.map(t => {
          const live = t.status === 'running' && project && run.region ? batchHref(project, run.region, t.job_name) : null
          const end = t.end ?? (t.status === 'running' ? Math.floor(Date.now() / 1000) : null)
          return (
            <tr key={t.job_name}>
              <td className={t.status === 'failed' ? 'failed-label' : undefined}>{t.phases.join(', ')}{(t.status === 'running' || t.status === 'cancelled') && <span className="dim"> · {t.status}</span>}</td>
              <td className="nb">{t.machine ?? <span className="dim">—</span>}</td>
              <td className="num nb">{t.start != null && t0 != null ? `+${fmtDur(t.start - t0)}` : '—'}</td>
              <td className="num nb">{t.start != null && end != null ? fmtDur(end - t.start) : '—'}</td>
              <td className="nb">{live ? <a href={live} target="_blank" rel="noreferrer"><code>{t.job_name}</code></a> : <code className="dim">{t.job_name}</code>}</td>
              <td className="nb">{project ? <a href={taskLogsHref(project, t.job_name, t.start)} target="_blank" rel="noreferrer">logs ↗</a> : <span className="dim">—</span>}</td>
            </tr>
          )
        })}</tbody>
      </StickyTable>
    </div>
    <Pager paged={paged} label="Tasks" />
  </>)
}

const vmH = (h: number) => (h < 10 ? h.toFixed(2) : Math.round(h).toLocaleString('en-US'))

/** A run's compute by stage → job (specs/scan-cost-by-stage.md), its store upkeep apart: an estimate at the profile's rates. */
function RunCost({ report, project }: { report: RunCostReport; project: string | null }) {
  const { stages, total, billed, upkeep } = costStages(report)
  const anyBilled = report.billed_jobs != null
  const rows = (s: CostStage, apart = false) => s.jobs.length === 1 && s.jobs[0].label === s.stage ? [job(s.jobs[0].job, <b>{s.stage}</b>, 'sr-cost-stage')] : [
    <tr key={s.stage} className="sr-cost-stage">
      <td colSpan={2}><b>{s.stage}</b>{apart && <span className="dim"> (not in the run’s total)</span>}</td>
      <td className="num nb">{vmH(s.vmHours)}</td><td className="num nb">{usd(s.usd)}</td>{anyBilled && <td className="num nb">{usd(s.billed)}</td>}<td />
    </tr>,
    ...s.jobs.map(({ label, job: j }) => job(j, label)),
  ]
  function job(job: RunCostReport['jobs'][number], label: ReactNode, className?: string) {
      const href = project ? batchHref(project, job.region, job.job) : null
      return (
        <tr key={job.uid} className={className}>
          <td className={className ? undefined : 'sr-cost-job'}>{label}{job.state !== 'SUCCEEDED' && <span className="dim"> · {job.state.toLowerCase()}</span>}</td>
          <td className="nb">{job.machine ?? <span className="dim">—</span>}{job.provisioning_model === 'SPOT' && <span className="dim"> spot</span>}</td>
          <td className="num nb">{vmH(job.observed_vm_seconds / 3600)}</td>
          <td className="num nb">{job.estimated_compute_usd == null
            ? <Tooltip content={job.warnings.join('; ') || 'not priced'}><span className="dim">?</span></Tooltip>
            : usd(job.estimated_compute_usd)}</td>
          {anyBilled && <td className="num nb">{job.billed_usd == null ? <span className="dim">—</span> : usd(job.billed_usd)}</td>}
          <td className="nb">{href ? <a href={href} target="_blank" rel="noreferrer"><code>{job.job}</code></a> : <code>{job.job}</code>}</td>
        </tr>
      )
  }
  return (<>
    <p className="dim">
      ~{usd(total)} of compute
      {upkeep && <>, plus {usd(upkeep.usd)} of store upkeep (carries and folds serve every scan they merge, so they’re listed apart)</>}.
      {' '}<Tooltip content={<>{report.exclusions.map(x => <div key={x}>Excluded: {x}</div>)}</>}><span className="sr-cost-basis">An estimate at list prices</span></Tooltip>
      {' '}(spot at its multiplier), as of {fmtRunTime(Math.floor(Date.parse(report.as_of) / 1000))}.
      {report.ongoing_jobs.length > 0 && <> Still running then: {report.ongoing_jobs.join(', ')}; the next run’s report rereads it.</>}
      {report.legacy_inference && <> Jobs before run labels were matched by scan and time.</>}
      {anyBilled && (billed != null
        ? <> Billed so far (the billing export, about a day late): {usd(billed)}{upkeep?.billed != null && <> + {usd(upkeep.billed)} upkeep</>}.</>
        : <> Billed: no lines in the billing export yet (they arrive about a day after a job runs).</>)}
    </p>
    <div className="runs-wrap">
      <StickyTable className="runs sr-cost">
        <thead><tr><th>stage · job</th><th>machine</th><th className="num">VM-h</th><th className="num">estimate</th>{anyBilled && <th className="num">billed</th>}<th>Batch job</th></tr></thead>
        <tbody>{[...stages.flatMap(s => rows(s)), ...(upkeep ? rows(upkeep, true) : [])]}</tbody>
      </StickyTable>
    </div>
  </>)
}

function OutputsTable({ outputs, meta }: { outputs: OutputDelta[]; meta: string | null }) {
  const { bytes, delta } = useBytes()
  const [open, setOpen] = useState<ReadonlySet<string>>(new Set())
  if (!outputs.length) return <p className="dim">No outputs recorded for this run.</p>
  const tops = outputs.filter(o => !o.key.includes('/'))
  const kids = (k: string) => outputs.filter(o => o.key.startsWith(`${k}/`))
  const row = (o: OutputDelta, child: boolean) => {
    const href = metaHref(meta, o.uri)
    const n = child ? 0 : kids(o.key).length
    const isOpen = open.has(o.key)
    return (
      <tr key={o.key} className={child ? 'child' : undefined}>
        <td className="nb">
          {n > 0 ? <button type="button" className="fold" aria-expanded={isOpen} onClick={() => setOpen(s => { const t = new Set(s); if (isOpen) t.delete(o.key); else t.add(o.key); return t })}>{isOpen ? '▾' : '▸'}</button> : <span className="fold-pad" />}
          <Tooltip content={<code>{o.uri}</code>}><span>{child ? o.key.split('/').slice(1).join('/') : o.key}</span></Tooltip>
          {n > 0 && <span className="dim"> ({n})</span>}
        </td>
        <td className="num nb">{bytes(o.bytes)}</td>
        <td className={`num nb ${deltaClass(o.delta_bytes)}`}>{delta(o.delta_bytes)}</td>
        <td className="num nb">{o.objects == null ? '—' : fmtN(o.objects)}</td>
        <td className="num nb">{o.rows == null ? <span className="dim">—</span> : fmtN(o.rows)}</td>
        <td className={`num nb ${deltaClass(o.delta_rows)}`}>{o.delta_rows == null ? '—' : `${o.delta_rows > 0 ? '+' : o.delta_rows < 0 ? '−' : '±'}${fmtN(Math.abs(o.delta_rows))}`}</td>
        <td className="nb hide-md">{o.gen ? <code className="dim">{o.gen}</code> : ''}</td>
        <td className="nb">{href ? <a href={href} target="_blank" rel="noreferrer">meta ↗</a> : <span className="dim">—</span>}</td>
      </tr>
    )
  }
  return (
    <div className="runs-wrap">
      <StickyTable className="runs sr-outputs">
        <thead><tr>
          <th>structure</th><th className="num">bytes</th>
          <th className="num"><Tooltip content={`Against the previous scan${tops[0]?.prev_scan ? ` (${tops[0].prev_scan})` : ''}: the same structure's bytes.`}>Δ prev</Tooltip></th>
          <th className="num">objects</th><th className="num">rows</th><th className="num">Δ rows</th><th className="hide-md">gen</th>
          <th><Tooltip content="The output's directory in the /meta tree (the deployments' own data bucket, scanned periodically: a just-written output appears after its next meta scan).">tree</Tooltip></th>
        </tr></thead>
        <tbody>{tops.flatMap(o => [row(o, false), ...(open.has(o.key) ? kids(o.key).map(k => row(k, true)) : [])])}</tbody>
      </StickyTable>
    </div>
  )
}

function RunList({ runs, links, title, scanHref }: { runs: ScanRun[]; links: Links; title: string; scanHref: (id: string) => string }) {
  if (!runs.length) return null
  return <>
    <h3>{title}</h3>
    <div className="runs-wrap">
      <StickyTable className="runs">
        <thead><tr><th>run</th><th>kind</th><th>Batch status</th><th>started</th><th className="num">duration</th><th>machine</th><th className="num">cost</th><th>links</th></tr></thead>
        <tbody>{runs.map(r => (
          <tr key={r.run_id} className={r.status === 'failed' ? 'failed' : undefined}>
            <td className="nb">{r.parent && r.kind !== 'phase-recovery' ? <code>{r.job_name ?? r.run_id}</code> : <Link to={scanHref(r.run_id)}><code>{r.job_name ?? r.run_id}</code></Link>}</td>
            <td>{r.kind}</td><td><Status cell run={r} /></td><td className="nb">{r.started_ts == null ? '—' : <RunWhen ts={r.started_ts} scan={r.job_name ?? r.run_id} />}</td>
            <td className="num nb">{r.started_ts != null && r.finished_ts != null ? fmtDur(r.finished_ts - r.started_ts) : '—'}</td>
            <td className="nb">{r.machine ?? '—'}{r.tasks && r.tasks > 1 ? ` × ${r.tasks}` : ''}{r.spot ? ' (spot)' : ''}</td>
            <td className="num nb">{r.cost_usd == null ? '—' : usd(r.cost_usd)}</td>
            <td className="nb"><Links run={r} links={links} /></td>
          </tr>
        ))}</tbody>
      </StickyTable>
    </div>
  </>
}

/** A run's kind, a maintenance run's with its store (`compact · interval-store`). */
/** What each job type is, for its chip's tooltip and the column header's. */
const KIND_TIPS: Record<string, string> = {
  scan: 'A scan: every bucket listed, its index cut and published, then the search index and the run’s other steps.',
  'access-ingest': 'An hourly access-log ingest: it updates the read-recency aggregates later scans use, and publishes no snapshot.',
  compact: 'A compaction (fold): the search index’s base and the runs appended since, folded into a new base generation. It holds the index’s lock, so scans skip their search update meanwhile.',
  race: 'A race of a compaction: the same fold built beside it, on another image or code (from its saved steps), to compare or to finish first. It publishes nothing; a compaction adopts its output only if chosen.',
  merge: 'A merge of deferred carries: runs of the search index combined at a level the scans deferred.',
}
const kindTip = (kind: string): string => KIND_TIPS[kind] ?? `A ${kind} run.`

function KindLabel({ run }: { run: ScanRun }) {
  const st = maintStore(run)
  return <>{runKindLabel(run.kind)}{st && <span className="dim"> · {st}</span>}</>
}

const kindClass = (kind: string): string => kind === 'access-ingest' ? 'sr-type-access' : isMaintenance(kind) ? 'sr-type-maintenance' : 'sr-type-scan'

/** A running run's current phase and its elapsed time (its heartbeat's live note in the tip), and a warning when the
 * run has gone quiet (no heartbeat). */
function Live({ live, inline }: { live: NonNullable<ReturnType<typeof liveness>>; inline?: boolean }) {
  return <span className={`sr-live${inline ? ' inline' : ''}`}>{inline && ' · '}
    {live.phase && <Tooltip content={<><div>The phase running now, and how long it has run.</div>{live.note && <div className="dim">{live.note}</div>}</>}><span>{live.phase}{live.elapsed != null && <> · {fmtDur(live.elapsed)}</>}</span></Tooltip>}
    {live.quiet != null && <Tooltip content={QUIET_TIP}><span className="sr-quiet">{live.phase ? ' · ' : ''}quiet {fmtDur(live.quiet)}</span></Tooltip>}
  </span>
}

/** Each phase's note (rows, bytes, seconds, peaks), in timeline order. */
function PhaseNotes({ spans, color }: { spans: PhaseSpan[]; color: (p: string) => string }) {
  return <div className="runs-wrap">
    <StickyTable className="runs sr-notes">
      <thead><tr><th>phase</th><th className="num">duration</th><th>note</th></tr></thead>
      <tbody>{spans.map(p => <tr key={p.phase} className={p.status === 'failed' ? 'failed' : undefined}>
        <td className="nb"><i className="sw" style={{ background: phaseFill(p, color) }} />{p.phase}{(p.status === 'running' || p.status === 'cancelled') && <span className="dim"> · {p.status}</span>}</td>
        <td className="num nb">{fmtDur(p.end - p.start)}</td>
        <td>{p.note ?? <span className="dim">—</span>}</td>
      </tr>)}</tbody>
    </StickyTable>
  </div>
}

export function ScanRunPage() {
  const id = useParams()['*'] ?? ''
  const { store, scanHref } = useScansStore()
  const q = useScanRun(id, store)
  const list = useScanRuns(store)
  // where a busy skip's holder links (`ReasonText`): its recorded run in this store's list, else its Batch job
  const jobs = useMemo((): JobLinks => ({ runs: (list.data?.runs ?? []).map(s => s.run), project: q.data?.project ?? list.data?.project ?? null }),
    [list.data, q.data?.project])
  const slug = useMinSlug(store)
  useDocTitle(q.data ? q.data.run.scan : 'Scan', 'Scans')
  const order = useMemo(() => phaseOrder((list.data?.runs ?? []).flatMap(r => r.spans.map((s, i) => ({ phase: s.phase, seq: i })))), [list.data])
  const color = colorer(order.length ? order : (q.data?.spans ?? []).map(s => s.phase))
  const d = q.data
  const downstream = d?.downstream.filter(r => r.kind !== 'phase-recovery') ?? []
  const scanRun = (scan: string | null) => {
    const peers = list.data?.runs.filter(s => s.run.scan === scan && (d?.run.kind === 'access-ingest' ? s.run.kind === 'access-ingest' : isScanProducer(s.run.kind))) ?? []
    return peers.find(s => s.run.status === 'succeeded') ?? peers[0]
  }
  const prev = scanRun(d?.prev_scan ?? null), next = scanRun(d?.next_scan ?? null)
  // The newest run of its kind: nothing after it, once the run list has loaded (unknown till then: no badge)
  const latest = !!d && !!list.data && !d.next_scan && !next
  const r = d?.run
  const kinds = new Set(list.data?.runs.map(s => s.run.kind))
  const map = r && r.status === 'succeeded' && isScanProducer(r.kind) ? mapHref(r.scan, store.path, slug) : null
  const liveDetail = d && r ? liveness(r, d.spans, Math.floor(Date.now() / 1000)) : null
  const tasks = useMemo(() => runTasks(d?.phases ?? [], d?.run), [d])
  const brush = useBrush()
  const nodes = useMemo(() => (d?.dag ? dagNodes(d.dag.dag, d.phases, d.run) : []), [d])
  const pinnedNode = nodes.find(n => n.id === brush.pinned)
  return (
    <main className="staged-page scans-page">
      <SiteNav />
      <p className="sr-crumbs"><Link to={scanHref()}>Scan runs</Link>{prev && <> · <Link to={scanHref(prev.run.run_id)}>‹ {prev.run.scan}</Link></>}{next && <> · <Link to={scanHref(next.run.run_id)}>{next.run.scan} ›</Link></>}</p>
      {q.isLoading ? <p>Loading run…</p> : q.error ? <p className="err">{q.error.message}</p> : d && r && <>
        <h1><code>{r.scan}</code>{(kinds.size > 1 || !isScanProducer(r.kind)) && <> <span className="dim"><KindLabel run={r} /></span></>}</h1>
        {r.kind === 'access-ingest' && <p className="sub">An independent hourly access-log ingest. It updates the aggregates used by future scans; it does not publish a snapshot or change an existing scan’s recorded read data.</p>}
        {isMaintenance(r.kind) && <p className="sub">{r.kind === 'compact' ? 'A compaction' : r.kind === 'race' ? 'A race of a compaction (built beside it; published only if a compaction adopts it)' : 'A merge of deferred carries'} of <code>{r.gen ?? '?'}</code>, its own Batch job; <code>{r.scan}</code> is the newest scan it {r.kind === 'merge' ? 'carries' : 'folds'}{d.siblings.length > 0 && <> (<Link to={scanHref(d.siblings[d.siblings.length - 1].run_id)}>its scan run</Link>)</>}.{store.key === DEFAULT_STORE.key && upkeepAnchor(r.gen) && <> Its store's upkeep is on <Link to={`/health#${upkeepAnchor(r.gen)}`}>Health</Link>.</>}</p>}
        <p className="sub">
          <Status run={r} failedAt={d.failed_at} issues={d.phase_issues} lost={liveDetail?.lost} runHref={scanHref} jobs={jobs} />{liveDetail && <Live live={liveDetail} inline />}
          {latest && <> <Tooltip content={`The newest ${isScanProducer(r.kind) ? 'scan' : r.kind} run recorded here.`}><span className="sr-latest">latest</span></Tooltip></>}
          {' · '}<Tooltip content={<><div>started {fmtRunTime(r.started_ts)}</div><div>{r.finished_ts ? <>finished {fmtRunTime(r.finished_ts)}</> : 'still running'}</div></>}>
            <span className="sr-when">{r.finished_ts ? `${agoLong(r.finished_ts)} ago` : r.started_ts != null ? `started ${agoLong(r.started_ts)} ago` : 'start unknown'}</span>
          </Tooltip>
          {d.secs != null && <> · {fmtDur(d.secs)}</>}
          {tasks.length
            ? <> · <Tooltip content="A Nextflow run: a head job on this machine runs the pipeline, and each step runs as its own Batch job on a machine sized for it (Tasks below)."><span>Nextflow · {tasks.length} tasks{r.machine && <span className="dim"> + {r.machine} head</span>}</span></Tooltip></>
            : r.machine && <> · {r.machine}{r.spot ? ' (spot)' : ''}</>}
          {r.cost_usd != null && <> · ~{usd(r.cost_usd)}</>}
          {map && <> · <Link to={map}>map at this scan</Link></>}
          {' · '}<Links run={r} links={d} />
          {isScanProducer(r.kind) && <>{' '}<CancelScanButton run={r} invalidate={[['scan-run', store.key, id], ['scan-runs', store.key]]} /></>}
        </p>
        {r.status === 'succeeded' && isScanProducer(r.kind) && kinds.has('access-ingest') && <ScanAccessInput scan={r.scan} store={store} />}
        {r.status === 'cancelled' && <div className="sr-failure cancelled"><b>Cancelled</b> (stopped on purpose, not a failure){r.error && <div><code>{r.error}</code></div>}</div>}
        {r.status === 'failed' && <div className="sr-failure"><b>Failed {d.failed_at ? (d.failed_at.startsWith('after') ? d.failed_at : `in ${d.failed_at}`) : ''}</b>{r.error && <div><code>{r.error}</code></div>}</div>}
        {d.phase_issues?.map(i => <div className={`sr-failure ${issueState(i)}`} key={i.phase}>
          {i.outcome === BEHIND
            ? <><b>{i.phase}: search doesn't cover this scan yet.</b> {sentence(i.reason ?? '')} The data is published.</>
            : i.outcome === DEFERRED
              ? <><b>{i.phase}: deferred.</b> {sentence(i.reason ?? '')} The data is published.</>
              : <><b>{i.phase}</b> <ReasonText text={stop(issueWhat(i))} jobs={jobs} runHref={scanHref} />{i.detail && <> {sentence(i.detail)}</>}{r.kind !== 'access-ingest' && issueLeaves(i) && <> {sentence(issueLeaves(i)!)}</>}</>}
          {' '}<IssueStanding issue={i} runHref={scanHref} />
          {list.data && !(r.status === 'failed' && i.phase === r.failed_phase) && <>{' '}<AcceptButton issue={i} runs={list.data.runs} accepted={list.data.accepted ?? []} store={store} /></>}
        </div>)}
        {r.kind === 'phase-recovery' && r.parent && <p className="sub">Phase recovery for <Link to={scanHref(r.parent)}>the original scan run</Link>. This attempt has its own clock; it does not replace the original timings.</p>}
        <dl className="sr-facts">
          <div><dt>run id</dt><dd>{d.project ? <a href={logsHref(d.project, r)} target="_blank" rel="noreferrer"><code>{r.run_id}</code></a> : <code>{r.run_id}</code>}</dd></div>
          {r.job_name && <div><dt>{tasks.length ? 'head Batch job' : 'Batch job'}</dt><dd>{d.project && r.region ? <a href={batchHref(d.project, r.region, r.job_name)} target="_blank" rel="noreferrer"><code>{r.job_name}</code></a> : <code>{r.job_name}</code>}{r.region && <span className="dim"> · {r.region}</span>}</dd></div>}
          {r.gen && <div><dt>{isMaintenance(r.kind) ? 'store generation' : 'index generation'}</dt><dd><code>{r.gen}</code></dd></div>}
          {r.image && <div><dt>image</dt><dd><code>{r.image}</code></dd></div>}
          {r.trigger && <div><dt>started by</dt><dd>{r.trigger === 'schedule' ? 'the schedule (cron)' : r.trigger_by ?? 'hand (a submit or a resume)'}</dd></div>}
          {r.thread_url && <div><dt>reported in</dt><dd><a href={r.thread_url} target="_blank" rel="noreferrer">its run thread (Slack)</a></dd></div>}
          <div><dt>recorded by</dt><dd>{r.source === 'job' ? 'the job' : 'backfill (Batch, logs, the bucket)'}</dd></div>
        </dl>
        {d.dag && <>
          <h3>Pipeline</h3>
          {!!d.dag.dag.cached_tasks?.length && <p className="dim">This retry reuses completed tasks from an earlier attempt. Reused nodes do not run again; waiting nodes have yet to start.</p>}
          <RunDag nodes={nodes} edges={d.dag.dag.edges} brush={brush} />
          {pinnedNode && <StepDrawer node={pinnedNode} run={r} project={d.project} onClose={() => brush.toggle(pinnedNode.id)} />}
        </>}
        <h3>Phases</h3>
        {d.phase_issues?.some(i => !i.reason) && <p className="dim">Original attempt: failed bars include time spent waiting until failure or timeout, not successful build time. Later recoveries are separate below.</p>}
        <PhaseTimeline spans={d.spans} secs={d.secs} color={color} brush={d.dag ? brush : undefined} />
        {d.spans.some(p => p.note) && <PhaseNotes spans={d.spans} color={color} />}
        {!!tasks.length && <>
          <h3>Tasks</h3>
          <TasksTable tasks={tasks} run={r} project={d.project} />
        </>}
        {d.cost && <>
          <h3>Cost</h3>
          <RunCost report={d.cost} project={d.project} />
        </>}
        {!!d.recoveries?.length && <>
          <h3>Phase recovery attempts</h3>
          <p className="dim">Each attempt is linked to its original phase. Durations exclude the gap between attempts and are not added to the original job duration.</p>
          {d.recoveries.map(a => <div className="sr-recovery" key={a.run.run_id}>
            <div><b>{a.phases.map(p => p.phase).join(', ')}</b>{' · '}<Status run={a.run} />{' · '}{a.secs == null ? '—' : fmtDur(a.secs)}{' · '}{fmtRunTime(a.run.started_ts)} → {fmtRunTime(a.run.finished_ts)}{' · '}<Link to={scanHref(a.run.run_id)}>attempt details</Link>{' · '}<Links run={a.run} links={d} /></div>
            {a.phases.map(p => p.note && <p className="dim" key={p.phase}>{p.note}</p>)}
          </div>)}
        </>}
        {(isScanProducer(r.kind) || d.outputs.length > 0) && <>
          <h3>Outputs</h3>
          <OutputsTable outputs={d.outputs} meta={d.meta} />
        </>}
        <RunList runs={downstream} links={d} title={`Downstream jobs (${downstream.length})`} scanHref={scanHref} />
        <RunList runs={d.siblings} links={d} title={isMaintenance(r.kind) ? 'The scan it follows' : "This scan's other runs"} scanHref={scanHref} />
      </>}
      <SiteKbd />
    </main>
  )
}
