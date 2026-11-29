# Path cost: storage + operations per path, over time

Status: spec, no code (2026-11-29). First consumer: gcs (the marin buckets). `[cloud]`: any deployment whose store delivers request logs (GCS usage logs today; S3 server access logs / R2 Logpush later) gets it.

## 1. Goal

For any path (bucket, dir or object), at any time range: what its data costs, as two measured components and their sum.

- **Storage at rest**: bytes by storage class × the bucket's per-class rate, plus Autoclass's per-object management fee.
- **Operations**: Class A and Class B request counts × the bucket's per-class operation rate.
- **Total cost of data** = storage + operations, per path, per bin.

Surfaces: a Map lens sized (and colored) by cost or by ops over a chosen window; ops and cost lines beside bytes on the over-time chart (`/api/series`); optionally a digest line (the month's top paths by operation cost).

**Not in v1, by design:** network transfer (§6) and VM egress (§7). A path's number never includes a component we can't reproduce from the bill; the UI says which components a number includes.

## 2. Why the numbers are measured, not modelled

| Component | Source | Depends on reader location? |
|---|---|---|
| Storage at rest | the scan's per-class bytes per path (the interval store's class columns), the bucket's location and Autoclass setting | no |
| Autoclass management fee | the scan's object counts per path | no |
| Operations | the usage logs' requests per path (already ingested hourly, §3) | no: GCS prices a request by the bucket's location type and class, not by who sends it |
| Network transfer | bytes sent × a rate that depends on where the reader is (same region: free; another region on the continent; another continent; internet) | **yes**: §6 |

Storage + operations are exact up to list-price accuracy, and they are most of what the data costs: on the marin buckets in late November, network transfer was under a tenth of the Cloud Storage total on the bill.

Operation pricing per request (GCS list prices, per 1,000): regional / Autoclass Class A 0.005, Class B 0.0004; multi-region Class A 0.010, Class B 0.0004. Autoclass buckets bill every operation at Standard rates (the bill's SKUs are "Regional Autoclass Standard Class A/B Operations"). Non-Autoclass Nearline/Coldline/Archive objects add class-specific operation and retrieval rates. The price table is data (`dt-cloud cost`'s `PRICES` / `load_prices`, extended with operations), keyed by (location type, Autoclass, class).

## 3. What already exists

- **Request rollups** (`dt-cloud access ingest`, `disk_tree.access.aggregate`): per bucket, per path (every ancestor dir and every object), per UTC hour, per op (`GET|PUT|LIST|HEAD|DELETE|OTHER`): `n_ops`, `bytes_out`, `bytes_in`, `n_requesters`, `last_ts`, under `access/agg/<bucket>/`. Since 2026-08-13 on the marin buckets. The lossless per-request rows (`op_raw`, `user_agent`, `ts` to the microsecond) are under `access/raw/<bucket>/`.
- **Op classification**: `access_requesters.OP_CLASS_SQL` (lifecycle and deletes free; lists and writes A; reads and metadata B), already used by `access readers`.
- **Who sent a request**: hourly VM snapshots (`access hosts`) map a requester IP to the TPU/VM holding it; `access attribute` maps that to jobs and owners (specs/access-job-attribution.md).
- **Per-path bytes by class over time**: the interval store (the Map's path store) and the over-time index (`overtime.py`, pyrmts' interval kernel).
- **pyrmts**: multi-scale pyramids (`~/c/pyrmts`), already used for over-time, the age pyramid and the interval store.

Measured size of the request rollups (2026-11-29): one 4-hour `marin-us-central2` shard is 902K rows over 374K paths, about 16 bytes a row compressed, 95% of rows objects (depths 5–8). All seven marin buckets since 08-13: 28.6 GB (about 100 GB a year at hourly, per-object grain). Raw: 279 GB.

## 4. Design

### 4.1 The ops pyramid

A pyrmts pyramid over the request rollups, per deployment:

- `binCol` = hour; `dims` = `(bucket, depth, path)`, rows sorted path-major (`bucket, depth, path, bin`) so one path's line is a contiguous range, RG-pruned by path (the `overtime.py` layout).
- `metrics` (sum monoids): `a_ops`, `b_ops`, `free_ops` (from `OP_CLASS_SQL` over the raw rows, not the normalized `op`, so `GET` on a bucket listing is A), `bytes_out`, `bytes_in`. `n_requesters` is not additive; drop it, or carry an HLL only if a surface needs it.
- Tier ladder (fixed-width only, per pyrmts): `1h → 1d → 7d`. Coarser tiers are monoid re-sums, at most about as many rows again as the base tier.
- Built from the hourly raw shards by the existing ingest step (a new output beside `access/agg/`), incrementally behind the ingest's watermark; pyrmts' watermark marks the last complete bin.

