// The executors' Batch job spec, and the plan-sweep executor's run names. Everything deployment-specific comes from
// the batch config (`batchConfig.ts`: store, image, data bucket, S3 endpoint and keys, project, region); the
// GCP auth lives in `gcp.ts`. A plan-sweep run deletes from one bucket, so it
// always runs in the deployment's Batch region (`BATCH_REGION`), which its
// callers require: the job mounts the data bucket, so that is its region.
import type { BatchConfig } from "./batchConfig.js"
import { labelBatchSpec } from "./costLabels.js"
import { batchJobsUrl } from "./gcp.js"

export const secretRef = (cfg: Pick<BatchConfig, 'project'>, name: string): string =>
  `projects/${cfg.project}/secrets/${name}/versions/latest`

/** The `GCP_PROJECT` … `STORE` a plan-sweep dispatch (`planDispatch`, `plan-sweep/undo`, `plan-sweep/purge`) needs
 *  before it submits: a deployment that leaves any unset has no plan-sweep executor. */
export const PLAN_SWEEP_NEEDS = ['GCP_PROJECT', 'BATCH_REGION', 'DATA_BUCKET', 'SWEEP_IMAGE', 'SWEEP_S3_ENDPOINT', 'SWEEP_S3_SECRETS', 'SWEEP_SITE_TOKEN_SECRET', 'STORE'] as const

/** `{"<ENV>": "<secret>"}` JSON (a `[vars]` binding: `SWEEP_S3_SECRETS`, `SWEEP_REVIEW_SECRETS`) → each env var's Secret
 *  Manager ref. Unset: none. A name that isn't an env var, or a secret that isn't a bare secret name, throws. */
export function secretBindings(cfg: Pick<BatchConfig, 'project'>, raw: string | undefined, what: string): Record<string, string> {
  const bindings = JSON.parse(raw || '{}') as Record<string, unknown>
  const out: Record<string, string> = {}
  for (const [key, name] of Object.entries(bindings)) {
    if (!/^[A-Z][A-Z0-9_]*$/.test(key) || typeof name !== 'string' || !/^[\w-]+$/.test(name)) throw new Error(`invalid ${what} secret binding`)
    out[key] = secretRef(cfg, name)
  }
  return out
}

/** A Batch job running `bash -c <script>` on `image` as `jobSa`, in the deployment's Batch region, the data bucket
 *  FUSE-mounted at /gcs/<bucket>, with `DATA_BUCKET` and exactly the `env` and Secret Manager refs (`secrets`) given: no
 *  store credentials of its own, so a job that reads a store names its keys. `component` is its cost-attribution label
 *  (with `cfg.labels`). */
export function batchTaskSpec(cfg: BatchConfig, jobSa: string, image: string, script: string, env: Record<string, string>, secrets: Record<string, string>, component: string): unknown {
  const DATA_BUCKET = cfg.dataBucket
  return labelBatchSpec({
    taskGroups: [{
      taskCount: 1,
      taskSpec: {
        runnables: [{
          container: {
            imageUri: image,
            entrypoint: "/bin/bash",
            commands: ["-c", script],
            volumes: [`/mnt/disks/gcs/${DATA_BUCKET}:/gcs/${DATA_BUCKET}:rw`],
          },
        }],
        computeResource: { cpuMilli: 8000, memoryMib: 16000 },
        maxRetryCount: 0,
        maxRunDuration: "86400s",
        volumes: [{
          gcs: { remotePath: DATA_BUCKET },
          mountPath: `/mnt/disks/gcs/${DATA_BUCKET}`,
          mountOptions: ["--implicit-dirs"],
        }],
        environment: {
          variables: { DATA_BUCKET, ...env },
          secretVariables: { ...secrets },
        },
      },
    }],
    allocationPolicy: {
      instances: [{ policy: { machineType: "n2-standard-8", bootDisk: { type: "pd-balanced", sizeGb: "100" } } }],
      serviceAccount: { email: jobSa },
      location: { allowedLocations: [`regions/${cfg.region}`] },
    },
    logsPolicy: { destination: "CLOUD_LOGGING" },
  }, cfg.labels, component)
}

/** The route a plan-sweep job's end is reflected by (into D1, and its result posted to the plan's Slack thread). */
export const PLAN_SWEEP_REFRESH = "/api/plan-sweep/jobs"

