import { postRewrite, type RewriteOutcome, type RewritePlan } from '@open-athena/thrds'
import { PlanView } from '@open-athena/thrds/plan-view'
import { useMutation, useQueries, useQuery, useQueryClient } from '@tanstack/react-query'
import { type ReactNode, useEffect, useState } from 'react'
import { Link } from 'react-router-dom'
import { stringParam, useUrlState } from 'use-prms'
import { ArmedButton } from './ArmedButton'
import { SiteNav } from './SiteNav'
import { useDocTitle } from './title'
import { DEFAULT_PARAMS, type DigestParams, imageRequest, opText, type QuotaRows, type PreviewBundle, type PreviewReply, type RenderedReply, type ReplyCell, replies as renderReplies } from './digest'
import { decodeParams, encodeParams, jobParams, previewMarks } from './digest/codec'
import { RUNWAY_HUE, type Tok, tokenize } from './digest/mrkdwn'
import { canonicalTemplate, VARIANTS } from './digest/templates'
import './slack.scss'

// /admin/slack (specs/slack-preview-page.md), admin only: the monthly digest's OP as the job posted it (its preview
// bundle, `/api/digest-preview`), beside the same rows re-rendered under other params (`src/digest`, the job's
// renderer ported byte for byte) with their plots drawn by `/api/digest-image`. Candidates live in the URL
// (`?dc=<params>;<params>…`, `digest/codec`), so a comparison is a link. Two panels act (specs/digest-runway-marks.md
// §4): the live settings the job renders under (`/api/digest-settings`, D1), and re-applying the digest to chosen
// messages of the thread (`/api/digest-reapply`: a Batch job running the CLI's selectors, a dry run first). A dry run
// of the OP or of days writes a thrds rewrite plan, reviewed here in thrds' `PlanView` and applied message by message
// (`/api/digest-reapply/<job>/{plan,check,apply}`, specs/done/digest-rewrite-review.md). The thread's reply style is
// switched here too (specs/digest-thread-variant.md): a whole-thread preview under the new style lists what it posts and
// deletes; switching records it (`/api/digest-threads`, with that preview's deletes) and runs the converge that does it.

interface Listing { bundles: { key: string; month: string; channel: string; variant: string }[] }

async function getJson<T>(url: string): Promise<T> {
  const r = await fetch(url, { credentials: 'same-origin' })
  if (!r.ok) throw new Error(r.status === 401 ? 'unauthenticated' : r.status === 403 ? 'admins only' : `HTTP ${r.status}: ${await r.text()}`)
  return (await r.json()) as T
}

function useDebounced<T>(v: T, ms = 400): T {
  const [d, setD] = useState(v)
  useEffect(() => {
    const t = setTimeout(() => setD(v), ms)
    return () => clearTimeout(t)
  }, [v, ms])
  return d
}

/** A plot request drawn by the site (`/api/digest-image`), as an object URL; debounced, one render per distinct request. */
function usePlot(req: Record<string, unknown>) {
  const body = useDebounced(JSON.stringify(req))
  return useQuery({
    queryKey: ['digest-image', body],
    staleTime: Infinity,
    queryFn: async () => {
      const r = await fetch('/api/digest-image', { method: 'POST', credentials: 'same-origin', headers: { 'content-type': 'application/json' }, body })
      if (!r.ok) throw new Error(`plot: HTTP ${r.status}: ${await r.text()}`)
      return URL.createObjectURL(await r.blob())
    },
  })
}

const PLOT = '<plot>'
/** A line, its image's URL normalized (the posted OP names the hosted plot, a candidate the placeholder). */
const norm = (l: string) => l.replace(/^(!\[[^\]]*\])\(.*\)$/, `$1(${PLOT})`)

const ARROW_POINTS = '10,39 58,39 58,23 90,50 58,77 58,61 10,61'

/** A candidate `ArrowMark`: the trend avatars' arrow at `deg`, bare in `color` or white on a `color` disc / chip. */
function PoolMarkSvg({ form, deg, color }: { form: 'bare' | 'disc' | 'chip'; deg: number; color: string }) {
  const arrow = form === 'bare' ? 1 : form === 'disc' ? 0.72 : 0.8
  return (
    <svg className="pool-mark" viewBox="0 0 100 100" aria-label={`${form} ${deg}°`}>
      {form === 'disc' && <circle cx="50" cy="50" r="50" fill={color} />}
      {form === 'chip' && <rect width="100" height="100" rx="20" fill={color} />}
      <polygon points={ARROW_POINTS} fill={form === 'bare' ? color : '#fff'} transform={`rotate(${-deg} 50 50) translate(50 50) scale(${arrow}) translate(-50 -50)`} />
    </svg>
  )
}

/** A candidate's collage avatar: a tile per pool, in its reply's order, each its `runway-hue` color with its arrow. */
function CollageAvatar({ cells }: { cells: ReplyCell[] }) {
  const [gap, cols] = [3, Math.ceil(Math.sqrt(cells.length))]
  const rows = Array.from({ length: Math.ceil(cells.length / cols) }, (_, i) => cells.slice(i * cols, (i + 1) * cols))
  const h = (100 - gap * (rows.length - 1)) / rows.length
  return (
    <svg className="collage" viewBox="0 0 100 100" aria-label="each pool's runway">
      {rows.flatMap((row, y) => row.map((c, x) => {
        const w = (100 - gap * (row.length - 1)) / row.length
        const [left, top] = [x * (w + gap), y * (h + gap)]
        const scale = Math.min(w, h) / 100
        return (
          <g key={`${y}-${x}`}>
            <rect x={left} y={top} width={w} height={h} rx="5" fill={RUNWAY_HUE[c.n - 1]} />
            <polygon points={ARROW_POINTS} fill="#fff" transform={`translate(${left + w / 2} ${top + h / 2}) rotate(${-c.deg}) scale(${scale}) translate(-50 -50)`} />
          </g>
        )
      }))}
    </svg>
  )
}

