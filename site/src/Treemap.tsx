import { Explain } from './Help'
import { useCallback, useEffect, useMemo, useState } from 'react'
import type { PointerEvent, ReactNode } from 'react'
import { stringParam, useUrlState } from 'use-prms'
import { Treemap as DtTreemap } from '@disk-tree/react'
import type { CellCtx, CellStyle } from '@disk-tree/react'
import { Avatar } from './Avatar'
import { CopyName, copyText } from './CopyName'
import { FaRegCopy } from 'react-icons/fa6'
import { pathCopy, pathCrumbs, pathDisplay, pathText } from './pathCrumbs'
import { PrefixStageAction, tableCoverItem, useStagedIndex } from './StageAction'
import { useCanStage } from './auth'
import { stageRefusal } from './stageRefuse'
import { cellAction, type CellHrefs } from './objects'
import { canonId, UserChip, ghHandle, shortName } from './UserChip'
import { newestLabel, shareOfTotal } from './viewNums'
import { dateColor, dateGradientCss, epochDaysToDate, epochDaysToMonth, inkFor, slotColor, userColor } from './colors'
import type { UserIndexEntry } from './colors'
import { OwnerControls } from './OwnerControls'
import type { OwnerIndex } from './owners'
import { ClassMixTip, Tooltip } from './Tooltip'
import type { ColorMode, Pricing, TreeNode } from './types'
import { CLASS_NAMES, classMix, fmtN, fmtUsd, mtimeDay, ratePerByte, unownedBytes } from './types'
import { SettingsMenu, useBorderStep, useRenderer, useTiling, useTitleSpace } from './prefs'
import { useStore } from './store'
import { useUnits } from './units'
import { usePerfCommit } from './perf'
import { listingTime } from './listingTime'
import { gradientBand } from './dayBand'
import { DATE_SCALES, type DateAxis, useDateScale } from './dateScale'
import type { DayBand } from './dayBand'
import { RootSourceLine } from './UnionNotes'
import { AppActions, useProxyInfo } from './laptop'
import { READ_TINTS, readDay, type ReadThrough, readState, readThroughText, unreadSinceWrite, WRITTEN_HATCH, writtenAfter } from './readLens'
import { useReadTint } from './readTint'

const allLogged = () => true

// Legend rows inline only the metrics toggled on (swatch + name always show).
// URL param `?li=` — a subset of "spc" (size / percent / cost); absent = "s"
// (just sizes: all three at once made the bar unreadable).
type LiMetric = 's' | 'p' | 'c'
const LI_METRIC_CHIPS: [LiMetric, string, string][] = [
  ['s', 'size', 'Show each legend row’s bytes'],
  ['p', '%', 'Show each legend row’s share of the current view'],
  ['c', '$', 'Show each legend row’s estimated storage cost ($/mo, list price)'],
]

/** The path atop a docked/pinned tooltip, as drillable per-segment crumbs: each
 * ancestor segment drills the map to that level (the deepest — the cell itself,
 * or a folded `(other)` — is inert, bold). A copy icon ejects the whole prefix
 * to the CLI (via `copyText`, which also works off the tailnet dev server's
 * insecure origin). Its own component so the copy state has somewhere to live
 * (renderTooltip is a plain function). */
function PathBar({ path, scheme, home, onDrill }: { path: TreeNode[]; scheme: string; home?: string[]; onDrill?: (p: TreeNode[]) => void }) {
  const [copied, setCopied] = useState(false)
  const names = path.slice(1).map(n => n.name)
  const uri = pathCopy(scheme, names)
  // A store home folds to a `~` lead (drilling to the home dir); a file
  // store's other paths lead with `/`, not `file:///`.
  const { lead, leadSegs } = pathDisplay(scheme, names, home)
  const crumbs = pathCrumbs(names).slice(leadSegs)
  const homeNode = leadSegs ? path.slice(0, leadSegs + 1) : null
  return (
    <div className="path" onClick={e => e.stopPropagation()}>
      <span className="crumbs">
        {homeNode && onDrill && crumbs.length
          ? <button type="button" className="seg" onClick={() => onDrill(homeNode)}>~</button>
          : <span className={'dirname' + (homeNode && !crumbs.length ? ' basename' : '')}>{lead}</span>}
        {crumbs.map(({ name, segs, drillable, last }, i) => (
          <span key={i}>
            {(i > 0 || homeNode) && <span className="sep">/</span>}
            {onDrill && drillable
              ? <button type="button" className="seg" onClick={() => onDrill(path.slice(0, segs.length + 1))}>{name}</button>
              : <span className={'seg' + (last ? ' basename' : '')}>{name}</span>}
          </span>
        ))}
      </span>
      <button
        type="button" className="path-copy" title={copied ? 'copied ✓' : 'Copy path to clipboard'} aria-label="Copy path to clipboard"
        onClick={() => copyText(uri).then(() => { setCopied(true); setTimeout(() => setCopied(false), 1200) })}
      >{copied ? <span className="copied">✓</span> : <FaRegCopy aria-hidden />}</button>
    </div>
  )
}

// A top-level prefix holding more than this share of the store is split one
// level deeper for colouring (see catSlot).
// Tree-mode colouring is relative to the *drilled* root: its direct children
// (L1) take the distinct category hues, ranked by size — the macro axis — and
// each L1's own children (L2) fan across shades of that hue — the micro axis;
// deeper cells inherit their L2 ancestor's shade. Drilling re-keys both, so
// whatever you're looking at gets the full palette.
const MAX_SLOTS = 8 // legend entries; the map colours every child (slotHsl)

/**
 * Legend names in one directory tend to share a long run-name prefix
 * (`exp5611_sft_qwen3_1_7b_swe_zero_…` × 4) that carries no information
 * *within* the legend and, on a phone, is the whole first fold. Cluster names
 * whose token-aligned common prefix is long enough, render the prefix once,
 * and give the swatches to the parts that differ. Rank order is kept: a
 * cluster sits where its first member would.
 */