/** The plan-sweep executor's job: `batchTaskSpec` on `SWEEP_IMAGE`, with the executor's S3 env and its store keys
 *  (`SWEEP_S3_SECRETS`). `bucket` is the bucket the executor acts on (`SWEEP_BUCKET`); `env` merges in per-job
 *  variables, `secrets` per-job Secret Manager refs; `component` the jobs' cost-attribution label.
 *
 *  With `BATCH_EVENTS_TOPIC` (`cfg.eventsTopic`) and the job's `SITE_URL`, the job publishes its state changes there
 *  (`notifications`, `JOB_STATE_CHANGED`) and carries what `dt-cloud batch-events serve` reads on its terminal state:
 *  `SITE_REFRESH` (the route, under `SITE_URL`) and `SITE_TOKEN` (the job grant, `SWEEP_SITE_TOKEN_SECRET`). So a run,
 *  an undo or a purge is reflected as Batch reports its end, not when someone next reads the route. */
export function sweepBatchSpec(cfg: BatchConfig, jobSa: string, script: string, bucket: string, env: Record<string, string> = {}, secrets: Record<string, string> = {}, component = "sweep"): unknown {
  const events = cfg.eventsTopic && env.SITE_URL ? cfg.eventsTopic : null
  const spec = batchTaskSpec(cfg, jobSa, cfg.image, script, {
    SWEEP_BUCKET: bucket, SWEEP_S3_ENDPOINT: cfg.s3Endpoint,
    AWS_DEFAULT_REGION: "us-east-1",
    AWS_EC2_METADATA_DISABLED: "true",
    DT_S3_ADDRESSING_STYLE: "virtual",
    ...(events ? { SITE_REFRESH: PLAN_SWEEP_REFRESH } : {}),
    ...env,
  }, {
    ...secretBindings(cfg, cfg.s3Secrets, "SWEEP_S3"),
    ...(events ? { SITE_TOKEN: secretRef(cfg, cfg.siteTokenSecret) } : {}),
    ...secrets,
  }, component)
  return events ? { ...(spec as object), notifications: [{ pubsubTopic: events, message: { type: "JOB_STATE_CHANGED" } }] } : spec
}

/** Submit a Batch job; returns { ok, status, text } (caller maps errors). */
export async function submitBatch(cfg: BatchConfig, token: string, jobId: string, spec: unknown): Promise<{ ok: boolean; status: number; text: string }> {
  const r = await fetch(`${batchJobsUrl(cfg, cfg.region)}?job_id=${jobId}`, {
    method: "POST",
    headers: { authorization: `Bearer ${token}`, "content-type": "application/json" },
    body: JSON.stringify(spec),
  })
  return { ok: r.ok, status: r.status, text: await r.text() }
}

/** Compact UTC stamp `YYYYMMDD-HHMMSS` for a job id. */
export const jobStamp = (): string =>
  new Date().toISOString().replace(/[-:]/g, "").replace("T", "-").slice(0, 15).toLowerCase()

type Names = Pick<BatchConfig, 'store'>

/** A plan-sweep run dir's key in the data bucket: `sweep/<STORE>/runs/<job>`. */
export const runKey = (cfg: Names, jobId: string): string => `sweep/${cfg.store}/runs/${jobId}`
/** The FUSE-mount path of a run dir inside the Batch job. */
export const runMountPath = (cfg: Names & Pick<BatchConfig, 'dataBucket'>, jobId: string): string => `/gcs/${cfg.dataBucket}/${runKey(cfg, jobId)}`
export const runGsPath = (cfg: Names & Pick<BatchConfig, 'dataBucket'>, jobId: string): string => `gs://${cfg.dataBucket}/${runKey(cfg, jobId)}`

/** A plan-sweep run's job id, `<STORE>-sweep-<mode>-<stamp>z`; an op on one (undo, purge), `<STORE>-<op>-<stamp>z`. */
export const sweepJobId = (cfg: Names, mode: 'dry' | 'real', stamp = jobStamp()): string => `${cfg.store}-sweep-${mode}-${stamp}z`
export const opJobId = (cfg: Names, op: 'undo' | 'purge', stamp = jobStamp()): string => `${cfg.store}-${op}-${stamp}z`

const escapeRe = (s: string): string => s.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')
/** A run id this deployment's plan-sweep dispatch made (`sweepJobId`), exactly. */
export const sweepRunRe = (cfg: Names): RegExp => new RegExp(`^${escapeRe(cfg.store)}-sweep-(dry|real)-\\d{8}-\\d{6}z$`)
/** A Batch job name (`…/jobs/<id>`) of this deployment's plan-sweep runs, or of its ops (`undo`, `purge`). */
export const sweepJobNameRe = (cfg: Names): RegExp => new RegExp(`/jobs/${escapeRe(cfg.store)}-sweep-(dry|real)-`)
export const opJobNameRe = (cfg: Names): RegExp => new RegExp(`/jobs/${escapeRe(cfg.store)}-(undo|purge)-`)
/** A plan-sweep run id's mode. */
export const runMode = (cfg: Names, jobId: string): 'dry' | 'real' => jobId.startsWith(`${cfg.store}-sweep-real-`) ? 'real' : 'dry'
