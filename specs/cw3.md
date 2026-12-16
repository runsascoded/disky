# cw3: cw as a VM-mode tenant, served from a CoreWeave node

Status: draft, 2026-11-22; rewritten 2026-11-29 on top of [vm-pilot.md] (built 2026-11-26..28 for r2 + hf), which already has most of what this needed. Nothing built here. The serving half of Ryan's three-layer split ([cw2.md] has the table): cw's map, diff and series requests answered by `vmd` over cw's pack, on a CoreWeave node. Independent of [cw2.md]: the pack comes from cw's interval store as it is published today, whichever pipeline wrote it. This is the pilot's Order step 5 ("what cw … needs beyond this"), for cw.

## 1. What the pilot already gives cw

Every mechanism below is `[cloud]` code, so cw's branch has it on its next merge of `cloud`:
- **The site's half** (`site/functions/_lib/vmServe.ts`, [vm-pilot.md] "Serving beside the indexes"): each session pinned `idx` or `vm` (cookie, `?be=`), a `vm` session's `/api/subtree`, `/api/diff` (`dm=max`) and `/api/series` from `vmd`, everything `vmd` doesn't answer yet (`q=`, `lens=`/`o=`/`by=`, `dm=delta` under `DIFF_DESCENT`, the name summary, restricted links) from the indexes, and a down or stale box answered by the indexes with an `idx*` badge and the reason. Turned on per environment by `VMD_URL`, `VM_TENANT`, `VM_KEY`; `VM_SHARE` moves a share of new sessions.
- **The tunnel**: `cloudflared` beside `vmd`, dialing out; HMAC per tenant authorizes every `/v1/*` (an Access service token on the hostname is the pilot's open option, not taken).
- **Pack sync**: `dt-cloud vm-pack pull` every 10 minutes per tenant, `vmd.json` rewritten to the tenants with a pack; `vmd` swaps without a restart.
- **The pack writer**: `dt-cloud vm-pack build` (`fsb pack-slim` over the store's current generation and newest manifest), as a scan step or its own Batch job.

Ryan's routing rule of 2026-11-22 (no "heavy query" lanes) holds: the pilot routes by session pin and by request kind (what `vmd` can answer), never by a request's cost. Its fallback answers the earlier open question of what a box outage serves: the indexes, labelled, while they exist ([vm-pilot.md] "Open questions": after static-names is retired for a tenant, search has none).

## 2. What's different for cw

### 2.1 Size

cw's pack, measured 2026-11-26 ([vm-pilot.md] "Open questions"): 13.74 GB on disk, 16.8 GB resident, 391.6M rows over 348 scans; written in 6 m 50 s at a 41.2 GiB RSS peak on an n2-highmem-16. ~3× the 11-14 estimate behind vm-mode.md §10 item 5's 8 vCPU / 32 GB request, and 15–20× r2's or hf's (each < 1 GB). Until [vm-pilot.md]'s incremental packs (its Order step 3: a delta mapped beside the base) land, every scan rewrites the whole pack.

### 2.2 Where the pack is built: on the node, from R2

cw's site already reads its interval store from R2 (`oa-cw-s3-usage-index`, `PATH_STORE = "intervals"`), and R2 bills no egress. So the node builds cw's pack itself, from R2, and maps it: nothing leaves GCP, and nothing is published.
- **Not on GCP Batch.** A Batch writer (vm-mode.md §6's job) reads the store in-region, but its pack then has to reach CoreWeave: 13.74 GB out of GCP per scan, and cw scans every 6 hours, so ~1.6 TB a month, ~$200 at ~$0.12/GB.
- **Not via CAIOS.** Copying the pack to a CAIOS bucket ([cw2.md]'s) still pays that egress, and ties cw3 to cw2.
- **The loop** (the pack sync's place): every 10 minutes, compare the store's newest manifest with the local pack's; when it moved, `vm-pack build` into the node's disk, then rewrite `vmd.json`. Needs a local output for `vm-pack build` (a `[cloud]` flag: write the pack and its pointer to a local dir, publish nothing), so the node holds only a **read-only** R2 key for the index bucket.
- **The node:** the writer (41.2 GiB peak, ~7 min) beside the serving pack (16.8 GB), then a swap with two packs mapped (~34 GB): ~96 GB of memory, 16 vCPU (the writer's 7 minutes were on 16), and disk for the work dir (~1.3× the pack) plus two packs, ~60 GB.

### 2.3 The node on CoreWeave

The pilot's box is a GCE VM with systemd slices. On CoreWeave the same processes are one pod:
- `vmd` and `cloudflared` (with the tunnel token), plus the build loop (§2.2) with `fsb` and `dt-cloud` (the scan image built with `FSB=build` has both), sharing a volume for packs.
- Memory request = limit (~96 GB), so the scheduler never places it where the writer could be OOM-killed mid-swap.
- Where (open, §4 item 1): an Iris job on Marin's CPU nodes (below; no kube access), a Deployment in a namespace of ours on them (kube access), or a CoreWeave instance of our own. Either of the first two needs Marin's go. On Marin's 192 vCPU / 1.5 TB nodes it's ~8% of one's memory.
- No scans on it: cw's scans run on Batch (cw) or Iris ([cw2.md]).

**As an Iris job** (found 2026-11-29 from Iris's docs and config at `marin-iris` 0.2.385; not run):
- **Long-running is supported.** An Iris job has no deadline unless it sets one (`--timeout`), and Iris already serves long-running endpoints: Marin's inference servers, reached through `iris.oa.dev`'s `/proxy/t/…` relay.
- **Submitted as cw2's head is** ([cw2.md] §2.1 "Submitting the head"): a root job through `marin`, pinned `--target-cluster cw-us-east-02a`, under Ryan's identity or a service principal both clusters admit. It needs `--enable-extra-resources` for its size.
- **Outbound only works.** `cw-us-east-02a`'s default egress is `CLUSTER` (the node's host network, unfiltered), so `cloudflared` dials out and nothing needs ingress. Because the pod is on the host network, `vmd` should listen on a port Iris allocates (a fray `JobRequest`'s `ports`, read from `IRIS_PORT_<name>`) or an unlikely fixed one, on localhost.
- **Resources as §2.2 wants.** Iris sets the pod's memory limit equal to its request (~96 GB). CPU is a request with no limit, so ask for a few cores and the build loop bursts onto idle ones.
- **Disk is ephemeral** (`--disk`, ~60 GB on the node's NVMe) and goes with the pod: a restart rebuilds the pack from R2 (~7 min).
- **Restarts.** A node drain may evict it (an INTERACTIVE or BATCH single-task job has `maxUnavailable: 1`), and Iris reschedules it (`max_retries_preemption`). It should run at INTERACTIVE, since BATCH yields to anyone. An owner over their budget has INTERACTIVE downgraded to BATCH, but the budget caps what a user holds at once ([cw2.md] §2.1, "The budget"): a 96 GB, 4-CPU job counts 96 + 5 × 4 = 116 of Ryan's 75,000, so it needs no uplift.
- **Secrets** (the tunnel token, the tenant key, the read-only R2 key) are the job's secret files (`--secret`, `--secret-behavior isolate`). No Kubernetes Secret.
- **Ownership:** it runs as its submitter, and a resubmit after it fails for good needs that login, with a `marin-iris` client at most 14 days older than the controller's build.

### 2.4 Is it strictly better?

For the requests it answers, yes: exact over every filter combination the view language has. What it gives up:
- **Availability:** one pod. A restart, a node drain or a tunnel drop sends `vm` sessions to the indexes (labelled) until it's back; a restart also rebuilds the pack (~7 min) unless its volume persists.
- **Latency:** one region (US-East); every `vm` request pays edge → tunnel → US-East. The colo cache still holds repeated requests (`vmKey`).
- **Freshness:** a `vm` session sees a new scan ~10–20 minutes after its manifest lands (poll + build); until then the status says the scan is newer than the pack and those requests go to the indexes.
- **Cost:** an always-on ~96 GB pod: free at the margin on Marin's nodes (`specs/oa-hosting.md`), billed on an instance of our own.

## 3. Steps

1. The pilot's step 4 on r2 and hf (its owner, the root session): the `vm` pin baked on their dev stacks, so cw starts from a measured path.
2. `vm-pack build`'s local output (§2.2) and the build loop beside `pack-sync` (`[cloud]`), tested over a fixture store.
3. The pod (§2.3) with a tunnel and hostname of its own (`vmd-cw.oa.dev`), a tenant key for `cw` (in cw's Secret Manager, as the pilot's `vm-pilot-vmd-key-<tenant>`; the pod gets it as a Kubernetes Secret), and a read-only R2 token on `oa-cw-s3-usage-index`.
4. cw's dev stack (`dev.cw.oa.dev`): `VMD_URL`, `VM_TENANT=cw`, `VM_KEY` on the preview environment only; `?be=vm` sessions checked as [vm-pilot.md] "Turning it on" lists; `dt-cloud diff-bench` cold/warm, `idx` vs `vm`, over the same cases.
5. Prod beside `idx` (`VM_SHARE` unset: only `?be=vm`), then a share after a bake.

## 4. Open (Ryan's)

1. Where the pod runs: an Iris job on Marin's CPU nodes (Marin's go; §2.3), a Deployment on them (Marin's go, kube access), or a CoreWeave instance of our own. Or, instead of CoreWeave, the pilot's shared box grown to an n2-highmem-16 on GCP ([vm-pilot.md] "Open questions": cw + gcs + the small tenants ~50 GB of packs); its writer would read R2 the same way (paying only Cloud NAT's $0.045/GB on what it mirrors), so the egress argument (§2.2) barely separates them.

[cw2.md]: cw2.md
[vm-pilot.md]: vm-pilot.md
