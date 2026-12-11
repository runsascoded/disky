/**
 * The executor contract behind the dispatch seam (`_lib/executor.ts`,
 * specs/done/staged-slack.md). Each implementation (`planDispatch.planSweep`,
 * `sweepDispatch.sweep`) depends only on this module, so the seam can import
 * them without a cycle.
 */
import type { D1Database } from '@cloudflare/workers-types'
import type { BatchEnv } from './batchConfig.js'
import type { FinishedRun, RunRow } from './plans.js'
import type { NotifyEnv } from './stagedSlack.js'

export type ExecEnv = NotifyEnv & BatchEnv & {
  DB?: D1Database
  GCP_SA_KEY?: string
  /** The service account a dispatched Batch job runs as (a `[vars]` entry;
   *  the dispatcher behind `GCP_SA_KEY` must be able to act as it). */
  JOB_SA?: string
  EXECUTOR?: string
  /** `"0"`: this environment never acts on a sweep's jobs or data, nor on the real digest, whatever credentials it holds
   *  (a dev stack on production's data whose `GCP_SA_KEY` is there for "Run a scan"): no sweep, undo or purge dispatch
   *  (`dispatchPlan`, `undoSweepRun`, `/api/plan-sweep/undo` and `/purge`), no stop (`/api/plan-sweep/stop`'s cancel,
   *  `/api/sweep/stop`'s STOP file) and no digest re-apply (`POST /api/digest-reapply`), each a 403 after its auth gate.
   *  Reads (job lists, logs, run files) stay open, but the job lists (`/api/sweep/jobs`, `/api/plan-sweep/jobs`) don't
   *  record finished runs in D1 or announce them in Slack: production does that on its next read. Unset: dispatch as configured. */
  SWEEP_DISPATCH?: string
  STORE_SCHEME?: string
  STORE_BUCKETS?: string
}

/** The refusal where `SWEEP_DISPATCH` is `"0"`. */
export const SWEEPS_OFF = 'sweep and job dispatch is off in this environment (SWEEP_DISPATCH = "0")'

/** Whether `env` refuses every sweep, undo and purge dispatch, sweep stop and digest re-apply. */
export const sweepsOff = (env: { SWEEP_DISPATCH?: string }): boolean => env.SWEEP_DISPATCH === '0'

/** What a dispatch selected, by the sizes its page showed at the scan. Display only (a run's row until its manifest
 *  says, the thread's dispatched line): client-sent, and nothing about what a run deletes reads it. */
export interface Expected { bytes: number; objects: number }

const count = (v: unknown): v is number => typeof v === 'number' && Number.isFinite(v) && v >= 0

/** A request's `expected`, when it is one; anything else is dropped, never a refused dispatch. */
export function parseExpected(raw: unknown): Expected | undefined {
  const e = raw as Partial<Expected> | null | undefined
  return e && count(e.bytes) && count(e.objects) ? { bytes: e.bytes, objects: e.objects } : undefined
}

/** The job env carrying it (the executor ignores these), read back by the jobs list (`expectedOfVars`). */
export const expectedVars = (e: Expected | undefined): Record<string, string> =>
  e ? { EXPECTED_BYTES: String(e.bytes), EXPECTED_OBJECTS: String(e.objects) } : {}

export function expectedOfVars(vars: Record<string, string | undefined>): Expected | undefined {
  const { EXPECTED_BYTES: b, EXPECTED_OBJECTS: o } = vars
  return b === undefined || o === undefined ? undefined : parseExpected({ bytes: Number(b), objects: Number(o) })
}

export interface DispatchReq {
  planId: number
  mode: 'dry' | 'real'
  /** The scan to list from (each item is held to its own staging scan, `plan_items.as_of`). Optional for `real` when
   *  a dry run of exactly `items` exists: its scan. */
  date?: string
  /** The items the run acts on (`digestLines`: a prefix, or `=<key>` for an object): the rows checked on /staged.
   *  Absent: the whole plan (the Slack thread's buttons). Never more than named (specs/done/delete-what-you-see.md). */
  items?: string[]
  actor: string
  siteUrl: string
  /** gcs only: a `-b` cut of the plan's buckets (empty/absent = all). */
  buckets?: string[]
  /** Real runs: the soft-delete minimum the person confirming was shown (absent, an old card or an API client: the executor's default).
   *  A lower current minimum refuses the run (`softDelete.weakerThanShown`). */
  shownMinSoftDeleteDays?: number
  /** gcs only: the executor's machine (`SWEEP_MACHINES`; absent = the default). */
  machine?: 'n2-highmem-8' | 'n2-highmem-32'
  /** What the dispatcher selected, display only. */
  expected?: Expected
}

export interface DispatchErr { ok: false; status: number; error: string; extra?: Record<string, unknown> }

export const refuse = (status: number, error: string, extra?: Record<string, unknown>): DispatchErr =>
  ({ ok: false, status, error, ...(extra ? { extra } : {}) })

export interface Launched { job_id: string; extra: Record<string, unknown> }

/** A dispatch an executor has validated against the plan, ready to launch. */
export interface Prepared {
  /** The items the run acts on, as `digestLines` (canonical prefixes; an
   * exact object as `=<key>`): the digest's input. */
  prefixes: string[]
  launch(date: string, digest: string, reviewed?: RunRow): Promise<Launched | DispatchErr>
}

export interface Executor {
  /** The scan ids this executor accepts, and how to say so. */
  dateRe: RegExp
  dateHint: string
  prepare(env: ExecEnv, db: D1Database, req: DispatchReq): Promise<Prepared | DispatchErr>
  /** Reflect finished runs into D1 (totals, digests); the runs this call closed. */
  refresh(env: ExecEnv, db: D1Database): Promise<FinishedRun[]>
}
