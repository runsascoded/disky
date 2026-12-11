/**
 * Reflect plan-sweep (plan-first) runs into D1 (moved from api/plan-sweep/jobs.ts
 * so the dispatch seam shares it; specs/done/staged-slack.md). The Batch job writes
 * only gs:// artifacts; a run's `<mode>-summary.json` fills in its
 * `deletion_runs` totals + `deletion_bands` (idempotent — only while
 * finished_ts IS NULL). A clean summary (no failed deletion) is reflected as
 * soon as it exists, while Batch still reports the job RUNNING: `plan-sweep
 * execute` writes it last and then exits 0, and the job never retries
 * (`maxRetryCount: 0`). The job's exit trap pings the site in that moment, and
 * nothing else may read this route for hours, so waiting for Batch's terminal
 * state left a finished run open (and unannounced) until someone opened /staged.
 * A summary with failed deletions waits for the terminal outcome (the job exits
 * 1); a terminal job with no summary closes with the empty digest.
 */
import type { D1Database } from "@cloudflare/workers-types"
import type { BatchConfig } from "./batchConfig.js"
import { opJobNameRe, runKey, runMode, sweepJobNameRe } from "./batchJobs.js"
import { batchJobsUrl } from "./gcp.js"
import type { FinishedRun } from "./plans.js"
import { NO_EXPIRY_DAYS } from "../../src/softDelete.js"

export const TERMINAL = new Set(["SUCCEEDED", "FAILED", "CANCELLED"])

export interface BatchJob {
  name: string
  uid: string
  createTime: string
  updateTime?: string
  status?: { state?: string; runDuration?: string; statusEvents?: { description?: string }[] }
  taskGroups?: { taskSpec?: { environment?: { variables?: Record<string, string> } } }[]
}

export interface RunSummary {
  mode: string
  bucket?: string // the run's bucket (specs/done/cw-multi-bucket.md §4); older summaries: the primary
  deleted_objects: number
  deleted_bytes: number
  skipped_gone: number
  skipped_overwritten: number
  drift_new: number
  delete_failed: number
  /** What `plan-sweep execute` required, and measured on its bucket (null: unreadable). Absent: a job from before they were recorded. */
  min_soft_delete_days?: number
  soft_delete_days?: number | null
  preserved_breakdown?: { new_since_review: number; changed_since_review: number; new_since_scan: number; unclassified: number }
  finished_ts: number
  bands: { prefix: string; bytes: number; objects: number; gone: number; overwritten: number; drift_new: number }[]
}

export async function readRunJson<T>(cfg: BatchConfig, token: string, jobId: string, filename: string): Promise<T | null> {
  const obj = encodeURIComponent(`${runKey(cfg, jobId)}/${filename}`)
  const r = await fetch(`https://storage.googleapis.com/storage/v1/b/${cfg.dataBucket}/o/${obj}?alt=media`, {
    headers: { authorization: `Bearer ${token}` },
  })
  if (r.status === 404) return null
  if (!r.ok) throw new Error(`Run artifact ${filename}: HTTP ${r.status}`)
  return r.json() as Promise<T>
}

async function readSummary(cfg: BatchConfig, token: string, jobId: string, mode: string): Promise<RunSummary | null> {
  const dir = mode === "real" ? "deleted" : "would-delete"
  return readRunJson<RunSummary>(cfg, token, jobId, `${dir}-summary.json`)
}

/** The part of `progress/<bucket>.json` (`sweep.execute_plan`, gcs's executor's snapshot) a sample keeps. */
interface ProgressSnapshot {
  decisions: Record<string, number>
  delete_bytes: number
  updated: string
  done: boolean
}

const isSnapshot = (x: unknown): x is ProgressSnapshot => {
  const p = x as Partial<ProgressSnapshot> | null
  return !!p && typeof p.updated === 'string' && Number.isFinite(Date.parse(p.updated)) && typeof p.decisions === 'object' && p.decisions !== null && typeof p.delete_bytes === 'number'
}

/** A running run's newest progress, as one `deletion_progress` sample (the history `/api/plans/progress` serves): what
 *  gcs's executor writes to D1 itself, from a job that has no D1 access. Each refresh adds at most one; a file unchanged
 *  since the last adds nothing (its `updated` is the key). Progress is advisory: an unreadable file is skipped. */
