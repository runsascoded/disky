# cw2: cw's pipeline and store on CoreWeave, still served from R2

Status: draft, 2026-11-22; revised 2026-11-29 for [vm-pilot.md]'s `JobBackend` (step 1, built 2026-11-26) and pyarrow 26 (landed 2026-11-28). §3 step 2 built 2026-11-29 (`executor.kind: iris`, local tests only; no Iris job has run). Ryan's framing (2026-11-22): a disky stack has three layers that can move to CoreWeave independently: the **pipeline** (scan jobs), the **store** (the work and data dirs) and **serving** (the site and its API). cw2 moves the first two and keeps serving as it is: its outputs go to R2 and a Cloudflare site reads them, exactly as cw's do. [cw3.md] is the independent serving effort. A fully self-hosted stack (no Cloudflare) is the eventual combination, not a goal of either.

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

- `executor.kind: iris` in the scan profile (`cluster`, `image`; optional `controller`, `user`); `dt-cloud scan head` picks `FrayBackend` over fray's Iris client (`backend_for`). Built 2026-11-29 (§3 step 2).
- **The client** (`iris_cluster.client`, made when the run starts, so `scan head -n` needs no cluster): inside an Iris task, the task's own client. Each task's job is then a child of the head's (`/<user>/<head>/<task>`), the cluster trusts it as in-cluster, and it presents the task's controller-minted token as the job's owner: the principal is whoever submitted the head. Off the cluster (an operator through a port-forward), a client for `cluster`'s controller (`controller`, else Iris's own config for `cluster`) with rigging's credentials (`$MARIN_CLUSTER_TOKEN`), its top-level jobs under `user` (`IRIS_USER`).
- **Each task's job** runs `executor.image` as is (`setup_scripts=[]`: no Iris uv sync, no workspace bundle). A resubmitted name adopts a job still running under it (fray's `adopt_existing`; Iris replaces a finished one), so a head restarted for the scan re-attaches to its running tasks rather than starting them twice. That needs a stable name for the head's own job per scan (e.g. `disky-cw2-scan-<scan>`): its tasks' names sit under it.
- Marin's `cw-us-east-02a` cluster (config `lib/iris/config/cw-us-east-02a.yaml`, read 2026-10-26): 4 always-warm `cd-gp-a192-genoa` CPU nodes (192 vCPU, 1.5 TB RAM, 7 TB NVMe each), shared with Marin's CPU work; tasks are pods (`KubernetesProvider`), so there's no VM to wait for. A scan task asks for its profile label's CPU / RAM / disk as it does on Batch (`machine_shape`).
- The head itself runs as an Iris job (a small CPU pod) and submits the DAG's tasks as child jobs.
- **Two seams.** The DAG's tasks go through `scan_backend.Backend` (`FrayBackend` here). A step can also submit jobs of its own, through `job_backend.JobBackend` ([vm-pilot.md] step 1: `GcpBatch`, `Local`). On Iris such a step needs either an `Iris` `JobBackend` or the profile's in-task path. For the first runs: in-task (§2.1.1).
- **Not the pilot's route.** The pilot runs a scan's whole head as one job with Nextflow's local executor inside (its tasks processes of that container), because a single VM has no per-task isolation to offer. Iris does (a pod per task, its own resources and secrets), and `FrayBackend` is built for it.
- **The trigger** (open, §4 item 2): what starts the head on schedule (cw scans every 6 hours). Candidates: a scheduled GitHub Actions workflow running `iris job run` (needs an Iris principal in GHA), or a Kubernetes CronJob in Marin's cluster (needs kube access). Found 2026-11-29 (`lib/iris/config/cw-us-east-02a.yaml` at the pinned `marin-iris`): the controller is IP-locked to Marin's egress ("no off-cluster user surface"), and an off-cluster request must present a bearer whose principal is in `allowed_submitters`. A GitHub-hosted runner can't reach it directly; the routes are a CronJob in the cluster, a runner on Marin's network, or submitting through the federation parent (`iris.oa.dev`, IAP-fronted), if Marin's federation forwards a job to `cw-us-east-02a` (a question for Marin).
- pyarrow ≥ 23 for `marin-finestore`: disky is on 26.0.1 since 2026-11-28 (`[cloud]` b7b463a84 + 4b81fbd24; pyrmts `>=21,<27`).

#### 2.1.1 Steps that submit their own jobs: in-task first

cw's steps that submit, or could submit, jobs of their own (`o/cw:job/profiles/cw.yml`), and what cw2's profile does instead:

| step | on cw today | in cw2's profile |
|---|---|---|
| `static-names` | staged (`profile`): its stages are Batch jobs coordinated by leases in GCS (`static_runner`), and a due compaction goes to `compact_cmd`'s Batch coordinator | the one-machine path (`gen`, `store`): `static-names add` in the task, its carries and a due compaction with it; the `static` label asks for a large pod |
| `interval-store` | `add` in the task (`source: data`, `mem: 40GB`); its compactions (every 2^5 scans) in the same task | unchanged |
| `gcp-cost`, `run-cost` | GCP billing exports | left out (no GCP) |
| `retire`, `store-gc` | the store's maintenance, over `gs://` stores | cw2's own stores |
| `vm-pack` with `batch`, `access-jobs` | not on cw | not on cw2 |

So only `static-names` changes. Why in-task first:
- A pod can ask for up to a whole node (192 vCPU, 1.5 TB RAM, 7 TB NVMe), more than any VM cw's staged path uses. The staged path exists for wall time on Batch-sized VMs.
- An `Iris` `JobBackend` is more work than the job mapping. Every Batch-JSON spec builder names its secrets as Secret Manager versions (`secretVariables`), which would instead have to name bundle entries the head forwards. The staged static-names path also coordinates through leases in GCS (`gcs_coordinator_lease`, `gcs_compaction_lease_file`), which cw2 has no GCS for.
- Unmeasured: one cw scan's `static-names add` on one machine, and a due compaction there (cw's fold takes hours on Batch). The first manual runs measure both. The parity check (§2.5) compares the result with cw's bytes.