function Toks({ toks, plot }: { toks: Tok[]; plot: ReactNode }) {
  return <>{toks.map((k, i) => {
    switch (k.t) {
      case 'text': return <span key={i}>{k.s}</span>
      case 'bold': return <b key={i}>{k.s}</b>
      case 'italic': return <i key={i}>{k.s}</i>
      case 'link': return <a key={i} href={k.href} target="_blank" rel="noreferrer">{k.s}</a>
      case 'arrow': return <span key={i} className={`arrow ${k.deg > 0 ? 'up' : k.deg < 0 ? 'down' : 'flat'}`} style={{ transform: `rotate(${-k.deg}deg)` }} title={`arrow_deg${k.deg}`}>➜</span>
      case 'emoji': return <span key={i} title={`:${k.name}:`}>{k.char}</span>
      case 'hue': return <span key={i} className={`hue ${k.shape}`} title={`:${k.name}:`} style={{ background: k.color }} />
      case 'pool': return <PoolMarkSvg key={i} form={k.form} deg={k.deg} color={k.color} />
      case 'image': return <span key={i} className="plot">{plot}</span>
    }
  })}</>
}

/** A plot at full size over the page; a click or Escape closes it. */
function Lightbox({ src, close }: { src: string; close: () => void }) {
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => { if (e.key === 'Escape') close() }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [close])
  return <div className="slack-lightbox" onClick={close} role="dialog" aria-label="plot"><img src={src} alt="plot" /></div>
}

/** An OP as Slack shows it; `live`'s lines given, the lines not among them are marked. The plot opens in a lightbox. */
function Op({ text, plotReq, live }: { text: string; plotReq: Record<string, unknown>; live?: string[] }) {
  const plot = usePlot(plotReq)
  const [big, setBig] = useState(false)
  const img = plot.error ? <span className="err">{plot.error.message}</span>
    : plot.data ? <><img src={plot.data} alt="plot" className="zoomable" onClick={() => setBig(true)} />{big && <Lightbox src={plot.data} close={() => setBig(false)} />}</>
    : <span className="loading">drawing…</span>
  const seen = new Set(live)
  return (
    <div className="slack-op">
      {text.split('\n').map((l, i) => (
        <div key={i} className={`line${live && !seen.has(norm(l)) ? ' changed' : ''}${l ? '' : ' blank'}`}><Toks toks={tokenize(l)} plot={img} /></div>
      ))}
    </div>
  )
}

const CHANNEL_ID = /^[CG][A-Z0-9]{6,}$/

/** Channels as the page names them: `#name` (`/api/slack-channel`, the bot's `conversations.info`), or the ID while that
 *  loads or when Slack can't say. */
function useChannelLabels(ids: string[]): Record<string, string> {
  const uniq = [...new Set(ids)]
  const qs = useQueries({
    queries: uniq.map(id => ({
      queryKey: ['slack-channel', id], enabled: CHANNEL_ID.test(id), staleTime: Infinity, retry: false,
      queryFn: () => getJson<{ name: string | null }>(`/api/slack-channel?id=${encodeURIComponent(id)}`),
    })),
  })
  return Object.fromEntries(uniq.map((id, i) => {
    const name = qs[i]?.data?.name
    return [id, name ? `#${name}` : id]
  }))
}
const useChannelLabel = (id: string): string => useChannelLabels([id])[id] ?? id

/** A channel in running text: `#name`, or its ID in code until the name is known. */
function Channel({ id }: { id: string }) {
  const label = useChannelLabel(id)
  return label === id ? <code>{id}</code> : <span className="slack-channel">{label}</span>
}

/** A reply as Slack shows it: its sender (name + avatar, or emoji icon) over its body. */
function Reply({ r, changed }: { r: PreviewReply | RenderedReply; changed?: boolean }) {
  const cells = 'icon_cells' in r ? r.icon_cells : undefined
  const icon = cells ? <CollageAvatar cells={cells} /> : r.icon_url ? <img src={r.icon_url} alt="" /> : <span className="emoji-icon"><Toks toks={tokenize(r.icon_emoji ?? '')} plot={null} /></span>
  return (
    <div className={`slack-reply${changed ? ' changed' : ''}`}>
      <div className="avi">{icon}</div>
      <div><div className="sender"><Toks toks={tokenize(r.username)} plot={null} /></div>
        <div className="body">{r.body.split('\n').map((l, i) => <div key={i}><Toks toks={tokenize(l)} plot={null} /></div>)}</div></div>
    </div>
  )
}

/** The month's replies in Slack's order, oldest first (the bundle lists them newest first, `digest.replies_json`): the
 *  latest few, the earlier ones behind a toggle above them, as Slack collapses a long thread. */
function Replies({ replies, live, note }: { replies: (PreviewReply | RenderedReply)[]; live?: PreviewReply[]; note?: ReactNode }) {
  const [all, setAll] = useState(false)
  const ordered = [...replies].reverse()
  const hidden = all ? 0 : Math.max(0, ordered.length - REPLIES_SHOWN)
  return (
    <div className="slack-replies">
      <h3>Replies <span className="dim">({replies.length})</span></h3>
      {note}
      {ordered.length > REPLIES_SHOWN && <button onClick={() => setAll(!all)}>{all ? 'fewer' : `${hidden} earlier ${hidden === 1 ? 'reply' : 'replies'}`}</button>}
      {ordered.slice(hidden).map(r => {
        const l = live?.find(x => x.key === r.key)
        return <Reply key={r.key} r={r} changed={!!live && (l?.username !== r.username || l?.body !== r.body || l?.icon_url !== r.icon_url)} />
      })}
    </div>
  )
}
const REPLIES_SHOWN = 4

const HEADLINES: [string, DigestParams['headline']][] = [['mtd · window', ['mtd', 'window']], ['window · mtd', ['window', 'mtd']], ['mtd only', ['mtd']], ['window only', ['window']], ['none', []]]

const ARROW_MARK_OPTIONS = <>
  <option value="arrow">A: arrow, runway color (preview)</option>
  <option value="arrow-disc">B: white arrow on runway disc (preview)</option>
  <option value="arrow-chip">C: white arrow on runway square</option>
  <option value="arrow-circle">D: trend arrow + runway circle (preview)</option>
</>
const POOL_MARK_OPTIONS = <>
  <option value="runway">🔴🟠🟡🟢 by runway</option><option value="runway-hue">:runway-1…8: by runway</option>{ARROW_MARK_OPTIONS}
