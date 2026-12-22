/** The fleet document's shape (`fleet.ts` reads it, `/api/fleet` serves it), with no imports: the page (`src/`) reads
 *  it too. */

export interface FleetRun {
  run_id: string
  scan: string
  status: string
  /** What started it: `schedule` (the deployment's cron), `manual` (a hand submit), null when the deployment doesn't
   *  record triggers. */
  trigger: 'schedule' | 'manual' | null
  /** Epoch s the job started. */
  started: number | null
  secs: number | null
  /** The run's cost with its downstream jobs', null when none was recorded. */
  cost_usd: number | null
  failed_at: string | null
  /** The phases whose issue is still open: no later attempt or run did its work, no later run's same check passed, and no
   *  acceptance covers it. */
  open_issues: string[]
  /** The phases whose issue is unresolved as `open_issues`' but accepted (specs/accepted-issues.md): known, not open; the
   *  rule's input (`runOutcome`: only these, `known`). */
  known_issues: string[]
  /** Each known issue's acceptance, its `phase` the issue's own (one per `known_issues` entry, in order); absent when
   *  there are none. */
  known?: Acceptance[]
  /** The Slack permalink of the run's reply in `#<deployment>-admin`; absent or null when it has none (or the deployment's
   *  `/api/scan-runs` predates it). */
  thread_url?: string | null
  /** A manual run's starter's own Slack emoji (`:name:`), as the deployment's `/api/scan-runs?emoji=1` answers it (asked
   *  of OA's broker); absent when it has none, or for any other run. */
  trigger_emoji?: string
  /** A failed run's recorded error: one line, clipped, nothing Slack reads as markup (`fleet.ts` `oneLine`); absent when
   *  none was recorded, or for any other run. */
  error?: string
  /** The run's seconds per step family (`deployCard.ts` `familySeconds`, from the phases its site lists), summing to its
   *  duration; `''` is the time no step ran. Only on the newest `CARD_RUNS` runs (what the deployment card draws), and
   *  absent from a run whose site listed no phases. */
  families?: [string, number][]
  /** The families with a step that didn't finish clean, and how (beside `families`). */
  bad?: [string, StepState][]
}

/** An acceptance (specs/accepted-issues.md): a known gap in one phase, shown once as a range rather than once per run,
 *  as a deployment's `/api/scan-runs` answers it. */
export interface Acceptance {
  /** Its row's id in the deployment's `accepted_issues`. */
  id: number
  /** A step's phase (or family, e.g. `list`), or `schedule` for a paused cron. */
  phase: string
  /** Epoch s the gap began (it may be dated back). */
  since: number
  why: string
  /** A spec path or URL. */
  ref: string | null
  /** Who accepted it, as shown: an address's local part, a grant's name; null when the deployment didn't say. */
  by: string | null
}

/** The phase an acceptance of a paused cron names. */
export const SCHEDULE = 'schedule'

/** How a step family's worst phase ended, when not clean. */
export type StepState = 'running' | 'cancelled' | 'failed'

export interface MetaPoint {
  /** The scan id, and its time (epoch s). */
  scan: string
  t: number
  bytes: number
}

/** A primary-store scan's object count and bytes (`/api/series`' root `objects`, `bytes`). */
export interface ObjPoint {
  scan: string
  t: number
  objects: number
  /** Null from a series that carried none. */
  bytes: number | null
}

export interface FleetMeta {
  /** The newest scan's bytes, and the newest at or before a day and a week before the document's `now`. */
  now: number | null
  d1: number | null
  d7: number | null
  /** The newest scan per UTC day, oldest first, over `HISTORY_DAYS`. */
  daily: MetaPoint[]
}

/** A UTC day (its 00:00, epoch s) and its scan runs' summed cost. */
export interface CostDay {
  t: number
  usd: number
}

export interface FleetHealth {
  newest_scan: string | null
  /** Seconds. */
  newest_scan_age: number | null
  /** Scans with a coverage gap, summed over the columns. */
  gaps: number
}

/** A quota's value: bytes, and the provider's own labels for it (`910 TiB`, `283 TB public`; `short`: `910Ti`). */
export interface QuotaValue {
  bytes: number
  name: string
  short: string
}