If a step's own fan-out is needed later for wall time, the `Iris` `JobBackend` is the pilot's "Kubernetes Job (later)" slot (`$DISKY_JOB_BACKEND=iris`):
- `submit(job_id, spec)`: a fray `JobRequest` over the head's client (`iris_cluster.client`, in-cluster). The runnable's image and commands, its `environment.variables`, and its secrets as bundle names (`ISOLATE`). `computeResource` becomes cpu and RAM, the boot disk becomes disk, `maxRunDuration` becomes `timeout`.
- `status`, `logs`, `cancel` from the job's handle.
- The job id is the name. Adopting a running job on resubmit gives Batch's 409 idempotency.
- Plus the lease coordination above, moved off GCS: its leases rely on GCS generation preconditions, and whether CAIOS honours a conditional write is unverified.

### 2.2 Store: a dedicated CAIOS bucket

- One bucket for work and data (prefixes `work/`, `data/`), ~1–2 TB, in a zone with spare quota (Ryan, 2026-11-22: no permission needed at that size). Zones per the 2026-10-07 quotas: US-EAST-02A 910 TiB (767 TiB used on 9/16), US-EAST-01A 100 TiB (empty). The same zone as the Iris cluster that runs the tasks keeps reads on LOTA: US-EAST-02A.
- Inside CoreWeave, `http://cwlota.com`; from outside (the laptop, Cloudflare), `https://cwobject.com`. Every path is already `blobstore.Store` / `blobfs` over s3fs with an endpoint, which cw uses for its scanned buckets.
- Not a public bucket; the site never reads it (R2 serves).

### 2.3 Secrets and identity

Per orchestrator-abstraction §4's research, option (a): the head resolves the profile's bindings once and hands each task exactly its own through `EnvironmentConfig.secrets` with `SecretBehavior.ISOLATE` (files under `/run/rigging/secrets/<NAME>`, read by `rigging.secrets.get_secret`). The head's own come with its Iris job submission. No GCP identity anywhere: no Secret Manager, no service-account key (the key in §4's option (b) was only for a CoreWeave pipeline writing a GCS store, which cw2 doesn't do).

As built (2026-11-29):
- In an `iris` profile a binding `ENV: <secret>` names an entry in the head's Iris secret bundle (rigging's name rule: letters, digits, `_.-`; the profile refuses `@VERSION` and `projects/…`).
- Before submitting anything the head reads every secret its tasks bind from its own bundle (`$RIGGING_SECRETS_DIR`, else `/run/rigging/secrets`). A missing one fails the run then, its error naming each.
- Each task's job carries exactly the secrets its calls bind, isolated (none of the head's bundle inherited). Its calls read them with `dt-cloud secrets exec -f`, which sets each bound `ENV` from its file, over any value the job inherited (an Iris child inherits its parent's env vars, never its secrets).
- Tested through fray's `LocalClient`, with a test client delivering each job's secrets as files in a directory of its own, as Iris's mount does.
- Still open: what holds the head's bundle and submits it (the trigger, §4 item 2).

The bindings: CW keys (scanned buckets read; the cw2 bucket read/write), R2 publish keys (cw2's own R2 bucket), D1 (`index-sync`, `scan-run` records), Slack (cw2's own channel pair).

### 2.4 Serving: R2, as cw

- `publish-r2` copies the served set to cw2's own R2 bucket; `index-sync` writes footers to cw2's D1; a Pages project for cw2 (open, §4 item 3: a full deployment with prod + dev per the parity baseline, or a dev-only experiment).

### 2.5 Validation

- **Pipeline parity** (deterministic): cw's listing for scan `S`, fed to cw2's pipeline from `index` on, gives the same interval-store and static-name bytes as cw's own run of `S` (same image, same pyarrow). Listings themselves can't match: 02a churns ±90 TiB between scans.
- **Live**: cw and cw2 scanning the same day, totals agree within the churn between their listings' times; `/scans` records both.
- **Cost / time**: per-stage wall time and CPU-hours, cw (Batch) vs cw2 (Iris), from each run's phases.
- **Run records** ([vm-pilot.md] "Still open", the same gap for box runs): `scan-run reconcile` and `finish`'s pricing look a run's jobs up on Batch. Built 2026-11-29 for the lookup: a head in an Iris task records its own job as the run's `job_name` and `iris:<cluster>` as its `region` (`scan-run start -j -R`). `reconcile` (`scan-run start`'s pass, and the `reconcile` command, with or without a GCP project) looks such a run up on its cluster (`iris_cluster.lookup`: `IrisClient.job_status`). A killed job's run is `cancelled`; a failed, succeeded-unrecorded or vanished one is `failed` with the job's state and error; a live one is left alone. Its run id is `<deployment>-iris-<scan>` unless the submitter sets `DT_RUN_ID`. Still open: a per-step cost from a rate (Marin's nodes are free at the margin), with the pilot's step 6 for the box (not built either); until then an Iris run prices nothing.

## 3. Steps

1. Done (2026-11-28): pyarrow 26 + pyrmts widening; `marin-fray[iris]` as the `fray` extra.
2. `executor.kind: iris`: `backend_for`, the Iris client construction (cluster, principal), secrets per §2.3, and the run-record lookup (§2.5). Built 2026-11-29, tested against fray's `LocalClient` and fakes of the Iris client. Left: one manual run on Iris (needs §4 item 1).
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
