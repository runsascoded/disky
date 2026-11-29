# cw2: cw's pipeline and store on CoreWeave, still served from R2

Status: draft, 2026-11-22; revised 2026-11-29 for [vm-pilot.md]'s `JobBackend` (step 1, built 2026-11-26) and pyarrow 26 (landed 2026-11-28). Nothing built. Ryan's framing (2026-11-22): a disky stack has three layers that can move to CoreWeave independently: the **pipeline** (scan jobs), the **store** (the work and data dirs) and **serving** (the site and its API). cw2 moves the first two and keeps serving as it is: its outputs go to R2 and a Cloudflare site reads them, exactly as cw's do. [cw3.md] is the independent serving effort. A fully self-hosted stack (no Cloudflare) is the eventual combination, not a goal of either.

| | pipeline | store | serving |
|---|---|---|---|
| cw (today) | GCP Batch (Nextflow head) | GCS (`gs://oa-cw-s3-usage-data`) | Cloudflare, from R2 (`oa-cw-s3-usage-index`) |
| **cw2** | **Iris on CoreWeave** (`FrayBackend`) | **CAIOS** (a dedicated bucket) | Cloudflare, from R2 (unchanged) |
| [cw3] | either | either | VM mode on a CoreWeave node |

## 1. Why

- It is the first real run of the scan DAG on a second engine ([orchestrator-abstraction.md] §4): `FrayBackend` is built and tested over fray's `LocalClient`, and wiring it to Iris is what's left.
- cw scans CoreWeave buckets from GCP: every listing crosses clouds. On CoreWeave the listers sit beside the buckets (LOTA, `http://cwlota.com`, inside CoreWeave).
- cw stays up beside it, scanning the same buckets, so every cw2 output has a same-day baseline.

## 2. Design

### 2.1 Pipeline: Iris

