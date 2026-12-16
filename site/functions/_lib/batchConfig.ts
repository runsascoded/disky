// The deployment's GCP Batch settings for the sweep executors
// (specs/done/oa-decoupling.md step 5): which project the jobs run in, where, from
// which image, against which data bucket. All from `[vars]`; nothing here
// names a deployment, the region included (`BATCH_REGION`: no default). A route
// asks for the keys it needs and answers 503 naming the first one unset.
import { type Labels, parseLabels } from './costLabels.js'

/** The `[vars]` (and the `GCP_SA_KEY` secret) the executors read. */
export interface BatchEnv {
  /** The GCP project the Batch jobs, secrets and logs live in. Unset: the
   *  `project_id` of `GCP_SA_KEY`. */
  GCP_PROJECT?: string
  GCP_SA_KEY?: string
  /** Full resource name of an IaC-managed, task-log-only Logging view. */
  GCP_LOG_VIEW?: string
  /** The deployment's Batch region: where a job whose buckets name no one
   *  region of their own (`BUCKET_REGIONS`) runs. No default: a job belongs
   *  beside its buckets, and only the deployment knows where those are. The
   *  plan-sweep routes need it (their jobs always run there); a sweep whose
   *  cut `BUCKET_REGIONS` places in one region doesn't. */
  BATCH_REGION?: string
  /** `{bucket: region}` as JSON: a one-region bucket cut runs its job there,
   *  beside the data. Unset: every job in `BATCH_REGION`. */
  BUCKET_REGIONS?: string
  /** The bucket a run's plan.json, manifest and logs land in. */
  DATA_BUCKET?: string
  /** This deployment's D1 (id + name), passed to executor jobs so they record their runs. */
  D1_DB_ID?: string
  D1_DB_NAME?: string
  /** The executor's container image. */
  SWEEP_IMAGE?: string
  /** The Secret Manager secret (a name in `GCP_PROJECT`) holding a read-only site token: the executors' jobs get it as
   *  `$SITE_TOKEN`. */
  SWEEP_SITE_TOKEN_SECRET?: string
  /** The store this build serves (`src/stores.ts`): the plan-sweep executor names its run dirs
   *  (`sweep/<store>/runs/<job>`) and jobs (`<store>-sweep-<mode>-…`, `<store>-undo-…`, `<store>-purge-…`) by it. */
  STORE?: string
  /** Historical review source after per-scan files retire, and its Secret Manager ENV-to-name bindings. */
  SWEEP_REVIEW_STORE?: string
  SWEEP_REVIEW_SECRETS?: string
  /** Guided cold-ramp envelope by default; adaptive probes faster after validation. */
  SWEEP_PACING?: string
  /** The Cloudflare account the executor records runs to (its D1). */
  CF_ACCOUNT_ID?: string
  /** The S3 endpoint a plan-sweep run deletes through. */
  SWEEP_S3_ENDPOINT?: string
  /** A plan-sweep run's store keys: `{"<ENV>": "<secret>"}` JSON (`AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY`), each a
   *  Secret Manager name in `GCP_PROJECT`. */
  SWEEP_S3_SECRETS?: string
  /** Cost-attribution labels (`k=v,…`) for the jobs' VMs and disks (`costLabels.ts`). Unset: none. */
  DISKY_LABELS?: string
  /** The Pub/Sub topic (`projects/<p>/topics/<t>`) a plan-sweep job publishes its state changes to (infra `BatchEvents`:
   *  `dt-cloud batch-events serve`), which reads the jobs route as Batch reports the job's end (`batchJobs.sweepBatchSpec`).
   *  Unset: none, and a job's end is reflected by the next read of that route. */
  BATCH_EVENTS_TOPIC?: string
}

export interface BatchConfig {
  project: string
  region: string
  bucketRegions: Record<string, string>
  dataBucket: string
  image: string
  /** `SWEEP_SITE_TOKEN_SECRET`. */
  siteTokenSecret: string
  cfAccountId: string
  s3Endpoint: string
  /** `SWEEP_S3_SECRETS`, as given (`batchJobs.secretBindings` reads it). */
  s3Secrets: string
  /** `STORE`. */
  store: string
  /** The deployment's D1 (`sweep execute`/`undo` record their runs there). */
  d1DbId: string
  d1DbName: string
  /** `DISKY_LABELS`, parsed; each job adds its `component`. */
  labels?: Labels
  /** `BATCH_EVENTS_TOPIC`. */
  eventsTopic?: string
}

export type BatchKey = 'GCP_PROJECT' | 'BATCH_REGION' | 'DATA_BUCKET' | 'SWEEP_IMAGE' | 'SWEEP_SITE_TOKEN_SECRET' | 'CF_ACCOUNT_ID' | 'SWEEP_S3_ENDPOINT' | 'SWEEP_S3_SECRETS' | 'STORE' | 'D1_DB_ID'

const projectOfKey = (saKey?: string): string => {
  if (!saKey) return ''
  try { return (JSON.parse(saKey) as { project_id?: string }).project_id ?? '' } catch { return '' }
}

/** The config, or the first of `need` that is unset. Keys not needed come back
 *  as ''. */
export function batchConfig(env: BatchEnv, need: readonly BatchKey[]): BatchConfig | { missing: BatchKey } {
  const cfg: BatchConfig = {
    project: env.GCP_PROJECT || projectOfKey(env.GCP_SA_KEY),
    region: env.BATCH_REGION ?? '',
    bucketRegions: env.BUCKET_REGIONS ? JSON.parse(env.BUCKET_REGIONS) as Record<string, string> : {},
    dataBucket: env.DATA_BUCKET ?? '',
    image: env.SWEEP_IMAGE ?? '',
    siteTokenSecret: env.SWEEP_SITE_TOKEN_SECRET ?? '',
    cfAccountId: env.CF_ACCOUNT_ID ?? '',
    s3Endpoint: env.SWEEP_S3_ENDPOINT ?? '',
    s3Secrets: env.SWEEP_S3_SECRETS ?? '',
    store: env.STORE ?? '',
    d1DbId: env.D1_DB_ID ?? '',
    d1DbName: env.D1_DB_NAME ?? '',
    labels: parseLabels(env.DISKY_LABELS),
    ...(env.BATCH_EVENTS_TOPIC ? { eventsTopic: env.BATCH_EVENTS_TOPIC } : {}),
  }
  const field: Record<BatchKey, keyof BatchConfig> = {
    GCP_PROJECT: 'project', BATCH_REGION: 'region', DATA_BUCKET: 'dataBucket', SWEEP_IMAGE: 'image', SWEEP_SITE_TOKEN_SECRET: 'siteTokenSecret', CF_ACCOUNT_ID: 'cfAccountId', SWEEP_S3_ENDPOINT: 's3Endpoint', SWEEP_S3_SECRETS: 's3Secrets', STORE: 'store', D1_DB_ID: 'd1DbId',
  }
  const missing = need.find(k => !cfg[field[k]])
  return missing ? { missing } : cfg
}

/** The 503 message for an unset key: `<what> not configured (<KEY> unset)`. */
export const notConfigured = (what: string, key: string): string => `${what} not configured (${key} unset)`
