# cw2: cw's pipeline and store on CoreWeave, still served from R2

Status: draft, 2026-11-22; revised 2026-11-29 for [vm-pilot.md]'s `JobBackend` (step 1, built 2026-11-26) and pyarrow 26 (landed 2026-11-28). §3 step 2 built 2026-11-29 (`executor.kind: iris`, local tests only). Tests 0 and 0b passed 2026-12-01 on Ryan's own CoreWeave key (§3.1). The submit path works, and cw's primary listing (`marin-us-east-02a`, 120M objects) took 13.9 min in a 16-CPU BATCH pod beside the bucket, against about 34.4 min on GCP (about 2.5× faster). Ryan's framing (2026-11-22): a disky stack has three layers that can move to CoreWeave independently: the **pipeline** (scan jobs), the **store** (the work and data dirs) and **serving** (the site and its API). cw2 moves the first two and keeps serving as it is: its outputs go to R2 and a Cloudflare site reads them, exactly as cw's do. [cw3.md] is the independent serving effort. A fully self-hosted stack (no Cloudflare) is the eventual combination, not a goal of either.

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
- **Submitting the head** (read-only probes, 2026-11-29, with `marin-iris` 0.2.385):
  - Not to `cw-us-east-02a` directly. Its controller is IP-locked to Marin's egress, and an off-cluster caller needs a bearer for a principal in its `allowed_submitters`.
  - Instead, to `marin` (`https://iris.oa.dev`, behind IAP), as a root job pinned with `--target-cluster cw-us-east-02a`. `marin` hands whole root jobs to that peer, which admits the submitter against its `allowed_submitters` (`*@openathena.ai`) and runs the job under the same id. The head's tasks are then its children there (a job tree stays on one cluster), and its env and secrets travel with it.
  - Ryan's cached `iris login` for `marin` (from July) still works. `GetCurrentUser`: `ryan.williams@openathena.ai`, role `admin` on `marin`.
  - **The budget** (`iris user budget get ryan`, 2026-11-29): limit 75,000, `max_band` INTERACTIVE (the researchers tier in `marin.yaml`; an unlisted user gets 1,000). It caps what a user holds at once, not what they use over time: each active non-BATCH task counts `1000 × accelerators + RAM GB + 5 × CPU cores`, and while a user's total is over the limit their INTERACTIVE tasks are scheduled as BATCH. BATCH tasks count nothing. `cw-us-east-02a` keeps its budgets on `marin` (`budget_parent`).
  - **Each job carries its submitter's own CoreWeave object-storage key** (`CW_KEY_ID`, `CW_KEY_SECRET`): `cw-us-east-02a` refuses a job without them (Test 0, §3.1). Marin's convention is a personal key from the CoreWeave console (`console.coreweave.com/object-storage/access-keys`), sent as `--secret CW_KEY_ID <source> --secret CW_KEY_SECRET <source>` (`env:NAME`, `file:/path` or `gcp-secret://…`, resolved on the submitting machine). Iris delivers them as secret files, and its task-output uploader writes with them. `--secret-behavior inherit` forwards them from the shell's env instead. Ryan's Iris key is a dedicated one (created 2026-12-01), not cw's scan key: the laptop's AWS profile `cw` (console name `s3-scanner`) is Secret Manager `cw-s3-access-key-id`, cw's own.
  - `list-peers`: `cw-us-east-02a` reachable, 36 nodes (the 4 `cw-use02a-cpu-genoa` CPU nodes and 32 H100 nodes), 278 pods running and 16 pending. It reports allocatable capacity only, not what's requested; root's Grafana numbers cover that.
  - The submitting `marin-iris` must be within 14 days of the controller's build. That applies to root launches only; the head's in-cluster child submissions aren't checked.