- `executor.kind: iris` in the scan profile; `dt-cloud scan head` picks `FrayBackend` over fray's Iris client (orchestrator-abstraction §4's `backend_for`).
- Marin's `cw-us-east-02a` cluster (config `lib/iris/config/cw-us-east-02a.yaml`, read 2026-10-26): 4 always-warm `cd-gp-a192-genoa` CPU nodes (192 vCPU, 1.5 TB RAM, 7 TB NVMe each), shared with Marin's CPU work; tasks are pods (`KubernetesProvider`), so there's no VM to wait for. A scan task asks for its profile label's CPU / RAM / disk as it does on Batch (`machine_shape`).
- The head itself runs as an Iris job (a small CPU pod) and submits the DAG's tasks as child jobs.
- **Two seams.** The DAG's tasks go through `scan_backend.Backend` (`FrayBackend` here). Some steps also submit jobs of their own, through `job_backend.JobBackend` ([vm-pilot.md] step 1: `GcpBatch`, `Local`): cw's `static-names` (`options.static-names.profile`: the staged stages, and `compact_cmd`'s coordinator), the interval store's carries and compactions (`append_runner.BatchRunner`), `vm-pack` with `batch`, `access-jobs`. On Iris each needs either an `Iris` `JobBackend` (a Batch-JSON spec's container, env, secrets and resources as a fray `JobRequest`, over the head's client: the pilot's "Kubernetes Job (later)" slot), or cw2's profile choosing the in-task path, as the pilot's `scan box` does (`static-names` without `profile`: the one-machine `static-names add`; cw's interval-store append is already in-task). Recommended for the first runs: in-task, each task asking Iris for what its step needs; an `Iris` `JobBackend` only where a step's own fan-out is needed for wall time. cw runs static-names staged today; whether one pod on a 192 vCPU node holds `static-names add` for cw is unmeasured.
- **Not the pilot's route.** The pilot runs a scan's whole head as one job with Nextflow's local executor inside (its tasks processes of that container), because a single VM has no per-task isolation to offer. Iris does (a pod per task, its own resources and secrets), and `FrayBackend` is built for it.
- **The trigger** (open, §4 item 2): what starts the head on schedule (cw scans every 6 hours). Candidates: a scheduled GitHub Actions workflow running `iris job run` (needs an Iris principal in GHA), or a Kubernetes CronJob in Marin's cluster (needs kube access).
- pyarrow ≥ 23 for `marin-finestore`: disky is on 26.0.1 since 2026-11-28 (`[cloud]` b7b463a84 + 4b81fbd24; pyrmts `>=21,<27`).

### 2.2 Store: a dedicated CAIOS bucket

- One bucket for work and data (prefixes `work/`, `data/`), ~1–2 TB, in a zone with spare quota (Ryan, 2026-11-22: no permission needed at that size). Zones per the 2026-10-07 quotas: US-EAST-02A 910 TiB (767 TiB used on 9/16), US-EAST-01A 100 TiB (empty). The same zone as the Iris cluster that runs the tasks keeps reads on LOTA: US-EAST-02A.
- Inside CoreWeave, `http://cwlota.com`; from outside (the laptop, Cloudflare), `https://cwobject.com`. Every path is already `blobstore.Store` / `blobfs` over s3fs with an endpoint, which cw uses for its scanned buckets.
- Not a public bucket; the site never reads it (R2 serves).

### 2.3 Secrets and identity

Per orchestrator-abstraction §4's research, option (a): the head resolves the profile's bindings once and hands each task exactly its own through `EnvironmentConfig.secrets` with `SecretBehavior.ISOLATE` (files under `/run/rigging/secrets/<NAME>`, read by `rigging.secrets.get_secret`). The head's own come with its Iris job submission. No GCP identity anywhere: no Secret Manager, no service-account key (the key in §4's option (b) was only for a CoreWeave pipeline writing a GCS store, which cw2 doesn't do).

The bindings: CW keys (scanned buckets read; the cw2 bucket read/write), R2 publish keys (cw2's own R2 bucket), D1 (`index-sync`, `scan-run` records), Slack (cw2's own channel pair).

### 2.4 Serving: R2, as cw

- `publish-r2` copies the served set to cw2's own R2 bucket; `index-sync` writes footers to cw2's D1; a Pages project for cw2 (open, §4 item 3: a full deployment with prod + dev per the parity baseline, or a dev-only experiment).

### 2.5 Validation

- **Pipeline parity** (deterministic): cw's listing for scan `S`, fed to cw2's pipeline from `index` on, gives the same interval-store and static-name bytes as cw's own run of `S` (same image, same pyarrow). Listings themselves can't match: 02a churns ±90 TiB between scans.
- **Live**: cw and cw2 scanning the same day, totals agree within the churn between their listings' times; `/scans` records both.
- **Cost / time**: per-stage wall time and CPU-hours, cw (Batch) vs cw2 (Iris), from each run's phases.
- **Run records** ([vm-pilot.md] "Still open", the same gap for box runs): `scan-run reconcile` and `finish`'s pricing look a run's jobs up on Batch. An Iris run needs the fray client as the lookup (a head lost mid-run otherwise stays `running` on `/scans`), and a per-step cost from a rate (Marin's nodes are free at the margin), as the pilot's step 6 does for the box.

## 3. Steps

1. Done (2026-11-28): pyarrow 26 + pyrmts widening; `marin-fray[iris]` as the `fray` extra.
2. `executor.kind: iris`: `backend_for`, the Iris client construction (cluster, principal), secrets per §2.3, and the run-record lookup (§2.5); tested against fray's `LocalClient` as now, plus one manual run on Iris (needs §4 item 1).
3. The bucket (§2.2) and cw2's profile on a `cw2` branch (one deployment, one branch).
4. Manual scans (§2.5), then the trigger (§2.1), then the schedule.

## 4. Open (Ryan's)

1. Marin's go for scan tasks on `cw-us-east-02a`'s CPU nodes (earlier rule: no CoreWeave jobs until Marin's go). The bucket needs none (Ryan, 2026-11-22).
2. The trigger (§2.1).
3. Serving shape: a full deployment (prod + dev, `cw2.oa.dev`) or a dev-only one.
4. Who creates the bucket: whose CW key has bucket-create.

[cw3]: cw3.md
[cw3.md]: cw3.md
[orchestrator-abstraction.md]: orchestrator-abstraction.md
[vm-pilot.md]: vm-pilot.md
