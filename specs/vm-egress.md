# VM egress attribution

Status: 2026-12-01. Proposed. Phase 0 is partly measured (the gcs trial's first hours, below; what's left is under "Phase 0 remainder"); phases 1–5 are unbuilt.

## Why

A deployment's buckets are read by VMs, and some of those VMs send what they read out of the cloud: to another cloud's object store, to a partner, to the internet. That traffic is billed to the VMs' project as egress, per byte, with no label tying it to a job or a person. `specs/access-job-attribution.md` attributes bucket *requests* to jobs and owners; this attributes the *bytes VMs send out*, through the same chain (VM → job → owner), so "who moves how much where" sits beside "who stores what" and "who reads what".

Generic (`[cloud]`), opt-in per deployment, no deployment defaults. Today gcs is its only consumer: Marin's TPU fleet (project `hai-gcp-models`) is the one VM fleet among the deployments' accounts. An AWS deployment would add a source adapter (CloudWatch's per-instance `NetworkOut`, VPC Flow Logs in S3); the aggregation, attribution and page are shared.

## What the gcs trial measured (2026-11-29 22:33Z → 11-30 22:33Z)

VPC Flow Logs on `hai-gcp-models`'s two `default` subnets (us-central2, us-central1): 100% flow sampling, 15-minute aggregation, filter `reporter=='SRC' && !has(dest_vpc.vpc_name) && !has(dest_google_service.type)` (only traffic leaving Google), into the project's `_Default` bucket.

- **Volume:** 3.0–3.5 GiB of log entries an hour (about 4M entries), so about 80 GiB a day.
- **Fidelity:** flow-log bytes match Monitoring's per-node sent bytes (`tpu.googleapis.com/network/sent_bytes_count`, `tpu_worker`) within about 1%: the v4-512 slice `t1v-n-ccbfb65c` sent 1,347.9 GiB in flows ending in 03Z against 1,361.1 GiB sent; a v4-32, 102.8 against 104.0. The reported bytes are scaled for packet sampling.
- **Shape:** in the first 6.5 h, 9.2 TiB left Google; 99.7% went to one CoreWeave object-storage endpoint (AS33425). Two v4-512 slices sent about 63% of it, one after the other (the second took over at 02Z at the same rate). The rest came from v4-32 and v4-8 slices; the us-central1 fleet sent almost nothing out. Iris's controller sends a steady ~1.4 GiB/h of its own to three other CoreWeave addresses (not object stores).
- **The bill agrees:** the project's Compute Engine internet egress ("Americas to Americas") bills at an effective $0.08/GiB list, and its daily GiB track the free `vm_flow` metric below. 11-30 sent about 2 TiB/h, against about 5 TiB/day over 11-18..29.
- **Collection:** `entries:list` over the bucket took about 1.9 h per hour of data, so a standing pipeline can't read entries one by one.
- **Attribution (phase 2 by hand, 11-30):** `vm_flow`'s hourly external bytes per host, joined to Iris's 11-30 records by host name (`gce_instance_name` → worker → task, split by the task's samples in the hour): 99.9% of the day's 52.3 TiB lands on a task. 97% is one RL job (its parent's 490 sub-jobs over 228 hosts); the v4-512 slice that took over at 02Z sent 28.8 TiB of it. The rest: Iris's controller (27 GiB) and two VMs outside Iris (3 GiB). The dip in 09–12Z (0.7–1.3 TiB/h against 2–3 TiB/h) is in both `vm_flow` and the flow logs.

## Sources

1. **Monitoring's `vm_flow` metric** (primary; per host, per minute, no charge at this volume). `networking.googleapis.com/vm_flow/egress_bytes_count` with `metric.label.remote_location_type = "EXTERNAL"`, per `gce_instance`, named by `metadata.system_labels.name`: a TPU host is `t1v-n-<id>-w-<k>`, exactly Iris's `gce_instance_name` for that worker, so it joins to Iris's records with no IPs and no snapshots. Carries `remote_country`, not the destination's address or network. Built on Google's packet sampling; over 11-18..29 it came within about 7% of the bill's internet-egress GiB.
2. **Flow logs** (destinations only, sampled now and then). The only source naming where bytes go (IP, ASN, city). Billed to the compute project at generation, per GiB of log entries, before any aggregation: kept in Cloud Logging as vended network logs, $0.25/GiB ingested (list, 30 days of storage included, the generation charge waived); routed elsewhere and excluded from Logging, the generation charge ($0.25/GiB at this volume) plus the destination's. Aggregating downstream can't lower it; only the source settings can (flow sampling, `CUSTOM` metadata, the filter, the 15-minute interval). The trial's settings cost about $20/day, so a standing pipeline doesn't keep them on: it samples destinations, e.g. an hour a day at 10%.
3. **The billing export** (per VM × SKU, daily, exact $). Resource-level lines name the VM: gcs's own Batch VMs' Carrier Peering egress is billed per instance (`resource.name`, e.g. 11-27's static-names compaction, 609 GiB). Free, but only where the compute project's billing account exports to a dataset the deployment reads, and the SKU says only the destination class. `hai-gcp-models` is on a Stanford billing account where OA has no permissions; an export needs its billing admin.

## Design

### Phase 1: `dt-cloud egress hosts` (generic)

One UTC day of `vm_flow` external egress per host per hour, from the configured projects, into `<data>/egress/hosts/<day>.parquet`: `hour`, `project`, `zone`, `host` (`metadata.system_labels.name`), `instance_id`, `country`, `bytes`. A day is read once it's complete plus Monitoring's lag. Tests: a recorded `timeSeries` page → exact parquet rows.

### Phase 2: `dt-cloud egress attribute` (generic, pluggable rosters)

Joins a day's hosts by hour with a roster adapter: Iris (`access/jobs/<day>/{workers,tasks}`: `gce_instance_name` → worker → task → job, owner), Batch (an instance name's job → its labels), or Compute labels. Writes `<data>/egress/<day>.parquet`: the host columns plus `node`, `job`, `owner`, and `why` for each unattributed row (no roster row, roster not landed). `owner` is the deployment's canonical owner id (its email → user map), never an email; `job` is the job's basename (Iris job paths embed their owner's address). Bytes are conserved: attributed + unattributed = the hosts' total, checked.

### Phase 3: destination samples (opt-in)

`dt-cloud egress sample`: turns flow logs on for a window (e.g. an hour a day at 10%) on the configured subnets, then rolls that window's records up by host and destination network (ASN → organization, plus known ranges for CoreWeave, Hugging Face, AWS, Cloudflare) into `<data>/egress/dests/<day>.parquet`, querying where the logs are (Log Analytics' linked BigQuery dataset), then turns them off. Each host's daily bytes are split across destinations by its sampled shares. Changing a subnet's settings is the compute project owners' call; the sample's account needs `compute.subnetworks.update` there.

### Phase 4: scan step `egress` (opt-in)

`options.egress`: the projects, the roster, the sample settings, and how many days back to catch up (default 2: Iris records land a day late). Runs after `access-jobs`; never blocks the scan; not core. Alerts in `#<deploy>-admin` when a day's unattributed share passes a threshold or a day is missing.

### Phase 5: `/egress` and `/api/egress`

By owner, job, node and destination organization / country, over time, with the access views' controls. No raw IPs on the site.

### Run-cost overlap

The run-cost report's `egress_prices` (`scan_cost.py`) prices a deployment's *own* jobs' copies to R2 from their task-log events. That stays as it is. Fleet egress is priced from the deployment's configured $/GiB per destination class (gcs: internet egress, Americas, the bill's effective rate).

## Open questions (Ryan)

1. **Destination samples in `hai-gcp-models`:** an hour a day at 10% (cents a day), its owners' setting to approve.
2. **Billing export access:** `hai-gcp-models`'s billing account is Stanford's; an export (or a view filtered to the project) needs its billing admin. It would give exact $ per VM per SKU daily.
3. **Visibility:** admin only to start, or every viewer (Ryan, 2026-11-30: maybe every viewer, like the usage pages, which already show per-person storage).

## Phase 0 remainder

- `vm_flow` per host against the trial's flow-log bytes per host, hour by hour.
- The trial's Logging charge as billed on `hai-gcp-models`'s bill, against the list-price estimate.