</>

function Controls({ p, set }: { p: DigestParams; set: (p: DigestParams) => void }) {
  const num = (v: string, lo: number, hi: number) => Math.min(hi, Math.max(lo, Number(v) || lo))
  return (
    <div className="slack-controls">
      <label>window <input type="number" min={1} max={92} value={p.windowDays} onChange={e => set({ ...p, windowDays: num(e.target.value, 1, 92) })} /> d</label>
      <label>today at <input type="number" min={0.05} max={1} step={0.05} value={p.todayAt[0]} onChange={e => set({ ...p, todayAt: [Math.min(num(e.target.value, 0.05, 1), p.todayAt[1]), p.todayAt[1]] })} />
        → <input type="number" min={0.05} max={1} step={0.05} value={p.todayAt[1]} onChange={e => set({ ...p, todayAt: [p.todayAt[0], Math.max(num(e.target.value, 0.05, 1), p.todayAt[0])] })} /></label>
      <label>diff <select value={p.diff} onChange={e => set({ ...p, diff: e.target.value as DigestParams['diff'] })}>
        <option value="window">window</option><option value="mtd">month-to-date</option></select></label>
      <label>headline <select value={p.headline.join()} onChange={e => set({ ...p, headline: HEADLINES.find(([, h]) => h.join() === e.target.value)![1] })}>
        {HEADLINES.map(([l, h]) => <option key={l} value={h.join()}>{l}</option>)}</select></label>
      <label>weeks <select value={p.weeks} onChange={e => set({ ...p, weeks: e.target.value as DigestParams['weeks'] })}>
        <option value="window">window's</option><option value="month">month's</option></select></label>
      <label>layout <select value={p.layout} onChange={e => set({ ...p, layout: e.target.value as DigestParams['layout'] })}>
        <option value="primary">primary + others</option>
        <option value="pools">a line per pool</option>
      </select></label>
      <label>quotas <select value={p.quotas} onChange={e => set({ ...p, quotas: e.target.value as DigestParams['quotas'] })}>
        <option value="off">off</option><option value="circles">line, 🔴🟠🟡🟢 by fill</option><option value="runway">line, 🔴🟠🟡🟢 by runway</option><option value="runway-hue">line, :runway-1…8: by runway</option>{ARROW_MARK_OPTIONS}</select></label>
      <label>plot <select value={p.plot} onChange={e => set({ ...p, plot: e.target.value as DigestParams['plot'] })}>
        <option value="usage">usage vs quota</option><option value="pools">% of each quota</option></select></label>
      <label>red at <input type="number" min={1} max={100} value={p.alertAt} onChange={e => set({ ...p, alertAt: num(e.target.value, 1, 100) })} />%</label>
      <label>reply marks <select value={p.replyMarks ?? ''} onChange={e => set({ ...p, replyMarks: (e.target.value || undefined) as DigestParams['replyMarks'] })}>
        <option value="">as rendered</option>
        <option value="warning">⚠️ over the alert share</option><option value="circles">🔴🟠🟡🟢 by fill</option>{POOL_MARK_OPTIONS}</select></label>
      <label>reply headline <select value={p.replyTotal === undefined ? '' : p.replyTotal ? 'total' : 'primary'} onChange={e => set({ ...p, replyTotal: e.target.value === '' ? undefined : e.target.value === 'total' })}>
        <option value="">as rendered</option><option value="primary">primary</option><option value="total">every bucket</option></select></label>
      <label><input type="checkbox" checked={!!p.replyLines} onChange={e => set({ ...p, replyLines: e.target.checked || undefined })} /> reply pools on their own lines</label>
      <label><input type="checkbox" checked={!!p.replyCollage} onChange={e => set({ ...p, replyCollage: e.target.checked || undefined })} /> reply avatar: collage of pools</label>
    </div>
  )
}

interface Settings { template: string; params: string; quota_marks: string; variant: string | null; updated_by: string; updated_at: number }
interface Run { job_id: string; month: string; channel: string; target: string; dry_run: boolean; params: string | null; quota_marks: string | null; variant: string | null; actor: string; ts: number }
interface SwitchPlan {
  from: string; to: string; notes?: string[]; thread_read?: boolean; links_checked?: boolean
  edit?: { key: string; ts: string; to: string; was: string; headline: string }[]
  post: { key: string; scan: string; headline: string }[]
  delete: { key: string; ts: string; reactions?: { name: string; count: number }[]; replies?: number; files?: number; links?: { channel: string; author: string; permalink: string }[] | null }[]
  reorder?: { ts: string; user: string }[]
}
interface RunDetail { run: Run; status: string | null; output: string | null; switch: SwitchPlan | null }
interface Thread { variant: string; deletes: string[]; plan_job: string; updated_by: string; updated_at: number }
type Form = { params: string; quota_marks: string; variant: string | null }

const MARKS = ['warning', 'circles', 'runway', 'runway-hue']
const DONE = ['SUCCEEDED', 'FAILED', 'DELETION_IN_PROGRESS']
const when = (ts: number) => new Date(ts * 1000).toISOString().slice(0, 16).replace('T', ' ') + 'Z'

async function send<T>(url: string, method: string, body: unknown): Promise<T> {
  const r = await fetch(url, { method, credentials: 'same-origin', headers: { 'content-type': 'application/json' }, body: JSON.stringify(body) })
  const j = await r.json().catch(() => ({})) as T & { error?: string }
  if (!r.ok) throw new Error(j.error ?? `HTTP ${r.status}`)
  return j
}

