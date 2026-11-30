# VM egress attribution

Status: 2026-11-30. Proposed. Phase 0 is partly measured (the gcs trial's first hours, below; what's left is under "Phase 0 remainder"); phases 1–4 are unbuilt.

## Why

A deployment's buckets are read by VMs, and some of those VMs send what they read out of the cloud: to another cloud's object store, to a partner, to the internet. That traffic is billed to the VMs' project as egress, per byte, with no label tying it to a job or a person. `specs/access-job-attribution.md` attributes bucket *requests* to jobs and owners; this attributes the *bytes VMs send out*, through the same chain (VM → job → owner), so "who moves how much where" sits beside "who stores what" and "who reads what".

Generic (`[cloud]`), opt-in per deployment, no deployment defaults. Today gcs is its only consumer: Marin's TPU fleet (project `hai-gcp-models`) is the one VM fleet among the deployments' accounts. An AWS deployment would add a source adapter (VPC Flow Logs land in S3 with the same columns); the aggregation, attribution and page are shared.

## What the gcs trial measured (2026-11-29 22:33Z → 11-30 22:33Z)

VPC Flow Logs on `hai-gcp-models`'s two `default` subnets (us-central2, us-central1): 100% flow sampling, 15-minute aggregation, filter `reporter=='SRC' && !has(dest_vpc.vpc_name) && !has(dest_google_service.type)` (only traffic leaving Google), into the project's `_Default` bucket.

- **Volume:** 3.2–3.5 GiB of log entries an hour (about 4M entries), so about 80 GiB a day.
- **Fidelity:** flow-log bytes match Monitoring's per-node sent bytes (`tpu.googleapis.com/network/sent_bytes_count`, `tpu_worker`) within about 1%: the v4-512 slice `t1v-n-ccbfb65c` sent 1,347.9 GiB in flows ending in 03Z against 1,361.1 GiB sent; a v4-32, 102.8 against 104.0. The reported bytes are scaled for packet sampling. For a node whose traffic is nearly all external, sent bytes are a free cross-check.
- **Shape:** in the first 6.5 h, 9.2 TiB left Google; 99.7% went to one CoreWeave object-storage endpoint (AS33425). Two v4-512 slices sent about 63% of it. The rest came from v4-32 and v4-8 slices; the us-central1 fleet sent almost nothing out (its traffic stays in Google).
- **Attribution:** a source `vm` is a TPU worker's hostname (`t1v-n-<id>-w-<k>`). Its node comes from the TPU API's `networkEndpoints` (worker IP → node); node labels name only the Iris pool and capacity type, never an owner. The owner comes from Iris's worker → task records (`access/jobs/<day>/`), which land the next day. Slices are recreated often (`t1v-n-ccbfb65c` was created 02:20Z), so every join is by hour.
- **Collection:** `entries:list` over the bucket took about 1.9 h per hour of data. A daily job can't read entries one by one; it has to aggregate where the logs are (below).

## Sources