export async function mirrorProgress(cfg: BatchConfig, db: D1Database, token: string, jobId: string, bucket: string): Promise<void> {
  let p: unknown
  try {
    p = await readRunJson<unknown>(cfg, token, jobId, `progress/${bucket}.json`)
  } catch (e) {
    console.error(`${jobId}: progress unreadable`, e)
    return
  }
  if (!isSnapshot(p)) return
  const d = p.decisions
  await db.prepare(`
    INSERT OR IGNORE INTO deletion_progress (run_id, bucket, ts, deletes, bytes, gone, overwritten, failed, done, bytes_exact)
    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 1)
  `).bind(jobId, bucket, Date.parse(p.updated) / 1000, d.delete ?? 0, p.delete_bytes, d.skipped_gone ?? 0, d.skipped_overwritten ?? 0, d.delete_failed ?? 0, p.done ? 1 : 0).run()
}

/** `undo-summary.json`: the undo job rewrites it as it goes, so it says what a job that died had restored. */
export interface UndoSummary {
  dry_run: boolean
  restored: number
  restore_failed: number
  unrecoverable: number
  finished_ts: number
}

/** A run's `undo_state` from its newest undo job, once that ended: `full` when the job succeeded with every logged key live
 *  again, `partial` when it restored anything short of that, else unchanged. A summary older than the job is an earlier
 *  undo's, and a job that died before writing one reports nothing. */
async function settleUndo(cfg: BatchConfig, db: D1Database, token: string, j: BatchJob, target: string): Promise<void> {
  const row = await db.prepare("SELECT undo_state FROM deletion_runs WHERE run_id = ?").bind(target).first<{ undo_state: string }>()
  if (!row || row.undo_state === 'full') return
  const s = await readRunJson<UndoSummary>(cfg, token, target, 'undo-summary.json')
  if (!s || s.dry_run || s.finished_ts * 1000 < Date.parse(j.createTime)) return
  const state = j.status?.state === 'SUCCEEDED' && !s.restore_failed && !s.unrecoverable ? 'full' : s.restored ? 'partial' : null
  if (state) await db.prepare("UPDATE deletion_runs SET undo_state = ? WHERE run_id = ?").bind(state, target).run()
}

async function reflect(db: D1Database, jobId: string, mode: string, s: RunSummary, scheme: string, primary: string): Promise<void> {
  const real = mode === "real"
  // A bucket that retained nothing has no undo and nothing to purge; one that keeps deleted data until purged has no deadline.
  const days = real ? s.soft_delete_days ?? 0 : 0
  const undoDeadline = days > 0 && days < NO_EXPIRY_DAYS ? s.finished_ts + days * 86400 : null
  const purgeState = days > 0 && s.deleted_objects > 0 ? "pending" : "none"
  await db.prepare(`
    UPDATE deletion_runs SET
      finished_ts = ?, deleted_bytes = ?, deleted_objects = ?, skipped_gone = ?,
      skipped_overwritten = ?, drift_dirs = ?, undo_deadline = ?, purge_state = ?,
      min_soft_delete_days = COALESCE(?, min_soft_delete_days), soft_delete_days = ?
    WHERE run_id = ? AND finished_ts IS NULL
  `).bind(
    s.finished_ts, s.deleted_bytes, s.deleted_objects, s.skipped_gone,
    s.skipped_overwritten, s.drift_new, undoDeadline, purgeState, s.min_soft_delete_days ?? null, s.soft_delete_days ?? null, jobId,
  ).run()
  for (const b of s.bands ?? []) {
    await db.prepare(`
      INSERT OR REPLACE INTO deletion_bands
        (run_id, prefix, bytes, objects, gone, overwritten, drift_new_objects, undone_objects)
      VALUES (?, ?, ?, ?, ?, ?, ?, 0)
    `).bind(jobId, `${scheme}${s.bucket ?? primary}/${b.prefix}`, b.bytes, b.objects, b.gone, b.overwritten, b.drift_new).run()
  }
}