- **The image**: Iris's Kubernetes backend sets no image-pull secrets, and CoreWeave pulls `ghcr.io` and Docker Hub images directly. Each deployment's scan image is built by Cloud Build (`job/build.sh` → `dt-cloud image build`) and pushed to private Artifact Registry repositories in `oa-internal-450019` (cw's: `us-central1-docker.pkg.dev/oa-internal-450019/cw-s3-usage/scan`, a 12-character sha tag per build and `latest` as the live tag), which a CoreWeave pod can't pull. cw2 needs it public:
  - Not a public Artifact Registry repository: the project's org policy restricts IAM members to OA's own Workspace (`iam.allowedPolicyMemberDomains`, read 2026-11-29), so `allUsers` can't be granted without an org-policy exception.
  - `ghcr.io/open-athena/disky-scan`, a public GHCR package (Ryan's yes, 2026-12-08). Each push to `cw2` builds it in GitHub Actions (`.github/workflows/cw2-image.yml` on the `cw2` branch): `dt-cloud image build` with `job/build.json`'s `"builder": "docker"`, pushed with `GITHUB_TOKEN` (`packages: write`), tagged with the commit's first 12 hex chars. No Artifact Registry copy and no GCP credentials; the plan was a `crane copy` from Artifact Registry, but that needed GitHub Actions to authenticate to GCP mid-incident. Open-Athena's Actions policy (since 2026-12-08) allows only GitHub- and Open-Athena-owned actions pinned to SHAs, so uv and the GHCR login are run steps. First run (48114020238): the image built and its layers uploaded, then GHCR refused the manifest (`denied`), most likely the org's package settings for a new package. Not investigated during the incident.
  - The image holds no secrets, only the code and profiles the public repo has. Publishing it is Ryan's call.
- **A task's resources** on Iris: a CPU request but no CPU limit (it bursts onto idle cores; under contention CFS shares CPU by request), and memory as a hard limit equal to the request (overshoot is an OOM kill). Each task therefore exports its request as `DT_NPROC` / `DT_MEM` (built), so a step sizes its threads and DuckDB memory to what it asked for, not the node's 192 cores and 1.5 TB.
- **Egress**: `cw-us-east-02a` sets no egress allowlist, so a job's default is `CLUSTER` (the node's host network, unfiltered). R2, the Cloudflare API and Slack are reachable. A cluster that later defaults to `ALLOWLIST` would need each such host as an `--egress-allow` rule.
- **The trigger** (open, §4 item 2): what starts the head on schedule (cw scans every 6 hours). It submits as above, under an identity `marin`'s IAP admits and `cw-us-east-02a` allows. For an unattended runner that is a service account on both lists, like Marin's `iris-ci-smoke@hai-gcp-models…` (impersonated, or through Workload Identity Federation from GitHub Actions); Marin grants both. The alternative is a Kubernetes CronJob in the cluster (needs kube access).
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

### 3.1 The first runs on Iris (2026-12-01: Tests 0 and 0b passed)

Each stage waits for Ryan's go (Test 0 and a bigger listing test: given 2026-11-29). All run in the BATCH band (Iris's lowest; anyone else's work preempts it), submitted through `marin` as above. `--secret-behavior isolate` sends only the secrets named with `--secret`: `inherit`, the default, forwards `HF_TOKEN`, `WANDB_API_KEY` and `CW_KEY_ID`/`CW_KEY_SECRET` from the shell when set. Every job names Ryan's own CoreWeave key (§2.1, "Each job carries"). Every command runs from an empty directory (`iris job run` bundles a workspace it finds), with the CLI as probed:

```bash
iris() { uv run -q --no-project --python 3.13 --with 'marin-iris[iap]==0.2.385.dev46273755097' \
  --with marin-finelog==0.2.90.dev45866220959 iris "$@"; }
cw_key=(--secret CW_KEY_ID env:CW_KEY_ID --secret CW_KEY_SECRET env:CW_KEY_SECRET)
```

**Test 0: the submit path, no disky code** (~1 minute, 0.5 CPU, 512 MB):

```bash
cd "$(mktemp -d)"
iris --cluster=marin job run --target-cluster cw-us-east-02a --priority batch \
  --no-sync --task-image python:3.12-slim --cpu 0.5 --memory 512MB --disk 1GB \
  --secret-behavior isolate "${cw_key[@]}" --job-name disky-smoke-2 \
  -- python -c 'import os; print(os.cpu_count(), open("/sys/fs/cgroup/memory.max").read())'
```

It shows:
- the handoff admitted (Ryan's identity);
- a CPU node scheduling a BATCH pod;
- a Docker Hub pull;
- the CPU and memory as a task sees them: 192 CPUs (no CPU limit), and a 512 MB memory cap.

First try, 2026-11-29 17:51Z, without the key (`/ryan/disky-smoke-1`). `marin` took it and federated it, and `cw-us-east-02a` refused it in its launch checks: `CoreWeave jobs require your own object-storage credentials. Missing: CW_KEY_ID, CW_KEY_SECRET`. That check runs after the peer's identity check, so the route and Ryan's admission work. Nothing ran.

Second try, 2026-12-01 16:31Z, with Ryan's key (`/ryan/disky-smoke-2`): it succeeded 45 s after the submit (admission, scheduling, the image pull and the run). The task printed `192 536870912`: 192 CPUs, and a 512 MiB memory cap.

**Test 0b: an in-cluster listing, still no image** (~20–40 minutes, 16 CPU, 32 GB, BATCH). cw's primary listing, as its `list` step runs it, from a pod beside the bucket. The engine comes from the public repo's archive at a `cloud` commit, onto Astral's public `uv` image (no `git` needed):

```bash
sha=<an o/cloud commit>
iris --cluster=marin job run --target-cluster cw-us-east-02a --priority batch \
  --no-sync --task-image ghcr.io/astral-sh/uv:python3.13-bookworm-slim --cpu 16 --memory 32GB --disk 100GB \
  --enable-extra-resources --secret-behavior isolate "${cw_key[@]}" --job-name disky-list-02a-3 -- bash -c '
    set -eo pipefail
    s=${RIGGING_SECRETS_DIR:-/run/rigging/secrets}
    export AWS_DEFAULT_REGION=us-east-1 AWS_EC2_METADATA_DISABLED=true DT_S3_ADDRESSING_STYLE=virtual
    export AWS_ACCESS_KEY_ID=$(cat $s/CW_KEY_ID) AWS_SECRET_ACCESS_KEY=$(cat $s/CW_KEY_SECRET)
    uv tool install -q "disk-tree[s3] @ https://github.com/Open-Athena/disky/archive/'$sha'.tar.gz"
    export PATH=$HOME/.local/bin:$PATH
    time disk-tree bulk-list -a s3://marin-us-east-02a -E https://cwobject.com -o /tmp/l -P 16 -w 8 -x clear
    cat /sys/fs/cgroup/memory.peak; du -sh /tmp/l; ls /tmp/l | wc -l'
```

- First try, 2026-12-01 16:33Z (`/ryan/disky-list-02a-1`, `sha` = `0b9d15dab`): installed without the `s3` extra, so `bulk-list -a` failed at `import fsspec` within 2 s. The job still reported success, since `bash -c` exits with its last command's status (`wc -l`). Hence `disk-tree[s3]` and `set -eo pipefail`. Second try, 16:36Z (`/ryan/disky-list-02a-2`): CAIOS refused ListObjectsV2 with `PathStyleRequestNotAllowed`, since boto's `auto` addressing picks path-style for a custom endpoint. Hence cw's profile's S3 env (`cw.yml` `env`): `DT_S3_ADDRESSING_STYLE=virtual` (`bulk_s3.py` reads it), `AWS_DEFAULT_REGION`, `AWS_EC2_METADATA_DISABLED`. The scan head's tasks get these from the profile's `env`, as on GCP.
- Third try, 16:38Z (`/ryan/disky-list-02a-3`): succeeded, the task 14 min 12 s in all (the install included). 16 workers listed 120,453,167 objects in 58,381 final ranges, into 124 shards (7.8 GB; `ls` counts 125 files). It took 13 min 52 s wall and 173 min 54 s user CPU: 12.5 of the 16 CPUs busy on average, so still CPU-bound. cw's own runs of the same command on GCP (an n2-standard-16, or the n2d fallback, in us-east1, reaching `cwobject.com` over the internet) take about 34.4 min for about 120M objects. Its three 2026-12-01 scans took 34m45s, 34m12s and 34m25s (the `PHASE list` boundaries in its `list_source` task logs), with about 14.2 of 16 CPUs busy. So Iris lists about 2.5× faster (145K objects/s against 58K/s), on about 2.8× less CPU per object (about 89 CPU-s per million objects, user plus sys, against about 245). Where the GCP side's extra CPU goes (TLS or retries over the WAN, or a slower CPU) isn't measured. `cw.yml`'s "22.8 min on 16 vCPUs" was stale. `memory.peak` read 34,359,738,368, exactly the 32 GiB cap (Iris's `GB` is GiB). The cgroup counts page cache, which the 7.8 GB of shards went through, and nothing was OOM-killed, so it shows the cap was reached, not 32 GiB of RSS.
- `--enable-extra-resources`: the CLI refuses a root job asking for 4 GB of memory or more, or 10 GB of disk or more, without it (`validate_extra_resources`, a client-side check against a coordinator asking for a worker's resources by mistake).
- It reads only (ListObjectsV2 under Ryan's key) and writes only the pod's ephemeral disk. Nothing is kept or published.
- It compares with cw's own runs of the same command on GCP, which are CPU-bound. `time` gives its wall and CPU time, and the cgroup's `memory.peak` its peak memory.
- On ~10% of one CPU node in the BATCH band, it yields to anyone else's work.

**Test 1: the scan head, one small source, nothing published.** It needs:
1. The scan image public, at a commit with `executor.kind: iris`.
2. A CAIOS location for `work` and `data` (§2.2's bucket, or a prefix Ryan names), and a CoreWeave key that reads the source and writes there. It must be cw2's own key, not cw's: no borrowing another deployment's secrets.
   - 2026-12-08: Ryan's console key `disky-cw2` exists (permanent), but no object-storage access policy names his principal (§4 item 4), so it most likely reads and writes nothing. It stays out of Iris jobs until Ryan or the incident owners say otherwise: Iris's controller database is where the incident's leaked secrets came from, and the 2026-12-01 key that Tests 0 and 0b sent is on the rotation list.
3. A test profile on the `cw2` branch (§3 step 3), `cw2-smoke.yml`:
   - `executor: {kind: iris, cluster: cw-us-east-02a, image: <the public digest>}`;
   - `work` and `data` under that location;
   - one source, cw's smallest;
   - `skip` the steps that write to R2 or Slack (`static-names`, `interval-store`, `publish-r2`, `warm-cache`, `probe`, `digest`), and `DT_RECORD=off` (cw2 has no D1 yet). `index-rows` and `index-sync` can't be skipped; with no Cloudflare credentials they warn and write nothing;
   - `queue_size: 2`, and small labels: `list` and `index` 4 CPU / 16 GB.
4. Then:

```bash
iris --cluster=marin job run --target-cluster cw-us-east-02a --priority batch \
  --no-sync --task-image <the public digest> --cpu 1 --memory 2GB --disk 5GB \
  --secret-behavior isolate "${cw_key[@]}" \
  --secret cw2-s3-key-id gcp-secret://projects/<p>/secrets/cw2-s3-key-id/versions/latest \
  --secret cw2-s3-secret gcp-secret://projects/<p>/secrets/cw2-s3-secret/versions/latest \
  -e DT_RECORD off -e DT_TRIGGER manual -e DISKY_LABELS app=disky,deployment=cw2 \
  --job-name disky-cw2-smoke-1 --no-wait \
  -- dt-cloud scan head /app/job/profiles/cw2-smoke.yml
```

- The `--secret` sources resolve on the submitter's machine (Ryan's `gcloud`). The profile binds `AWS_ACCESS_KEY_ID: cw2-s3-key-id` and `AWS_SECRET_ACCESS_KEY: cw2-s3-secret`, and the head hands each task exactly those.
- Peak: the head's 1 CPU / 2 GB plus two tasks of 4 CPU / 16 GB, about 9 CPU and 34 GB in the BATCH band. On the 4 CPU nodes that is a few percent of the CPU still unrequested at ~19:30Z (~44 / 7 / 42 / 16% of 192 each) and under 1% of the ~3.7 TB of memory.
- It measures each task's wall time and peak memory. Cancelling it mid-run and submitting the same `--job-name` again checks resume on Iris: the tasks with done markers are skipped.

**Test 2: one manual cw2 scan** (after §3 step 3 and §4 items 3 and 4):
- All of cw's sources, `queue_size: 3`, BATCH.
- CPU requests of 2–4 per task. Memory as cw's labels: a list task 16 GB; the two big buckets 64 GB and 375 GB of disk (ephemeral, on the node's NVMe); `interval` 64 GB for its 40 GB DuckDB limit; `index` 24 GB for its 16 GB.
- `static-names` on its one-machine path (§2.1.1), sized after Test 1.
- Peak about 12 CPU, and memory around 150 GB at the listing (two big buckets and one small at once), in BATCH pods that yield to everything else.
- Ryan posts what was started in #marin-eng.

## 4. Open (Ryan's)

1. Marin's go for scan tasks on `cw-us-east-02a`'s CPU nodes (earlier rule: no CoreWeave jobs until Marin's go). The bucket needs none (Ryan, 2026-11-22).
2. The trigger (§2.1).
3. Serving shape: a full deployment (prod + dev, `cw2.oa.dev`) or a dev-only one.
4. Who creates the bucket. 2026-12-08: not Ryan. The console refused `disky-cw2` in US-EAST-02A (`AccessDenied`), though he is in the console's `admin` group: object storage is governed by the org's four object-storage access policies, and none names his principal. `russell-power-s3-all-buckets` (`s3:*` on every bucket, Russell's user) is the only grant of `s3:CreateBucket`. `openbao-oidc-marin-us-east-02a` gives any `openbao.oa.dev` OIDC identity object read/write/list on every bucket and `CreateAccessKeyOIDC`, and denies key and policy management. `marin-belay` and `data-platforms-backups` cover one service principal and CoreWeave's CKS roles. So the bucket is Russell's to create (or a policy change, the incident owners' call), and cw2's key should come from OpenBao, not the console.

[cw3]: cw3.md
[cw3.md]: cw3.md
[orchestrator-abstraction.md]: orchestrator-abstraction.md
[vm-pilot.md]: vm-pilot.md
