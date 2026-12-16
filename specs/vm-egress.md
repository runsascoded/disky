# VM egress attribution

Status: 2026-12-07. Phases 1, 2 and 4 built (`egress.py`, `dt-cloud egress hosts|attribute`, scan step `egress`); phase 3 (destinations) and 5 (`/egress`) unbuilt. Phase 0 is measured (the gcs trial, below) but for the billed Logging charge ("Phase 0 remainder").

## Why

A deployment's buckets are read by VMs, and some of those VMs send what they read out of the cloud: to another cloud's object store, to a partner, to the internet. That traffic is billed to the VMs' project as egress, per byte, with no label tying it to a job or a person. `specs/access-job-attribution.md` attributes bucket *requests* to jobs and owners; this attributes the *bytes VMs send out*, through the same chain (VM → job → owner), so "who moves how much where" sits beside "who stores what" and "who reads what".

Generic (`[cloud]`), opt-in per deployment, no deployment defaults. Today gcs is its only consumer: Marin's TPU fleet (project `hai-gcp-models`) is the one VM fleet among the deployments' accounts. An AWS deployment would add a source adapter (CloudWatch's per-instance `NetworkOut`, VPC Flow Logs in S3); the aggregation, attribution and page are shared.

## What the gcs trial measured (2026-11-29 22:33Z → 11-30 22:33Z)

VPC Flow Logs on `hai-gcp-models`'s two `default` subnets (us-central2, us-central1): 100% flow sampling, 15-minute aggregation, filter `reporter=='SRC' && !has(dest_vpc.vpc_name) && !has(dest_google_service.type)` (only traffic leaving Google), into the project's `_Default` bucket.

- **Volume:** 3.0–3.5 GiB of log entries an hour (about 4M entries), so about 80 GiB a day.
- **Fidelity:** flow-log bytes match Monitoring's per-node sent bytes (`tpu.googleapis.com/network/sent_bytes_count`, `tpu_worker`) within about 1%: the v4-512 slice `t1v-n-ccbfb65c` sent 1,347.9 GiB in flows ending in 03Z against 1,361.1 GiB sent; a v4-32, 102.8 against 104.0. The reported bytes are scaled for packet sampling.
- **Shape:** over the whole trial day, 48.62 TiB left Google from the two subnets: 99.83% to CoreWeave (AS33425), 99.67% to one of its object-storage endpoints; the other 0.33% went to 23,213 other addresses. us-central2-b sent 46.56 TiB (848 VMs), us-central1-a 2.05 TiB (299). In the first 6.5 h, two v4-512 slices sent about 63%, one after the other (the second took over at 02Z at the same rate); the rest came from v4-32 and v4-8 slices. Iris's controller sent 31.8 GiB, 25.4 GiB of it to three other CoreWeave addresses (not object stores).
- **Keeping the records:** `entries:list` copies of the day's records (3.0–3.9M an hour), rolled up as they landed to one row per 15-minute window × VM × destination address × port (< 1024; higher ports pooled) × protocol, each hour's totals checked against the copy before the raw file went: 1.0M rows, 8.9 MB of parquet for the day (about 80 GiB of log entries).
- **The bill agrees:** the project's Compute Engine internet egress ("Americas to Americas") bills at an effective $0.08/GiB list, and its daily GiB track the free `vm_flow` metric below. 11-30 sent about 2 TiB/h, against about 5 TiB/day over 11-18..29.
- **What the entries are:** 96.3% of the day's 92.3M entries were the VMs answering Google's health-check probers (35.191.0.0/16; 1,086 VMs, about 3,250 short connections per VM-hour, 16 GiB in all), and CoreWeave's transfers (99.83% of bytes) were 2.2%. Entries held at 3.6–4.3M an hour while bytes swung from 669 to 2,900 GiB an hour: the log volume follows VMs and connections, not bytes. A filter can't test `bytes_sent` (not a filterable field), but can drop the range (`!inIpRange(connection.dest_ip, '35.191.0.0/16')`, in the documented CEL subset), leaving 3.75% of the entries. These replies count as egress in the logs because their destination isn't in the VPC or a named Google service, but they never reach the internet: Google routes them [inside its own production network][hc-paths]. Its pricing pages have no line that charges or exempts them. At the internet rate, 16 GiB/day would be at most about $1.30/day.
- **Collection:** `entries:list` over the bucket took about 1.9 h per hour of data, so a standing pipeline can't read entries one by one.
- **`vm_flow` against the flow logs, per host per hour (11-30 00–14Z):** in the trial's two subnets they agree: 26.39 TiB of flow logs against 26.37 TiB of `vm_flow`, 0.992–1.014 by hour, and per host-hour (≥ 1 GiB) p05 0.973, p25–p75 1.000, p95 1.04; 0.4 GiB is on hosts only the flow logs see. So per host, the flow logs add nothing `vm_flow` lacks; they add only destinations. The trial's subnets carried 96% of the window's external bytes; TPU VMs in us-west4-a and us-east5-b, which it didn't log, sent the rest.
- **Reading `vm_flow` by name loses bytes:** grouped by `metadata.system_labels.name`, every instance's last hour is dropped (filtering on the label still finds it): on 11-30, 589 GiB of 52.87 TiB (1.1%), the last hours of 1,186 instances, among them the v4-512 slice that stopped at 02Z. Grouped by `resource.label.instance_id`, nothing is lost. 690 of those instances never carry the name label in any hour (they ran under an hour); `compute.googleapis.com/instance/uptime`'s `metric.label.instance_name` names every instance, and agrees with the label wherever both exist (1,073 of 1,073). One `uptime` read came back silently short (310 of 1,886 instances), so a reader checks each response's `executionErrors` and retries.
- **Attribution (phase 2 by hand, 11-30):** `vm_flow`'s hourly external bytes per instance, named from `uptime`, joined to Iris's 11-30 records by host name (`gce_instance_name` → worker → task, split by the task's samples in the hour): 99.94% of the day's 52.87 TiB lands on a task. 97% is one RL job (its parent's 503 sub-jobs over 254 hosts); the v4-512 slice that took over at 02Z sent 28.8 TiB of it. The rest: Iris's controller (27 GiB) and two VMs outside Iris (3 GiB). The dip in 09–12Z (0.7–1.3 TiB/h against 2–3 TiB/h) is in both `vm_flow` and the flow logs.

## Sources

1. **Monitoring's `vm_flow` metric** (primary; per host, per minute, no charge at this volume). `networking.googleapis.com/vm_flow/egress_bytes_count` with `metric.label.remote_location_type = "EXTERNAL"`, per `gce_instance`, read by `resource.label.instance_id` and named from `compute.googleapis.com/instance/uptime`'s `metric.label.instance_name` (not by grouping on `metadata.system_labels.name`, which drops each instance's last hour): a TPU host is `t1v-n-<id>-w-<k>`, exactly Iris's `gce_instance_name` for that worker, so it joins to Iris's records with no IPs and no snapshots. Carries `remote_country`, not the destination's address or network. Built on Google's packet sampling; over 11-18..29 it came within about 7% of the bill's internet-egress GiB.
2. **Flow logs** (destinations only, sampled now and then). The only source naming where bytes go (IP, ASN, city). Billed to the compute project at generation, per GiB of log entries, before any aggregation: kept in Cloud Logging as vended network logs, $0.25/GiB ingested (list, 30 days of storage included, the generation charge waived); routed elsewhere and excluded from Logging, the generation charge ($0.25/GiB at this volume) plus the destination's. Aggregating downstream can't lower it; only the source settings can (flow sampling, `CUSTOM` metadata, the filter, the 15-minute interval). The trial's settings cost about $20/day, so a standing pipeline doesn't keep them on: it samples destinations, e.g. an hour a day at 10%.
3. **The billing export** (per VM × SKU, daily, exact $). Resource-level lines name the VM: gcs's own Batch VMs' Carrier Peering egress is billed per instance (`resource.name`, e.g. 11-27's static-names compaction, 609 GiB). Free, but only where the compute project's billing account exports to a dataset the deployment reads, and the SKU says only the destination class. `hai-gcp-models` is on a Stanford billing account where OA has no permissions; an export needs its billing admin.

## Design

### Phase 1: `dt-cloud egress hosts` (generic; built)

One UTC day of `vm_flow` external egress per instance, hour and remote country, from each `-p` project, into `<data>/egress/hosts/<day>.parquet`: `hour`, `project`, `zone`, `instance_id`, `host` (`instance/uptime`'s `instance_name` for that id), `country`, `bytes`. Hourly `ALIGN_SUM` points, grouped by `instance_id`, `zone` and `remote_country`; a point's hour is its interval's end less an hour, and points outside the day are dropped. A response carrying `executionErrors`, or a transient failure (429, 5xx, a dropped connection), is read again (3 reads, backing off), then fails the day. A short read can also be silent, so the per-instance rows must sum exactly to the same series read by zone alone; otherwise both are read again, then the day fails. While an instance with egress has no `uptime` name, the names are read again until two reads in a row agree (a short read answers differently each time). An instance still unnamed then, a VM that lived minutes with no `uptime` series at all (12-06: one, 813 KB in one hour, gone from Compute), keeps its rows with `host` null, unless such instances hold over 1% of the day's bytes (`UNNAMED_MAX`), which fails the day. A day is read once it ended `LAG` (2 h) ago; earlier it is `incomplete`, and nothing is written. `-s` leaves a day already written. Tests (`test_egress.py`): recorded `timeSeries` pages → exact rows, including an instance whose last hour has no `system_labels`.

First real days (`hai-gcp-models`): 12-05, 39.6 GiB external, 1,572 hosts, 183 countries: 96,882 rows, 346 KB of parquet, read in 9 s; 12-06, 353 GiB, 1,520 hosts, 104,944 rows. The rows match the by-zone read to the byte.

### Phase 2: `dt-cloud egress attribute` (generic; built for the `access jobs` tables)

Joins a day's hosts by hour with the job tables `access jobs` writes (Iris for gcs: `access/jobs/<day>/{workers,tasks}`, `gce_instance_name` → that hour's workers → their tasks, a host-hour split between its tasks by their samples, as `access_attribute` splits requests). Writes `<data>/egress/attributed/<day>.parquet`: the host columns plus `node` (the worker's slice, `tpu_name`), `variant`, `owner`, `job`, and `via`: `task`, `worker` (an Iris worker with no sampled task that hour), `host` (no worker on the host that hour: the controller, VMs outside Iris) or `no-roster` (the day's tables aren't written yet). `owner` is `usernames.sanitize_username` of Iris's owner (the canonical user segment), never an email; `job` is the job path's last segment (Iris's paths embed their owner's address). Bytes are conserved: the day's rows sum to its hosts' bytes, checked. The day records its inputs' sizes in the parquet metadata, so `-s` redoes a day whose job tables landed (or changed) since and leaves the rest. Other rosters (a Batch job's labels, Compute labels) are adapters still to write, when a deployment needs one.

12-05: 69% `host` (the Iris controller, 26.1 GiB), 30.5% `task`, 0.5% `worker`; 12 owners.

### Phase 3: destination samples (opt-in)

`dt-cloud egress sample`: turns flow logs on for a window (e.g. an hour a day at 10%) on the configured subnets, then rolls that window's records up by host and destination network (ASN → organization, plus known ranges for CoreWeave, Hugging Face, AWS, Cloudflare) into `<data>/egress/dests/<day>.parquet`, querying where the logs are (Log Analytics' linked BigQuery dataset), then turns them off. Each host's daily bytes are split across destinations by its sampled shares. Changing a subnet's settings is the compute project owners' call; the sample's account needs `compute.subnetworks.update` there.

### Phase 4: scan step `egress` (opt-in; built)

`options.egress`: `projects` (required) and `days` (default 2). For each day before the scan's: `egress hosts -s` then `egress attribute -s -j <data>/access/jobs`. Runs after `access-jobs`; soft, never fatal; skipped on REPROC; primary store only; not core. The `access-jobs` job a scan submits lands after the step runs, so a day is attributed `no-roster` first and redone by the next run. The job's account needs `monitoring.viewer` on each project (gcs's has it on `hai-gcp-models`). Still to build: the sample settings (phase 3), and an alert in `#<deploy>-admin` when a day's unattributed share passes a threshold or a day is missing.

### Phase 5: `/egress` and `/api/egress`

By owner, job, node and destination organization / country, over time, with the access views' controls. No raw IPs on the site.

### Run-cost overlap

The run-cost report's `egress_prices` (`scan_cost.py`) prices a deployment's *own* jobs' copies to R2 from their task-log events. That stays as it is. Fleet egress is priced from the deployment's configured $/GiB per destination class (gcs: internet egress, Americas, the bill's effective rate).

### Turning it on

For someone with `compute.subnetworks.update` on `hai-gcp-models` (one command per region; the same settings as the trial plus the health-check exclusion). Not run yet; the exclusion hasn't been tried on a subnet.

```bash
for region in us-central2 us-central1; do
  gcloud compute networks subnets update default --project=hai-gcp-models --region=$region \
    --enable-flow-logs \
    --logging-aggregation-interval=interval-15-min \
    --logging-flow-sampling=1.0 \
    --logging-metadata=include-all \
    --logging-filter-expr='reporter=="SRC" && !has(dest_vpc.vpc_name) && !has(dest_google_service.type) && !inIpRange(connection.dest_ip, "35.191.0.0/16")'
done
```

`--logging-metadata=include-all` is needed: the default leaves out VM names. Check what is set, and turn it off again:

```bash
for region in us-central2 us-central1; do
  gcloud compute networks subnets describe default --project=hai-gcp-models --region=$region --format='yaml(region,logConfig)'
done
for region in us-central2 us-central1; do
  gcloud compute networks subnets update default --project=hai-gcp-models --region=$region --no-enable-flow-logs
done
```

## Open questions (Ryan)

1. **Destination samples in `hai-gcp-models`:** (Ryan, 2026-12-07: collect some destination info continuously, soon; sampling is fine.) Continuous flow sampling rather than a window a day: a window misses bursts. At the trial's settings, 100% was about $20/day list, so 10% all day is about $2/day (about $60/mo) and 1% about $0.20/day (about $6/mo), billed to Stanford's project. 1% still sees the heavy flows (TiB/h) with exact scaling and drops mostly the long tail (about 23K small destinations, 0.3% of bytes). With the health-check range excluded (above), each rate costs about 1/27 as much: 100% about $20/mo, 10% about $2/mo. On the trial day less the health-check flows, 10% sees the destinations of all but a millionth of the bytes, about 7,100 of 22,401 addresses, CoreWeave's daily bytes within ±0.6% (1σ) and the rest within ±7%; 1%: ±2% and ±24%, about 2,200 addresses. **Decided (Ryan, 2026-12-09): 100% with the exclusion, about $20/mo.** It waits on someone with `compute.subnetworks.update` on `hai-gcp-models`; the commands are under "Turning it on" below. Open: whether Marin's owners hear before the subnets change.
2. **Billing export access:** `hai-gcp-models`'s billing account is Stanford's; an export (or a view filtered to the project) needs its billing admin. It would give exact $ per VM per SKU daily.
3. **Visibility:** admin only to start, or every viewer (Ryan, 2026-11-30: maybe every viewer, like the usage pages, which already show per-person storage).

## Phase 0 remainder

- The trial's Logging charge as billed on `hai-gcp-models`'s bill, against the list-price estimate.

[hc-paths]: https://docs.cloud.google.com/load-balancing/docs/health-check-concepts