/** The deployment's recent Batch jobs (newest first): `reflectRuns` and `/api/plan-sweep/jobs` pick its sweeps and ops. */
export async function listBatchJobs(cfg: BatchConfig, token: string): Promise<BatchJob[] | { error: string }> {
  const r = await fetch(`${batchJobsUrl(cfg, cfg.region)}?pageSize=100&orderBy=${encodeURIComponent("create_time desc")}`, {
    headers: { authorization: `Bearer ${token}` },
  })
  if (!r.ok) return { error: `batch list failed (${r.status})` }
  return ((await r.json()) as { jobs?: BatchJob[] }).jobs ?? []
}

/** The deployment's recent plan-sweep runs among `jobs` (`sweepJobId`'s names). */
export const sweepJobs = (jobs: BatchJob[], cfg: Pick<BatchConfig, "store">): BatchJob[] => jobs.filter(j => sweepJobNameRe(cfg).test(j.name)).slice(0, 20)
export const jobIdOf = (j: BatchJob): string => j.name.slice(j.name.lastIndexOf("/") + 1)

/** Reflect every in-progress run that has finished (a clean summary present, one
 * with failed deletions once Batch is terminal, or Batch terminal without one)
 * plus terminal undo/purge ops. Returns the runs this
 * call finished — the caller announces them. A run that ended without a
 * summary reviewed nothing: its `plan_digest` becomes the empty digest, so a
 * failed dry-run never opens the real gate. */
export async function reflectRuns(cfg: BatchConfig, db: D1Database, token: string, jobs: BatchJob[], shape: { scheme: string; buckets: readonly string[] }): Promise<FinishedRun[]> {
  const primary = shape.buckets[0]
  const done: FinishedRun[] = []
  const pending = new Set(
    (await db.prepare("SELECT run_id FROM deletion_runs WHERE finished_ts IS NULL").all<{ run_id: string }>())
      .results.map(x => x.run_id),
  )
  for (const j of sweepJobs(jobs, cfg)) {
    const jobId = jobIdOf(j)
    if (!pending.has(jobId)) continue
    const mode = runMode(cfg, jobId)
    const terminal = TERMINAL.has(j.status?.state ?? "")
    await mirrorProgress(cfg, db, token, jobId, j.taskGroups?.[0]?.taskSpec?.environment?.variables?.SWEEP_BUCKET ?? primary)
    const summary = await readSummary(cfg, token, jobId, mode)
    if (summary && (terminal || summary.delete_failed === 0)) {
      await reflect(db, jobId, mode, summary, shape.scheme, primary)
      const ok = (!terminal || j.status?.state === 'SUCCEEDED') && summary.delete_failed === 0
      if (!ok) await db.prepare("UPDATE deletion_runs SET plan_digest = '' WHERE run_id = ?").bind(jobId).run()
      done.push({ run_id: jobId, ok })
    } else if (terminal) {
      const r = await db.prepare("UPDATE deletion_runs SET finished_ts = ?, plan_digest = '' WHERE run_id = ? AND finished_ts IS NULL")
        .bind(Math.floor(Date.now() / 1000), jobId).run()
      if (r.meta.changes) done.push({ run_id: jobId, ok: false })
    }
  }
  // Reflect terminal undo/purge ops onto their target run (state guards keep it
  // idempotent). TARGET_RUN + OP are in the op job's env. `jobs` is newest first; only a
  // run's newest undo counts, since each rewrites the same summary.
  const undoSeen = new Set<string>()
  for (const j of jobs) {
    if (!opJobNameRe(cfg).test(j.name)) continue
    const vars = j.taskGroups?.[0]?.taskSpec?.environment?.variables ?? {}
    const target = vars.TARGET_RUN
    if (!target) continue
    if (vars.OP === "undo") {
      if (undoSeen.has(target)) continue
      undoSeen.add(target)
      if (TERMINAL.has(j.status?.state ?? "")) await settleUndo(cfg, db, token, j, target)
    } else if (vars.OP === "purge" && j.status?.state === "SUCCEEDED") {
      await db.prepare("UPDATE deletion_runs SET purge_state = 'done' WHERE run_id = ? AND purge_state = 'pending'").bind(target).run()
    }
  }
  return done
}