/** One storage quota pool at a deployment's newest measured scan, as its `/api/quotas` answers it (the scan step `quotas`,
 *  `dt-cloud quota snapshot`; specs/fleet-quotas.md): what the deployment's digest measures. */
export interface QuotaPool {
  /** `zone:<zone>`, `bucket:<name>`, `bucket:<name>:c<classes>`. */
  id: string
  /** The zone, else the bucket's label. */
  name: string
  /** A Slack emoji shortcode the digest marks the pool with (hf: `:earth_americas:` public, `:lock:` private). */
  icon: string | null
  buckets: string[]
  /** The storage classes it counts; empty: every byte. */
  classes: number[]
  used: number
  /** The quota in force at the scan. */
  quota: QuotaValue
  /** Its next known change, however far off. */
  next: (QuotaValue & { at: string; why: string | null }) | null
  /** Bytes a day, the digest's runway rate (negative: draining); null with no earlier scan in reach. */
  growth_per_day: number | null
  /** Days to full at that rate, 0 at or over quota; null when not filling. */
  runway_days: number | null
  /** The look-back the rate was measured over (`3d`, `1d12h`). */
  runway_span: string | null
}

/** A deployment's quota table. */
export interface FleetQuotas {
  /** False: it writes none (the step isn't on, or its site predates `/api/quotas`). True with no pools: it declares no
   *  storage quotas. */
  configured: boolean
  /** The scan measured, and its time (epoch s). */
  scan: string | null
  t: number | null
  /** The deployment's digest unit (CoreWeave states TiB, Hugging Face TB). */
  unit: { name: string; bytes: number; short: string } | null
  pools: QuotaPool[]
}

export interface FleetDeployment {
  name: string
  url: string
  color: string
  /** Its admin channel's Slack id (`FLEET_JSON`), when named. */
  channel?: string
  health: FleetHealth | null
  /** The newest scan run (maintenance runs aside). */
  last: FleetRun | null
  /** The scan runs started in the last `HISTORY_DAYS` (the newest always), at most `FLEET_RUNS`, newest first. */
  runs: FleetRun[]
  meta: FleetMeta | null
  /** The primary store's object count and bytes: the newest scan per UTC day over `HISTORY_DAYS`, oldest first. */
  objects: ObjPoint[] | null
  /** When its cron started a scan (epoch s, newest first), no-op runs included: the starts of the last `HISTORY_DAYS`, and
   *  at least the newest `RHYTHM + 1` (`freshness.ts`: its usual gap, and whether the cron has stopped). Absent when its
   *  runs couldn't be read. */
  scheduled?: number[]
  /** Each UTC day's summed cost of the scan runs that recorded one, oldest first, from the start of the previous UTC month
   *  (the month-over-month cost reply's data). From every run the deployment lists, so it reaches past `runs`'
   *  `HISTORY_DAYS`; absent when its runs couldn't be read. */
  cost_daily?: CostDay[]
  /** Its storage quotas (`/api/quotas`); null when they couldn't be read. */
  quotas?: FleetQuotas | null
  /** Its open acceptances (no end yet), newest first: a step's known gap, or `SCHEDULE`'s paused cron. Empty from a
   *  deployment that has none (or whose site predates them); absent when its runs couldn't be read. */
  accepted?: Acceptance[]
  /** Why a part is missing: `health`, `runs`, `meta`, `objects`, `quotas`. */
  errors: Partial<Record<'health' | 'runs' | 'meta' | 'objects' | 'quotas', string>>
}

export interface FleetDoc {
  /** Epoch s the document was read at. */
  now: number
  /** How many days back each deployment's runs and series reach (`HISTORY_DAYS`): the page's longest chart range. */
  days: number
  deployments: FleetDeployment[]
}

/** `/api/fleet`'s answer: the document, the full card's signed URLs per theme (null with no `SESSION_SECRET`), and each
 *  hand starter's emoji in it (`trigger_emoji`, `:name:`) as its image's URL (`faces.ts`; one with no image is absent). */
export interface FleetResponse extends FleetDoc {
  card: { dark: string; light: string } | null
  faces: Record<string, string>
}