1. **Flow logs** (per VM × destination, every 15 minutes). The only source with destinations. Billed to the compute project as vended network logs: kept in Cloud Logging, $0.25/GiB ingested (list, including 30 days of storage; the separate generation charge is waived); routed elsewhere and excluded from Logging, the generation charge ($0.25/GiB at this volume) plus the destination's. About 80 GiB/day at the trial's settings, so the cost is paid at generation, before any aggregation. Levers: flow sampling (phase 0 measures 25% and 10% against Monitoring's sent bytes), `CUSTOM` metadata (only `src_instance.vm_name` and `dest_location`), the external-only filter (already on).
2. **The billing export** (per VM × SKU, daily, exact $). Resource-level lines name the VM: gcs's own Batch VMs' Carrier Peering egress is billed per instance (`resource.name` = the instance, e.g. 11-27's static-names compaction, 609 GiB). Free, but only where the compute project's billing account exports to a dataset the deployment reads, and the SKU says only the destination class (internet, carrier peering, inter-region). `hai-gcp-models` isn't on OA's billing account, so gcs can't use it today.
3. **Monitoring sent bytes** (per node, per minute, free). No destinations: it counts traffic to Google services and the VPC too. Used only as a coverage check.

## Design

### Phase 1: `dt-cloud egress flows` (generic)

One UTC day of flow records, aggregated where they live, into `<data>/egress/flows/<day>.parquet`: `hour`, `project`, `zone`, `vm`, `src_ip`, `dest_ip`, `dest_port`, `dest_asn`, `dest_country`, `dest_city`, `bytes`, `packets`, `records`. Sources: a BigQuery table (a log bucket's linked dataset, or a sink to BigQuery), one SQL `GROUP BY` per day; the reader needs `bigquery.dataViewer` on that dataset and `jobUser` in its own project. A day not complete through its end (the last aggregation interval plus the sink's lag) is left for a later run. Tests: fixture records → exact parquet rows.

### Phase 2: `dt-cloud egress attribute` (generic, pluggable rosters)

Joins a day's flows with, by hour:
- `access/hosts/<day>/` (`access hosts`, already hourly): `vm` / `src_ip` → node (TPU node or Compute instance), its labels and creation time;
- a roster adapter: Iris (`access/jobs/<day>/{workers,tasks}`: node + worker → task → job, owner), Batch (an instance name's job → its labels), or Compute labels.

Writes `<data>/egress/<day>.parquet`: the flow columns plus `node`, `job`, `owner`, and `why` for each unattributed row (no host, no roster row, roster not landed). `owner` is the deployment's canonical owner id (its email → user map), never an email; `job` is the job's basename (Iris job paths embed their owner's address). Bytes are conserved: attributed + unattributed = the flows' total, checked.

### Phase 3: scan step `egress` (opt-in)

`options.egress`: the source (`bigquery: <dataset>`), the projects, and how many days back to catch up (default 2: Iris records land a day late). Runs after `access-jobs`; never blocks the scan; not core. Per node and hour it records flow bytes against Monitoring's sent bytes, and alerts in `#<deploy>-admin` when flow bytes exceed sent bytes (impossible, so it's a broken join) or an hour is missing.

### Phase 4: `/egress` and `/api/egress`

By owner, job, node and destination (ASN, org), over time, with the access views' controls. Admin only to start (Ryan, 2026-11-30); per-person egress is more sensitive than storage.

### Run-cost overlap

The run-cost report's `egress_prices` (`scan_cost.py`) prices a deployment's *own* jobs' copies to R2 from their task-log events. That stays as it is. This is the fleet's traffic, and its bytes come first: no $ until the compute project's bill shows which SKU class the traffic lands on.

## Open questions (Ryan)

1. **Keep flow logs on in `hai-gcp-models`?** It's that project's cost and setting, so its owners decide. Proposal: 25% sampling with `CUSTOM` metadata, if phase 0 shows per-slice totals within a few percent of Monitoring.
2. **Billing export access:** can OA read `hai-gcp-models`'s billing account export? It would give exact $ per node by SKU at no cost, and flow logs would only be needed for destinations.
3. **Visibility:** decided, admin only to start.
4. **Collection path:** keep the flow logs in Cloud Logging, which is the cheapest: the generation charge is waived and 30 days of storage are included, while a sink straight to BigQuery (with the logs excluded from Logging) pays generation plus BigQuery's storage and inserts. Proposal: a dedicated log bucket for them (excluded from `_Default`, about 7 days retention) with Log Analytics and a linked BigQuery dataset, which the daily step queries (BigQuery on-demand rates on the columns it reads: cents a day). It lives in the compute project and needs its owners' go, plus a reader grant for the deployment's job account.

## Phase 0 remainder

- Sampling fidelity: a day at 25% (then 10%), per-slice totals ×(1/rate) against Monitoring's sent bytes for slices that are almost all external.
- The trial's ingestion as billed on `hai-gcp-models`'s bill (its owners can read it), against the list-price estimate.
- The 11-30 Iris records (12-01) attribute the trial's slices end to end. That's the hand-run version of phase 2.