const MIN_PFX = 12
function tokenPrefix(a: string, b: string): string {
  let i = 0
  while (i < a.length && i < b.length && a[i] === b[i]) i++
  const cut = a.slice(0, i).search(/[_\-./][^_\-./]*$/)
  return cut < 0 ? '' : a.slice(0, cut + 1)
}
export function legendGroups(names: string[]): { prefix: string; names: string[] }[] {
  const parent = names.map((_, i) => i)
  const find = (i: number): number => (parent[i] === i ? i : (parent[i] = find(parent[i])))
  for (let i = 0; i < names.length; i++) {
    for (let j = i + 1; j < names.length; j++) {
      if (tokenPrefix(names[i], names[j]).length >= MIN_PFX) parent[find(j)] = find(i)
    }
  }
  const members = new Map<number, string[]>()
  names.forEach((n, i) => { const r = find(i); members.set(r, [...(members.get(r) ?? []), n]) })
  const out: { prefix: string; names: string[] }[] = []
  for (const ms of members.values()) {
    const pfx = ms.length > 1 ? ms.slice(1).reduce((p, n) => tokenPrefix(p, n), ms[0]) : ''
    if (ms.length > 1 && pfx.length >= MIN_PFX) out.push({ prefix: pfx, names: ms })
    else for (const n of ms) out.push({ prefix: '', names: [n] })
  }
  return out
}

/** Nesting levels of tiles a subtree renders as (see `viewLevels`). */
function tileLevels(node: TreeNode): number {
  const kids = node.children ?? []
  if (kids.length === 0) return 0
  const real = kids.filter(c => !c.name.startsWith('('))
  if (real.length === 1 && kids.length === 1) return tileLevels(real[0])
  let deepest = 0
  for (const k of kids) if (!k.name.startsWith('(')) deepest = Math.max(deepest, tileLevels(k))
  return 1 + deepest
}
const rankCache = new WeakMap<TreeNode, Map<string, [number, number]>>()
/** name → [rank, count] over a node's real (non-fold) children, largest first. */
function childRanks(node: TreeNode): Map<string, [number, number]> {
  let m = rankCache.get(node)
  if (!m) {
    const kids = (node.children ?? []).filter(c => !c.name.startsWith('(')).sort((a, b) => b.bytes - a.bytes)
    m = new Map(kids.map((c, i): [string, [number, number]] => [c.name, [i, kids.length]]))
    rankCache.set(node, m)
  }
  return m
}

// Micro-hue for the user axis: a cell's owner sets the hue (macro), and its
// storage-class mix nudges the shade (micro) — colder classes (Nearline /
// Coldline / Archive) pull the owner's color toward black, up to ~35% at 100%
// cold. Same hue family, so the legend swatch still identifies the person;
// within one person's band, darker just means colder. `color-mix` keeps this a
// string op that works for any color the palette hands back (hex, hsl, var()).
const coldShade = (color: string, cold: number): string =>
  cold > 0.01 ? `color-mix(in srgb, ${color} ${Math.round(100 - 35 * Math.min(1, cold))}%, black)` : color

export interface DateRange { min: number; max: number }

const SCALE_TIP = 'How dates spread over the gradient. log (default): by age back from the newest date in view, so recent weeks get distinct colors and the old tail shares a few. lin: evenly by calendar time. rank: by bytes, so each stretch of the gradient covers about the same area of the map; neighboring colors can be far apart in time.'
const READ_TINT_TIP = 'How the read lens colors a cell. hatch (default): by its last read; an object written since logging began and not read since, or a folder with nothing under it read, is cross-hatched by the write\'s age. touch: by its last touch, the newer of its last read and its last write since logging began, with no hatch.'

/** The secondary color axis ("shade by"): a perturbation *within* each cell's
 * primary color. `none` = the primary color as-is; `class` = darker for a
 * larger share of cold storage classes (`coldShade`). Opt-in — the primary
 * axis reads the same as before unless a shade is picked. */
export type ShadeMode = 'none' | 'class'

export interface Highlight {
  user?: string
  /** The unowned pool (bytes no person owns). */
  unowned?: boolean
}

// Domain wrapper over @disk-tree/react's generic <Treemap>: all layout,
// drill/crumb state, hover-pinning, folding, and keyboard nav live upstream;
// this file supplies marin's business logic (attribution color modes, class
// lens, $-pricing, rollup bar, tooltip content) through the accessor props.
// Scale a user's fleet-wide class-byte mix down to `b` bytes, so the rollup
// tooltip's table totals the $ figure it explains (rate × this view's bytes)
// rather than showing their whole-fleet Ti/$ next to a small slice.
const scaleMix = (mix: Record<string, number>, b: number): Record<string, number> => {
  const tot = Object.values(mix).reduce((s, x) => s + x, 0)
  return tot ? Object.fromEntries(Object.entries(mix).map(([c, x]) => [c, (x * b) / tot])) : mix
}