/** The live settings: what the job renders the OP (`params`) and replies (`quota_marks`) under, over its file's. */
function LiveSettings({ b, cands, form, setForm }: { b: PreviewBundle; cands: string[]; form: Form; setForm: (f: Form) => void }) {
  const qc = useQueryClient()
  const template = b.cfg.template
  const s = useQuery({ queryKey: ['digest-settings', template], queryFn: () => getJson<{ settings: Settings | null }>(`/api/digest-settings?template=${template}`) })
  const save = useMutation({
    mutationFn: () => send<{ settings: Settings }>('/api/digest-settings', 'PUT', { template, ...form }),
    onSuccess: () => qc.invalidateQueries({ queryKey: ['digest-settings', template] }),
  })
  const cur = s.data?.settings
  // the form starts from the live row (none: the bundle's params; reply marks unknown to the page until set)
  const [seeded, setSeeded] = useState(false)
  useEffect(() => {
    if (!seeded && cur) { setForm({ params: cur.params, quota_marks: cur.quota_marks, variant: cur.variant }); setSeeded(true) }
  }, [cur, seeded, setForm])
  return (
    <section className="slack-act">
      <h2>Live settings</h2>
      <p className="dim">
        {s.isLoading ? 'Loading…' : cur
          ? <>The job renders under params <code>{cur.params || '(defaults)'}</code> and quota marks <code>{cur.quota_marks}</code>; a new month's thread starts as <code>{cur.variant ?? "the config file's style"}</code> (set by {cur.updated_by}, {when(cur.updated_at)}).</>
          : <>No live settings: the job uses its config file's (this bundle was rendered under params <code>{b.params || '(defaults)'}</code>).</>}
        {' '}A change applies from the next converge (the next scan, or a re-apply below).
      </p>
      {s.error && <p className="err">{s.error.message}</p>}
      <div className="slack-controls">
        <label>OP params <input className="wide" value={form.params} onChange={e => setForm({ ...form, params: e.target.value })} placeholder="(defaults)" /></label>
        {cands.map((c, i) => {
          const op = jobParams(c)
          const p = decodeParams(c)
          return previewMarks(p) ? <span key={i} className="dim">candidate {i + 1}: preview marks, no emoji yet</span>
            : <button key={i} onClick={() => setForm({ ...form, params: op })} disabled={form.params === op}>candidate {i + 1}'s</button>
        })}
        <label>reply marks <select value={form.quota_marks} onChange={e => setForm({ ...form, quota_marks: e.target.value })}>
          {MARKS.map(m => <option key={m} value={m}>{m}</option>)}</select></label>
        <label>new months' style <select value={form.variant ?? ''} onChange={e => setForm({ ...form, variant: e.target.value || null })}>
          <option value="">the config file's</option>
          {(VARIANTS[canonicalTemplate(template) ?? 'quota'] ?? []).map(v => <option key={v} value={v}>{v}</option>)}</select></label>
        <ArmedButton label="save" confirm={`save as live (${template})?`} disabled={save.isPending || (cur?.params === form.params && cur?.quota_marks === form.quota_marks && (cur?.variant ?? null) === form.variant)} onClick={() => save.mutate()} />
      </div>
      {save.error && <p className="err">{save.error.message}</p>}
    </section>
  )
}

/** A run's status, polled until it's done (`/api/digest-reapply?job=`). */
function useRun(job: string | null) {
  return useQuery({
    queryKey: ['digest-reapply', job], enabled: !!job,
    queryFn: () => getJson<RunDetail>(`/api/digest-reapply?job=${job}`),
    refetchInterval: q => (q.state.data && DONE.includes(q.state.data.status ?? '') ? false : 5000),
  })
}

/** What deleting a reply loses: its reactions, its own replies and files, and the links to it found elsewhere. */
function lost(d: SwitchPlan['delete'][number]): string {
  return [
    ...(d.reactions?.length ? [d.reactions.map(r => `:${r.name}: ${r.count}`).join(' ')] : []),
    ...(d.replies ? [`${d.replies} replies of its own`] : []),
    ...(d.files ? [`${d.files} file(s)`] : []),
    ...(d.links?.length ? [`linked from ${d.links.map(l => `#${l.channel} by ${l.author}`).join(', ')}`] : []),
  ].join('; ')
}

/** The thread's reply style (specs/digest-thread-variant.md): what it was posted as, an admin's switch if one is set,
 *  and switching it: a whole-thread preview under the new style lists the replies it posts and the ones it deletes;
 *  "switch" records the switch with exactly those deletes (`PUT /api/digest-threads`), then runs the converge that does
 *  it. A failed or interrupted switch is finished by the next scheduled converge, deleting only the listed replies. */
function ThreadStyle({ b }: { b: PreviewBundle }) {
  const qc = useQueryClient()
  const styles = VARIANTS[canonicalTemplate(b.cfg.template) ?? 'quota'] ?? []
  const [to, setTo] = useState(styles.find(v => v !== b.variant) ?? b.variant)
  const [preview, setPreview] = useState<string | null>(null)
  const [real, setReal] = useState<string | null>(null)
  const [reorder, setReorder] = useState(false)
  const key = ['digest-threads', b.channel, b.month]
  const row = useQuery({ queryKey: key, queryFn: () => getJson<{ thread: Thread | null }>(`/api/digest-threads?channel=${b.channel}&month=${b.month}`) })
  const pre = useRun(preview)
  const done = useRun(real)
  // A preview the site does itself (`DIGEST_CFN = "1"`) comes back with its Slack job, which the page steps until done.
  const dry = useMutation({
    mutationFn: async () => {
      const res = await send<{ run: Run; job?: SlackJob }>('/api/digest-reapply', 'POST', { month: b.month, channel: b.channel, target: 'thread', dry_run: true, variant: to })
      setPreview(res.run.job_id)
      setReal(null)
      if (res.job) await driveJob(async () => res.job!, () => qc.invalidateQueries({ queryKey: ['digest-reapply', res.run.job_id] }))
      return res
    },
    onSuccess: ({ run }) => { qc.invalidateQueries({ queryKey: ['digest-reapply', run.job_id] }) },
  })
  const plan = pre.data?.status === 'SUCCEEDED' ? pre.data.switch : null
  const edits = plan?.edit ?? []
  const moved = plan?.reorder ?? []
  const lossy = (plan?.delete ?? []).filter(d => lost(d))
  // Where the site converges the thread itself (`DIGEST_CFN = "1"`), the switch runs there and now, a step a request;
  // else a Batch job runs it (`/api/digest-reapply`).
  const site = useQuery({ queryKey: ['slack-jobs'], queryFn: () => getJson<{ mode: string | null; jobs: SlackJob[] }>('/api/slack-jobs'), retry: false })
  const [siteJob, setSiteJob] = useState<SlackJob | null>(null)
  const go = useMutation({
    mutationFn: async () => {
      await send('/api/digest-threads', 'PUT', { channel: b.channel, month: b.month, variant: to, plan_job: preview, allow_reorder: reorder })
      if (site.data?.mode === 'live') {
        const j = await driveJob(async () => (await send<{ job: SlackJob }>('/api/slack-jobs', 'POST', { kind: 'digest-converge', month: b.month })).job,
          () => qc.invalidateQueries({ queryKey: ['slack-jobs'] }))
        setSiteJob(j)
        return null
      }
      return send<{ run: Run }>('/api/digest-reapply', 'POST', { month: b.month, channel: b.channel, target: 'thread', dry_run: false })
    },
    onSuccess: res => { if (res) setReal(res.run.job_id); qc.invalidateQueries({ queryKey: key }); qc.invalidateQueries({ queryKey: ['digest-reapply'] }) },
  })
  const t = row.data?.thread
  return (
    <section className="slack-act">
      <h2>Reply style</h2>
      <p className="dim">
        {b.month}'s thread was last converged as <code>{b.variant}</code>.
        {t && <> An admin set it to <code>{t.variant}</code> ({t.updated_by}, {when(t.updated_at)}){t.variant !== b.variant && ': the switch is pending (the switch job, or the next scheduled converge, finishes it)'}.</>}
        {' '}Switching posts the new style's replies into the same thread, then deletes the old style's: only the ones its preview listed.
      </p>
      {row.error && <p className="err">{row.error.message}</p>}
      <div className="slack-controls">
        <label>style <select value={to} onChange={e => { setTo(e.target.value); setPreview(null) }}>
          {styles.map(v => <option key={v} value={v}>{v}{v === b.variant ? ' (current)' : ''}</option>)}</select></label>
        <button disabled={dry.isPending || to === b.variant} onClick={() => dry.mutate()}>preview the switch</button>
      </div>
      {dry.error && <p className="err">{dry.error.message}</p>}
      {preview && pre.data && !plan && <div className="slack-run">
        <p className="dim"><code>{preview}</code>: {pre.data.status ?? 'status unknown'}{!DONE.includes(pre.data.status ?? '') && ' …'}</p>
        <pre>{pre.data.output ?? '(no output yet)'}</pre>
      </div>}
      {plan && <div className="slack-switch">
        <p>Switching {b.month} from <code>{plan.from}</code> to <code>{plan.to}</code> edits <b>{edits.length}</b> replies in place, posts <b>{plan.post.length}</b> and deletes <b>{plan.delete.length}</b>.</p>
        {(plan.notes ?? []).map(n => <p key={n} className="dim">{n}</p>)}
        {edits.length > 0 && <details open={edits.length <= 8}><summary>To edit in place ({edits.length}, sender unchanged, kept where they are)</summary>
          <ul>{edits.map(e => <li key={e.ts}><code>{e.key}</code> <span className="dim">{e.was}</span> → <Toks toks={tokenize(e.headline)} plot={null} /></li>)}</ul></details>}
        <details open={plan.post.length <= 8}><summary>To post ({plan.post.length})</summary>
          <ul>{plan.post.map(p => <li key={p.key}><code>{p.key}</code> <Toks toks={tokenize(p.headline)} plot={null} /></li>)}</ul></details>
        <details open><summary>To delete ({plan.delete.length})</summary>
          <ul className={lossy.length ? '' : 'cols'}>{plan.delete.map(d => <li key={d.ts}><code>{d.key}</code> <span className="dim">{d.ts}</span>{lost(d) && <> · <span className="err">{lost(d)}</span></>}</li>)}</ul></details>
        {plan.thread_read === false && <p className="err">The thread wasn't read (no Slack token): people's replies it would move, and what deleted replies lose, weren't checked.</p>}
        {plan.delete.length > 0 && !plan.links_checked && <p className="err">Links to the deleted replies weren't checked (no <code>SLACK_SEARCH_TOKEN</code>): a link elsewhere would break.</p>}
        {moved.length > 0 && <div className="err">
          <p>{moved.length} of people's replies would end up above the new replies (Slack only appends to a thread):</p>
          <ul>{moved.map(m => <li key={m.ts}><code>{m.ts}</code> by <code>{m.user}</code></li>)}</ul>
          <label><input type="checkbox" checked={reorder} onChange={e => setReorder(e.target.checked)} /> allow reorder</label>
        </div>}
        <ArmedButton label={`switch to ${plan.to}`} disabled={go.isPending || !!real || (moved.length > 0 && !reorder)}
          confirm={[edits.length ? `edit ${edits.length} replies in place, ` : '', `post ${plan.post.length} ${plan.to} replies, then delete ${plan.delete.length} ${plan.from} replies`,
            moved.length ? `, moving ${moved.length} of people's replies above the new ones` : '', `? Deletes can't be undone.`].join('')}
          onClick={() => go.mutate()} />
        {go.error && <p className="err">{go.error.message}</p>}
      </div>}
      {go.isPending && site.data?.mode === 'live' && <p className="dim">Switching in the site, a step at a time (see "Site converges" below) …</p>}
      {siteJob && <p className={siteJob.state === 'failed' ? 'err' : 'dim'}>The site's converge <code>{siteJob.id}</code>: {siteJob.state}{siteJob.error ? ` (${siteJob.error})` : ''}.</p>}
      {real && done.data && <div className="slack-run">
        <p className="dim"><code>{real}</code>: {done.data.status ?? 'status unknown'}{!DONE.includes(done.data.status ?? '') && ' …'}</p>
        <pre>{done.data.output ?? '(no output yet)'}</pre>
      </div>}
    </section>
  )
}

/** A dry run's rewrite plan (`/api/digest-reapply/<job>/plan`) in thrds' review: each message before and after, and the
 *  selected edits checked (re-read, nothing written) or applied in place, 10 to a request. */
export function Review({ job, permalink, channel }: { job: string; permalink: string | null; channel: string }) {
  const plan = useQuery({
    queryKey: ['digest-reapply', job, 'plan'], staleTime: Infinity, retry: false,
    queryFn: () => getJson<{ path: string; plan: RewritePlan }>(`/api/digest-reapply/${job}/plan`),
  })
  // every channel the plan names, so the review's thread heads read `#name` too (the ID on hover)
  const labels = useChannelLabels([channel, ...(plan.data?.plan.actions.map(a => a.channel) ?? [])])
  const channelLabel = labels[channel] ?? channel
  const channelName = (id: string) => (labels[id] && labels[id] !== id ? labels[id] : undefined)
  // the workspace's custom emoji (`/api/slack-emoji`: name → image URL), so `:runway-3:` shows as Slack draws it; until
  // it answers (or when it can't read them), each shows as its name
  const emoji = useQuery({
    queryKey: ['slack-emoji'], staleTime: 5 * 60_000, retry: false,
    queryFn: () => getJson<{ emoji: Record<string, string> }>('/api/slack-emoji'),
  })
  const [outcomes, setOutcomes] = useState<Record<string, RewriteOutcome>>({})
  const [error, setError] = useState<string | null>(null)
  const record = (os: RewriteOutcome[]) => setOutcomes(cur => ({ ...cur, ...Object.fromEntries(os.map(o => [o.ts, o])) }))
  const run = (op: 'check' | 'apply') => async (sel: { ts: string }[]) => {
    setError(null)
    try {
      await postRewrite(`/api/digest-reapply/${job}/${op}`, sel.map(a => a.ts), { onOutcomes: record })
    } catch (e) {
      setError((e as Error).message)
    }
  }
  // the workspace's permalinks: `https://<workspace>.slack.com/archives/<channel>/p<ts without the dot>`
  const workspace = permalink?.replace(/\/archives\/.*$/, '')
  if (plan.error) return <p className="err">{plan.error.message}</p>
  if (!plan.data) return <p className="loading">Loading the plan…</p>
  return (
    <div className="slack-review">
      <p className="dim">Review: {plan.data.path.split(' · ').map(x => (x === channel ? channelLabel : x)).join(' · ')}. Check re-reads the selected messages and writes nothing; apply edits them in place, refusing any that changed since this preview.</p>
      {error && <p className="err">{error}</p>}
      <PlanView plan={plan.data.plan} outcomes={outcomes} onCheck={run('check')} onApply={run('apply')} emoji={emoji.data?.emoji} channelName={channelName}
        messageHref={a => workspace ? `${workspace}/archives/${a.channel}/p${a.ts.replace('.', '')}${a.thread_ts ? `?thread_ts=${a.thread_ts}&cid=${a.channel}` : ''}` : undefined} />
    </div>
  )
}

/** Re-apply the digest to chosen messages of the thread: a dry run lists what would change; the OP's or days' is reviewed
 *  and applied here message by message, a whole-thread run converges as the cron does. */
function Reapply({ b, form }: { b: PreviewBundle; form: Form }) {
  const qc = useQueryClient()
  const [channel, setChannel] = useState(b.channel)
  // the name of what's typed, asked for once typing stops, not per keystroke
  const [settled, setSettled] = useState(channel)
  useEffect(() => {
    const t = setTimeout(() => setSettled(channel), 500)
    return () => clearTimeout(t)
  }, [channel])
  const settledLabel = useChannelLabel(settled)
  const channelLabel = settled === channel ? settledLabel : channel
  const [kind, setKind] = useState<'op' | 'days' | 'thread'>('op')
  const [from, setFrom] = useState(`${b.month}-01`)
  const [to, setTo] = useState(`${b.month}-01`)
  const [underForm, setUnderForm] = useState(true)
  const [job, setJob] = useState<string | null>(null)
  const target = kind === 'days' ? (from === to ? from : `${from}..${to}`) : kind
  const runs = useQuery({ queryKey: ['digest-reapply'], queryFn: () => getJson<{ runs: Run[] }>('/api/digest-reapply') })
  const detail = useQuery({
    queryKey: ['digest-reapply', job], enabled: !!job,
    queryFn: () => getJson<RunDetail>(`/api/digest-reapply?job=${job}`),
    refetchInterval: q => (q.state.data && DONE.includes(q.state.data.status ?? '') ? false : 5000),
  })
  const go = useMutation({
    // A dry run the site does itself (`DIGEST_CFN = "1"`) comes back with its Slack job, which the page steps until done.
    mutationFn: async (dry: boolean) => {
      const res = await send<{ run: Run; job?: SlackJob }>('/api/digest-reapply', 'POST', {
        month: b.month, channel, target, dry_run: dry, ...(underForm ? { params: form.params, quota_marks: form.quota_marks } : {}),
      })
      setJob(res.run.job_id)
      qc.invalidateQueries({ queryKey: ['digest-reapply'] })
      if (res.job) await driveJob(async () => res.job!, () => qc.invalidateQueries({ queryKey: ['digest-reapply', res.run.job_id] }))
      return res
    },
    onSuccess: ({ run }) => { qc.invalidateQueries({ queryKey: ['digest-reapply', run.job_id] }) },
  })
  const days = { min: `${b.month}-01`, max: `${b.month}-31` }
  return (
    <section className="slack-act">
      <h2>Re-apply</h2>
      <p className="dim">Re-renders exactly the chosen messages of {b.month}'s thread (no new replies, no alert) (a dry run in the site where it converges the digest, else a Batch job, ~2 min), then lists them for review below: pick the edits to apply, each re-checked against the message first. A whole-thread run converges as the cron does.</p>
      <div className="slack-controls">
        <label>channel <input className="wide" value={channel} onChange={e => setChannel(e.target.value.trim())} />{channelLabel !== channel && <> {channelLabel}</>}</label>
        <label>what <select value={kind} onChange={e => setKind(e.target.value as typeof kind)}>
          <option value="op">the OP</option><option value="days">replies of days…</option><option value="thread">the whole thread</option></select></label>
        {kind === 'days' && <>
          <input type="date" {...days} value={from} onChange={e => { setFrom(e.target.value); if (e.target.value > to) setTo(e.target.value) }} />
          → <input type="date" {...days} value={to} min={from} onChange={e => setTo(e.target.value)} />
        </>}
        <label><input type="checkbox" checked={underForm} onChange={e => setUnderForm(e.target.checked)} /> under the form's settings above (else the live ones)</label>
        <button disabled={go.isPending} onClick={() => go.mutate(true)}>preview (dry run)</button>
        {kind === 'thread' && <ArmedButton label="converge" confirm={`converge the whole thread in ${channelLabel}?`} disabled={go.isPending} onClick={() => go.mutate(false)} />}
      </div>
      {go.error && <p className="err">{go.error.message}</p>}
      {runs.data && runs.data.runs.length > 0 && (
        <ul className="slack-runs">
          {runs.data.runs.map(r => (
            <li key={r.job_id}><button className={job === r.job_id ? 'on' : ''} onClick={() => setJob(r.job_id)}>{when(r.ts)}</button>
              {' '}{r.dry_run ? 'preview' : <b>apply</b>} {r.target} in <Channel id={r.channel} />
              {(r.params !== null || r.quota_marks !== null) && <> under <code>{r.params || '(defaults)'}</code> / <code>{r.quota_marks}</code></>}
              {r.variant !== null && <> as <code>{r.variant}</code></>} · {r.actor}</li>
          ))}
        </ul>
      )}
      {job && detail.data && <div className="slack-run">
        <p className="dim"><code>{job}</code>: {detail.data.status ?? 'status unknown'}{!DONE.includes(detail.data.status ?? '') && ' …'}</p>
        {detail.data.status === 'SUCCEEDED' && detail.data.run.dry_run && detail.data.run.target !== 'thread' ? <>
          <Review job={job} permalink={b.permalink} channel={detail.data.run.channel} />
          <details><summary>The job's output</summary><pre>{detail.data.output ?? '(none)'}</pre></details>
        </> : <pre>{detail.data.output ?? '(no output yet)'}</pre>}
      </div>}
      {detail.error && <p className="err">{detail.error.message}</p>}
    </section>
  )
}

function Bundle({ b, cands, setCands }: { b: PreviewBundle; cands: string[]; setCands: (c: string[]) => void }) {
  const links = { plotUrl: PLOT, prevUrl: b.prev_url, nextUrl: b.next_url ?? null }
  // the bundle's params (absent or '' = the defaults) are what the OP was rendered under
  const posted = b.params ?? ''
  const rerender = opText(b.rows, b.month, b.cfg, { ...links, plotUrl: b.plot_url === null ? null : PLOT }, decodeParams(posted))
  const matches = rerender.split('\n').map(norm).join('\n') === b.op.split('\n').map(norm).join('\n')
  const live = b.op.split('\n').map(norm)
  const [form, setForm] = useState<Form>({ params: posted, quota_marks: 'runway', variant: null })
  const replyCfg = b.rows.template === 'quota' ? b.reply : null
  const candReplies = (p: DigestParams) => replyCfg ? renderReplies(b.rows as QuotaRows, b.cfg, replyCfg, b.variant, { marks: p.replyMarks, total: p.replyTotal, lines: p.replyLines, collage: p.replyCollage }) : null
  const rendered = candReplies(DEFAULT_PARAMS)
  const repliesMatch = !!rendered && JSON.stringify(rendered) === JSON.stringify(b.replies)
  return <>
    <p className="dim">
      {b.op_ts ? 'Posted' : 'Never posted: preview only, written'} {b.posted_at} {b.op_ts ? 'to' : 'as'} <Channel id={b.channel} /> ({b.variant}){b.permalink && <> · <a href={b.permalink} target="_blank" rel="noreferrer">the thread</a></>}.
      {posted && <> Rendered under params <code>{posted}</code>.</>}
      {' '}{matches ? 'The site\'s renderer reproduces it exactly.' : <span className="err">The site's renderer no longer reproduces it (the job or the renderer changed since).</span>}
      {rendered && (repliesMatch ? ' Its replies too.' : <span className="err"> The site's renderer no longer reproduces its replies.</span>)}
    </p>
    <div className="slack-cols">
      <section className="slack-col live">
        <h2>Live</h2>
        <Op text={b.op} plotReq={b.image} />
        {b.replies?.length ? <Replies replies={b.replies} note={<p className="dim">As the latest scan renders them. Slack keeps each reply as it was last posted or edited, so one from before a change to the renderer reads differently there until it's re-applied (Re-apply, below).</p>} /> : null}
      </section>
      {cands.map((c, i) => {
        const p = decodeParams(c)
        const set = (q: DigestParams) => setCands(cands.map((x, j) => (j === i ? encodeParams(q) : x)))
        return (
          <section key={i} className="slack-col">
            <h2>Candidate {i + 1} <button onClick={() => set(DEFAULT_PARAMS)} disabled={!c}>reset</button>
              <button onClick={() => setCands(cands.filter((_, j) => j !== i))}>remove</button></h2>
            <Controls p={p} set={set} />
            <Op text={opText(b.rows, b.month, b.cfg, links, p)} plotReq={imageRequest(b.rows, b.month, b.cfg, p)} live={live} />
            {replyCfg ? <Replies replies={candReplies(p)!} live={b.replies} />
              : b.rows.template === 'quota' && <p className="dim">This bundle predates re-rendered replies; the next scan's will have them.</p>}
          </section>
        )
      })}
      {cands.length < 3 && <button className="slack-add" onClick={() => setCands([...cands, cands[cands.length - 1] ?? ''])}>+ compare</button>}
    </div>
    {/* a never-posted bundle's params are a try-out's: not seeded into the panels that change the live thread */}
    {b.op_ts && <>
      <ThreadStyle b={b} />
      <LiveSettings b={b} cands={cands} form={form} setForm={setForm} />
      <Reapply b={b} form={form} />
    </>}
    <details className="slack-rows">
      <summary>Rows ({b.rows.template})</summary>
      <pre>{JSON.stringify(b.rows, null, 1)}</pre>
    </details>
  </>
}

interface AuditLine { what: string; ts: string; same: 'same' | 'slugs' | 'differs'; live?: string; want?: string }
interface SlackJob {
  id: string; kind: string; key: string; args: { month: string; current: boolean }; state: string; shadow: boolean; done: boolean
  report: { month: string; variant: string; op_ts?: string | null; audit?: AuditLine[]; writes?: { method: string; ts: string | null; text?: string }[]; create_only_refused?: boolean | null } | null
  retry_at: number | null; calls: number; steps: number; error: string | null; created_by: string; updated_at: number
}

/** A Slack job stepped from the page until it's done (each step a request; a step Slack asked to wait is retried when
 *  it says, at most a minute later), `onStep` after each. */
async function driveJob(start: () => Promise<SlackJob>, onStep: () => void): Promise<SlackJob> {
  let j = await start()
  for (let i = 0; i < 200 && !j.done; i++) {
    onStep()
    const wait = j.retry_at ? Math.min(60_000, Math.max(0, j.retry_at - Date.now())) : 0
    if (wait) await new Promise(r => setTimeout(r, wait))
    j = (await send<{ job: SlackJob }>(`/api/slack-jobs/${j.id}/step`, 'POST', {})).job
  }
  onStep()
  return j
}

/** The site's own converges (specs/slack-in-workers.md, `/api/slack-jobs`): each job's state and, for a shadow (a dev
 *  stack's), its audit: every message of the thread as Slack holds it against what the site renders for it. A stack
 *  without the feature (or the recipe) answers an error, and the section stays away. */
function SlackJobs() {
  const qc = useQueryClient()
  const jobs = useQuery({ queryKey: ['slack-jobs'], queryFn: () => getJson<{ mode: string | null; jobs: SlackJob[] }>('/api/slack-jobs'), retry: false })
  const step = useMutation({
    mutationFn: async (id: string) => {
      const r = await fetch(`/api/slack-jobs/${id}/step`, { method: 'POST', credentials: 'same-origin' })
      if (!r.ok) throw new Error(`HTTP ${r.status}: ${await r.text()}`)
    },
    onSettled: () => qc.invalidateQueries({ queryKey: ['slack-jobs'] }),
  })
  if (jobs.error || !jobs.data?.jobs.length) return null
  return (
    <section className="slack-act">
      <h2>Site converges</h2>
      <p className="dim">The digest converged by the site itself, a step at a time. A <b>shadow</b> (the dev stack) writes nothing: it renders the thread and compares each message with Slack's copy, the gate for moving a deployment's converge into the site.</p>
      {jobs.data.jobs.map(j => {
        const audit = j.report?.audit ?? []
        const bad = audit.filter(a => a.same === 'differs')
        const slugs = audit.filter(a => a.same === 'slugs').length
        return (
          <details key={j.id} open={!j.done || bad.length > 0}>
            <summary>
              {j.args.month} · {j.shadow ? 'shadow' : 'live'} · <b className={j.state === 'failed' ? 'err' : undefined}>{j.state}</b> · {j.steps} step{j.steps === 1 ? '' : 's'}, {j.calls} Slack calls · {new Date(j.updated_at).toISOString().slice(0, 16).replace('T', ' ')}Z
              {j.shadow && j.state === 'done' && <> · {audit.length - bad.length}/{audit.length} as rendered{slugs ? ` (${slugs} up to their links' slug forms)` : ''}</>}
              {!j.done && <> <button disabled={step.isPending} onClick={e => { e.preventDefault(); step.mutate(j.id) }}>resume</button></>}
            </summary>
            {j.error && <p className={j.state === 'failed' ? 'err' : 'dim'}>{j.error}</p>}
            {bad.map(a => (
              <div key={a.ts}>
                <p><code>{a.what}</code> <code>{a.ts}</code> differs</p>
                <pre>live: {a.live}{'\n'}want: {a.want}</pre>
              </div>
            ))}
            {j.report?.create_only_refused === false && <p className="err">The store accepted a create-only write over an existing record: its compare-and-swap can't be trusted for a live converge.</p>}
            {j.report?.writes?.length ? <p className="dim">{j.report.writes.length} write{j.report.writes.length === 1 ? '' : 's'} it would make: {j.report.writes.map(w => w.method).join(', ')}</p> : null}
          </details>
        )
      })}
      {step.error && <p className="err">{step.error.message}</p>}
    </section>
  )
}

export function SlackPage() {
  useDocTitle('Slack digest', 'Admin')
  const [k, setK] = useUrlState('dk', stringParam())
  const [c, setC] = useUrlState('dc', stringParam())
  const list = useQuery({ queryKey: ['digest-preview'], queryFn: () => getJson<Listing>('/api/digest-preview') })
  const key = k ?? list.data?.bundles[0]?.key
  const channels = useChannelLabels(list.data?.bundles.map(x => x.channel) ?? [])
  const b = useQuery({ queryKey: ['digest-preview', key], enabled: !!key, queryFn: () => getJson<PreviewBundle>(`/api/digest-preview?b=${encodeURIComponent(key!)}`) })
  // a default candidate is `.` in the URL (its params encode empty); no `dc` at all: one default candidate
  const cands = c === undefined ? [''] : c ? c.split(';').map(x => (x === '.' ? '' : x)) : []
  return (
    <div className="admin-page slack-page">
      <SiteNav />
      <p className="crumbs"><Link to="/admin">admin</Link> · <Link to="/admin/usage">usage</Link></p>
      <h1>Slack digest</h1>
      <p className="dim">
        The month thread's OP as the job last posted it, beside the same scans re-rendered under other parameters.
        Below them, the live settings the job renders under, and re-applying the digest to chosen messages.
      </p>
      {list.error && <p className="err">{list.error.message}</p>}
      {list.data && !list.data.bundles.length && <p>No preview bundles yet: the job writes one per converge once its digest config sets <code>preview</code>.</p>}
      {list.data && list.data.bundles.length > 0 && (
        <div className="usage-filters">
          <label>thread <select value={key} onChange={e => setK(e.target.value)}>
            {list.data.bundles.map(x => <option key={x.key} value={x.key}>{x.month} · {channels[x.channel] ?? x.channel} · {x.variant}</option>)}
          </select></label>
        </div>
      )}
      {b.error && <p className="err">{b.error.message}</p>}
      {b.isLoading && key && <p className="loading">Loading…</p>}
      {b.data && <Bundle b={b.data} cands={cands} setCands={x => setC(x.map(y => y || '.').join(';'))} />}
      <SlackJobs />
    </div>
  )
}
