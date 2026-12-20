# Fleet quota table on disky.oa.dev

Status: proposed by the cw session, 2026-12-20, on Ryan's go ("spec for root"). Root owns `cloud` (the Python step, the site route) and `front-door` (the fleet app). The cw and hf sessions enable the step in their profiles after merging `cloud`.

- **Phase 1 (cloud), done:** `dt-cloud quota snapshot`, the `quotas` step and `/api/quotas`, as built below.
- **Phase 2 (deployments):** cw and hf (and gcs, r2 for parity) turn the step on.
- **Phase 3 (fleet app), built:** the fleet's read and panel (`fleet/` on `cloud`, below); disky.oa.dev shows it once `front-door` merges `cloud` and releases.

## Why

Ryan asked where storage could go when one store fills up. The case: CoreWeave's five 100 TiB zones hold ~249 TiB that might move to a bigger zone or to another provider. Today each deployment's quotas are visible only in that deployment's Slack digest thread, as one line per pool in the OP. No page shows every pool across the fleet with its free space side by side. disky.oa.dev reads each deployment's health, runs, meta series and object counts (`fleet/functions/_lib/fleet.ts`), but no quotas.

As of the 12-19 scans, the table would have shown this. Sizes are fine in public.

| Deployment | Pool | Used | Quota | Free | Note |
|---|---|---|---|---|---|
| cw | US-EAST-02A | 709 Ti | 910 Ti | 201 Ti | +13.4 Ti/d, ≈15 d to full |
| cw | US-EAST-08A | 299 Ti | 500 Ti | 201 Ti | |
| cw | US-WEST-04A | 0 | 100 Ti | 100 Ti | |
| cw | US-EAST-01A | 35 Ti | 100 Ti | 65 Ti | |
| cw | RNO2A | 53 Ti | 100 Ti | 47 Ti | |
| cw | US-EAST-04A | 72 Ti | 100 Ti | 28 Ti | |
| cw | US-EAST-06A | 88.5 Ti | 100 Ti | 11.5 Ti | |
| hf | 🔒 private | 477 TB | 526 TB | 49 TB | 26 TB from 2027-12-10 |
| hf | 🌎 public | 97 TB | 283 TB | 186 TB | world-readable |

gcs and r2 have no storage quotas. Their configs carry none, so they show no rows.

## Design

The scan job already measures every pool against its quota: it renders the digest (`digest_quota.py`: `_groups`, `_group_used`, `_quota_runway`, `Quota.at`). It is the one place quotas are defined (each deployment's `job/digest.yml`, including hf's hand-entered `changes` schedule). It should write what it measured as a small per-scan file. The site serves the newest one, and the fleet reads that from each deployment.

**Rejected: the site computes it from `DIGEST_CONFIG`.** The site has a TS port of the pool math (`site/src/digest/pools.ts`, `common.ts` `quotaAt`). But `DIGEST_CONFIG` is set only on r2, and nothing pins it to `job/digest.yml`. A second copy of hf's quota schedule in `wrangler.toml` would drift the first time HF's billing changes. The job-written file keeps one source, and it can carry the `quota-check` step's live-source result.

### 1. `dt-cloud quota snapshot` + the `quotas` scan step (cloud, Python)

- **CLI:** `dt-cloud quota snapshot -C CONFIG -s SCAN [-r SNAPSHOTS_ROOT] [-o OUT] [-j]`.
  - It reads the window's `meta.json`s the way the digest does (`rows_from_meta`), so growth and runway have their history.
  - It computes each pool at SCAN's time, writes `quotas.json`, and prints a table (`-j`: the JSON).
  - `-o OUT` (repeatable) writes `<OUT>/<scan>.json` and `<OUT>/latest.json`; `latest.json` only moves forward, so a resumed older run never hides a newer table.
- **Step:** `@step("quotas", core=False, soft=True, side=True, requires=primary_only(...))`, a post step, so after `meta.json` is published.
  - Config: `options.quotas.config`, else `options.digest.config`, as `quota-check` resolves it. The scans are read from the digest's snapshots root (`options.digest.root`, else `<data>/<snapshots>`).
  - Writes `<data>/snapshots/quotas/` and, with `R2_ARCHIVE`, `<archive>/snapshots/quotas/`, as the `soft-delete` step does. Not `<snapshots>/<scan>/quotas.json`: the site reads only its served store (`servedStore`), where `snapshots/quotas/latest.json` is one GET, and a failed step leaves the last table there, dated.
  - Skipped on REPROC or with no config.
  - A config with no quotas writes `"pools": []`, so "no quotas" is stated rather than inferred.
- **Shape**, versioned. Bytes are integers. Every pool comes from the config: one row per quota, a zone's pool once.

```json
{
  "version": 1,
  "scan": "2026-12-19T1539",
  "at": "2026-12-19T15:39:00Z",
  "unit": {"name": "TiB", "bytes": 1099511627776, "short": "Ti"},
  "pools": [
    {
      "id": "zone:08a",
      "name": "08a",
      "icon": null,
      "buckets": ["hero-checkpoints", "rhoarnet-us-east-08a", "marin-us-east-08a"],
      "classes": [],
      "used": 328753615175680,
      "quota": {"bytes": 549755813888000, "name": "500 TiB", "short": "500Ti"},
      "next": null,
      "growth_per_day": 1099511627776,
      "runway_days": 201.0,
      "runway_span": "7d"
    }
  ]
}
```