Open (measure before choosing; numbers in §3): keep per-object rows at the hourly tier, or only dirs hourly and objects from the daily tier up. Objects are 95% of hourly rows; a Map lens over a window needs a dir's children (objects included) at daily or coarser bins, while an hourly line is wanted mostly for dirs.

### 4.2 Pricing

Cost is computed at read time, never stored: the pyramid stores counts, the price table is applied per bucket (location type, Autoclass) when a request is served, so a price correction never rewrites history. Storage cost per bin: the interval store's per-class bytes for that path, prorated over the bin (GiB-month = GiB × bin length / month length), plus Autoclass's per-object fee from its object count.

### 4.3 Serving

- `/api/series` gains `m=ops|cost` (lens-aware, specs/done/lens-aware-time-series.md): ops as A/B lines, cost as storage + operations stacked. The planner picks the tier from the range and the chart's width.
- The Map gains a cost lens: size and color by cost (or by B ops) summed over the chosen window, children read from the daily or weekly tier. Objects are first-class nodes as everywhere else.
- Responses carry which components a number includes (`components: ["storage", "ops"]`), and the UI labels it ("storage + operations; transfer not included").

## 5. Acceptance gate: reproduce the bill

No surface ships until the totals reproduce the billed SKUs for a window of full days (late enough that the bill's daily rows have settled; storage rows post days late):

- per bucket location and class: storage GiB-month (from scans) vs the bill's storage SKUs;
- per location type: Class A and Class B operation counts (from the pyramid's root rows) vs the bill's operation SKUs;
- Autoclass management fee vs its SKU.

Tolerance: a few percent per SKU family, every exception explained and recorded in this spec. Known so far: Cloud Monitoring's per-bucket read counts for 11-20–23 were within 2% of the billed Class B count (the usage logs still need the same check); the bill shows no us-central2 Coldline/Nearline storage rows although `marin-us-central2` holds both (a billing quirk, in the deployment's favour, to record rather than chase).

The check is a command (`dt-cloud cost check -w FROM..TO BILL.csv`): the bill as the console's report CSV (gcs's billing account has no BigQuery export), or the BigQuery export where a deployment has one. It prints each SKU family's measured vs billed and exits 1 outside tolerance.

## 6. Phase 2: network transfer, only if it reconciles

A GCS read's transfer price depends on where the reader is: free in the bucket's region, a per-GiB rate to another region on the same continent, a higher one across continents, internet rates beyond. The usage logs carry the requester's IP:

- a VM in the deployment's projects: its zone from the hourly host snapshot → region;
- other Google Cloud addresses: Google's published ranges (`cloud.json`, with scope = region);
- anything else: internet.

Phase 2 measures the matched share first (11-18: 88% of TensorStore reads matched a VM, before hourly snapshots), then prices transfer per path and checks it against the bill's Cloud Storage network SKUs (inter-region within a continent, between continents, multi-region, downloads). It ships only if those reconcile within tolerance. Otherwise the surfaces keep saying transfer isn't included.

## 7. Out of scope: VM egress

Egress from VMs to the internet (Compute Engine's "Internet Data Transfer Out" SKUs) is traffic a VM sends, not a read of stored data, so it is no path's cost. It is measurable separately and for free: Network Topology's `networking.googleapis.com/vm_flow/egress_bytes_count` (labels `remote_location_type` = `EXTERNAL` | `GOOGLE_INTERNAL` | `CLOUD`, `remote_country`, per instance) reconciled within about 7% with the bill's internet-egress usage for 11-17–28. A separate surface (egress by VM, zone and day, joined to jobs through the host snapshots) is its own spec if wanted.

## 8. Phases

1. The ops pyramid from the raw shards (backfill from 08-13), plus `cost check` for the operations families. Gate: §5 for operations.
2. Storage pricing from the interval store's class bytes. Gate: §5 for storage and the management fee.
3. `/api/series` `m=ops|cost`, then the Map's cost lens; then (optional) the digest line.
4. Network transfer (§6), only past its gate.
