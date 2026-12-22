// The site's URL params, described once (use-prms `describeParams`): the "URL params" dialog (`UrlParamsModal`)
// shows each beside the hooks a page mounts, and `urlParams.test.ts` fails on a hook key missing here.
import { describeParams } from 'use-prms'

export interface UrlParamDoc {
  label: string
  description: string
  examples?: string[]
  /** The routes that read it, when not the map. */
  pages?: string[]
  /** A legacy spelling rewritten on load, or a dev fixture's: listed only when the URL carries it. */
  hidden?: boolean
}

export const URL_PARAMS: Record<string, UrlParamDoc> = {
  ac: {
    label: 'Age chart color',
    description: 'Colors the age chart by its own axis, using the same one-letter tokens as `c` (t tree, w written, r read, u user). When absent, the age chart follows the map\'s color.',
    examples: ['t', 'w', 'r', 'u'],
  },
  af: {
    label: 'Artifact folder',
    description: 'In a run\'s details, the folder of decision files being browsed, relative to the run\'s log directory (paths containing `..` are ignored). When absent, the table lists the per-bucket log folders.',
    pages: ['/staged', '/runs'],
  },
  after: {
    hidden: true,
    label: 'Fixture compare to',
    description: 'Development fixture only: the UTC instant the federated-scans preview compares to. Defaults to the fixture\'s built-in instant, and an invalid value shows an error.',
    pages: ['/dev/federated-scans'],
  },
  area: {
    label: 'Deletion map area',
    description: 'On a run\'s bucket-completion treemap, sizes cells by `bytes` or by `objects`. Defaults to bytes.',
    examples: ['bytes', 'objects'],
    pages: ['/staged', '/runs'],
  },
  at: {
    label: 'As-of instant',
    description: 'On the map of a union view, sets the cutoff instant: the page shows each source\'s newest scan at or before it. It is written as compact UTC (`20261013T1935Z`; ISO is also accepted), and replaces an end scan in `d`. On the federated-scans dev fixture it sets the fixture\'s "as of" instant instead. When absent, the page uses `d`.',
    examples: ['20261013T1935Z'],
  },
  atf: {
    label: 'Diff start instant',
    description: 'On the map of a union view, sets the diff\'s start as a cutoff instant (compact UTC, like `at`) when no single scan id names it. Can\'t be combined with a start scan or span in `d`. When absent, the diff starts at the previous scan.',
    examples: ['20261013T1935Z'],
  },
  avg: {
    label: 'Rate average',
    description: 'On a run\'s progress chart, smooths the rate metrics with a trailing average of this many seconds (capped at a day). The menu offers 300, 900 and 3600. Defaults to 0, which shows raw interval rates.',
    examples: ['300', '900', '3600'],
    pages: ['/staged', '/runs'],
  },
  attr: {
    label: 'Usage by',
    description: 'Groups the Cloudflare usage page\'s attribution table by `caller` (a grant, token or `session`) or `route`. Defaults to `caller`.',
    examples: ['route'],
    pages: ['/admin/usage'],
  },
  axis: {
    label: 'Right axis',
    description: 'On a run\'s progress chart, adds a second metric on the right axis: `rate`, `objects`, `bytes` or `byteRate`. Defaults to `none`, and a value equal to the left metric is ignored.',
    examples: ['none', 'objects', 'bytes', 'byteRate'],
    pages: ['/staged', '/runs'],
  },
  be: {
    label: 'Backend',
    description: 'Pins this session to a backend where VM mode is on: `vm` answers the map from `vmd` (an in-memory server over every scan), `idx` from the indexes. It re-pins the session (a cookie), stays in the URL while pinned `vm` so the links the page builds keep it, and rides on the page\'s `/api/` requests. The top bar\'s badge says which backend answered. Ignored where VM mode is off. When absent, the session keeps its pin (new sessions: `idx`, unless the deployment moves a share to `vm`).',
    examples: ['vm', 'idx'],
  },
  before: {
    hidden: true,
    label: 'Fixture compare from',
    description: 'Development fixture only: the UTC instant the federated-scans preview compares from. Defaults to the fixture\'s built-in instant.',
    pages: ['/dev/federated-scans'],
  },
  bucket: {
    label: 'Progress bucket',
    description: 'On a run\'s progress chart, limits the plotted samples (and the target line) to one bucket. When absent, all buckets are shown.',
    pages: ['/staged', '/runs'],
  },
  by: {
    label: 'Assigner',
    description: 'With a person picked in `o`, counts only the assignments this assigner made (the lens behind the assignments heatmap\'s cells). It is ignored without a person in `o`, and on deployments without ownership.',
  },
  c: {
    label: 'Map color',
    description: 'Colors the treemap by `t` (tree), `w` (when written), `r` (last read) or `u` (owner). Older spellings (`tree`, `written`, `age`, `date`, `read`, `user`) are rewritten to the letter on load. When absent, the deployment\'s default applies (owner on stores with ownership, else tree), and an axis the scan can\'t support falls back.',
    examples: ['t', 'w', 'r', 'u'],
  },
  cl: {
    label: 'Storage classes',
    description: 'Limits the view\'s bytes to the listed storage classes, one letter each, in order: `s` Standard, `n` Nearline, `c` Coldline, `a` Archive. When absent (or when all four are listed), every class is counted.',
    examples: ['s', 'nc', 'sna'],
  },
  cx: {
    label: 'Class table open',
    description: 'When present, the storage-class row under the map\'s listing is expanded into its table: each class\'s bytes, share, list price and estimated $/mo for the drilled path. When absent, the row shows only the stacked bar (its tooltip has the same numbers).',
    examples: [''],
  },
  d: {
    label: 'Scan',
    description: 'Picks the scan the page shows, and optionally the diff\'s start. A slug is a compact `YYMMDD[HH[MM]]` prefix that resolves to the latest matching scan. `END-START` pins both ends, a trailing `-7d`/`-12h` sets a look-back span, and a leading `-` keeps the end on the latest scan. When absent, the page follows the latest scan and diffs against the previous one. The map and `/names` share it, and a slug that matches no scan shows a "no scan matches" notice instead of falling back. On `/dups`, the scan whose duplicate report shows (a slug or a scan id; when absent, the newest scan with a report). On `/staged`, the scan the staged prefixes are sized at (the "sized at scan" menu; a slug naming no scan reads as absent); when absent, the newest, which the page keeps following. A run always reads the newest scan, so while an older one is picked the page dispatches none, dry or real: its run controls say to switch back.',
    examples: ['261009', '26100912', '2610091200', '-7d', '2609040002-7d', '-2609010002', '2609040002-2609010002'],
  },
  date: {
    hidden: true,
    label: 'Scan (legacy)',
    description: 'Legacy spelling of the scan selection: an ISO or compact scan id for the shown scan. It is folded into `d` and rewritten on load.',
    examples: ['2026-10-06'],
  },
  dc: {
    label: 'Digest candidates',
    description: 'The Slack digest page\'s candidate columns, `;`-separated, each the OP\'s params as `digest/codec` writes them: `w<days>` window, `t<p0>-<p1>` today\'s position, `d<w|m>` diff span, `h<m|w…>` headline figures, `k<w|m>` weeks; `.` is the defaults. Absent: one default candidate.',
    examples: ['.', 'w14,dm', '.;w45,hw'],
    pages: ['/admin/slack'],
  },
  days: {
    label: 'Usage window',
    description: 'The Cloudflare usage and cloud cost pages\' window: the last `7` or `30` days of daily snapshots. Defaults to 30.',
    examples: ['7'],
    pages: ['/admin/usage', '/admin/cost/gcp'],
  },
  denied: {
    label: 'Denied address',
    description: 'Set when a verified address isn\'t on the access list. The login wall then opens the request-access form, pre-filled with that address.',
  },
  done: {
    label: 'Completed batches open',
    description: 'When present, the fold of completed (or no longer staged) batches is open: a bare `?done` on its first page, `?done=3` on its third. When absent, it is folded. A `#batch-<id>` link to a batch in it opens it on that batch\'s page.',
    examples: ['', '3'],
    pages: ['/staged'],
  },
  dk: {
    label: 'Digest thread',
    description: 'The Slack digest page\'s preview bundle: its key, `digest/preview/<channel>/<variant>/<YYYY-MM>.json`. Absent: the newest month\'s first.',
    examples: ['digest/preview/C0C9G547AP7/sender/2026-11.json'],
    pages: ['/admin/slack'],
  },
  dm: {
    label: 'Diff area mode',
    description: '`max` sizes the diff treemap\'s cells by the larger of the old and new sizes. When absent, cells are sized by the size change (|Δ|), falling back to `max` when nothing moved.',
    examples: ['max'],
  },
  err: {
    label: 'Errors only',
    description: '`1` lists only sessions that logged errors. When absent, all sessions are listed.',
    examples: ['1'],
    pages: ['/admin/sessions'],
  },
  error: {
    label: 'Sign-in error',
    description: 'A code the sign-in endpoints attach after a failed sign-in (for example `link`, `app-link:…`, `google:…`). The sign-in page shows a matching message.',
    examples: ['link', 'app-link:not-allowed'],
    pages: ['/signin'],
  },
  ex: {
    label: 'Peak callouts',
    description: '`0` turns off the size-over-time chart\'s labels for local peaks and dips. When absent, they are on.',
    examples: ['0'],
  },
  exp: {
    label: 'Callout floor',
    description: 'The smallest prominence a peak or dip needs to get a label on the size-over-time chart, as a percent of the trace\'s range. Defaults to 10.',
    examples: ['5', '20'],
  },
  exr: {
    label: 'Callout radius',
    description: 'How far apart, in days, labeled peaks and dips on the size-over-time chart must be (a weaker one within this distance is suppressed). Defaults to 3.',
    examples: ['1', '7'],
  },
  f: {
    label: 'Name filter',
    description: 'Filters the map, its tables, charts and diff to paths matching this query, applied on the server. It is parsed with the syntax in `qs`, and a query that doesn\'t parse shows an error and isn\'t applied. On a deployment that serves search only from its index, a filtered view without `d` opens on the newest indexed scan. When absent, nothing is filtered.',
  },
  fit: {
    label: 'Fit y-axis',
    description: 'When present (as a bare `?fit`), the size-over-time chart\'s y-axis starts at the data\'s minimum instead of zero.',
    examples: [''],
  },
  flat: {
    label: 'Flat list',
    description: 'When present (as a bare `?flat`), shows staged prefixes in one table instead of one per staging batch. A filter in `q` implies it.',
    examples: [''],
    pages: ['/staged'],
  },
  from: {
    hidden: true,
    label: 'Diff start (legacy)',
    description: 'Legacy spelling of a pinned diff start (a scan id, as once used on `/names`). It is folded into `d` and rewritten on load.',
  },
  g: {
    label: 'Bucket group',
    description: 'Shows one of the store\'s named bucket groups (its `groups` config) as the map\'s root: the group\'s buckets alone, its size, objects, diff and size over time their sums. Drilling into a bucket keeps it in the crumbs (root › group › bucket); it acts at the root only. When absent, the root shows every bucket.',
    examples: ['pool-a'],
  },
  iec: {
    label: 'Binary units',
    description: 'When present (as a bare `?iec`), shows sizes in binary units (KiB, MiB, GiB). Picking units also saves the choice in this browser. When absent, the saved choice applies, else decimal units.',
    examples: [''],
  },
  k: {
    label: 'Run kind',
    description: 'Lists only the scan runs of this kind (`scan`, `reproc`, or a maintenance kind: `compact`, `merge`, `race`), and charts only those. When absent, every kind is listed.',
    examples: ['scan', 'merge'],
    pages: ['/scans'],
  },
  key: {
    label: 'Share key',
    description: 'A share-link credential. On load it is exchanged for a session and removed from the address bar, so it never carries over into later navigation or re-shares.',
  },
  l: {
    hidden: true,
    label: 'Lens (legacy)',
    description: 'Legacy review lens. It is rewritten on load to the owner axis: `user`/`mine` becomes `o=<person>` or `o=me` (with `lu`), `unclaimed`/`communal` becomes bare `o`, and `todo` becomes `k=u`.',
    examples: ['user', 'unclaimed', 'todo'],
  },
  li: {
    label: 'Legend columns',
    description: 'Which figures each treemap legend row shows, one letter each: `s` size, `p` percent of the view, `c` estimated monthly cost. Defaults to `s`.',
    examples: ['s', 'sp', 'spc'],
  },
  ln: {
    label: 'Line layout',
    description: 'When present (as a bare `?ln`), draws the size-over-time chart as separate lines instead of stacked areas.',
    examples: [''],
  },
  lu: {
    hidden: true,
    label: 'Lens user (legacy)',
    description: 'Legacy companion to `l=user`, naming the person. It is rewritten to `o=<key>` on load.',
  },
  mapColor: {
    label: 'Deletion map color',
    description: 'Colors a run\'s bucket-completion treemap by `prefix`, `bucket` or `completion`. Defaults to `prefix`.',
    examples: ['prefix', 'bucket', 'completion'],
    pages: ['/staged', '/runs'],
  },
  metric: {
    label: 'Left axis',
    description: 'The main metric on a run\'s progress chart: `rate` (objects/s), `objects`, `bytes` or `byteRate` (bytes/s). Defaults to `rate`.',
    examples: ['rate', 'objects', 'bytes', 'byteRate'],
    pages: ['/staged', '/runs'],
  },
  min: {
    label: 'Duplicates: least reclaimable',
    description: 'On `/dups`, keeps the groups whose reclaimable bytes (size × (copies − 1)) reach this many bytes. The menu offers 10 GB, 100 GB, 1 TB and 10 TB. Defaults to 0 (every group).',
    examples: ['1000000000000'],
    pages: ['/dups'],
  },
  mm: {
    label: 'Manual scans',
    description: 'How the size-over-time chart sets scans a hand submit started apart from scheduled ones: `h` draws their dots hollow, `0` draws them like the rest. When absent, a tick under the x-axis marks each (named in the legend). The tooltip names them in every style.',
    examples: ['h', '0'],
  },
  mt: {
    hidden: true,
    label: 'Lens (legacy)',
    description: 'An older spelling of `l`: `mine` becomes `o=me` (or `o=<key>` with `mu`) on load.',
    examples: ['mine'],
  },
  mu: {
    hidden: true,
    label: 'Lens user (legacy)',
    description: 'An older spelling of `lu`, rewritten to `o=<key>` on load.',
  },
  n: {
    label: 'Rows per page',
    description: 'Page size for both the children table and the diff table on the map: 20, 50, 100 or 200. Defaults to 20, and any other value reads as 20.',
    examples: ['50', '100', '200'],
  },
  name: {
    label: 'Name literal',
    description: 'The name to summarize: a case-insensitive literal substring of any one path component. Defaults to `datakit`.',
    examples: ['datakit', '.json'],
    pages: ['/names'],
  },
  nested: {
    label: 'Duplicates: nested groups',
    description: 'On `/dups`, `true` also lists the groups whose every copy sits under another group\'s copy (their bytes are counted there). Defaults to off.',
    examples: ['true'],
    pages: ['/dups'],
  },
  next: {
    label: 'Return path',
    description: 'Where to return after signing in. Only same-origin paths are accepted; anything else returns to `/`.',
    pages: ['/signin'],
  },
  nn: {
    label: 'Notes hidden',
    description: 'When present (as a bare `?nn`), the size-over-time chart hides its notes (the markers pinned to dates); the chart\'s "notes" toggle sets it, and is offered only where the chart has notes. When absent, notes show.',
    examples: [''],
  },
  o: {
    label: 'Owner',
    description: 'Narrows the map to one owner pool or person: bare `o` is unowned bytes, `o=*` owned bytes, `o=me` your own, `o=<key>` one person\'s, and `o=!<key>,<key>` bytes owned by anyone other than those people. The older spellings `unowned`, `owned`, `unclaimed` and `claimed` are rewritten. It applies only on deployments with ownership, and when absent, everything is shown.',
    examples: ['', '*', 'me', '!rw'],
  },
  obj: {
    label: 'Objects over time',
    description: 'When present, the size-over-time chart plots object counts instead of stored bytes. The values (`ym`) and range (`xr`) apply to it the same way. When absent, it plots bytes.',
    examples: [''],
  },
  og: {
    label: 'Preview token',
    description: 'A per-view token that lets link unfurlers show a detailed preview card. It grants no access, and is removed from the address bar on load so a re-share doesn\'t carry it.',
  },
  open: {
    label: 'Open object',
    description: 'Opens the named object (a child of the current directory) in the viewer below the map. Opening adds a history entry, so Back closes it, and drilling to another directory clears it.',
  },
  order: {
    label: 'Runs sort order',
    description: 'Sort direction for the runs table, `asc` or `desc`. Defaults to `desc`.',
    examples: ['asc', 'desc'],
    pages: ['/staged'],
  },
  outcome: {
    hidden: true,
    label: 'Simulated outcome',
    description: 'Development fixture only: the simulated staging response for the children-table preview. Defaults to `success`.',
    examples: ['success'],
    pages: ['/dev/children-table'],
  },
  p: {
    label: 'Drilled path',
    description: 'On a person\'s page, the folder their map is drilled into, so a deep view can be shared and Back walks out. When absent, the map shows their whole estate.',
    pages: ['/user'],
  },
  pair: {
    label: 'Duplicates: bucket pair',
    description: 'On `/dups`, keeps the groups with a copy in each of two comma-separated buckets (the same bucket twice: two copies in it), or in one bucket. Clicking a cell of the bucket-pair matrix sets it. When absent, every bucket.',
    examples: ['marin-us-central1,marin-us-east5'],
    pages: ['/dups'],
  },
  path: {
    hidden: true,
    label: 'Path (legacy)',
    description: 'A legacy link\'s drill path, as a query parameter. It is converted to the URL-path form on load, keeping the other parameters.',
  },
  pg: {
    label: 'Table page',
    description: 'On /scans, the page of the scan runs table, counting from 1 (absent: the first, the newest runs; a filter change returns to it). On /staged, the staged tables that are off their first page, counting from 1, `.`-separated: `12-3` is batch 12 on its third page, `e-2` the group staged before batches existed, and a bare `3` the one flat table (`flat`, or a filter in `q`). A completed batch\'s list of original prefixes pages under its id too. When absent, every table is on its first page; a page past a table\'s end reads as its last.',
    examples: ['2', '12-3', '12-3.15-2'],
    pages: ['/scans', '/staged'],
  },
  perf: {
    label: 'Perf panel',
    description: '`1` at load shows the time-to-render panel. The timing marks themselves are always recorded.',
    examples: ['1'],
  },
  ph: {
    label: 'Phase filter',
    description: 'On /scans, draws and lists only the phases whose name, or family (`list`, `import`: the per-bucket phases), contains this text, case-insensitively: the duration chart\'s bars, the table\'s phase bars and the legend. Every run stays listed. When absent, every phase.',
    examples: ['list', 'static', 'interval-store'],
    pages: ['/scans'],
  },
  ps: {
    label: 'Path store',
    description: 'Picks which path store the page\'s data comes from: it is read once at load and forwarded on every same-origin `/api/` request. `iv` reads the interval store on a deployment where that is opt-in, and `scan` reads the per-scan sorts on one that serves the interval store (the parity check). It has no effect on requests to a secondary store. When absent, the deployment\'s default store is used.',
    examples: ['iv', 'scan'],
  },
  q: {
    label: 'Staged filter',
    description: 'Filters staged prefixes by substring. Terms can target a field (`owner:<who>`, `staged-by:<who>`), and `|` separates alternatives. Setting it also shows one flat table. When absent, all staged prefixes are listed. On `/dups`, keeps the groups with a copy whose path contains it (case-insensitive).',
    examples: ['hedy|grace', 'staged-by:barbara'],
    pages: ['/staged', '/dups'],
  },
  qs: {
    label: 'Query syntax',
    description: 'The syntax `f` is parsed with: `simple` (terms, with `*` wildcards and exclusions) or `regex` (one case-insensitive regex over the full path). An unknown id shows an error. When absent, the store\'s default applies, else `simple`. It is ignored on a deployment that serves search only from its index, where queries are always `plain` literals.',
    examples: ['simple', 'regex'],
  },
  range: {
    label: 'Chart window',
    description: 'The time window of a run\'s progress chart: a width (`2h`, `30m`, `1d`, or `all`), optionally after an ISO end instant and `~`. It is set by dragging, zooming or panning. Defaults to the last hour, ending now.',
    examples: ['all', '6h', '2026-10-13T19:35:00.000Z~2h'],
    pages: ['/staged', '/runs'],
  },
  rb: {
    label: 'Byte suffix',
    description: 'When present (as a bare `?rb`), writes sizes with a trailing B (`GB` instead of `G`). The choice is also saved in this browser. When absent, the saved choice applies, else no suffix.',
    examples: [''],
  },
  revoked: {
    label: 'Show revoked',
    description: '`1` includes revoked grants in the admin console\'s lists. When absent, they are hidden.',
    examples: ['1'],
    pages: ['/admin'],
  },
  rn: {
    label: 'Runs per page',
    description: 'Page size of the runs table: `50` or `all`. Defaults to 20, and any other value reads as 20.',
    examples: ['50', 'all'],
    pages: ['/staged'],
  },
  rp: {
    label: 'Runs page',
    description: 'The runs table\'s page, 1-based. When absent, the table opens on the page of the run held open by `run`, else on its first page; a page past the end reads as the last.',
    examples: ['2'],
    pages: ['/staged'],
  },
  rm: {
    label: 'Run mode filter',
    description: 'Shows only `real` or only `dry` runs in the runs table. When absent, both are shown.',
    examples: ['real', 'dry'],
    pages: ['/staged'],
  },
  rq: {
    label: 'Runs search',
    description: 'A case-insensitive substring match against each run\'s id, Batch job id, actor, mode, state and buckets. When absent, every run is listed.',
    pages: ['/staged'],
  },
  rs: {
    label: 'Run state filter',
    description: 'Shows only runs in this state (one of the states listed in the table\'s state menu). When absent, runs in every state are shown.',
    pages: ['/staged'],
  },
  rt: {
    label: 'Read tint',
    description: 'How the last-read color lens tints cells: `hatch` or `touch`. It is shared by the map, its tables and the age chart. Defaults to `hatch`.',
    examples: ['touch'],
  },
  ru: {
    label: 'Run user filter',
    description: 'Shows only runs started by this user. When absent, runs from every user are shown.',
    pages: ['/staged'],
  },
  run: {
    label: 'Focused run',
    description: 'A run id (or its Batch job id). The runs table opens on that row\'s page (unless `rp` names another) with its details open, and scrolls to it once it appears, unless the link also names a `section` to land on.',
    pages: ['/staged'],
  },
  s: {
    label: 'Shade / staged sort',
    description: 'On the map, `c` shades each cell by storage class within its main color (the older spelling `class` is rewritten); when absent, there is no shading. On `/staged`, it sorts the prefix tables by a column key (`name`, `b` size, `o` objects, `d` the listing-time column, `a` last read, `idle`, …), with a `-` prefix for descending; the default is `-b`.',
    examples: ['c', 'name', '-o', 'idle'],
  },
  section: {
    label: 'Section in view (older spelling)',
    description: 'The spelling of `v` before 2026-11-11, with the section id (`diff`, `over-time`, `batch-12`). Rewritten to `v` on load; link previews read either.',
    examples: ['diff', 'over-time'],
  },
  si: {
    label: 'Decimal units',
    description: 'When present (as a bare `?si`), shows sizes in decimal units (KB, MB, GB), overriding a saved binary-units choice. Decimal is also the default.',
    examples: [''],
  },
  since: {
    label: 'Active since',
    description: 'Lists only sessions active since this date (`YYYY-MM-DD`). When absent, sessions from any date are listed.',
    examples: ['2026-10-01'],
    pages: ['/admin/sessions'],
  },
  sort: {
    label: 'Runs sort',
    description: 'The column the runs table sorts by: `started`, `by`, `mode`, `state`, `planned`, `deleted`, `bytes`, `rate`, `elapsed`, `gone`, `overwritten`, `drift`, `undo` or `buckets`. Defaults to `started`. On `/dups`, the groups\' order: `reclaim` (reclaimable bytes, the default), `size` or `idle` (longest since a copy was read or written).',
    examples: ['started', 'deleted', 'rate'],
    pages: ['/staged', '/dups'],
  },
  spy: {
    label: 'Render spy',
    description: '`1` installs the render spy (`window.__renderSpy`) and exposes the query cache as `window.__qc`, for debugging re-renders and refetches. Both are always on in development builds.',
    examples: ['1'],
  },
  st: {
    label: 'Run status',
    description: 'Lists only the scan runs with this outcome, and charts only those: `attention` (failed, or published with its data or serving short), `succeeded`, `partial` (only a side step failed), `passing` (a check failed, and the same check has passed in a later run), `known` (its only open issues are accepted, known gaps), `incomplete`, `behind` (search behind), `recovered`, `failed`, `running` or `nop`. When absent (or for any other value), every run is listed.',
    examples: ['attention', 'partial', 'passing', 'recovered'],
    pages: ['/scans'],
  },
  store: {
    label: 'Scans store',
    description: 'Which configured store\'s scan runs to show, by its key. When absent, or for an unknown key, the primary store\'s runs are shown.',
    pages: ['/scans'],
  },
  suspect: {
    label: 'Duplicates: suspect groups',
    description: 'On `/dups`, `true` also lists the groups of many copies (the report\'s threshold, 7 by default), mostly same-size collisions such as shards named alike. Defaults to off.',
    examples: ['true'],
    pages: ['/dups'],
  },
  t: {
    hidden: true,
    label: 'Group pin (legacy)',
    description: 'Retired group pin. On load, `unattributed` and `communal` become bare `o` (the unowned pool), and any other value is dropped.',
    examples: ['unattributed', 'communal'],
  },
  tier: {
    label: 'Duplicates: tier',
    description: 'On `/dups`, keeps one tier\'s groups: `tree` (the same relative path in several buckets) or `moved` (the same basename and size under different paths). When absent, both.',
    examples: ['tree', 'moved'],
    pages: ['/dups'],
  },
  tm: {
    label: 'Table mode',
    description: 'What the children table lists: `c` the directory\'s children, `f` the largest files below it, or `d` the largest folders below it. The flat modes apply only to an unscoped view of a scan that lists objects. Defaults to children.',
    examples: ['f', 'd'],
  },
  ts: {
    label: 'Date scale',
    description: 'How dates map onto the date color gradient (on the map and its tables): `log` (age on a log scale, so recent weeks spread out), `lin` (linear in calendar time) or `rank` (by bytes, so each stretch of the gradient covers about the same area). Defaults to `log`.',
    examples: ['lin', 'rank'],
  },
  u: {
    label: 'Viewer / legend pin',
    description: 'On `/admin/sessions`, filters sessions to viewers whose address contains this text. On the map it is a legacy legend pin, rewritten to `o=<key>` on load.',
  },
  um: {
    label: 'Usage ranking',
    description: 'The metric the Cloudflare usage page\'s attribution table ranks its top rows by: `requests`, `r2_reads`, `d1_rows_read` or `d1_rows_written`. Defaults to `requests`.',
    examples: ['d1_rows_written'],
    pages: ['/admin/usage'],
  },
  v: {
    label: 'Section in view',
    description: 'The section the page is scrolled to, written as the reader scrolls (unless the scroll-spy is turned off) and scrolled to on load. On the map: `map`, `table`, `time` (size over time), `diff`, `mtime` (bytes by modification date). On `/staged`: a batch (`batch-12`) or `runs`; an older `#batch-12` link is rewritten to it, and also opens that batch. The one-letter codes briefly written on 2026-11-11 (`v=o`, `v=b12`) are read too. When absent, the page opens at its top.',
    examples: ['d', 'o', 'b12', 'r'],
  },
  via: {
    label: 'Agent tab',
    description: '`agent` marks this tab as an agent\'s (an agent checking the site in someone\'s browser): the tab keeps the mark until it closes, and its visits are logged and posted to the admin channel as the agent\'s, apart from the person\'s own. Any other value clears the mark. It is removed from the address bar on load.',
    examples: ['agent'],
  },
  w: {
    label: 'Run window',
    description: 'Lists only the scan runs that started in this UTC window, written as `START~END` stamps (`YYYY-MM-DDTHHMM`) and set by dragging on the duration chart. Esc clears it, and Back undoes it. When absent, every run is listed.',
    examples: ['2026-10-12T0600~2026-10-13T0600'],
    pages: ['/scans'],
  },
  wall: {
    hidden: true,
    label: 'Force login wall',
    description: 'Development builds only: when present, shows the login wall instead of signing in automatically as the dev identity.',
    examples: [''],
  },
  x: {
    label: 'Expanded batches',
    description: 'Which staging batches are open, as `<open>_<folded>`: each side lists batch ids (`.`-separated, a run of consecutive ids as `12-15`, `e` for the group staged before batches existed) or is `*` for every batch. `12` opens batch 12, `_7` folds batch 7, `*` is "expand all", `*_7` all but 7, `_*` "collapse all", `12_*` all folded but 12. When absent, each batch follows its completion: open while anything in it is still staged, folded once done.',
    examples: ['12', '*', '_*', '*_7-9', '12.15_3'],
    pages: ['/staged'],
  },
  xr: {
    label: 'Time range',
    description: 'The size-over-time or scan-duration chart\'s displayed x-range: `1w` or `1m` (the last week / 30 days), or `<from>..<to>` (two scan stamps: the stretch brushed on the overview strip, or fitted to the selection). It only frames the chart; the selected window is `w`. When absent, the chart shows every date.',
    examples: ['1w', '1m', '2026-09-01..2026-10-01'],
  },
  yb: {
    label: 'Duration axis break',
    description: 'On scan-duration charts, `0` shows the full linear y-axis. By default a large empty range is collapsed, with slash marks on the axis and affected bars and an explicit omitted-range label. Run ends and phase transitions are kept visible.',
    examples: ['0'],
    pages: ['/scans', '/dev/scan-durations'],
  },
  ym: {
    label: 'Y values',
    description: 'What the size-over-time chart plots: `d` the change, `p` the percent change. When absent, it plots absolute sizes.',
    examples: ['d', 'p'],
  },
}

/** Register the catalogue (once, at load). */
export const describeUrlParams = (): (() => void) =>
  describeParams(Object.fromEntries(Object.entries(URL_PARAMS).map(([k, { label, description, examples }]) => [k, { label, description, examples }])))
