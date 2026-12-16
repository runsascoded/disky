// /staged — the opt-in deletion console (specs/done/staged-delete.md; the OA build
// plan `sweep-plan-union.md` checkpoint 4). Trash gestures on the map's table
// stage prefixes into one shared set (an open plan, internally — plans are
// bookkeeping, never shown); this page shows that set — a
// treemap of everything staged (and of the selection), then each gesture's
// batch with who/when/memo, its items sized at a scan — lets a stager take
// their own back, and lets an admin dry-run or really dispatch it to the
// deployment's executor (`EXEC_API`, `Store.executor`: cw's plan-first Batch
// bridge, or gcs's sweep bridge). Non-admins see everything read-only.
// Nothing is deleted by inaction: no deadline, no auto-sweep.
//
// Below it, every run (`StagedRuns.tsx`, specs/staged-runs.md), whatever it
// was dispatched against: live progress, totals, undo windows, files and
// logs, and the run controls the executor offers (`CAPS`); `?run=<id>` opens
// one (the Slack thread links there). A gesture whose prefixes all went (absorbed by a later
// ancestor, taken back) folds to one line.
//
// The view is the URL's (`stagedParams.ts`, `urlParams.ts`): the filter, sort and scan, which batches are open, each
// table's page, the section in view. So a link, a reload and Back land on the same view. What a deletion acts on is
// never there: the checked rows, the armed confirm and the bucket cut are set by hand, on the page, every time. The
// scan (`?d=`) decides which rows can be checked and what the confirm totals, so a page sized at any scan but the
// newest, which a run reads, dispatches nothing (`sizedAtOldScan`).
import { Fragment, type ReactNode, useEffect, useMemo, useRef, useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import { boolParam, stringParam, useUrlState } from 'use-prms'
import { SiteNav } from './SiteNav'
import { SiteKbd } from './SiteKbd'
import { Tooltip } from './Tooltip'
import { UndoTerms, useSoftDeleteNow, useSweepSettings } from './SweepSoftDelete'
import { Treemap } from './Treemap'
import { UserChip, canonId, shortName } from './UserChip'
import { ownerShares } from './OwnerBar'
import { encodeSort, filterStaged, parseSort } from './stagedFilter'
import { PrefixTable, TimeCell } from './PrefixTable'
import { useUnits } from './units'
import { fmtBytesPrecise, fmtN, type Meta, mtimeDay, type TreeNode } from './types'
import { DEFAULT_STORE } from './stores'
import { buildUserIndex } from './colors'
import { useCanStage, useIdent } from './auth'
import { applyLedger } from './ledgerOverlay'
import { useOwnerIndex, useOwners } from './owners'
import { useRowSelection, useRowSelectionKeys } from './rowSelection'
import { CAPS, useDispatch, useExecJobs, usePrefixHistory, useRunAction, useRunFiles, useScanDeletions, useSettleEnded, useStagedPlan, useUnstage } from './plans'
import { CleanupAgentStatus, useCleanupAgent } from './CleanupAgentStatus'
import { dispatchFailure } from './dispatchStatus'
import type { EmptiedBatch, StagedItem } from './plans'
import { addBatchDeletion } from './batchDeletion'
import { itemsDigest, joinRuns, LIVE_STATES, reusableDryRun, runFilesRel, viewBuckets, viewLive, viewSettling, viewUnsettled, type ProgressFile } from './runs'
import { PrefixRecovery } from './PrefixRecovery'
import { liveTargetOf, prefixExecution } from './prefixExecution'
import type { PrefixExecution, RunItems } from './prefixExecution'
import { RunsSection } from './StagedRuns'
import { idleLabel, idleness, idleSortKey, prefixBucket, readLogged, readThrough } from './readLens'
import { type PrefixSortKey, type PrefixStat, relAgo, sortPrefixRows, usePrefixes } from './prefixes'
import { batchCompletion, batchIsCollapsed, isCurrentlyStaged, stagedMapTree, stagedState, type StagedState } from './stagedCompletion'
import { batchAnchor } from './runHistory'
import { batchLeads, coalesceBatches, idRanges } from '../functions/_lib/batchGroups'
import { useLocation, useNavigate, useNavigationType } from 'react-router-dom'
import { useSectionSpy, type SectionMode } from 'use-prms/sections'
import { machineFor } from '../functions/_lib/sweepMachines'
import { useDocTitle } from './title'
import { Loading, Skeleton } from './Busy'
import { copyText } from './CopyName'
import { Paginated, Pager, pageOfIndex, usePaged } from './Pager'
import { pickedScan, pickedSlug, sizedAtOldScan, sizedScan, withoutDeleted } from './stagedScan'
import { adoptSection, dropSection, EARLIER_KEY, foldAll, foldOverride, foldsParam, pagesParam, sectionOfHash, setFold, settledParam, settleFolds } from './stagedParams'
import { decodeSection, encodeSection, SECTION_KEY } from './homeSections'
import { useScrollSpyPref } from './prefs'

const iso = (ts: number): string => new Date(ts * 1000).toISOString()
const store = DEFAULT_STORE

// `<scheme><bucket>/<path>/` → the treemap's URL path (below the store root).
const prefixToPath = (prefix: string): string => {
  const m = /^[a-z0-9]+:\/\/(.*?)\/?$/.exec(prefix)
  return m ? m[1] : prefix
}

// The section in view lives in the query (`?v=batch-12`, `?v=runs`: `encodeSection`), as on the map: beside the rest of
// the view, where a reload, a copied link and the server (a sign-in bounce, a link preview) all see it. A `#batch-12`
// fragment is a link *to* a batch (its permalink, a Slack thread's, the staged card's): the page adopts it into the
// param itself (`adoptSection`; the spy can't, as the sections aren't known until the batches load) and reveals the
// batch. Module constants: `useSectionSpy` re-resolves its mode, and reads its sections, by these objects' identity.
const SECTION_MODE: SectionMode = { kind: 'param', key: SECTION_KEY, encode: encodeSection, decode: decodeSection, adoptFragment: false }
// Found in the document, so always in page order: live batches, the completed ones' page while their fold is open
// (folded, they have no position to compare), then the runs.
const SECTIONS = { selector: '.staged-batches > [data-section], .staged-settled[open] > [data-section], #runs[data-section]' }
/** Rows per batch page; the flat (filtered or ungrouped) table pages longer. */
const PAGE = 20
const FLAT_PAGE = 50

const stateLabel: Partial<Record<StagedState, string>> = { deleted: '✓ Deleted', empty: 'Empty at scan', recorded: 'Deletion recorded', running: 'Running' }

function PrefixStatus({ state, execution }: { state: StagedState; execution: PrefixExecution }) {
  const label = state === 'restored' && execution?.kind === 'recorded' ? execution.undone >= execution.objects ? 'Restored' : 'Partly restored' : stateLabel[state]
  return label ? <span className={`staged-status ${state}`}>{label}</span> : null
}

/** A user id or email as its search text: the canonical id and the display name. */
const searchName = (who: string) => `${canonId(who)} ${shortName(who)}`

/** Whoami's admin flag: the plan-first console keys on it server-side too. */
/** Select / deselect a set of rows by key — a batch (every page, folded or
 *  not) or everything shown — half-checked when some of them are selected. */
function KeysCheckbox({ sel, keys, label }: { sel: { selected: Set<string>; setKeys: (keys: Iterable<string>, on: boolean) => void }; keys: string[]; label: string }) {
  const n = keys.filter(k => sel.selected.has(k)).length
  const all = n === keys.length
  return <input type="checkbox" checked={all} ref={el => { if (el) el.indeterminate = n > 0 && !all }} onChange={() => sel.setKeys(keys, !all)} aria-label={label} />
}

/** Does any node of the staged map carry an owner other than "unowned"? */
const anyOwned = (t: TreeNode): boolean => (t.owners ?? []).some(([u]) => u !== 'unowned') || (t.children ?? []).some(anyOwned)

/** A fold triangle (▾ open / ▸ closed), drawn: the text glyphs render tiny. */
function Tri({ open = false }: { open?: boolean }) {
  return <svg className="tri" viewBox="0 0 10 10" width="10" height="10" aria-hidden><path d={open ? 'M1 2.5h8L5 8z' : 'M2.5 1v8L8 5z'} fill="currentColor" /></svg>
}

function useIsAdmin(): boolean {
  const [admin, setAdmin] = useState(false)
  useEffect(() => {
    let live = true
    void fetch('/api/whoami', { credentials: 'include' }).then(r => r.ok ? r.json() : null).then((w: { admin?: boolean } | null) => { if (live) setAdmin(!!w?.admin) }).catch(() => {})
    return () => { live = false }
  }, [])
  return admin
}

type Row = StagedItem & { name: string; to: string; stat?: PrefixStat }
/** `id` = the lead (oldest) of the stage batches `ids` grouped as one session (`coalesceBatches`). */
type Group = { id: number | null; ids: number[]; batch?: { created_by: string; created_ts: number; note: string | null }; rows: Row[]; emptied?: EmptiedBatch }

/** A session's permalink (its lead batch); several requests say so on hover. */
function SessionLink({ g }: { g: Group }) {
  const a = <a className="batch-permalink" href={`#${batchAnchor(g.id)}`} aria-label={`Link to batch ${g.id}`}>#{g.id}</a>
  if (g.ids.length < 2) return a
  return <Tooltip content={`${g.ids.length} stage requests, each within 15 min of the last (${idRanges(g.ids)})`}>{a}</Tooltip>
}

/** An emptied gesture's fate, as one line: what absorbed it, what was taken
 * back, what was already covered. */
function EmptiedLine({ e, batches, fmtBytes }: { e: EmptiedBatch; batches: Map<number, { created_by: string; created_ts: number }>; fmtBytes: (b: number) => string }) {
  const n = (k: number) => `${k} ${k === 1 ? 'prefix' : 'prefixes'}`
  const parts: ReactNode[] = e.absorbed.map(a => {
    const into = batches.get(a.into)
    return (
      <span key={`a${a.into}`}>
        {n(a.n)} absorbed into <a href={`#${batchAnchor(a.into)}`}>{into ? <>{shortName(into.created_by)}’s batch <Tooltip content={iso(into.created_ts)}><span>{relAgo(into.created_ts)}</span></Tooltip></> : <>batch #{a.into}</>}</a>
      </span>
    )
  })
  if (e.deleted) parts.push(<Tooltip key="d" content="The reviewed snapshot was processed successfully. Newer objects were left alone and require a separate staging review."><span>{n(e.deleted)} completed</span></Tooltip>)
  if (e.deletion) parts.push(<Tooltip key="size" content={`Recorded processing totals from the real runs that completed ${e.deletion.prefixes} of ${e.deleted} prefixes. Generation-specific acknowledgements can include versions already gone, so these totals do not prove reclaimed storage. Earlier attempts and missing bands are excluded; later restores do not change these counts.`}>
    <span>{e.deletion.prefixes < e.deleted && 'at least '}{fmtBytes(e.deletion.bytes)} · {fmtN(e.deletion.objects)} {e.deletion.objects === 1 ? 'object' : 'objects'} processed{e.deletion.prefixes < e.deleted && ' (partial history)'}</span>
  </Tooltip>)
  else if (e.deleted) parts.push(<span key="size">deletion size unavailable</span>)
  if (e.unstaged) parts.push(<span key="u">{n(e.unstaged)} unstaged</span>)
  if (e.covered) parts.push(<span key="c">{n(e.covered)} already covered by a staged ancestor</span>)
  if (!parts.length) parts.push(<span key="none">nothing new (already staged)</span>)
  return <span className="emptied-fate">{parts.map((p, i) => <Fragment key={i}>{i > 0 && ' · '}{p}</Fragment>)}</span>
}

/** The paths a real delete takes, every one reviewable: page through, or copy the whole list out. */
const CONFIRM_SIZES = [50, 200, 500]
function ConfirmList({ rows, fmtBytes }: { rows: Row[]; fmtBytes: (b: number) => string }) {
  const [copied, setCopied] = useState(false)
  const copy = () => void copyText(rows.map(r => r.prefix).join('\n')).then(() => { setCopied(true); setTimeout(() => setCopied(false), 1200) })
  return (
    <Paginated rows={rows} sizes={CONFIRM_SIZES} label="Paths to be deleted">{page => <>
      <div className="dispatch-confirm-head">
        <span className="dim">To be deleted: {fmtN(rows.length)} {rows.length === 1 ? 'path' : 'paths'}</span>
        <Tooltip content="Copy every path, one per line, to review elsewhere"><button type="button" onClick={copy}>{copied ? 'copied ✓' : 'copy all'}</button></Tooltip>
      </div>
      <ul className="dispatch-confirm-list" aria-label="To be deleted">
        {page.map(r => <li key={r.prefix}><code>{r.prefix}</code>{r.stat && <span className="dim"> · {fmtBytes(r.stat.bytes)}</span>}</li>)}
      </ul>
    </>}</Paginated>
  )
}

/** A run control (dry-run, real delete): offered, or shown unavailable with why (`off`: `sizedAtOldScan`), and then with
 *  no handler at all. `aria-disabled`, not `disabled`, as `UndoControl`: a disabled button takes no pointer or focus
 *  events, so its tip could never open; this one opens on hover and focus, and a tap pins it. */
function RunButton({ off, className, disabled, onClick, children }: { off: string | null; className: string; disabled: boolean; onClick: () => void; children: ReactNode }) {
  return off
    ? <Tooltip pinnable content={off}><button type="button" className={className} aria-disabled="true">{children}</button></Tooltip>
    : <button type="button" className={className} disabled={disabled} onClick={onClick}>{children}</button>
}

const SETTLED_SIZES = [20]
const SCANS_POLL_MS = 60_000

export function StagedPage() {
  useDocTitle('Staged')
  const { fmtBytes, units, suffixB } = useUnits()
  const ident = useIdent()
  const admin = useIsAdmin()
  const canStage = useCanStage()

  const [live, setLive] = useState(false)
  const staged = useStagedPlan(live, null)
  const jobs = useExecJobs(live)
  const laptop = DEFAULT_STORE.executor === 'laptop'
  const agent = useCleanupAgent(admin && laptop)
  const agentOffline = !agent.error && agent.data?.ready === false
  const jobList = useMemo(() => jobs.data?.jobs ?? [], [jobs.data])
  const plan = staged.data?.plan ?? null
  const items = useMemo(() => staged.data?.items ?? [], [staged.data])
  const batches = useMemo(() => staged.data?.batches ?? [], [staged.data])
  const emptied = useMemo(() => staged.data?.emptied ?? [], [staged.data])
  const batchById = useMemo(() => new Map(batches.map(b => [b.id, b])), [batches])
  // A stager's row-by-row requests are one session (`batchGroups.ts`): each batch id → its group's lead.
  const sessions = useMemo(() => coalesceBatches(batches), [batches])
  const leadOf = useMemo(() => batchLeads(sessions), [sessions])
  const membersOf = useMemo(() => new Map(sessions.map(g => [g[0].id, g.map(b => b.id)])), [sessions])
  const lead = (id: number) => leadOf.get(id) ?? id
  const runs = useMemo(() => staged.data?.runs ?? [], [staged.data])
  const unstage = useUnstage(plan?.id ?? null)
  const dispatch = useDispatch(plan?.id ?? null)
  const views = useMemo(() => joinRuns(runs, jobList), [runs, jobList])
  // A just-dispatched job before the jobs list shows it (or its executor
  // records its run row — gcs's does that from inside Batch, once the VM is
  // up): shown under the buttons, and it keeps the page polling meanwhile.
  // A job that ended without recording one stops counting.
  const dispatched = dispatch.data?.job_id
  const dispatchedState = dispatched ? jobList.find(j => j.job_id === dispatched)?.state : undefined
  const pendingJob = dispatched && !views.some(v => v.run?.run_id === dispatched || (v.job?.job_id === dispatched && v.run)) && !['SUCCEEDED', 'FAILED', 'CANCELLED'].includes(dispatchedState ?? '') ? dispatched : null
  const pendingState = pendingJob ? dispatchedState : undefined
  const anyLive = !!pendingJob
    || views.some(v => viewLive(v) || v.ops.some(o => LIVE_STATES.has(o.state)) || (v.run && !v.run.finished_ts && !v.job)
      || viewSettling(v, Math.floor(Date.now() / 1000)))
  useEffect(() => setLive(anyLive), [anyLive])
  useSettleEnded(views.some(viewUnsettled), jobs.dataUpdatedAt)
  const history = usePrefixHistory(plan?.id ?? null, anyLive)
  const liveRuns = views.filter(v => v.run?.mode === 'real' && v.run.plan_id === plan?.id && !v.run.finished_ts && (!v.job || viewLive(v)) && v.run.log_dir)
  // Each live run's pinned item set: a row is in a run by this, not by sharing its bucket.
  const liveItemsQs = useRunFiles<RunItems>(liveRuns.map(v => `${runFilesRel(v.run!.log_dir!)}plan.json`), false)
  const progressTargets = liveRuns.flatMap((v, i) => viewBuckets(v).map(bucket => ({ bucket, run: v.run!, items: liveItemsQs[i]?.data, rel: `${runFilesRel(v.run!.log_dir!)}progress/${bucket}.json` })))
  const progressQs = useRunFiles<ProgressFile>(progressTargets.map(t => t.rel), anyLive)
  // What the buckets' soft delete is now: a recorded deletion on one that is off reads "undo unavailable".
  const softDelete = useSoftDeleteNow(CAPS.softDelete)
  const rowExecution = (r: Row) => {
    const ix = liveTargetOf(r.prefix, r.added_ts, progressTargets)
    const progress = ix >= 0 ? progressQs[ix]?.data : null
    return prefixExecution(r.prefix, history.data?.bands ?? [], progress ? { runId: progressTargets[ix].run.run_id, progress } : undefined, Date.now() / 1000, softDelete)
  }

  const runAction = useRunAction()
  const busy = unstage.isPending || dispatch.isPending || runAction.isPending

  // The scan everything on the page is sized at — and the one a dispatch reads.
  // A tab stays open across scans, and a dispatch reads the newest: the list refetches, and `date` follows it unless a scan was picked.
  const scansQ = useQuery<string[]>({
    queryKey: ['staged-scans', store.key],
    queryFn: async () => {
      const r = await fetch(`${store.base}/scans.json`, { credentials: 'include' })
      if (!r.ok) throw new Error(`scans: ${r.status}`)
      return await r.json() as string[]
    },
    refetchInterval: SCANS_POLL_MS,
    refetchOnWindowFocus: true,
    staleTime: SCANS_POLL_MS / 2,
  })
  const scans = useMemo(() => scansQ.data ?? [], [scansQ.data])
  // A scan picked in the menu is in the URL (`?d=`, a history entry as on the map); the newest, which the page
  // follows, is not.
  const [dP, setD] = useUrlState('d', stringParam(), true)
  const date = sizedScan(scans, pickedScan(dP, scans))
  // the newest scan: each item is held to the one it was staged at (`as_of`), so the run lists from the newest and
  // deletes only what that staging scan saw
  const runScan = scans[0] ?? ''
  // Sized at any other scan, the page dispatches nothing, dry or real: the rows that can be checked, the buckets, the
  // machine, the confirm's total and the run row's expected size would all be read at a scan the run doesn't read, and
  // a link can carry the pick. Why, as the run controls say it; null at the newest.
  const noRun = sizedAtOldScan(date, runScan)
  const prefixes = useMemo(() => items.map(it => it.prefix), [items])
  const statsQ = usePrefixes(date, prefixes)
  // Less what a run on this scan has since deleted, as the Slack card counts it.
  const deletionsQ = useScanDeletions(date, anyLive)
  const stats = useMemo(() => statsQ.data && deletionsQ.data ? withoutDeleted(statsQ.data, deletionsQ.data.bands) : undefined, [statsQ.data, deletionsQ.data])
  const sizing = statsQ.isLoading || deletionsQ.isLoading
  const metaQ = useQuery<Meta>({
    queryKey: ['meta', store.key, date],
    queryFn: () => fetch(`${store.base}/${date}/meta.json`).then(r => r.json() as Promise<Meta>),
    enabled: !!date,
    staleTime: Infinity,
  })
  const userIdx = useMemo(() => buildUserIndex(metaQ.data?.users ?? []), [metaQ.data])
  // The review's idle rule (spec `access-log-freshness.md` §C): idle only when a prefix's last read and
  // last write both precede the logs' end (`access.through`), counted from it; no column on a scan
  // published before `through`.
  const access = metaQ.data?.access
  const thru = useMemo(() => readThrough(access), [access])
  const idleOf = useMemo(() => {
    const logged = readLogged(access)
    return (r: { prefix: string, stat?: PrefixStat }) => r.stat ? idleness(r.stat.last_read, mtimeDay(r.stat), access, logged(prefixBucket(r.prefix))) : null
  }, [access])
  const ownerIdx = useOwnerIndex(useOwners(!!store.owners).data)
  const error = unstage.error ?? runAction.error ?? staged.error ?? statsQ.error ?? deletionsQ.error ?? history.error

  const rows: Row[] = useMemo(() => items.map(it => ({ ...it, name: it.prefix, to: `/${prefixToPath(it.prefix)}`, stat: stats?.[it.prefix] })), [items, stats])
  // The view lives in the URL, so a link carries it: `?q=hedy|grace&s=-b`
  // (filter, sort; `-` = descending, `-b` default) and `flat=1` (one table,
  // not one per batch — implied by a filter).
  const [qP, setQ] = useUrlState('q', stringParam())
  const [sP, setS] = useUrlState('s', stringParam())
  const [flatP, setFlat] = useUrlState('flat', boolParam)
  const q = qP ?? ''
  const sort = parseSort(sP) as { k: PrefixSortKey; asc: boolean }
  const onSort = (k: PrefixSortKey) => setS(encodeSort({ k, asc: sort.k === k ? !sort.asc : k === 'name' }))
  // What a row is found by: its prefix, its owners (the ledger's assignee, else
  // the scan's attribution — what the owner(s) column shows) and its stager.
  const filtered = useMemo(() => filterStaged(rows, q, r => {
    const cl = ownerIdx.count ? ownerIdx.assignmentOf(r.prefix, r.kind) : null
    const owners = cl ? [cl.who] : r.stat ? ownerShares({ name: r.name, bytes: r.stat.bytes, objects: r.stat.objects, ...(r.stat.owners ? { owners: r.stat.owners } : {}) }).map(([u]) => u) : []
    return { prefix: r.prefix, owners, stagedBy: r.added_by }
  }, searchName), [rows, q, ownerIdx])
  const shownRows = filtered.rows
  const flat = !!flatP || !!q.trim()

  // Items grouped by staging session (newest first; `coalesceBatches`); items
  // staged before batches existed fall into one "earlier" group. Each group
  // sorts by the table's key.
  const groups: Group[] = useMemo(() => {
    if (flat) return [{ id: -1, ids: [], rows: sortPrefixRows(shownRows, sort.k, sort.asc, r => sort.k === 'idle' ? idleSortKey(idleOf(r)) : r.added_ts) }]
    const byBatch = new Map<number | null, Row[]>()
    for (const r of shownRows) {
      const k = r.batch_id == null ? null : lead(r.batch_id)
      if (!byBatch.has(k)) byBatch.set(k, [])
      byBatch.get(k)!.push(r)
    }
    // Sessions whose prefixes all went (absorbed by a later ancestor, taken
    // back, covered from the start, or nothing new): one folded line each, its
    // members' fates summed. A session with live rows drops its emptied members.
    const gone = new Map<number, EmptiedBatch>()
    for (const e of emptied) {
      const k = lead(e.id)
      if (byBatch.has(k)) continue
      const g = gone.get(k) ?? { ...(batchById.get(k) ?? e), id: k, prefixes: [], staged: 0, covered: 0, absorbed: [], unstaged: 0, deleted: 0, deletion: undefined }
      const absorbed = new Map(g.absorbed.map(a => [a.into, a.n]))
      for (const a of e.absorbed) if (lead(a.into) !== k) absorbed.set(lead(a.into), (absorbed.get(lead(a.into)) ?? 0) + a.n)
      gone.set(k, { ...g, prefixes: [...new Set([...g.prefixes, ...(e.prefixes ?? [])])].sort(), staged: g.staged + e.staged, covered: g.covered + e.covered, unstaged: g.unstaged + e.unstaged, deleted: g.deleted + e.deleted, deletion: addBatchDeletion(g.deletion, e.deletion), absorbed: [...absorbed].map(([into, n]) => ({ into, n })) })
    }
    const ids = (id: number | null) => id == null ? [] : membersOf.get(id) ?? [id]
    return [...[...byBatch.entries()]
      .map(([id, rs]): Group => ({ id, ids: ids(id), batch: id != null ? batchById.get(id) : undefined, rows: sortPrefixRows(rs, sort.k, sort.asc, r => sort.k === 'idle' ? idleSortKey(idleOf(r)) : r.added_ts) })),
      ...[...gone.values()].map((e): Group => ({ id: e.id, ids: ids(e.id), batch: e, rows: [], emptied: e }))]
      .sort((a, b) => (b.batch?.created_ts ?? 0) - (a.batch?.created_ts ?? 0))
  }, [shownRows, batchById, leadOf, membersOf, emptied, sP, flat, idleOf]) // eslint-disable-line react-hooks/exhaustive-deps

  const outcomes = new Map(rows.map(r => {
    const execution = rowExecution(r)
    return [r.prefix, { execution, state: stagedState(r.stat, !!stats, execution) }]
  }))
  const completion = new Map(groups.map(g => [String(g.id ?? 'none'), batchCompletion(g.rows.map(r => outcomes.get(r.prefix)!.state))]))
  const activeRows = rows.filter(r => isCurrentlyStaged(outcomes.get(r.prefix)!.state))
  const activePrefixes = new Set(activeRows.map(r => r.prefix))
  // Which batches are open (`?x=`), each table's page (`?pg=`) and the completed batches' fold (`?done`) are the
  // URL's. A batch's default follows its completion; a choice made here outlives polling, a reload and a shared link.
  const [folds, setFolds] = useUrlState('x', foldsParam)
  const [pages, setPages] = useUrlState('pg', pagesParam)
  const [settledP, setSettledP] = useUrlState('done', settledParam)
  const foldsKey = foldsParam.encode(folds)
  const location = useLocation()
  const navigate = useNavigate()
  const navType = useNavigationType()
  // A `#batch-12` link (a permalink, a Slack thread's): into `?v=batch-12`, with the batch to reveal once it has loaded.
  const [reveal, setReveal] = useState<number | null>(null)
  useEffect(() => {
    const to = sectionOfHash(location.hash)
    if (!to) return
    setReveal(to.batch)
    // The address bar's query, not the router's: use-prms and the spy write it without the router seeing.
    navigate({ pathname: location.pathname, search: adoptSection(window.location.search, to) }, { replace: true })
  }, [location.hash]) // eslint-disable-line react-hooks/exhaustive-deps
  const gkey = (g: Group) => String(g.id ?? EARLIER_KEY)
  const isSettled = (g: Group) => !!g.emptied || completion.get(gkey(g))!.settled
  const defaultFoldKey = groups.map(g => `${gkey(g)}:${completion.get(gkey(g))!.settled}`).join(',')
  // Any member's permalink opens its session.
  const linked = (g: Group) => reveal != null && (g.id === reveal || g.ids.includes(reveal))
  const collapsed = useMemo(() => new Set(groups.filter(g => batchIsCollapsed(isSettled(g), foldOverride(folds, gkey(g)), linked(g), flat)).map(gkey)), [groups, defaultFoldKey, foldsKey, reveal, flat]) // eslint-disable-line react-hooks/exhaustive-deps
  // A fold, written against the batches' defaults: a view that matches them all leaves the URL.
  const writeFolds = (f: typeof folds) => setFolds(settleFolds(f, groups.map(g => [gkey(g), isSettled(g)])))
  const fold = (g: Group, shut: boolean) => writeFolds(setFold(folds, gkey(g), shut, isSettled(g)))
  // Batches with nothing left staged (all deleted, empty at scan, or absorbed
  // by a later batch) fold into one <details> below the live ones.
  const settled = flat ? [] : groups.filter(g => g.emptied || !g.rows.some(r => activePrefixes.has(r.prefix)))
  const liveGroups = groups.filter(g => !settled.includes(g))
  const settledOpen = settledP != null
  const settledPaged = usePaged(settled, SETTLED_SIZES, [settledP ?? 0, setSettledP])
  // The linked batch, shown: its fold opened (unless the link itself says otherwise) and, among the completed
  // ones, their fold opened on its page. Once, when it has loaded; after that the view is the reader's.
  useEffect(() => {
    if (reveal == null || flat) return
    const g = groups.find(linked)
    if (!g) return
    if (foldOverride(folds, gkey(g)) === undefined && isSettled(g)) fold(g, false)
    const i = settled.indexOf(g)
    if (i >= 0) setSettledP(pageOfIndex(i, settledPaged.size))
    setReveal(null)
  }, [reveal, groups, flat]) // eslint-disable-line react-hooks/exhaustive-deps
  const foldable = groups
  const pageSize = flat ? FLAT_PAGE : PAGE
  const pageOf = (g: Group) => Math.min(pages[gkey(g)] ?? 0, Math.max(0, Math.ceil(g.rows.length / pageSize) - 1))
  // What's on screen, in order: the rows selection and j/k walk.
  const visible = useMemo(
    () => groups.flatMap(g => collapsed.has(gkey(g)) ? [] : g.rows.slice(pageOf(g) * pageSize, (pageOf(g) + 1) * pageSize).filter(r => activePrefixes.has(r.prefix))),
    [groups, collapsed, pages, pageSize, activePrefixes], // eslint-disable-line react-hooks/exhaustive-deps
  )
  const sel = useRowSelection(visible, r => r.prefix)
  const tblFocus = useRowSelectionKeys(sel, 'staged', 'Staged')
  const selected = activeRows.filter(it => sel.selected.has(it.prefix)).map(it => it.prefix)
  const mine = (it: StagedItem) => !!ident && it.added_by === ident.email
  const canRemove = (it: StagedItem) => admin || (canStage && mine(it))
  const removable = selected.filter(p => { const it = items.find(i => i.prefix === p); return it ? canRemove(it) : false })

  const [armed, setArmed] = useState(false)
  // a changed selection disarms: the confirm names exactly what goes
  useEffect(() => setArmed(false), [plan?.id, items.length, selected.join('\n')])
  // The confirm names a total at a scan, and the run reads the newest: either moving disarms it.
  useEffect(() => setArmed(false), [runScan, date])
  // The armed confirm, shown: never at an older scan, the render before that disarm lands included.
  const confirming = armed && !noRun
  // What the armed confirm states, and what it sends: dispatch refuses a lower minimum than this.
  const softDeleteMin = useSweepSettings(confirming && CAPS.softDelete)

  // A dispatch may be cut to some of the plan's buckets (`CAPS.bucketCut`):
  // unchecked buckets stay out of the run. The cut's prefixes are what its
  // digest names, so a real run reuses only a dry run of the same cut.
  const [bucketsOff, setBucketsOff] = useState<ReadonlySet<string>>(new Set())
  const perBucket = useMemo(() => {
    const m = new Map<string, { n: number; b: number; o: number }>()
    for (const r of activeRows) {
      const bkt = prefixToPath(r.prefix).split('/')[0]
      const e = m.get(bkt) ?? { n: 0, b: 0, o: 0 }
      e.n++
      e.b += r.stat?.bytes ?? 0
      e.o += r.stat?.objects ?? 0
      m.set(bkt, e)
    }
    return m
  }, [activeRows])
  const planBuckets = [...perBucket.keys()].sort()
  const onBuckets = planBuckets.filter(b => !bucketsOff.has(b))
  const cut = CAPS.bucketCut && onBuckets.length < planBuckets.length ? onBuckets : undefined
  // What a dispatch acts on: the checked rows (in the checked buckets), nothing else (specs/done/delete-what-you-see.md:
  // a real run once deleted a prefix the person had unchecked). An object item goes as `=<key>`.
  const runRows = activeRows.filter(r => sel.selected.has(r.prefix) && onBuckets.includes(prefixToPath(r.prefix).split('/')[0]))
  const runItems = runRows.map(r => (r.kind === 'object' ? `=${r.prefix}` : r.prefix))
  const runTotal = runRows.reduce((t, r) => t + (r.stat?.bytes ?? 0), 0)
  // What the run's row says until its manifest does: display only, nothing a run deletes reads it.
  const expected = stats ? { bytes: runTotal, objects: runRows.reduce((t, r) => t + (r.stat?.objects ?? 0), 0) } : undefined
  // Which path a real run takes (gcs): reuse a dry run of exactly these items at this scan, or a fresh manifest.
  const digestQ = useQuery({
    queryKey: ['items-digest', runItems],
    queryFn: () => itemsDigest(runItems),
    enabled: confirming && DEFAULT_STORE.executor === 'sweep' && runItems.length > 0,
    staleTime: Infinity,
    retry: false,
  })
  const reused = digestQ.data && plan ? reusableDryRun(runs, plan.id, digestQ.data, runScan) : null
  // The executor holds a bucket's manifest in memory: a bucket with tens of
  // millions of planned objects needs the big machine (gcs only).
  const machine = CAPS.bucketCut ? machineFor(Math.max(0, ...onBuckets.map(b => perBucket.get(b)!.o))) : undefined

  const total = (rs: Row[]) => rs.reduce((t, r) => ({ b: t.b + (r.stat?.bytes ?? 0), o: t.o + (r.stat?.objects ?? 0), gone: t.gone + (stats && !r.stat ? 1 : 0) }), { b: 0, o: 0, gone: 0 })
  const activeShownRows = shownRows.filter(r => activePrefixes.has(r.prefix))
  const all = total(activeShownRows)
  const everything = total(activeRows)
  const selRows = activeRows.filter(r => sel.selected.has(r.prefix))
  const selTotal = total(selRows)

  const overlay = (t: TreeNode) => (ownerIdx.count ? applyLedger(t, ownerIdx, store.scheme) : t)
  const shownPrefixes = useMemo(() => activeShownRows.map(r => r.prefix), [activeShownRows])
  const tree = useMemo(() => {
    const t = stats && shownPrefixes.length ? stagedMapTree(shownPrefixes, stats, 'staged') : null
    return t ? overlay(t) : null
  }, [shownPrefixes, stats, ownerIdx]) // eslint-disable-line react-hooks/exhaustive-deps
  const selKey = selected.join('\n')
  const selTree = useMemo(() => {
    const t = stats && selected.length ? stagedMapTree(selected, stats, 'selected') : null
    return t ? overlay(t) : null
  }, [selKey, stats, ownerIdx]) // eslint-disable-line react-hooks/exhaustive-deps
  // Colour by owner when anything staged has one; otherwise (a store without attribution, like cw) by tree, as the
  // staged card does (`og/pages.ts` `stagedCard`), not every cell "unowned" grey.
  const mapMode = useMemo(() => (tree && anyOwned(tree) ? 'user' : 'tree'), [tree])

  const sizesNote = !date ? null : sizing ? 'sizing…' : stats ? null : 'sizes unavailable'
  const loadingContents = items.length > 0 && (!date || sizing || history.isLoading || progressQs.some(query => query.isLoading))
  // A link to a section scrolls it in, following it while the map and sizes land above it; scrolling names the
  // section in view in `?section=` (unless the reader turned the spy off). A member batch's link lands on its session.
  const memberAnchors = useMemo(() => Object.fromEntries([...leadOf].filter(([id, l]) => id !== l).map(([id, l]) => [batchAnchor(id), batchAnchor(l)])), [leadOf])
  const [spy] = useScrollSpyPref()
  useSectionSpy({ sections: SECTIONS, nav: { location, navType }, deps: [batches.length, loadingContents, stats, foldsKey, settledP], aliases: memberAnchors, mode: SECTION_MODE, write: spy === 'on' ? 'replace' : 'off' })
  // Turned off: the section it last wrote leaves the URL (as on the map), so a copied link doesn't open at one no
  // longer in view.
  const spyWas = useRef(spy)
  useEffect(() => {
    const search = dropSection(window.location.search)
    if (spyWas.current === 'on' && spy === 'off' && search !== window.location.search) navigate({ pathname: location.pathname, search }, { replace: true })
    spyWas.current = spy
  }, [spy]) // eslint-disable-line react-hooks/exhaustive-deps
  // The page arrived at a section: a run the link also holds open is part of that view, not where to scroll.
  const [arrived] = useState(() => !!sectionOfHash(window.location.hash) || new URLSearchParams(window.location.search).has(SECTION_KEY))

  const renderGroup = (g: Group) => {
    const k = gkey(g)
    const open = !collapsed.has(k)
    const status = completion.get(k)!
    const t = total(g.rows)
    const pg = pageOf(g)
    const np = Math.max(1, Math.ceil(g.rows.length / pageSize))
    const setPg = (p: number) => setPages({ ...pages, [k]: p })
    // A session the spy names and a link lands on: not the flat table, nor the items from before batches.
    const section = g.id != null && g.id > 0 ? batchAnchor(g.id) : undefined
    const shown = g.rows.slice(pg * pageSize, (pg + 1) * pageSize)
    // Every page of the batch, open or folded.
    const batchKeys = g.rows.filter(r => activePrefixes.has(r.prefix)).map(r => r.prefix)
    if (g.emptied) return (
      <section key={k} id={batchAnchor(g.id)} data-section={section} className={`stage-batch emptied${open ? '' : ' folded'}`}>
        <div className="batch-head">
          <button type="button" className="fold" aria-expanded={open} aria-label={open ? 'collapse completed batch' : 'expand completed batch'}
            onClick={() => fold(g, open)}><Tri open={open} /></button>
          <UserChip who={g.emptied.created_by} size={18} /> staged <Tooltip content={iso(g.emptied.created_ts)}><span>{relAgo(g.emptied.created_ts)}</span></Tooltip>
          <span className="dim">· <EmptiedLine e={g.emptied} batches={batchById} fmtBytes={fmtBytes} /></span>
          <SessionLink g={g} />
          {g.emptied.note && <i className="memo">{g.emptied.note}</i>}
        </div>
        {open && (g.emptied.prefixes.length ? <Paginated rows={g.emptied.prefixes} label="Originally staged prefixes" held={[pages[k] ?? 0, setPg]}>{page => <ul className="batch-prefix-history" aria-label="Originally staged prefixes">
          {page.map(prefix => <li key={prefix}><a href={`/${prefixToPath(prefix)}`}><code>{prefix}</code></a></li>)}
        </ul>}</Paginated> : <p className="dim">Original prefix list unavailable in this batch’s audit history.</p>)}
      </section>
    )
    return (
      <section key={k} id={batchAnchor(g.id)} data-section={section} className={`stage-batch${open ? '' : ' folded'}${status.settled && status.deleted > 0 ? ' completed' : ''}`}>
        {g.id !== -1 && <div className="batch-head">
          {batchKeys.length > 0 && <KeysCheckbox sel={sel} keys={batchKeys} label={`select all ${batchKeys.length} in batch ${g.id ?? 'earlier'}`} />}
          <button type="button" className="fold" aria-expanded={open} aria-label={open ? 'collapse batch' : 'expand batch'}
            onClick={() => fold(g, open)}><Tri open={open} /></button>
          {(status.deleted > 0 || status.empty === g.rows.length) && <span className={`staged-status ${status.deleted > 0 ? 'deleted' : 'empty'}`}>{status.settled && status.deleted > 0 ? '✓ Deleted' : status.deleted > 0 ? `${status.deleted} deleted` : 'Empty at scan'}</span>}
          {g.batch
            ? <><UserChip who={g.batch.created_by} size={18} /> staged <Tooltip content={iso(g.batch.created_ts)}><span>{relAgo(g.batch.created_ts)}</span></Tooltip></>
            : <span className="dim">staged earlier</span>}
          <span className="dim">· {g.rows.length} {g.rows.length === 1 ? 'prefix' : 'prefixes'}{status.deleted > 0 && <> · {status.deleted} with logged deletions</>}{status.empty > 0 && <> · {status.empty} empty at scan</>}{stats && t.b > 0 && <> · {fmtBytes(t.b)} at scan</>}</span>
          {g.id != null && <SessionLink g={g} />}
          {g.batch?.note && <i className="memo">{g.batch.note}</i>}
        </div>}
        {(open || g.id === -1) && (
          <div className="staged-wrap">
            <PrefixTable
              rows={shown}
              sort={sort}
              onSort={onSort}
              shareOf={all.b}
              userIdx={userIdx}
              ownerIdx={ownerIdx}
              loading={sizing}
              extra={[...(thru ? [{
                key: 'idle', label: 'idle', className: 'nb idle', sort: (r: Row) => idleSortKey(idleOf(r)),
                cell: (r: Row) => (i => i == null ? <span className="dim">—</span>
                  : <Tooltip content={i.idle ? `No read or write since, counted from the access logs' end (${thru.label}); at least this long (reads before logging began are unknown)` : `Written on or after the access logs' end (${thru.label}): reads since are not delivered yet, so not idle`}>
                    <span className={i.idle ? '' : 'dim'}>{idleLabel(i)}</span>
                  </Tooltip>)(idleOf(r)),
              }] : []), {
                key: 'execution', label: 'execution / recovery', className: 'nb',
                cell: r => <PrefixRecovery execution={outcomes.get(r.prefix)!.execution} fmtBytes={fmtBytes} />,
              }, {
                key: 'staged', label: 'staged', className: 'nb staged-by', sort: r => r.added_ts,
                cell: r => <>{r.added_by !== g.batch?.created_by && <UserChip who={r.added_by} size={16} />}<TimeCell ts={r.added_ts} /></>,
              }]}
              namePrefix={r => <PrefixStatus {...outcomes.get(r.prefix)!} />}
              lead={{
                header: g.id === -1 && batchKeys.length > 0 ? <KeysCheckbox sel={sel} keys={batchKeys} label="select all" /> : null,
                cell: r => activePrefixes.has(r.prefix) ? <input type="checkbox" checked={sel.selected.has(r.prefix)} onChange={e => sel.setKeys([r.prefix], e.target.checked)} aria-label={`select ${r.prefix}`} /> : null,
              }}
              rowProps={r => { const i = visible.indexOf(r); const state = outcomes.get(r.prefix)!.state; if (i < 0) return { className: `staged-${state}` }; const props = sel.rowProps(i); return { ref: sel.rowRef(i), ...props, className: `${props.className ?? ''} staged-${state}` } }}
              trail={r => activePrefixes.has(r.prefix) && canRemove(r) && <Tooltip content="Unstage this prefix (does not stop a dispatched run)"><button type="button" className="rm" aria-label="Unstage prefix" disabled={busy} onClick={() => unstage.mutate([r.prefix])}>×</button></Tooltip>}
            />
            {np > 1 && (
              <div className="pg">
                <button type="button" disabled={pg === 0} onClick={() => setPg(0)} aria-label="first page">«</button>
                <button type="button" disabled={pg === 0} onClick={() => setPg(pg - 1)} aria-label="previous page">‹</button>
                <span>{pg * pageSize + 1}–{Math.min(g.rows.length, (pg + 1) * pageSize)} of {g.rows.length.toLocaleString('en-US')}</span>
                <button type="button" disabled={pg >= np - 1} onClick={() => setPg(pg + 1)} aria-label="next page">›</button>
                <button type="button" disabled={pg >= np - 1} onClick={() => setPg(np - 1)} aria-label="last page">»</button>
              </div>
            )}
          </div>
        )}
      </section>
    )
  }

  return (
    <main className="staged-page">
      <SiteNav />
      <div className="staged-head">
        <h1>Staged for deletion</h1>
        <span className="who">
          {ident ? <>{admin ? 'admin' : canStage ? 'stager' : 'viewer'} · <UserChip who={ident.email} size={20} /></> : 'not signed in'}
        </span>
      </div>
      <p className="sub">
        Files are not deleted until an admin dispatches a deletion job. Stage prefixes
        from a directory’s table (the trash icon); a memo travels with each gesture.
        {admin ? ` A dry run previews what would be deleted and is optional.${laptop ? ' A real run moves paths to the laptop’s Trash for 7 days.' : DEFAULT_STORE.executor === 'plan-sweep' ? ' A real deletion may be permanent; recovery is not guaranteed.' : ' A real run\'s undo terms are stated before you confirm it.'}` : ' An admin reviews and dispatches from here.'}
      </p>
      {error && <p className="staged-err" role="alert">{error.message}</p>}
      {plan?.note && <p className="plan-note">{plan.note}</p>}

      {staged.isLoading ? <>
        <Skeleton height={140} label="Loading staged paths…" />
      </> : !plan || (!items.length && !groups.length) ? (
        <p className="staged-empty">Nothing is staged.</p>
      ) : (
        <>
          <div className="pp-head">
            <h2>
              {activeRows.length === 0 ? 'Nothing is staged.' : <>{activeShownRows.length !== activeRows.length && <>{activeShownRows.length} of </>}{activeRows.length} staged {activeRows.length === 1 ? 'path' : 'paths'}</>}
              {stats && <> · {fmtBytes(everything.b)} · {fmtN(everything.o)} objects</>}
            </h2>
            {activeRows.length > 0 && <label className="scan-pick">sized at scan <select value={date} onChange={e => setD(pickedSlug(e.target.value, scans))} aria-label="scan">{scans.map(s => <option key={s}>{s}</option>)}</select>
              {sizing ? <Loading label="Sizing prefixes…" /> : sizesNote && <span className="dim"> {sizesNote}</span>}
              {all.gone > 0 && <Tooltip content="Staged prefixes with nothing under them at this scan (already deleted, or never there)."><span className="dim"> · {all.gone} empty</span></Tooltip>}
            </label>}
          </div>

          {tree && <p className="dim staged-sizing-note">Map and size columns are snapshots at the selected scan, not live remaining totals. Execution / recovery updates while a run is active; older jobs report bucket progress only, with exact prefix totals recorded when the run ends.</p>}

          {tree ? <div className={`staged-maps${selTree ? ' two' : ''}`}>
            <section className="staged-map">
              <h3>{q.trim() ? <>staged, matching “{q.trim()}”</> : 'everything staged'}</h3>
              <div className="map-box">
                <Treemap key={`all:${date}`} root={tree} stagedRings={false} mode={mapMode} userIdx={userIdx} dateRange={null} scheme={store.scheme} />
              </div>
            </section>
            {selTree && (
              <section className="staged-map">
                <h3>selected · {selected.length} · {fmtBytes(selTotal.b)}</h3>
                <div className="map-box">
                  <Treemap key={`sel:${date}:${selKey}`} root={selTree} stagedRings={false} mode={mapMode} userIdx={userIdx} dateRange={null} scheme={store.scheme} />
                </div>
              </section>
            )}
          </div> : stats ? <section className="staged-no-map" aria-live="polite">
            <h3>{activeShownRows.length ? 'No sized rectangles to draw' : 'Nothing is staged.'}</h3>
            {activeShownRows.length > 0 && <p>{fmtN(all.o)} zero-byte objects at scan {date}.</p>}
          </section> : sizing ? <Skeleton height={180} label="Sizing staged prefixes…" /> : activeRows.length > 0 ? <p className="dim">{sizesNote ?? 'No size data available.'}</p> : null}

          <div className="staged-filter">
            <input type="search" value={q} onChange={e => setQ(e.target.value || undefined)} placeholder={activeRows.length ? 'filter: hedy|grace, isoflop -nemotron, owner:will, staged-by:david' : 'filter batch history…'}
              aria-label="filter staged prefixes" className={filtered.error ? 'bad' : undefined} />
            {filtered.error && <span className="err">{filtered.error}</span>}
            <Tooltip content={q.trim() ? 'A filter shows one table across batches.' : 'One table per staging gesture (who, when, note), or one table of everything.'}>
              <label className="group-by"><input type="checkbox" checked={!flat} disabled={!!q.trim()} onChange={e => setFlat(!e.target.checked)} /> group by batch</label>
            </Tooltip>
          </div>

          <div className="staged-batches" {...tblFocus}>
            <div className="staged-actions">
              {activeShownRows.length > 0 && <label className="sel-all"><KeysCheckbox sel={sel} keys={shownPrefixes} label={q.trim() ? 'select all matching' : 'select all'} /> {selected.length ? `${selected.length} selected · ${fmtBytes(selTotal.b)}` : 'select'}</label>}
              {sel.selected.size > 0 && <button type="button" onClick={sel.clear}>deselect</button>}
              {removable.length > 0 && (
                <button type="button" disabled={busy} onClick={() => unstage.mutate(removable, { onSuccess: () => sel.clear() })}>unstage {removable.length}</button>
              )}
              {!flat && <span className="fold-all">
                <button type="button" disabled={foldable.every(g => !collapsed.has(gkey(g)))} onClick={() => { if (!settledOpen) setSettledP(0); writeFolds(foldAll(false)) }} aria-label="expand all batches"><Tri open /> all</button>
                <button type="button" disabled={foldable.every(g => collapsed.has(gkey(g)))} onClick={() => writeFolds(foldAll(true))} aria-label="collapse all batches"><Tri /> all</button>
              </span>}
            </div>

            {liveGroups.map(renderGroup)}
            {settled.length > 0 && (
              <details className="staged-settled" open={settledOpen} onToggle={e => { const { open } = e.target as HTMLDetailsElement; if (open !== settledOpen) setSettledP(open ? 0 : null) }}>
                <summary className="dim">{settled.length} completed or no longer staged {settled.length === 1 ? 'batch' : 'batches'}</summary>
                {settledPaged.rows.map(renderGroup)}
                <Pager paged={settledPaged} label="Completed batches" />
              </details>
            )}
          </div>

          {admin && activeRows.length > 0 && (
            <div className="dispatch" id="dispatch">
              <h3>Dispatch</h3>
              {laptop && <CleanupAgentStatus agent={agent.data} error={agent.error} checking={agent.isFetching} recheck={() => { void agent.refetch(); void staged.refetch() }} />}
              {activeRows.length > 0 && CAPS.bucketCut && planBuckets.length > 1 && (
                <details className="dispatch-buckets" open={!!cut}>
                  <summary className="dim">limit this run to some buckets{cut ? <> — <b>{onBuckets.length} of {planBuckets.length}</b> checked</> : ''}</summary>
                  {planBuckets.map(b => {
                    const e = perBucket.get(b)!
                    return (
                      <label key={b} className={bucketsOff.has(b) ? 'off' : undefined}>
                        <input type="checkbox" checked={!bucketsOff.has(b)} onChange={ev => { setArmed(false); setBucketsOff(s => { const n = new Set(s); if (ev.target.checked) n.delete(b); else n.add(b); return n }) }} />
                        {' '}<code>{b}</code> <span className="dim">{e.n} {e.n === 1 ? 'prefix' : 'prefixes'}{stats && <> · {fmtBytes(e.b)}</>}</span>
                      </label>
                    )
                  })}
                  {cut && <p className="dim">Only the checked buckets are read and swept.</p>}
                </details>
              )}
              <div className="dispatch-btns">
                <RunButton off={noRun} className="dry" disabled={busy || agentOffline || !runScan || !runItems.length} onClick={() => dispatch.mutate({ mode: 'dry', date: runScan, sized: date, items: runItems, buckets: cut, machine, expected })}>
                  dry-run {runItems.length ? <>{runItems.length} selected</> : <>(check rows)</>}
                </RunButton>
                {!confirming
                  ? <RunButton off={noRun} className="danger" disabled={busy || agentOffline || !runScan || !runItems.length} onClick={() => setArmed(true)}>real delete{runItems.length ? <> {runItems.length} selected…</> : <> (check rows)</>}</RunButton>
                  : <>
                      <button type="button" className="danger armed" disabled={busy || agentOffline} onClick={() => dispatch.mutate({ mode: 'real', date: runScan, sized: date, items: runItems, buckets: cut, machine, shownMinSoftDeleteDays: softDeleteMin.data?.min_soft_delete_days, expected }, { onSuccess: () => setArmed(false) })}>
                        confirm REAL delete of {runItems.length} {runItems.length === 1 ? 'prefix' : 'prefixes'}{stats && <> · {fmtBytes(runTotal)}</>}
                      </button>
                      <button type="button" onClick={() => setArmed(false)}>cancel</button>
                    </>}
              </div>
              {confirming && DEFAULT_STORE.executor === 'sweep' && (
                <p className="dispatch-path" role="note">
                  {!digestQ.data
                    ? digestQ.isError ? 'Could not work out whether a dry run will be reused (this page needs a secure context).' : 'Checking for a dry run of exactly this selection…'
                    : reused
                      ? <>Reuses dry run <code>{reused.run_id}</code> (this selection, scan <code>{runScan}</code>): deletes the generations it reviewed, and skips any directory it reported as drift.</>
                      : <>No dry run of exactly this selection at scan <code>{runScan}</code>: deletes from a fresh manifest, with no dry run. A directory that gained new writes since the scan still has its older staged files deleted, and the new files survive; a dry run would report that directory as drift instead.</>}
                </p>
              )}
              {confirming && CAPS.softDelete && <UndoTerms min={softDeleteMin} buckets={[...new Set(runRows.map(r => prefixToPath(r.prefix).split('/')[0]))]} />}
              {confirming && <ConfirmList rows={runRows} fmtBytes={fmtBytes} />}
              {dispatch.error && <p className="staged-err" role="alert">{dispatchFailure(dispatch.error)}</p>}
              {pendingJob && (
                <p className="dispatch-pending">
                  Request accepted · <code>{pendingJob}</code> · {(pendingState ?? 'submitted').toLowerCase()}{dispatch.variables?.expected && <> · expected {fmtBytes(dispatch.variables.expected.bytes)} · {fmtN(dispatch.variables.expected.objects)} objects</>}. Completion has not been confirmed. Its run appears below {CAPS.startHint}.
                </p>
              )}
              <p className="dispatch-note dim">{laptop ? 'A real run moves the checked paths and their current contents to Trash on the laptop, retained for 7 days. Sizes are estimates from the scan; space is freed when Trash is emptied. A dry run previews sizes without moving files.' : <>A run acts on the checked rows only. Each is read at the scan it was staged at: objects written since are left alone (re-stage to include them), and anything rewritten since is skipped. A real run doesn't need a dry run first.{machine && <> Runs on <code>{machine}</code>.</>}</>}</p>
            </div>
          )}
        </>
      )}

      <RunsSection
        runs={runs}
        jobs={jobList}
        configured={jobs.data?.configured ?? true}
        jobsError={jobs.error}
        admin={admin}
        busy={busy}
        act={a => runAction.mutate(a)}
        fmtBytes={b => fmtBytesPrecise(b, units, suffixB)}
        refreshing={staged.isFetching || jobs.isFetching}
        placed={arrived}
      />
      <SiteKbd />
    </main>
  )
}