Field notes:
- `id`: `zone:<zone>`, `bucket:<name>`, or `bucket:<name>:c<classes>` where a bucket has several quotas (hf: `bucket:open-athena:c1`, `:c5`). `name`: the zone, else the bucket's label (`quota_check`'s naming); hf's two pools share it and differ by `icon` and `quota.name`.
- `used` is the scan's exact bytes from `meta.json`, counted as `_group_used` counts them. The digest's text rounds the same sums. A configured bucket the scan doesn't have holds 0.
- `quota` is the value in force at the scan (`Quota.at`); `short` falls back to `_qlabel` as the digest's does.
- `next` is the next scheduled change regardless of `quota_notice_days`, as `{at, bytes, name, short, why}`. The reader decides how far ahead to show it.
- `growth_per_day`, `runway_days` and `runway_span` come from `_quota_runway`. They are null where the runway rules read no growth.
- `check` (the `quota-check` step's verdict) is not in version 1: that step writes nothing durable for this one to read, cw's live source still waits on its CoreWeave API token, and hf's quotas name no source. A later version adds it once `quota-check` writes its rows beside the table.

Tests (`cloud/tests/test_quota_snapshot.py`): exact documents over a cw-like config (the primary's quota, a two-bucket zone on its schedule's value, a configured bucket no scan has with a raise ahead, a scanned bucket no quota names), an hf-like one (two class-scoped pools on one bucket, each a schedule), and a quota-free one; `latest.json` moving only forward; the CLI's table and `-o`s. The step's command line and its skips are in `test_scan_steps.py`.

### 2. `/api/quotas` (cloud, site)

- Answers `snapshots/quotas/latest.json` through the served seam, plus `configured: true` and `age` in seconds since its scan. A scan whose step failed leaves the previous table there, older.
- With none it answers `{"version": 1, "scan": null, "pools": [], "configured": false}`, so the fleet can tell "not enabled" from "no quotas".
- A failed read, or a table version the site doesn't read, is a 503 naming it.
- Gate: `requireViewer`, like the primary store's root `/api/series`.
  - Never public or anonymous.
  - Blocked for path-restricted links (`RESTRICTED_BLOCKED`): a pool's `used` sums whole buckets, hidden prefixes included.
  - Add its row to `functions/gates.test.ts`.
- The fleet's existing token (base read plus the meta store's `series_scope`, per [fleet read grants]) already covers it. No new grant.

### 3. The fleet's Quotas panel (`fleet/`, released by front-door)

**Data**
- `readDeployment` adds a fifth read, `getJson(f, ${d.url}/api/quotas, token)`.
- `FleetDeployment.quotas?: FleetQuotas | null` (`configured`, `scan`, its time `t`, `unit`, `pools`), with `errors.quotas` on failure, as the other parts do. `fleetTypes.ts` carries `FleetQuotas` and `QuotaPool`.
- A site that predates the route (a 404) reads as `configured: false` (`NO_QUOTAS`), not as an error: the deployments enable the step one by one.
- `fleet.test.ts` asserts the exact document, and each answer: none written, no pools, a 503, a 403.

**Panel**
- `fleet/src/quotas.tsx`, between the summary table and the charts. One row per pool, every deployment's together. Columns: deployment chip (its color), pool (icon, name; member buckets, classes and scan in a TT; two pools of one deployment sharing a name, as hf's do, also show their quota's own label: `🌎 open-athena · 910 TB public`), used, quota, free, fill bar, growth/day, runway (`≈N d`), next change (its size, date; its stated label and why in a TT), and how long ago it was measured.
- The fill bar and the runway take the digest's runway colours (`RUNWAY_*`: red under 3 d, orange under 14 d or ≥ 95 % full, yellow under 30 d, green); the runway's words are coloured only red or orange.
- Default sort: free, descending. That answers "where could this go". Every column sorts; names, runway and next change sort ascending first (the shortest runway first), the rest descending, a missing value last either way.
- Below the table, the total free per deployment.
- Units: one unit across the table, a TiB/TB toggle kept in `localStorage`. The quota column keeps the provider's own label (`910 TiB`, `910 TB public`) in its TT, because CoreWeave states TiB and HF states TB.
- Deployments with no pools show no rows. A footer names them by why: `r2: no storage quotas` (a table with no pools), `gcs: no quota table yet` (not configured), `quotas unreadable` (an error).

**Out of scope here:** a quota line in the fleet's Slack card, and fill-over-time charts. The per-scan files make the charts possible later.

## Rollout

1. **cloud:** the step, CLI, route and gates with tests (`scripts/remote-test` on mgu, then CI). Send the sha to the deployment sessions, as for any `[cloud]` change.
2. **cw, hf:** merge `cloud`, add `quotas` to the scan profile's steps (`options.quotas` not needed; they read `options.digest.config`), rebuild and promote the image. Verify on the next scan that `/api/quotas` answers the newest scan's pools.
   - cw runs manual 6-hourly scans while its cron is paused, so its first file lands within ~6 h of the promote.
   - gcs and r2 enable it too, for parity. Theirs write `"pools": []`.
3. **fleet app:** the read and panel land on `cloud` (checked on a fixture document in a local fleet dev server). `front-door` merges `cloud` and releases (Ryan's go). Then check disky.oa.dev against cw's and hf's routes, and against their digest threads' latest OP lines: the same scan should give the same used, quota and free.

[fleet read grants]: fleet-read-grants.md