export function Treemap({ root, mode, shade = 'none', userIdx, dateRange, readRange, readThrough, readLogged = allLogged, readUnlogged = [], hl, onPickUser, onPickUnowned, onClearHl, pricing, lens, ownerLensed, scheme = 'gs://', home, redact, ownerIdx, initialPath, path, onPathChange, objects = false, onOpen, hrefs, brush, onBrush, band, onBand, stageHere = false, mapOverlay, stagedRings = true }: {
  /** Ring the open plan's staged items (off where every cell is one: /staged). */
  stagedRings?: boolean
  /** Offer the drilled folder's own trash in the owner panel: an unfiltered view (under a filter the bulk bar
   *  stages the matches; a folder's whole prefix never stands in for them). */
  stageHere?: boolean
  root: TreeNode
  mode: ColorMode
  /** Secondary color axis — see `ShadeMode`. Default `none`. */
  shade?: ShadeMode
  userIdx: Map<string, UserIndexEntry>
  /** The written lens's axis: the drawn cells' days under the page's scale (`dateScale.ts`). */
  dateRange: DateAxis | null
  // Access-log observation window (epoch days) — domain of the read lens.
  readRange?: DateAxis | null
  /** Where the scan's read data ends (`meta.access.through`): the lens is then "last touch",
   *  `max(read, write)`, and a cell written after it is "written after reads were logged". */
  readThrough?: ReadThrough | null
  /** Whether the access logs cover a top-level cell (`readLens.ts`); uncovered cells show "not logged". */
  readLogged?: (bucket: string | undefined) => boolean
  /** The view's top-level cells the logs don't cover, for the legend. */
  readUnlogged?: string[]
  hl?: Highlight | null
  /** Legend-row interactions (plotly-style): hover a row = solo it (others
   *  fade, map dims to it), click = pin (sticky `hl`; click again, any empty
   *  spot, or `x` clears). Absent → rows are inert. */
  onPickUser?: (u: string) => void
  onPickUnowned?: () => void
  onClearHl?: () => void
  pricing?: Pricing | null
  lens?: boolean
  /** The view is filtered to one owner (`?o=<user>`): nodes carry that
   * person's slice alone, so the owner panel's inferred owner shows no share. */
  ownerLensed?: boolean
  // URI scheme for cell paths — `gs://` for GCS, `s3://` for CoreWeave.
  scheme?: string
  /** The store home, shown as `~` in the path bar (`Store.home`). */
  home?: string[]
  // OG-image mode: hide every text detail (cell labels, crumb/rollup bars, hint)
  // and render just the colored cells. Never set by the live app.
  redact?: boolean
  // The ownership ledger (`Store.owners`): the owner panel above the map and
  // in the pinned tooltip, with assignment controls for admins.
  ownerIdx?: OwnerIndex | null
  // Start drilled here (e.g. CW's lone bucket) — crumbs keep the ancestry.
  initialPath?: TreeNode[]
  // Controlled drill path + change reporting (upstream contract) — lets the
  // app keep the drill in the URL and command drills from worklist rows.
  path?: TreeNode[]
  onPathChange?: (p: TreeNode[]) => void
  /** The scan lists objects (a store generation — `listsObjects`): every
   *  directory cell drills, childless or not. A v1 scan's leaves are all
   *  directories, and one holding a single object pins instead (`cellAction`). */
  objects?: boolean
  /** An object cell was clicked: its path from the root (the leaf viewer opens it). */
  onOpen?: (p: TreeNode[]) => void
  /** Each cell's link, where its click goes (`cellAction`): ⌘/middle-click opens it in a new tab, and the DOM
   *  renderer's leaves and title strips are real anchors. */
  hrefs?: CellHrefs
  /** Brushing with the children table: the view's child (by name) to ring, and
   *  the child under the pointer (any depth inside it), `null` on leave. */
  brush?: string | null
  onBrush?: (name: string | null) => void
  /** Controlled date brush (shared with the age chart); absent → the map keeps its own. */
  band?: DayBand | null
  onBand?: (b: DayBand | null) => void
  /** Laid over the map's canvas (the core's `mapOverlay`): the "filling in…" marker, in the canvas's corner rather
   *  than the widget's, where the legend row sits. */
  mapOverlay?: ReactNode
}) {
  usePerfCommit('treemap')
  const time = listingTime(scheme)
  // ` · 12.34% of total`, or nothing for the whole total (`shareOfTotal`).
  const share = (n: TreeNode) => { const s = shareOfTotal(n.bytes, root.bytes); return s ? ` · ${s}` : '' }
  const { fmtBytes, fmtBytesLike } = useUnits()
  const [liP, setLiP] = useUrlState('li', stringParam('s'))
  const liMetrics = useMemo(() => new Set([...(liP ?? 's')].filter((m): m is LiMetric => m === 's' || m === 'p' || m === 'c')), [liP])
  // Toggling rebuilds the value in canonical "spc" order, so equal selections
  // always serialize identically.
  const liToggle = (m: LiMetric) => setLiP(LI_METRIC_CHIPS.map(([k]) => k).filter(k => liMetrics.has(k) !== (k === m)).join(''))
  // Tiling is a user preference (header toggle): `shared` by default.
  const [tiling] = useTiling()
  const store = useStore()
  // An admin on a store whose files open through the machine's tunnel: the view's directory
  // gets "Show in Finder" (specs/laptop-app-links.md).
  const fileTunnel = !!useProxyInfo().data?.fileTunnel
  const [renderer] = useRenderer()
  const [titleSpace] = useTitleSpace()
  const [borderStep] = useBorderStep()
  // Macro/micro hue for a cell, relative to the drilled root (see childRanks).
  // Every cell path starts with the drilled path, so the view root sits at a
  // fixed index — NOT `len - 2 - depth`: a collapsed chain (`run/…/checkpoints`
  // drawn as one tile) lengthens the path by the chain without adding depth,
  // and that arithmetic then walked past the root and colored by the *bucket's*
  // ranking (every chained run dir came out slot-0 blue).
  const drillLen = (path ?? initialPath)?.length ?? 1
  const slotOf = useCallback(
    (kidPath: TreeNode[]): { slot: number; i: number; n: number } | null => {
      let rootIdx = drillLen - 1
      // A single-child chain under the view root is drawn as one tile (`/staged`'s `bucket/marin/grug`): rank the
      // cells below it, else every cell takes the chain's slot-0 hue.
      while (kidPath[rootIdx + 2] && kidPath[rootIdx]?.children?.length === 1) rootIdx++
      const viewRoot = kidPath[rootIdx]
      const l1 = kidPath[rootIdx + 1]
      if (!viewRoot || !l1 || l1.name.startsWith('(')) return null
      const slot = childRanks(viewRoot).get(l1.name)?.[0]
      if (slot == null) return null
      const l2 = kidPath[rootIdx + 2]
      const [i, n] = l2 && !l2.name.startsWith('(') ? childRanks(l1).get(l2.name) ?? [0, 1] : [0, 1]
      return { slot, i, n }
    },
    [drillLen],
  )

  const staged = useStagedIndex()
  const ringed = stagedRings ? staged : null
  const canStage = useCanStage()
  const schemeOf = (path: TreeNode[]) => store.bucketSchemes?.[path[1]?.name] ?? scheme
  const uriOf = (path: TreeNode[]) => schemeOf(path) + path.slice(1).map(n => n.name).join('/')
  // a mixed-provider store's buckets title with their scheme (`r2://…`), so the map says which cloud each is on
  const bucketLabels = useMemo(() => {
    const bs = store.bucketSchemes
    return bs ? new Map((root.children ?? []).filter(b => bs[b.name]).map(b => [b, bs[b.name] + b.name])) : null
  }, [root, store.bucketSchemes])

  // Fold merger: first-class TreeNode aggregating owners/mtime so folded tiles keep
  // real tooltips (upstream calls this at every nesting level).
  const mergeSmall = useCallback((tiny: TreeNode[]): TreeNode => {
    const bytes = tiny.reduce((s, it) => s + it.bytes, 0)
    const objects = tiny.reduce((s, it) => s + it.objects, 0)
    const us: Record<string, number> = {}
    let mt = -1
    let ma = -1
    for (const it of tiny) {
      for (const [u, ub] of it.owners ?? []) us[u] = (us[u] ?? 0) + ub
      if (it.mtime != null && it.mtime > mt) mt = it.mtime
      if (it.last_read != null && it.last_read > ma) ma = it.last_read
    }
    // `folded` (the items it stands in for, an `(other)` among them counting its own) marks it as a fold, which
    // takes the dust hatch like the server's `(other)`.
    const folded: TreeNode = { name: `(+${tiny.length})`, bytes, objects, folded: tiny.reduce((s, it) => s + (it.folded ?? 1), 0) }
    const unknown = tiny.reduce((s, it) => s + (it.unknown_owner_bytes ?? 0), 0)
    if (unknown) folded.unknown_owner_bytes = unknown
    if (mt >= 0) folded.mtime = mt
    if (ma >= 0) folded.last_read = ma
    const topUs = Object.entries(us).sort((a, c) => c[1] - a[1])
    if (topUs.length) folded.owners = topUs as [string, number][]
    return folded
  }, [])

  // Transient solo from hovering a legend row; a pinned `hl` (URL state) wins.
  const [hoverHl, setHoverHl] = useState<Highlight | null>(null)
  const effHl = hl ?? hoverHl
  const [ownBand, setOwnBand] = useState<DayBand | null>(null)
  const effBand = band !== undefined ? band : ownBand
  const setBand = onBand ?? setOwnBand
  // Pinned highlight clears on a click anywhere that isn't a legend row, the
  // map, or a control — the plotly "click empty space to unpin" convention.
  useEffect(() => {
    if (!hl || !onClearHl) return
    const onDoc = (e: MouseEvent) => {
      const t = e.target as HTMLElement | null
      if (t?.closest('.ri, .dt-treemap-map, button, a, input, select, textarea, [role="dialog"], [role="tooltip"], .tt')) return
      onClearHl()
    }
    document.addEventListener('click', onDoc)
    return () => document.removeEventListener('click', onDoc)
  }, [hl, onClearHl])

  const [readTint, setReadTint] = useReadTint()
  const colorForCell = useCallback(
    (kid: TreeNode, kidPath: TreeNode[], depth: number, ctx: CellCtx): CellStyle => {
      let bg: string
      let ink: string
      let segments: CellStyle['segments']
      let writtenHatch = false
      // Cold-class share of the cell (NL/CL/AR bytes over all bytes) — the
      // "shade by" micro axis, applied to whichever base color the primary
      // axis picks. Ink is chosen from the base so labels stay legible.
      const cold = shade === 'class' && kid.bytes ? Object.values(kid.class_bytes ?? {}).reduce((a, b) => a + b, 0) / kid.bytes : 0
      const kidDay = mtimeDay(kid)
      if (mode === 'tree') {
        const s = slotOf(kidPath)
        const base = s ? slotColor(s.slot, s.i, s.n) : 'var(--other)'
        bg = s ? coldShade(base, cold) : base
        ink = s ? inkFor(base) : 'var(--ink)'
      } else if (ctx.hasKids) {
        // container: neutral so the nested tiles carry the data colors
        bg = 'var(--panel)'
        ink = 'var(--ink)'
      } else if (mode === 'date') {
        if (kidDay != null && dateRange && dateRange.max > dateRange.min) {
          bg = dateColor(dateRange.t(kidDay))
          ink = inkFor(bg)
        } else {
          bg = 'var(--other)'
          ink = 'var(--ink)'
        }
      } else if (mode === 'read') {
        const rs = readState(kid.last_read, readLogged(kidPath[1]?.name), readRange, { d: kidDay, dir: kid.kind !== 'file', tint: readTint })
        if (rs.kind === 'read') {
          bg = dateColor(rs.t)
          ink = inkFor(bg)
        } else if (rs.kind === 'written') {
          // Written since logging began, not read since: the write's age, cross-hatched.
          bg = dateColor(rs.t)
          ink = inkFor(bg)
          writtenHatch = true
        } else if (rs.kind === 'never') {
          // Never read since logging began — the sweep-interesting bucket.
          bg = 'var(--never-read)'
          ink = 'var(--ink)'
        } else {
          // No access logs cover this cell's bucket: unknown, not unread.
          bg = 'var(--other)'
          ink = 'var(--ink)'
        }
      } else {
        // user: a wholly-owned (~100%) cell takes its user's color; a mixed
        // cell renders its top users as proportional stripes (with a gray
        // remainder for unowned bytes) instead of one blob.
        const [u, ub] = kid.owners?.[0] ?? [null, 0]
        if (ub >= 0.98 * kid.bytes) {
          const base = userColor(u, userIdx)
          bg = coldShade(base, cold)
          ink = inkFor(base)
        } else {
          const us = (kid.owners ?? []).filter(([, b]) => b >= 0.06 * kid.bytes).slice(0, 4)
          const rem = kid.bytes - us.reduce((s, [, b]) => s + b, 0)
          const unknown = Math.min(kid.unknown_owner_bytes ?? 0, rem)
          if (us.length && (us.length > 1 || rem >= 0.06 * kid.bytes)) {
            segments = us.map(([uu, b]) => ({ color: coldShade(userColor(uu, userIdx), cold), frac: b / kid.bytes }))
            if (rem - unknown >= 0.06 * kid.bytes) segments.push({ color: userColor(null, userIdx), frac: (rem - unknown) / kid.bytes })
            if (unknown > 0) segments.push({ color: 'var(--other)', frac: unknown / kid.bytes })
            bg = 'var(--panel)'
            ink = 'var(--ink)'
          } else if (us.length === 1) {
            // One dominant user, remainder too small to stripe (<6%): their
            // color, not unattributed gray — covers the 94–98% window the
            // wholly-owned fast path above misses.
            const base = userColor(us[0][0], userIdx)
            bg = coldShade(base, cold)
            ink = inkFor(base)
          } else {
            bg = kid.unknown_owner_bytes ? 'var(--other)' : userColor(null, userIdx)
            ink = inkFor(bg)
          }
        }
      }
      // class lens: hatch by colder-class (non-STANDARD) byte fraction — leaf
      // cells only (cells are semi-transparent, so a parent hatch would bleed
      // through all-STANDARD children)
      const coldFrac = lens && !ctx.hasKids ? Object.values(kid.class_bytes ?? {}).reduce((a, b) => a + b, 0) / kid.bytes : 0
      const stripes: CellStyle['stripes'] = [
        ...(writtenHatch ? [45, 135].map(angle => ({ angle, color: 'rgb(0 0 0 / 0.3)', width: 1.5, period: 7 })) : []),
        ...(coldFrac > 0.01 ? [{ angle: 135, color: `rgb(120 170 255 / ${(0.18 + 0.5 * coldFrac).toFixed(2)})`, width: 4, period: 9 }] : []),
      ]
      // highlight mode: leaf cells not majority-owned by the selected user
      // (or, for the unowned pin, not majority-unowned) fade back
      let dim = false
      if (effHl && !ctx.hasKids) {
        if (effHl.user) dim = (kid.owners?.find(([u]) => u === effHl.user)?.[1] ?? 0) < 0.5 * kid.bytes
        else if (effHl.unowned) dim = unownedBytes(kid) < 0.5 * kid.bytes
      }
      if (effBand && !ctx.hasKids && !dim) {
        const v = effBand.axis === 'a'
          ? (readRange ? readDay(kid.last_read, readLogged(kidPath[1]?.name), readRange.min, { d: kidDay, dir: kid.kind !== 'file', tint: readTint }) : kid.last_read)
          : kidDay
        dim = v == null || v < effBand.lo || v > effBand.hi
      }
      // Shared-edge stroke, per cell: each neighbor paints its own half of a
      // boundary, so the line can adapt to the face it borders. Top-level
      // (bucket) rects take the page background — the strongest seam the
      // theme has — and deeper cells pull their own fill toward it, so even
      // grey-on-grey siblings show a visible edge. Gradient fills (stripe
      // segments paint over bg anyway) keep the themed default.
      // (`--surface` is the page ground; there is no `--bg` token, and an
      // undefined var here silently dropped the whole seam color.)
      const edge = depth === 0
        ? 'var(--surface)'
        : bg.includes('gradient')
          ? undefined
          : `color-mix(in oklab, ${bg} ${depth === 1 ? 40 : 62}%, var(--surface))`
      // The server's `(other)` and this map's own `(+N)` folds (`mergeSmall`) are aggregates: the dust hatch.
      const dustCount = kid.name === '(other)' || kid.folded !== undefined ? Math.max(1, kid.folded ?? 1) : undefined
      return { bg, ink, stripes, segments, edge, dustCount, opacity: dim ? 0.22 : undefined }
    },
    [mode, shade, slotOf, userIdx, dateRange, readRange, readThrough, readLogged, readTint, effHl, effBand, lens],
  )

  // owner roll-up for the current view (user coloring only): everyone ≥1% of
  // the node, at least 5, at most 12; the rest roll into "(other users)";
  // what no person owns is the unowned pool. $ figures use class-aware
  // per-user rates when the snapshot carries them.
  const rollupFor = (node: TreeNode) => {
    if (mode !== 'user' || (!node.owners && !node.unknown_owner_bytes)) return []
    const userRate = (u: string) => pricing && (pricing.userRates?.[u] ?? pricing.blended)
    const us = node.owners ?? []
    const userTotal = us.reduce((s, [, b]) => s + b, 0)
    const unattr = unownedBytes(node)
    const shown = us.filter(([, b], i) => i < 5 || (i < 12 && b >= 0.01 * node.bytes))
    const otherUsers = userTotal - shown.reduce((s, [, b]) => s + b, 0)
    return [
      ...shown.map(([u, b]) => ({ k: u, b, col: userColor(u, userIdx), rate: userRate(u), mix: pricing?.userMix?.[u], hl: { user: u } as Highlight | undefined })),
      ...(otherUsers > 0 ? [{ k: `(other users ×${us.length - shown.length})`, b: otherUsers, col: 'var(--other)', rate: pricing?.blended, mix: undefined, hl: undefined }] : []),
      ...(unattr > 0 ? [{ k: 'unowned', b: unattr, col: 'var(--t-unattr)', rate: pricing?.blended, mix: undefined, hl: { unowned: true } as Highlight | undefined }] : []),
      ...(node.unknown_owner_bytes ? [{ k: '(owner detail unavailable)', b: node.unknown_owner_bytes, col: 'var(--other)', rate: pricing?.blended, mix: undefined, hl: undefined }] : []),
    ].sort((a, b) => b.b - a.b)
  }

  // $/mo from the node's own storage-class mix at list price — the same
  // arithmetic as the Storage-classes table — not the store-wide blended
  // rate, which over-charged a Coldline-heavy directory by ~2×.
  const estUsd = (n: TreeNode) => n.bytes * (n.class_bytes ? ratePerByte(classMix(n)) : pricing?.blended ?? 0)
  const drillPath = path ?? initialPath
  // Levels of tiles the view will draw (the loaded subtree is already
  // pixel-budgeted, so its depth ≈ what renders). Lone-child chains collapse
  // into one tile and don't count; folds are leaves. Drives the seam widths:
  // the fat gutter belongs to a level with two more under it — a flat
  // directory of step dirs is one level and gets hairlines, not the
  // bucket-grade 6px frame around every cell.
  const viewLevels = drillPath?.length ? tileLevels(drillPath[drillPath.length - 1]) : 1

  const renderRollup = (node: TreeNode, path: TreeNode[]) => {
    if (redact) return null
    // The rollup follows the ACTIVE color axis: the owner breakdown renders
    // only when the map is colored by user (tree/written/read each key their
    // own legend). The owner panel is active whenever ownerIdx is, in every
    // coloring.
    const rollup = rollupFor(node)
    if (!ownerIdx && !rollup.length) return null
    // Nothing to key here (tree/date/read at a level with no owner panel, no
    // owner rows) — render no rollup at all, so an empty
    // `.dt-treemap-rollup` div doesn't sit as a gap between the crumb bar and
    // the map.
    const rollupRows = rollup.filter(r => r.b >= 0.001 * node.bytes)
    if (!hasPanel && rollupRows.length === 0) return null
    return (
      <>
        {/* A bucket itself isn't assignable (OwnerControls renders nothing
            there) — no panel for an empty box. */}
        {hasPanel && (
          <div className="root-owner">
            {/* The folder itself, beside its owner: the same trash as its row one level up (never a whole bucket). */}
            <OwnerControls uri={uriOf(path)} idx={ownerIdx!} node={node} lensed={ownerLensed} userIdx={userIdx} onPickUser={onPickUser}
              stage={stageHere && store.staging && canStage && !stageRefusal(path.slice(1).map(n => n.name), true)
                ? <PrefixStageAction item={tableCoverItem(node, path.slice(1).map(n => n.name).join('/'))} scheme={schemeOf(path)} fmtBytes={fmtBytes} mark={staged?.markOf(uriOf(path), true) ?? null} />
                : null} />
            {keys}
          </div>
        )}
        {rollupRows.map(r => {
          // Real per-user rows (not "(other users)"/"unowned") get a GitHub
          // avatar next to the color swatch.
          const isUser = mode === 'user' && !r.k.startsWith('(') && r.k !== 'unowned'
          const pickable = !!r.hl && !!(r.hl.user ? onPickUser : onPickUnowned)
          const same = (a: Highlight | null | undefined, b: Highlight | undefined) => !!a && !!b && a.user === b.user && !!a.unowned === !!b.unowned
          const pinned = same(hl, r.hl)
          // Hover-solo fades the other rows; a pin (the map is scoped to the
          // pinned row's bytes) hides them.
          const faded = !hl && !!hoverHl && !same(hoverHl, r.hl)
          const hidden = !!hl && !pinned
          const pick = () => {
            if (!r.hl) return
            if (pinned) onClearHl?.()
            else if (r.hl.user) onPickUser?.(r.hl.user)
            else if (r.hl.unowned) onPickUnowned?.()
          }
          return (
          <span
            className={`ri${pickable ? ' pickable' : ''}${pinned ? ' pinned' : ''}${faded ? ' faded' : ''}`}
            hidden={hidden}
            key={r.k}
            onMouseEnter={pickable ? () => setHoverHl(r.hl!) : undefined}
            onMouseLeave={pickable ? () => setHoverHl(null) : undefined}
            onClick={pickable ? pick : undefined}
            title={pickable ? (pinned ? 'Unpin (or press x)' : 'Click to pin this highlight') : undefined}
          >
            <span className="sw" style={{ background: r.col }} />
            {isUser ? <UserChip who={r.k} size={15} /> : r.k}
            {liMetrics.has('s') && <> <b>{fmtBytesLike(r.b, rollup[0]?.b ?? r.b)}</b></>}
            {liMetrics.has('p') && <span className="pct">{((100 * r.b) / node.bytes).toFixed(1)}%</span>}
            {r.rate != null && liMetrics.has('c') && (
              r.mix ? (
                <Tooltip content={<ClassMixTip mix={scaleMix(r.mix, r.b)} note="assumes this slice mirrors the user's fleet-wide class mix — the table is that mix scaled to this view's bytes" />}>
                  <span className="usd dotted">{fmtUsd(r.b * r.rate)}/mo</span>
                </Tooltip>
              ) : (
                <span className="usd">{fmtUsd(r.b * r.rate)}/mo</span>
              )
            )}
            {pinned && <span className="unpin" aria-hidden>✕</span>}
          </span>
        )})}
        {rollup.length > 0 && (
          <span className="li-metrics" role="group" aria-label="Legend row metrics">
            {LI_METRIC_CHIPS.map(([m, label, tip]) => (
              <Explain key={m} text={tip}>
                <button type="button" aria-pressed={liMetrics.has(m)} className={liMetrics.has(m) ? 'on' : ''} onClick={() => liToggle(m)}>{label}</button>
              </Explain>
            ))}
          </span>
        )}
      </>
    )
  }

  /* One keying strip per view: any CATEGORICAL axis keys through the roll-up
     bar (swatch + label + size + %, presence-filtered) — user,
     and state all render there, so a separate legend for them would be a
     strict-subset duplicate. This legend exists only for encodings the
     roll-up can't key: the date gradients (written/read). The tree palette
     needs no key either: each hue is a child of the drilled node, and those
     children are the map's own labelled tiles — the legend only repeated
     the first row of tile titles (and, on a phone, cost the first fold). */
  // The gradient key doubles as a brush: hovering a point on it dims every
  // leaf cell outside a window of days around that point (`gradientBand`).
  // A band from elsewhere (the age chart) on the same axis shows on it too.
  const [scale, setScale] = useDateScale()
  const gradLi = (range: DateAxis, axis: DayBand['axis']) => {
    const shown = effBand?.axis === axis && range.max > range.min ? effBand : null
    const at = (e: PointerEvent<HTMLSpanElement>) => {
      const r = e.currentTarget.getBoundingClientRect()
      const b = gradientBand(range, (e.clientX - r.left) / r.width, axis)
      if (b.lo !== effBand?.lo || b.hi !== effBand?.hi || effBand?.axis !== axis) setBand(b)
    }
    const lo = shown ? range.t(shown.lo) : 0
    const hi = shown ? range.t(shown.hi) : 0
    return (
      <span className="li gradli">
        {epochDaysToDate(range.min)}
        <span
          className="gradbar" style={{ background: dateGradientCss() }}
          onPointerMove={at} onPointerDown={at} onPointerLeave={() => setBand(null)}
          aria-label="Hover to highlight cells from these dates"
        >
          {shown && <span className="gradwin" style={{ left: `${100 * lo}%`, width: `${Math.max(1, 100 * (hi - lo))}%` }} />}
          {/* out of the row's flow (above the bar): showing or changing it never moves the bar under the pointer */}
          {shown && <span className="gradsel">{shown.lo === shown.hi ? epochDaysToDate(shown.lo) : `${epochDaysToDate(shown.lo)}–${epochDaysToDate(shown.hi)}`}</span>}
        </span>
        {epochDaysToDate(range.max)}
        <Explain text={SCALE_TIP} label="date scale">
          <span className="seg date-scale">
            {DATE_SCALES.map(k => (
              <button key={k} type="button" className={scale === k ? 'on' : ''} onClick={() => setScale(k)}>{k}</button>
            ))}
          </span>
        </Explain>
      </span>
    )
  }

  const modeLegend = (mode === 'read' && readRange) || (mode === 'date' && dateRange)
    ? () => (
        <>
          {mode === 'read' && readRange ? (
            <>
              <Tooltip content={readTint === 'touch'
                ? `Neither a read nor a write observed since access logging began (${epochDaysToDate(readRange.min)}). Logs may omit events; this is not proof of no access.`
                : `No reads observed since access logging began (${epochDaysToDate(readRange.min)}), and last written before it. Logs may omit events; this is not proof of no access.`}>
                <span className="li has-tt"><span className="sw" style={{ background: 'var(--never-read)' }} />{readTint === 'touch' ? 'not touched' : 'no observed reads'}</span>
              </Tooltip>
              {readTint === 'hatch' && (
                <Tooltip content={`An object written since access logging began (${epochDaysToDate(readRange.min)}) and not read since that write, or a folder with something written since then and nothing under it read: colored by the write's age on the same scale, cross-hatched. A folder with any read takes its newest read's color.${readThrough ? ` Reads after ${readThrough.label} aren't delivered yet.` : ''}`}>
                  <span className="li has-tt"><span className="sw" style={{ background: `${WRITTEN_HATCH}, ${dateGradientCss()}` }} />written, not read since</span>
                </Tooltip>
              )}
              {readUnlogged.length > 0 && (
                <Tooltip content={`No access logs are collected for ${readUnlogged.join(', ')}: reads there are unknown, not absent.`}>
                  <span className="li has-tt"><span className="sw" style={{ background: 'var(--other)' }} />not logged</span>
                </Tooltip>
              )}
              {gradLi(readRange, 'a')}
              <span className="li">
                <Explain text={READ_TINT_TIP} label="read color">
                  <span className="read-tint">
                    {READ_TINTS.map(k => (
                      <button key={k} type="button" className={readTint === k ? 'on' : ''} onClick={() => setReadTint(k)}>{k}</button>
                    ))}
                  </span>
                </Explain>
              </span>
            </>
          ) : dateRange ? gradLi(dateRange, 'd') : null}
        </>
      )
    : null

  // The tiling toggle rides in the same slot (right of the crumbs, left of ⛶)
  // in every mode: a map-level preference belongs on the map, not in the nav.
  // The keys (⚙, fullscreen) are the last flex items with `margin-left:
  // auto`: they take the free end of the LIs' last line, or wrap to a line of
  // their own only when there's no room — never a mostly-empty row. They sit
  // at the right edge of the owner panel (its head-matter row has the room);
  // without a panel (bucket level, no ledger) they take the free end of the
  // legend's last line instead. The core's own ⛶ is hidden.
  const hasPanel = !!ownerIdx && (path?.length ?? 0) > 2
  const keys = (
    <span className="keys">
      <SettingsMenu />
      <Explain text="Fullscreen (Esc to leave)">
        <button
          type="button" className="fs-btn" aria-label="Fullscreen"
          onClick={e => {
            const el = (e.currentTarget as HTMLElement).closest('.treemap') as HTMLElement | null
            if (!el) return
            if (document.fullscreenElement) void document.exitFullscreen()
            else void el.requestFullscreen()
          }}
        >⛶</button>
      </Explain>
    </span>
  )
  // The legend row exists only for a gradient key (written/read); the keys
  // (⚙, ⛶, outline key) live on the footer row with the totals, so nothing
  // reserves a line above the map for two icons.
  const legend = () => (modeLegend ? <div className="legend">{modeLegend()}</div> : null)

  const renderTooltip = (n: TreeNode, path: TreeNode[]) => {
    const userMode = mode === 'user'
    const mix = classMix(n)
    const classes = n.class_bytes && (
      <div className="classes-row">
        {Object.entries(mix).map(([c, b]) => (
          <span className="tt-cls" key={c}>
            {CLASS_NAMES[c]} {((100 * b) / n.bytes).toFixed(0)}%
          </span>
        ))}
        {pricing && <span className="usd">{fmtUsd(n.bytes * ratePerByte(mix))}/mo</span>}
      </div>
    )
    const users = n.owners && n.owners.length > 0 && (
      <div className="users">
        {n.owners.map(([u, b]) => (
          <div className="tt-user" key={u}>
            {userMode && <span className="sw" style={{ background: userColor(u, userIdx) }} />}
            <Avatar github={ghHandle(u)} name={shortName(u)} size={13} /> {shortName(u)} · {fmtBytes(b)}
          </div>
        ))}
      </div>
    )
    return (
      <>
        <PathBar path={path} scheme={schemeOf(path)} home={home} onDrill={onPathChange} />
        {/* Under a union root: the root's store and that store's scan. */}
        <RootSourceLine node={path[1]} />
        <div className="nums">
          {fmtBytes(n.bytes)} · {fmtN(n.objects)} objects{share(n)}
          {newestLabel(n) && <> · last {time.label} {newestLabel(n)}</>}
          {n.last_read != null
            ? <> · last read {epochDaysToDate(n.last_read)}</>
            : readRange && !n.name.startsWith('(') && (readLogged(path[1]?.name)
              ? <> · <span className="never-read">no observed reads since {epochDaysToDate(readRange.min)}</span></>
              : <> · reads not logged</>)}
          {readRange && !n.name.startsWith('(') && readLogged(path[1]?.name) && readTint === 'hatch' && unreadSinceWrite(n.last_read, mtimeDay(n), readRange.min, n.kind !== 'file')
            && <> · <span className="written-unread">{n.kind === 'file' ? 'not read since its last write' : 'written since logging began'}{readThrough && writtenAfter(mtimeDay(n), readThrough.day) ? ` (${readThroughText(readThrough).through})` : ''}</span></>}
        </div>
        {classes}
        {users}
        {/* interactive only when the tooltip is pinned; CSS hides it on hover */}
        {ownerIdx && !n.name.startsWith('(') && <OwnerControls uri={uriOf(path)} idx={ownerIdx} node={n} lensed={ownerLensed} userIdx={userIdx} onPickUser={onPickUser} />}
        {/* The passive preview says where the controls are: any cell, at any
            depth, assigns from its pinned box (the table below only lists the
            drilled node's children). Gone once pinned or hovered into. */}
        {ownerIdx && !n.name.startsWith('(') && <div className="tt-hint tt-pin-hint">{cellAction(n, objects) === 'pin' ? 'click' : '⌥-click'} to pin · assign it here</div>}
      </>
    )
  }

  return (
    <DtTreemap<TreeNode>
      root={root}
      initialPath={initialPath}
      path={path}
      onPathChange={onPathChange}
      onCellHover={onBrush ? (n, p) => onBrush(n && p.length > (path?.length ?? 1) ? p[path?.length ?? 1].name : null) : undefined}
      // Brushing puts the table's hovered row in the spotlight (lit above every cell, the rest dimmed); a cell the
      // open plan holds itself (`useStagedIndex`, as the table marks it) gets a thin inset ring in the deletion hue,
      // its size and colour untouched.
      spotlight={brush ? kid => kid.name === brush : undefined}
      lens={ringed?.size ? (kid, p, depth, _ctx, style) => {
        if (ringed?.size && !kid.name.startsWith('(') && ringed.isItem(uriOf(p[p.length - 1] === kid ? p : [...p, kid]), kid.kind !== 'file')) return { ...style, ring: { color: 'var(--s3)', width: 3, inset: true } }
        return undefined
      } : undefined}
      // `kind` decides (`cellAction`): an object opens in the leaf viewer; a
      // directory drills even when it arrived without `children` (its children fell
      // below this view's pixel budget — the drill's own fetch brings them),
      // where the core would treat it as a leaf and pin its tip.
      onCellClick={(n, p, e) => {
        const act = cellAction(n, objects, e.altKey)
        if (act === 'open' && onOpen) { onOpen(p); return true }
        if (act === 'drill' && onPathChange) { onPathChange(p); return true }
        return false
      }}
      cellHref={hrefs && !redact ? (n, p) => {
        const act = cellAction(n, objects)
        const segs = p.slice(1).map(x => x.name)
        return act === 'open' && onOpen ? hrefs.open(segs) : act === 'drill' && onPathChange ? hrefs.drill(segs) : undefined
      } : undefined}
      getSize={n => n.bytes}
      getChildren={n => n.children}
      getLabel={n => bucketLabels?.get(n) ?? n.name}
      getId={(_n, p) => uriOf(p)}
      formatSize={fmtBytes}
      collapseChains
      reclaimTitleSpace={titleSpace === 'reclaim'}
      borderStep={borderStep === 'on'}
      branchOutline="color-mix(in oklab, var(--ink) 30%, transparent)"
      mergeSmall={mergeSmall}
      colorForCell={colorForCell}
      // Opaque cells. Upstream's default fades every nesting level by 0.82,
      // which compounds: this store nests 6+ deep under `marin/datakit/...`,
      // so leaves landed near 0.4 alpha and every category washed out to the
      // same pale grey-blue. Structure comes from borders instead (app.scss).
      depthFade={1}
      rootFade={1}
      // Depth-emphasized seams: the core default (max(1, 3-depth)) tops out
      // at 1.5px painted per side — invisible between same-grey buckets. Give
      // the top level a fat gutter (3px per side → 6px between buckets), one
      // step down a clear line, leaves a hairline. Colors come from
      // `colorForCell`'s `edge` (page-bg at depth 0, fill-adaptive below).
      // Capped by cell size: drilling into a flat dir puts hundreds of small
      // cells at depth 0, where the bucket-grade 6px seam eats the area
      // shared-edges mode exists to preserve.
      borderWidth={(depth, { w, h }) => {
        const below = Math.max(0, viewLevels - 1 - depth)
        // Width alone is a blunt cue: the top seam gets 3px and one step down
        // 2px, the rest hairlines — nesting reads from the edge color (page
        // background at the top, fill-tinted deeper) and the header bars.
        // Stepped (`borderStep`): one more pixel per level below, rounded and
        // clamped under each parent's by the core, so every level's seam differs.
        const base = borderStep === 'on' ? below + 1 : below >= 2 ? 3 : below === 1 ? 2 : 1
        return Math.min(base, Math.max(1, Math.min(w, h) / 16))
      }}
      tiling={tiling}
      renderer={renderer}
      renderTooltip={renderTooltip}
      // One docked panel below the map (above the table) that updates in place,
      // instead of a tip that chases the pointer up and down a lineage and
      // covers the cells/controls under it.
      tipMode="dock"
      // Resting state (nothing hovered / on a phone): a card about the whole
      // current view, so the panel never collapses to an empty stub.
      renderTipDefault={(n, p) => (
        <div className="tip-viewcard">
          <div className="vc-scope">{p.length > 1 ? pathText(schemeOf(p), p.slice(1).map(x => x.name), home) : n.name}</div>
          <div className="nums">
            {fmtBytes(n.bytes)} · {fmtN(n.objects)} objects{share(n)}
            {newestLabel(n) && <> · last {time.label} {newestLabel(n)}</>}
          </div>
          <div className="vc-hint">Hover a cell for its details · click one to open it.</div>
          {fileTunnel && p.length > 1 && <AppActions path={p.slice(1).map(x => x.name).join('/')} dir />}
        </div>
      )}
      renderRollup={renderRollup}
      renderLegend={redact ? undefined : legend}
      renderCrumbSuffix={node => (
        <>
          — {fmtBytes(node.bytes)} · {fmtN(node.objects)} objects
          {pricing && <> · est. {fmtUsd(estUsd(node))}/mo</>}
        </>
      )}
      mapOverlay={mapOverlay}
      renderFooter={redact
        ? undefined
        : node => (
          <div className="hint">
            <span className="stats">{fmtBytes(node.bytes)} · {fmtN(node.objects)} objects{pricing && <> · est. {fmtUsd(estUsd(node))}/mo</>}</span>
            <Tooltip content={<>Click a directory to drill in · click an object to open it · ⌥-click any cell to pin its details · click the path above (or Backspace) to go up · small children fold into “(other)” · j/k select rows in the table below</>}>
              <span className="info" aria-label="how to use the map" tabIndex={0}>ⓘ</span>
            </Tooltip>
            {!hasPanel && keys}
          </div>
        )}
      chrome={!redact}
      showLabels={!redact}
      // Names over sizes: a cell narrower than this shows only its (often
      // long) path segment; the size waits in the tooltip / a tall leaf's 2nd
      // line. The core's default (90px) let a 3-char stub sit beside "694 GiB".
      inlineSizeMinWidth={150}
      // Per-store style hook: deliberate CW/GCS presentation differences live
      // under these classes in app.scss (one codebase, no branches).
      // At the un-drilled root the crumb bar is just the root label + totals —
      // a redundant near-empty row (the topbar already names the view, the
      // footer + resting card carry the totals) that read as a gap under the
      // controls. Hide it there; a drill (breadcrumbs) or a gradient legend
      // brings it back. `bar-hidden` → app.scss.
      className={`treemap store-${scheme === 's3://' ? 'cw' : 'gcs'} tiling-${tiling}${drillLen <= 1 && !modeLegend ? ' bar-hidden' : ''}`}
    />
  )
}
