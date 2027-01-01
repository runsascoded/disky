# VM pilot: r2 + hf served and scanned from one small always-on VM

Status: draft (2026-11-26, the cw session, from Ryan's ask: "get this working for r2+hf, on one small/cheap VM, where we'd nonetheless build out all the mechanisms"). For the root session to own (`cloud`, r2, hf). Builds on [vm-mode.md] (`vmd`, packs, tenants, the cell rule, parity: built and measured), [serverless-tiers.md] (the Worker ↔ VM hand-off, §5) and [full-scan-serving-bench.md]. Ryan's go on the box's infra (2026-11-27, high priority): one e2-standard-4 + a 50 GB pd-balanced disk in `oa-internal-450019`, labelled `app=disky`, `deployment=shared`, `component=vm-pilot`; a Cloudflare Tunnel; per-tenant HMAC secrets for `vmd`; a service account for the box. Per-deployment isolation (Ryan, 2026-11-27): the box's account holds nothing of a tenant's but `iam.serviceAccountTokenCreator` on its job account; a job runs as its spec's account, as on Batch. VM mode bakes beside prod (each session pinned `idx` or `vm`). The IaC and the box's bootstrap are built, not applied: see "Runbook". The site's half of step 4 (each session pinned `idx` or `vm`) is built, off on every deployment until it sets the config: see "Serving beside the indexes (step 4)".

## Why

Serving the full filter cube (start/end, dir, query, user, class, ledger status) exactly needs every version row in memory: precomputed indexes cover a slice (the static name index answers rare terms, refuses common ones and any query combined with a user or class scope) and are the costliest part of each scan. GCP compute, last 14 days scaled to a month (billing export, 2026-11-26): static-names (append, catalog, drill, anchors, folds) cw ~$700, gcs ~$400; scans cw ~$290, gcs ~$400; gcs's interval store ~$270; r2 ~$36, hf ~$13. `vmd` answers every axis in 0.1–2 s from a memory-mapped pack (gcs: 32.4 GB).

The pilot proves the shape on the two smallest deployments, where nothing has to move off GCP: one always-on VM that **serves** every view from `vmd` and **runs** the deployments' scans in its idle CPU, under a fixed memory budget for scan work, with no per-scan indexing beyond the interval store and the pack.

## The box

- One VM, `deployment=shared`, `component=vm-pilot`: an e2-highmem-2 (16 GB) or e2-standard-4 (16 GB, 4 vCPU), ~$65–100/month; a 50 GB pd-balanced disk for packs, the work dir and the job runner's state.
- Memory budget (systemd slices; cgroup v2):
  - `serve.slice`: `vmd` and its packs (r2 + hf, each < 1 GB), `MemoryMin` = packs + headroom, `CPUWeight=10000`.
  - `scan.slice`: every scan job, `MemoryMax` = the scan budget (e.g. 8 GB), `CPUWeight=100`, `IOWeight=100`. A request never waits on a scan for CPU; a scan that needs more memory spills to disk, it never grows the slice.
- Packs mlocked (or `MemoryMin`-protected) so scan page cache never evicts them.
- The slices are tracked unit files, [`deploy/vm-pilot/serve.slice`] and [`deploy/vm-pilot/scan.slice`] (copied to `/etc/systemd/system/`). Their values are placeholders until the box is sized:

  | slice | key | placeholder | sized as |
  |---|---|---|---|
  | `serve.slice` | `MemoryMin` | 3G | r2 + hf packs (each < 1 GB) + `vmd`'s headroom |
  | `serve.slice` | `CPUWeight` / `IOWeight` | 10000 / 1000 | fixed: serving always wins |
  | `scan.slice` | `MemoryMax` | 8G | the scan budget: box memory − `serve.slice`'s `MemoryMin` − the OS's |
  | `scan.slice` | `MemorySwapMax` | 0 | fixed: past the budget is an OOM kill in the slice, never a slow box |
  | `scan.slice` | `CPUWeight` / `IOWeight` | 100 / 100 | fixed |

## Mechanisms (each one cw and gcs need later)

1. **A job backend interface.** Today `batch.submit_job` is the one GCP seam for most jobs; the static-names runners, Nextflow's executor and the site's REST submits bypass it. Define `JobBackend` (`submit(spec) → id`, `status(id)`, `logs(id)`, `cancel(id)`) with three implementations: GCP Batch (today's), `local` (a process in `scan.slice`, state on disk, logs to Cloud Logging or the store), Kubernetes Job (later, cw's CoreWeave nodes). The scan profile names its backend; every step's job goes through it.
2. **Bounded scan steps.** Each step the pilot runs takes its memory from the slice budget: listing (already streaming), `import -e stream` / `path-index` (DuckDB `-M`), the interval-store append (`-M`, `-B` sub-ranges). Measure each at the budget on r2 and hf; fix any that doesn't fit by spilling, not by more memory.
3. **Incremental pack updates.** Today `vm-pack build` rewrites the whole pack, loading every version row (117 GB peak on gcs). Instead the interval-store append's output (the scan's opened versions and close records) is folded into the tenant's pack: a delta file `vmd` maps beside the base pack, compacted into a new base on the interval store's own compaction. Memory then scales with a scan's changes, not with history.
4. **Serving wiring, beside today's** ([serverless-tiers.md] §5, [vm-mode.md] §7): `vmAdapter.ts` called by `/api/subtree`, `/api/diff`, `/api/series`, search; the Worker reaches `vmd` through a Cloudflare Tunnel (HMAC per tenant, already built); `vmd`'s `/v1/status` copied to the store so the Worker knows the box's state. Both backends serve prod side by side (Ryan, 2026-11-27): each session is pinned to one, `idx` (today's indexes) or `vm` (`vmd`), and a URL parameter (`?be=vm` / `?be=idx`) overrides and re-pins it. The pin is a cookie the middleware reads; responses say which backend answered (`Server-Timing` and a small badge), and the pin passes through links the page builds. The default pin stays `idx` while VM mode bakes; an admin setting moves a share of new sessions to `vm`. When the box is down or loading, a `vm` session is answered by `idx` and says so (no silent partial answer). Built 2026-11-28 (the share is a var, `VM_SHARE`, not yet an `/admin` setting): "Serving beside the indexes (step 4)".
5. **Retiring per-scan indexing is out of the pilot** (Ryan, 2026-11-27): prod keeps indexing and serving as today while VM mode bakes beside it. Turning off static-names and the served sorts for a tenant (the site's `FILTER_STATIC*` flags replaced by `vmd`) comes only after a long bake, as its own call; then the last built generation stays frozen, dated, as the `idx` fallback.
6. **Cost per step on /scans**, from the same budget: the box's cost is fixed, so a step's share is its CPU-seconds × the box's $/CPU-s; Batch steps keep their billed cost (see the cw session's per-step cost proposal).

## JobBackend (step 1)

Built: mechanism 1 and the slices (code only; no VM, Pulumi, tunnel or secrets). [`cloud/src/disky_cloud/job_backend.py`], tests in `cloud/tests/test_job_backend.py`.

### The interface

A spec stays a Batch job's JSON (what every submitter builds today), so each backend takes the same dict:
- `submit(spec, job_id, *, buckets=(), cross_region=None, exists_ok=False, retry_for=0) -> id`: `exists_ok` makes a resubmit of an existing id count as submitted (Batch's 409); without it, an existing id is an error on both backends. `buckets` / `cross_region` / `retry_for` are `batch.submit_job`'s; `Local` ignores them.
- `status(id) -> JobStatus(state, detail)`: `state` in Batch's vocabulary (`QUEUED`, `SCHEDULED`, `RUNNING`, `SUCCEEDED`, `FAILED`, + `CANCELLED`); `detail` a backend's note (Batch: task counts, which `BatchRunner` logged before; local: an exit code, or why a job was lost).
- `logs(id, limit=40) -> list[str]`: the last `limit` output lines, oldest first.
- `cancel(id)`.
- `what`: how messages name a job (`Batch job` keeps every existing message byte-identical; `local job`).

### `GcpBatch` (today's)

`batch.submit_job` (still the one place a Batch job is created: cost labels, region check, retries), `gcp.batch_job`, Cloud Logging's task logs (`gcp.log_entries` over `task_log_filter`), and a cancel by delete: `batch.cancel_job`, split out of `batch.cancel_labelled`, which now calls it. No behaviour change for any caller, with one alignment: `BatchRunner` now creates its job in `Profile.project` (it already polled there; that defaults to the credentials' project, as the submit did).

### `Local` (this host)

- **Translation** (`container_runs`): each task (`taskCount`, run in turn, not `parallelism` at once) × each runnable becomes `<engine> run --rm --name disky-<job>-<task>-<runnable> --cgroup-parent=<slice> --network disky-<job> -e K=V… -v HOST:CTR… [--entrypoint E] IMAGE COMMANDS…`, with `$BATCH_TASK_INDEX` / `$BATCH_TASK_COUNT` as Batch sets them. Env is the task's then the runnable's `environment.variables`, sorted; their `secretVariables`, the job's metadata server's address (`$GCE_METADATA_HOST`, `$GCE_METADATA_IP`, `$GCE_METADATA_ROOT`: below, "Identity"; a spec's own values for these are dropped) and, unless set, `$GOOGLE_CLOUD_PROJECT` (the account's project) join them, a secret or the address as `-e NAME` alone. Task volumes:
  - a new disk (`deviceName`: the local-SSD `stage`, a `newDisk`) becomes a host dir (`$DISKY_LOCAL_WORK/<job>/<device>`, default `<root>/<job>/disks/<device>`), created before the first run and removed after the last (as Batch's VM teardown removes the SSD), never while anything is mounted under it;
  - an existing disk (the device's `allocationPolicy.instances[].policy.disks[].existingDisk`) becomes `$DISKY_LOCAL_WORK/_disks/<disk name>` (default under `<root>`), created when missing and never removed: it outlives the job, as the disk outlives a Batch job's VM;
  - a gcsfuse volume (`gcs.remotePath` `bucket[/dir]`; its `mountOptions` as gcsfuse argv, `-implicit-dirs` given its second dash) is mounted on the host at `<root>/<job>/gcs/<i>` for the job's runs, by `gcsfuse --foreground` as the supervisor's child (so in its unit, in the slice: the FUSE daemon's memory is the scan budget's), as the job's account through the job's metadata server; unmounted after the last run (`umount`, then `umount -l`); a mount point that won't go is left, said, and never removed under.

  A container volume whose host path is under a task volume's `mountPath` (the innermost) is mounted from that dir. `maxRunDuration` is enforced per task (the container is stopped, `FAILED`).
- **Refused** (`Unsupported`, before anything is written): a spec without `allocationPolicy.serviceAccount.email`, NFS volumes, a container volume outside every task volume, `encryptedVariables` (and a `secretVariables` ref that isn't a `projects/…/secrets/…/versions/…` name), non-container runnables (script, barrier), `background` / `ignoreExitStatus` / `alwaysRun`, a container's registry credentials or raw `options`, more than one task group. A spec missing its cost labels is refused as on Batch (`cost_labels.check_spec`), since `deployment` is the tenant.
- **Identity** (2026-11-27; a metadata server per job since 2026-11-28): a job runs as its spec's service account, never as the host. The supervisor creates the job's own Docker network (`disky-<job>`) and serves a GCE metadata server on its gateway ([`cloud/src/disky_cloud/job_metadata.py`]: project id, the account's email, scopes, aliases, universe domain, `token`), answering only that network's subnet and only with `Metadata-Flavor: Google`. Every container of the job gets its address, so every Google client in it takes the GCE path to it: Python's google-auth (gcsfs, `google-cloud-storage`, `gcp.session`, and the `disk-tree` CLI, which never imports `disky_cloud`), Go's, Java's, C++'s. Its tokens are minted for the job's account (IAM Credentials `generateAccessToken`, under the host's credentials, which hold `iam.serviceAccountTokenCreator` on it; lifetime `$DISKY_LOCAL_TOKEN_LIFETIME_S` at submit, default 3600 s) and reminted once under 5 minutes are left, so a job runs as long as it needs. That replaced the one-shot `$GOOGLE_OAUTH_ACCESS_TOKEN` in each container (`disky_cloud.job_identity`, removed), which lasted an hour and reached only processes importing `disky_cloud`: a scan's `disk-tree bulk-list` writes its listing to `gs://` with no credentials at all. Each run's `secretVariables` are read with the current token (Secret Manager `:access`; payloads verbatim, as Batch injects them) into the engine's environment only (argv carries `-e NAME`), beside the token itself for the engine's registry helper (`docker-credential-disky`: the image is pulled as the job's account), never a container's: `job.json` holds the secrets' names, never a value or a token. Job containers can't reach the host's metadata server (`docker-no-metadata.conf`), and another job's containers, on networks of their own, get 403 from this one; host processes reach it (their connections to the gateway come from inside its subnet), as the box's own services. Tests: `cloud/tests/test_job_backend.py`, `test_job_metadata.py` (each answer; the refusals; a token reused until it nears expiry; google-auth in a fresh interpreter finding the server and refreshing through it).
- **Usage:** each container run's cgroup (from its first process's `/proc/<pid>/cgroup`: `scan.slice/docker-<id>.scope`) is sampled every 2 s by the supervisor ([`cloud/src/disky_cloud/job_usage.py`]): `memory.current`, `memory.stat`'s `anon` / `file`, `memory.peak` and the slice's `memory.current` into `usage.tsv`, and at the run's end its summary into `usage.jsonl`: wall time, exit, `memory.peak` (its last reading: the run's high-water mark to within an interval, since the cgroup goes with the container), the sampled maxima, `memory.events`' `oom_kill`, `cpu.stat`'s CPU seconds. `memory.peak` counts page cache, which a cgroup fills to its limit whenever it reads or writes more than that and reclaims before an OOM kill: `anon` is what a run can't give back.
- **Not applied:** `computeResource` and the rest of `allocationPolicy` (the slice is the budget; only its existing disks are read), `maxRetryCount` (no spot here), `logsPolicy`.
- **State** under `$DISKY_LOCAL_JOBS/<job_id>/`: `spec.json`, `job.json` (tenant, submit order, the translated runs, the disks' dirs, gcsfuse volumes, network), `status.json`, `supervisor.json` (`{pid, boot, at}`), `log` (every run's output), `exit`, `cancel` (a cancel's marker), `usage.tsv` / `usage.jsonl`, `gcs/<i>` and `gcsfuse-<i>.log`. Every read is from disk, so `status` / `logs` / `cancel` work from any process: `dt-cloud local-job status [JOB]` (with each run's usage), `local-job logs [-n N] JOB`, `local-job cancel JOB`.
- **Supervisor:** `submit` spawns `python -m disky_cloud.job_backend supervise ROOT ID`, by default as its own transient unit (`systemd-run --collect --unit=disky-job-<id> --slice=<slice> --property=KillMode=mixed --property=TimeoutStopSec=180`, so it outlives a submitter that is itself a systemd unit; `$DISKY_LOCAL_SPAWN=direct` for a detached process on a dev box). It waits its turn, sets the job up (dirs, network, metadata server, gcsfuse mounts), runs the job's containers in order, records the end and takes the setup down. Its TERM (`systemctl stop disky-job-<id>`: `KillMode=mixed` sends it to the supervisor alone) is a cancel: it stops the running container, which has 60 s to end, then tears down as after any end.
- **One job at a time per tenant** (the spec's `deployment` label): under a per-tenant `flock`, a job starts only when it is the tenant's oldest queued job and none of the tenant's is running; other tenants run beside it (all inside `scan.slice`'s budget).
- **Restarts:** a queued or running job whose supervisor is gone (its pid dead, a different boot id, or never started within `START_GRACE_S`) is `FAILED`, "supervisor lost", the next time anyone asks. A reboot doesn't resume jobs; the caller resubmits (a new id).
- **Cancel:** a queued job is `CANCELLED` at once; a running one's current container is stopped (`<engine> stop -t 60`) and its supervisor records `CANCELLED` and starts nothing more.

### Selection

`job_backend.resolve(region, project)`: `$DISKY_JOB_BACKEND` = `batch` (default) or `local`. Local reads `$DISKY_LOCAL_JOBS` (required), `$DISKY_LOCAL_WORK`, `$DISKY_LOCAL_ENGINE` (`docker` | `podman`, default `docker`), `$DISKY_LOCAL_SLICE` (default `scan.slice`), `$DISKY_LOCAL_SPAWN` (`systemd-run` | `direct`). A deployment sets them in its job env; the pilot box's would be `DISKY_JOB_BACKEND=local`.

### Callers

Through `JobBackend`:
- `append_runner.BatchRunner`, i.e. every `Runner.run_job`: the interval store's `run` (`interval_append`), the static-names runner (`static_runner`) and its merge helpers (`static_merge`), with the `StillRunning` / `wait` polling and transient-error retries unchanged. Their specs mount gcsfuse buckets, which `local` now mounts (above); none has run locally yet.
- `dt-cloud scan box submit` ("A scan on the box", below): a deployment's whole scan head as one local job.
- `vm_pack.submit` and `access_jobs.submit` (submit only, not waited on). `vm-pack`'s spec runs locally as is unless it names `secrets` (a non-GCS store's credentials).

Outside `JobBackend` (known gaps):
- `scan_tasks` (`scan-run task`): it clones its worker's spec from its own controller's Batch job (`$BATCH_JOB_UID`) and checks an existing worker against Batch's stored job; it only exists inside a Batch controller.
- Nextflow's `google-batch` executor (`scan_head`), on Batch; the Fray backend (`scan_backend_fray`), on a fray `Client` (`LocalClient` today, Iris later), not Batch. A scan on the box uses neither: its head runs Nextflow's local executor inside a local job of its own.
- `batch_events.submit` (a compaction submitted from Batch's own state-change events).
- The shell's `dt-cloud batch submit`, `job submit-listing` (the listing fan-out, `wait_jobs`), `job submit-reviewed`; `job status|logs|watch|metrics` and `batch-cancel` (`cancel_labelled`) read Batch only.
- The site's REST submits (`_lib/sweepDispatch.ts`, `_lib/cwBatch.ts`) and `BatchCron` bodies (Cloud Scheduler posts them).

### For review

- **Secrets.** Resolved (2026-11-27): through the job's own impersonated account ("Identity" above), not the host's.
- **gcsfuse volumes.** Resolved (2026-11-28): the box mounts gcsfuse itself (3.13.1, pinned in `bootstrap.sh`), per job, as the job's account ("Translation" above): specs stay unchanged, and the FUSE daemon's memory is in `scan.slice`.
- **Logs.** A local job's output is its `log` file (`dt-cloud local-job logs`), not Cloud Logging: `dt-cloud job logs` (Batch only) doesn't see it, and nothing ships it off the box. Options: the store (copy `log` beside the scan's records at the end), or Docker's `gcplogs` driver (the spec's "logs to Cloud Logging"), which ties the box to GCP.
- **Identity.** Resolved (2026-11-27): impersonation of the spec's `serviceAccount`; since 2026-11-28 through the job's own metadata server, which remints its tokens ("Identity" above), so hf's hours-long listing needs no org-policy change.
- **Restart semantics.** A lost job fails rather than resumes; the scan steps already resume from their outputs on a resubmit.

## Serving beside the indexes (step 4)

Built 2026-11-28 (`[cloud]`): the site answers a session from `vmd` or from today's indexes, by the session's pin. Off on every deployment until its config names a `vmd` (below); with it off, no response changes. Code: [`site/functions/_lib/vmServe.ts`] (config, pin, `vmd` client, fallback, caching), its hooks in `api/subtree.ts` and `api/diff.ts`, the cookie in `_middleware.ts`; the page's side in [`site/src/backend.ts`] and `BackendBadge.tsx`. `vmAdapter.ts` (specs/vm-mode.md §7) builds the requests and bodies.

### Config

| key | kind | what |
|---|---|---|
| `VMD_URL` | var | `vmd`'s base URL, through the box's tunnel: `https://vmd-pilot.oa.dev` |
| `VM_TENANT` | var | the deployment's tenant on it (its `x-disky-tenant`): `oa-r2`, `hf` |
| `VM_KEY` | secret | the tenant's HMAC key: Secret Manager's `vm-pilot-vmd-key-<tenant>`, which `vmd` reads as `VMD_KEY_<TENANT>` |
| `VM_SHARE` | var, optional | the share (0–1) of new browser sessions pinned `vm`; unset: none |

Any of the first three unset: VM mode is off. No response carries a `be` timing entry (so the page shows no badge), and a `?be=vm` is ignored with a note (`x-disky-be-note: VM mode is off on this deployment …`; the page logs it once to the console).

### The pin

- **Cookie** `disky_be` = `vm` | `idx`: `Path=/`, 30 days, `SameSite=Lax`, `Secure` on https. Not `HttpOnly`: the page reads it, and it grants nothing (any viewer may pick either backend).
- **Per request** (`pinOf`): `?be=vm|idx`, else the cookie, else `idx`.
- **Written by the middleware** (`pinCookie`): a `?be=` other than the cookie's re-pins, on any response. A page view (an HTML `GET`) with neither gets a pin, `vm` with probability `VM_SHARE`, else `idx`. An API request with neither (an agent's token, `curl`) is `idx` and assigned nothing, so a client without a cookie jar never flips between backends. With VM mode off, a page view clears a leftover cookie.
- **Links** (`src/backend.ts`): a `vm` pin rides in the page's own URL (`be=vm`, added at load before the router reads the URL), so the links the page builds from it keep it: a drill (use-prms keeps the parameters it doesn't own), the prod/dev toggle (`g d`), a copied or shared link (which then pins its opener `vm` too). An `idx` pin is the default and rides nowhere. A peer deployment's link drops `be` (`hosts.ts` `LOCAL_PARAMS`): its VM mode is its own tenant. The page also adds `be=vm` to each same-origin `/api/` request (as `ps` rides, `pathStoreParam.ts`), so the browser's copy of one backend's answer (`private, max-age=300`) is never read for the other's.

### What answers

Per request, after the gate, the scan checks and the restriction checks, so a `vm` answer is gated exactly as an `idx` one:

| request | a `vm` session's answer |
|---|---|
| `/api/subtree`: the map, a drill, `depth=`, `cl=` (classes) | `vmd` |
| `/api/diff`: `dm=max`, `summary=1`, `depth=`, `cl=`; `dm=delta` where `DIFF_DESCENT` is off (it reads as `max` there) | `vmd` (rows cut to `top` as the index reader's: `capDiffRows`) |
| `/api/diff` `dm=delta` under `DIFF_DESCENT = "1"` (r2.oa.dev's default diff; the index reader's answer is its descent's) | `vmd`'s Δ map (`cell.measure: delta`, specs/vm-mode.md §2.3), drawn as the descent's rows (its rounds and its stop at `top`: `deltaRows`) |
| a union or group root (r2.oa.dev's main map is the union of `primary` and `meta`) | each member as its own request: the primary's from `vmd` under the composite's one byte floor (`cell.floor_bytes`), a store without a tenant (`meta`) from the indexes |
| `q=` on either, in `vmd`'s language (substrings, anchored or not, `/` terms, AND / OR / NOT), the hex-run rule changing none of its matches | `vmd`, its match roots and lists in the index reader's fields (specs/vm-mode.md §4.2); what the index reader refuses outright (`rejectQuery`, `rejectScope`) is refused first, and what only its index can't answer (`term-too-common`, `too-broad`, `scan-not-indexed`) `vmd` answers whole |
| `q=` with a glob or regex, or a hex-affected literal under the hex-run rule | `idx` (specs/vm-mode.md §4.4) |
| `lens=`, `o=`, `by=` | `vmd`, with the live ledger's regions under the view (`vmRegions.ts`, specs/vm-mode.md §2.1) |
| a path-restricted link | `idx`: never sent to `vmd` (§4.3) |
| `/api/series`: a path's series, the store root's `split=roots`, a group root's members, a union root's primary; under `q=` (in `vmd`'s language, as the map's) or for `paths=` | `vmd` (`/v1/series`, specs/vm-mode.md §4.5; the body the index reader's, byte for byte: `vmSeries.test.ts`) |
| `/api/series` with `cl=`, alone or over `paths=` (a filter's: its match roots, never its query, as the index reader sums them) | `vmd`, its objects as the index reader counts them in the scope (`cl_objects`, specs/vm-mode.md §4.5) |
| `/api/series` with `lens=` or `o=` (`me` resolved first; `by=` isn't read, as the index reader's series doesn't), alone, with `cl=`, over `paths=`, a pool's under `q=` | `vmd`, with the live ledger's regions (`vmRegions.ts`; the request's folder's, a filter's match roots' at the root), as the index reader folds the ledger into every scan's point (specs/vm-mode.md §4.5) |
| `/api/series` with `cl=` or `lens=` under a `q=` with no `paths=` (which the index reader refuses) | `idx`: a filter's class scope or lens with no match roots |
| `/api/name-summary` | `vmd` (the literal's `/v1/series` at the root by bucket; the static index's totals, `plan: "vm-pass"`), except a hex-affected literal under the hex-run rule or a dir-only scan: `idx` |

A `vm` subtree's nodes carry `mtime` and `last_read` (pack format 2), `owners` and `class_bytes` (and under a class scope its objects as the index reader counts them) as the index reader's do (specs/vm-mode.md §7.2), and `provenance`, which the Worker hydrates from each node's top owner and the scan's attribution: the tree, written, read and owner colors draw as on `idx`, and its answer carries no note (an owner pool's nodes can name another top owner than `idx`'s where the ledger moves bytes: specs/vm-mode.md §7.2). A `vm` map or diff body is `vmAdapter`'s (`tier: "vm"`, `index: "vm:<gen>/<manifest>"`) plus `vm: {tenant, pins, ms}`; a `vm` series body is exactly the index reader's (its points from `vmd`'s sums, the tier-less scans' `meta.json` points filled in by the Worker as before).

**A series** (`/api/series`) asks `vmd` for every scan the index reader would answer (`pathScans`), and falls back unless the pack holds them all: one newer than the pack is caught by the status (as a map's), one the pack never held (a scan in D1's `index_schema` older than the interval store's generation) by `vmd`'s `400` (`no scan <id>`), named in the note.

**Fallback.** A `vm` session's request goes to the indexes, saying why, when `vmd`: is unreachable or its status unsigned (the reason cached per isolate for 10 s, so a down box costs one 3 s timeout per isolate per window, not one per request); has no pack for the tenant, or is loading its first one; holds no scan as new as the request's (which also asks `vmd` for the tenant's pack sync: below); answers anything but `200` (a `400` for a class its pack doesn't hold, a `503` mid-swap, a `504` past the 6 s deadline; the fetch itself is given up at 8 s); or signs its answer with another key; or predates what it was asked (a box not yet rebuilt, which ignores a field it doesn't know): a view or a scoped diff whose answer has no `timing.brk_ms` (breakdowns and owner regions), a name filter's view or diff whose answer has no `q_rebased` (drawn inside its match roots from the folder's depth, not the roots': specs/vm-mode.md §2.2), a filtered series whose answer echoes no `q` / `paths`, a class-scoped series with no `cl_objects`, an owner-scoped series whose answer echoes no `owners` (`VMD_NO_BREAKDOWN`, `VMD_NO_REBASE`, `VMD_NO_FILTER`, `VMD_NO_CLASS_SERIES`, `VMD_NO_OWNER_SERIES`, beside the exact share's `VMD_NO_SHARE`; each on its own, since a box may know one field and not another). A `409 pins` (a new pack swapped in since the status was read) is asked once more at the pins `vmd` names. Never a partial answer: `vmd` answers whole or not at all.

**A stale pack asks for a pack sync.** When the status shows the tenant's pack holds no scan as new as the request's (a scan's `vm-pack` step has published, or is about to publish, a newer pack), the Worker also sends `vmd` a signed `POST /v1/sync {"scan": <the newest asked>}` for the tenant (`vmSync` in `vmServe.ts`): fire and forget (the route's `waitUntil`, else an unawaited fetch), every failure swallowed, at most once a minute per tenant per isolate (`VMD.syncEveryMs`). No other fallback reason sends one. `vmd` records it as `/var/lib/disky-vmd/sync/<tenant>`, at most one a minute per tenant (`SYNC_EVERY_S`; later ones answer `202` with `triggered: false`), and `disky-pack-sync.path` starts a pack sync pass that pulls only the tenants that asked (below). While stale requests keep coming, a published pack is pulled within about a minute (their pokes at most a minute apart, the pass ~5 s a tenant), then served once `vmd`'s 5 s watcher has mapped and prefaulted it and the Worker's 30 s status cache has turned over: about 1–2 minutes, not up to the timer's 10. The timer stays the fallback, and pulls every tenant. Before a pack is published (a scan visible to the site while its `vm-pack` step or job still runs), a `vm` session's traffic costs at most one such pass a minute for that tenant, each a no-op pull (`state: current`).

### What a response says

- `Server-Timing: be;desc="vm"` / `"idx"` / `"idx-fallback"` (a `vm` session answered by the indexes), on every `/api/subtree`, `/api/diff`, `/api/series` and `/api/name-summary` response while VM mode is on. A union or group root says its members' composite: any fallback makes it `idx-fallback`, else any `vm` part makes it `vm`; a store with no tenant is `idx` and named in the note, not a fallback.
- `x-disky-be-note`: why it fell back, or what a `vm` answer leaves out (ASCII, at most 300 characters).
- Timing entries on a `vm` answer: `vm-status` (the status read: ~0 when cached), `vmd` (the round trip), `vmd-pass` / `vmd-total` (`vmd`'s own timing), `vmd-bytes` (its reply's bytes on the wire, gzipped or not, as `dur`: the reply's `x-disky-bytes`, which `vmd` sets on every reply, else its `content-length`, which the tunnel drops from the large replies it re-chunks; absent when it has neither), beside the usual `auth`, `pre`, `match`, `total`.
- **The badge** (`BackendBadge`, in the top bar beside the avatar): `vm` (blue), `idx` (grey) or `idx*` (red: a fallback), for the newest map or diff answer; its tooltip names the session's pin, each request kind's latest backend with its note, and a link re-pinning the session to the other backend. No badge until an answer names a backend, so none with VM mode off.

### Caching

A `vm` answer is kept (colo + KV, as any answer) under the index reader's key for the same request plus `&be=vm&vv=<VM_RESPONSE_V>&vp=<gen>/<manifest>` (`vmKey`): an `idx` session never computes that key, so it never reads a `vm` answer, and a new pack's pins never hit an old pack's entry. An answer is stored under the pins it came back with. No index reader's body or key changed, so neither `CACHE_V` nor the static filter's `RESPONSE_V` moved; `VM_RESPONSE_V` (5 since `/api/series` from `vmd`, 6 since the Δ map's) versions the `vm` bodies alone. A Δ map's key is the descent's (it carries `&dm=d<DESCENT_V>`), so it never meets a plain diff's.

### Tests

`functions/_lib/vmServe.test.ts` (the pin, the cookie, the share, the stamps and composites, which kinds go to `vmd`; the client against a fake `vmd`: status caching, a down box, a newer scan and the pack sync it asks for (once a window, through `waitUntil` or not; no other reason asking), the `409` retry, unsigned replies, a member read's floor, a series' request and an answer naming other scans; the diff body, and a Δ map's: its rows, its stop at `top`, its floor; which series go to `vmd`), `functions/api/vmServing.test.ts` (the routes over two fixture scans and a fake `vmd`, `_lib/testVmd.ts`: a `vm` session's map and diff from `vmd`, an `idx` session never served a `vm` entry from the shared cache, a fallback with its reason (a stale pack's also asking for a pack sync in the background), VM mode off, a union root's composite; over the interval store's `g2` with `DIFF_DESCENT` on, a `dm=delta` diff and its first paint asking `vmd`'s Δ map, `dm=max` and a walk-answered `dm=delta` its plain rule; a `vm` series' body equal to the index reader's byte for byte over a path, a dir gone at the second scan, an object, an absent path, the root and its `split=roots`, kept under the pins, falling back for a lens under a name filter with no match roots, a `vmd` that predates owner-scoped series, a pack lacking a scan and a down box), `functions/_lib/vmAdapter.test.ts` (`seriesPoints`, the delta request and threshold), `functions/_lib/vmDelta.test.ts` (parity with the descent, below), `bench/full-scan/tests/series.rs` (`/v1/series` end to end: a pack whole, at 4 logical shards and cut into physical shard packs at every row, against the sums over the store's objects), `bench/full-scan/tests/sync.rs` (`/v1/sync`: signed as every tenant route, the tenant's file, its one-a-minute window per tenant, a `vmd` without `-s`), `src/backend.test.ts` (the page's pin, the URL and `/api/` carrying, the badge's state).

**Name filter parity** (`vmFilter.test.ts`): `vmd`'s answers to 306 filtered views and diffs on the interval-store fixtures `g2` and `g7` (18 queries: plain, anchored, `/` terms, AND, OR, NOT, negatives alone; folders down to depth 2; shares 2^-8 and 2^-12; 23 of the views a union member's floor twin) are pinned in `fixtures/vm-filter/answers.json` by `bench/full-scan/tests/filter.rs` (which holds `vmd` to them over one pack, 3 logical and 3 physical shards, and its roots and excluded paths to a brute force over the store's objects). Through the adapter, against the index reader's bodies on an indexed-only deployment whose static name index is a brute force over the same store: the match fields (`q`, `matches`, `matched`, `matchCount`, `matchesCapped`, `excluded`, no `partial` / `approximate`), `threshold`, `truncated`, the tree's root and a diff's totals are equal in every case, and so is every node both draw. The trees differ only where the index reader's filter view draws by rules of its own, each difference classified and counted (specs/vm-mode.md §7.2): roots it leaves undivided, its tile budget's folds, roots whose kind it didn't look up, and the `(other)`s it doesn't draw. Inside a match root both attenuate from the root's depth (since 2026-11-30, specs/vm-mode.md §2.2): the nodes the index reader draws there at a level only that rule clears are drawn by `vmd` too, node for node, and counted (`rebased`); until then they were an excused difference, and `vmd` drew a deep root as a leaf. A view of the folder is also asked as a union member reads it (its floor twin: `floor_bytes`, the index reader's `threshold`). `bench/full-scan/tests/filter.rs` `deep_match_root_rebases` holds the rule on a root five levels down under every cell form, a diff and a capped view, over every layout and merged across HTTP.

**Owner scope and breakdown parity** (`vmOwners.test.ts`): `vmd`'s answers on `g2` and `g11`, each under a ledger in D1 (lenses, pools, class scopes, a pool with a class scope, owner-scoped diffs, class-scoped and owner-scoped series, a path's and a filter's match roots'), pinned in `fixtures/vm-owners/answers.json` by `bench/full-scan/tests/owners.rs` (which holds them to a brute force over the store's objects with the same regions). The regions `vmd` was asked are the Worker's fold's (`vmRegions.ts`), every class-scoped series point (and through `/api/series`, every body) and owner-scoped diff total is the index reader's, every owner-scoped series point through `/api/series` too but where the index reader's own rule or error says otherwise (specs/vm-mode.md §4.5), and each node's bytes, objects, `owners`, `class_bytes` and the `provenance` hydrated over them are, but where the index reader scales the scan's attribution under the ledger or the fixtures hold a quirk, each classified and counted (specs/vm-mode.md §7.2).

**Δ map parity** (`vmDelta.test.ts`): on the interval-store fixtures the descent is tested on (`g2`, `g5`, `g7`), every date pair and folder down to depth 2, at canvases whose cell is an exact power of 2 of the view, the adapter's body over `vmd`'s answer equals the descent's (`noHandOff`) row for row: rows (order included), totals, `expansions`, `truncated`, `expansions_skipped`, `threshold`, at `top` 500 and 3 (where the descent stops early). `vmd`'s own answers at shares 2^-2 and 2^-8, with and without the first paint's one level, are pinned in `fixtures/vm-delta/answers.json` by `bench/full-scan/tests/delta.rs` (which holds `vmd` to them over one pack, 3 logical shards and 3 physical shard packs, and to a merge of every node's exact sums); the test's reference of the rule (`testVmd.ts` `deltaAnswer`) draws exactly those, and at 2^-12 stands in for `vmd`. At a union root's one fixed floor (`floor_bytes` to `vmd`, `threshold` to the descent: r2's root) the bodies are equal too. A descent that hands off is answered by the as-of walk at the same floor, which opens directories the Δ map leaves as leaves (changed by less than their children's level): the rows only the index reader draws in `vm-bench`'s Δ diffs (specs/vm-mode.md §2.3, "The descent hands off"); the test hands 14 fixture diffs off and checks each such row's parent.

### Turning it on: r2's dev stack (dev.r2.oa.dev)

The `vmd` key is the tenant's: `oa-r2`'s is Secret Manager's `vm-pilot-vmd-key-oa-r2` (project `oa-internal-450019`). The secret goes first: a Pages secret reaches the next deployment, and the vars' commit is that deployment.

1. The secret, on the Pages project's **preview** environment only (the dev stack), piped so the value is never printed or written to disk (in `wt/r2`, with its Cloudflare token):

   ```bash
   gcloud secrets versions access latest --secret vm-pilot-vmd-key-oa-r2 --project oa-internal-450019 \
     | wrangler pages secret put VM_KEY --project-name oa-r2-usage --env preview
   ```
2. The vars, in `site/wrangler.toml`'s `[env.preview.vars]` on `r2` (a `[r2]` commit; `VM_SHARE` stays unset, so only `?be=vm` pins a session `vm`):

   ```toml
   VMD_URL = "https://vmd-pilot.oa.dev"
   VM_TENANT = "oa-r2"
   ```
3. Merge `cloud` into `r2` and push `r2`: CI, then the dev deploy. Prod is unchanged (no `[vars]` entry, no production secret).
4. Check, signed in on dev:
   - `https://dev.r2.oa.dev/` (a new session): badge `idx`; DevTools' Server-Timing on `/api/subtree`: `be;desc="idx"`.
   - `https://dev.r2.oa.dev/?be=vm`: the URL keeps `be=vm`, badge `vm`; `/api/subtree?…&be=vm` carries `be;desc="vm"`, `vm-status`, `vmd`, `vmd-total`, and its note names `meta` (no tenant). Drill into a bucket: still `vm`, `tier: "vm"` in the body.
   - On that `vm` session: the over-time chart (`/api/series`, the root's `split=roots` and a drilled bucket's) shows `vm` in the badge's tooltip, with `vmd-total` in its Server-Timing (or `idx*` naming a scan `vmd`'s pack lacks: `scan … is newer than vmd's pack`, `vmd 400: bad-request: no scan …`); a diff `vm`, both the default (`dm=delta`, under `DIFF_DESCENT`: `/api/diff` asks `vmd` `cell.measure: "delta"`, its body has `tier: "vm"` and the descent's fields, `expansions_skipped` when `top` stopped it) and `&dm=max`; a `q=` search `vm` (a regex, `qs=regex`, `idx*`).
   - `https://dev.r2.oa.dev/?be=idx`: re-pinned, badge `idx`.
   - With the box down (or `VMD_URL` pointed elsewhere), a `vm` session's map answers `idx*` with `vmd unreachable: …` in the tip.

hf likewise (tenant `hf`, secret `vm-pilot-vmd-key-hf`, project `oa-hf-usage`, dev.hf.oa.dev): its pack holds classes 1, 5 and 6, and a `cl=` scope reaches `vmd` with hf's own ids. Prod, for either, later: the same two vars in `[vars]` and `wrangler pages secret put VM_KEY --project-name <project>` without `--env`; `VM_SHARE` only after a bake.

Not built (open): `VM_SHARE` as an `/admin` setting (a D1 row the middleware reads) rather than a var; the status object copied to the store (step 4's first form; the Worker reads `/v1/status` itself, cached per isolate).

**Owner-scoped series and objects in a directory's row (2026-11-29) on the box:** two independent rebuilds, either order, no pack format change. The owner-scoped series need the box's `vmd` rebuilt (`bootstrap.sh` from a checkout with them); until then the Worker finds no `owners` echo and answers those series from the indexes (`VMD_NO_OWNER_SERIES`), nothing else affected. The objects a store keeps only in a directory's row (folder placeholders, an object whose key is also a folder's prefix: specs/vm-mode.md §6.1) need each tenant's pack rebuilt by the new `fsb` (`dt-cloud vm-pack build -o STORE -F`, or the next scan's `vm-pack` step from an image with it), which the pack sync pulls as any new pack; an older `vmd` reads such a pack as is (they are ordinary object versions) and a new `vmd` an older pack (without them, as before). `VM_RESPONSE_V` 12 keys the `vm` bodies anew, so no cached `vm` answer from an older pack's rule is served after the site deploys.

**The rebased cell rule under a name filter (2026-11-30) on the box:** `vmd` rebuilt (`bootstrap.sh` from a checkout with it), no pack change. Until then its filtered views and diffs carry no `q_rebased`, and the Worker answers them from the indexes (`VMD_NO_REBASE`), nothing else affected. `VM_RESPONSE_V` 14 keys the `vm` bodies anew, so no filtered answer drawn by the old rule is served after the site deploys.

**Pack sync on demand (2026-11-30) on the box:** `vmd` rebuilt (`bootstrap.sh` from a checkout with it: the new `vmd` with `-s`, `vmd.service`'s `StateDirectory`, `disky-pack-sync.path` installed and started, `pack-sync`'s per-tenant passes), no pack change. Until then the Worker's `POST /v1/sync` gets a `404` (an old `vmd`'s `not-found`), which it ignores: nothing changes, and a new pack waits for the 10-minute timer as before. Either order: the site first (its pokes `404` until the rebuild), or the box first (nothing pokes it until the site deploys; the timer as before).

**Pack format 2 (the ages) on the box:** a format-2 pack needs a format-2 `vmd`, and each refuses the other, so the order is: the box rebuilt from a checkout with format 2 (`bootstrap.sh`: `vmd` + `fsb` from its `bench/full-scan` tree; restarted, it refuses the held format-1 packs, each tenant `error` and the site falling back to `idx`), then each tenant's pack rebuilt (`dt-cloud vm-pack build -o STORE -F`, or its next scan's `vm-pack` step from an image with the new `fsb`), which the next pack sync pulls (it asks `fsb pack-format` and pulls only a pack of that format; until then it says `pack format 1, this host's vmd reads 2`). Rebuilding the packs first is also safe: the old `vmd`'s pack sync then refuses them (`pack format 2, this host's vmd reads 1`) and it keeps serving its format-1 packs, without ages, until the box is rebuilt.
## A scan on the box (Order step 1)

Built 2026-11-28 (`[cloud]`); first run the same day ("First run", below): [`cloud/src/disky_cloud/scan_box.py`] (`dt-cloud scan box submit|report`), on the local backend's gcsfuse volumes, existing disks, per-job metadata server and usage sampling ("`Local`" above); `bootstrap.sh` installs gcsfuse.

### The gap, and the way through it

A deployment's scan is a Nextflow head whose tasks go to Batch through nf-google, past `JobBackend`. Two ways onto the box:
- **(a) the head on the box, under Nextflow's local executor: chosen.** The head is one local job (the deployment's pinned image, `dt-cloud scan head` over its own profile rewritten for the box), and every task is a process of the local executor inside that container. The whole scan is then in `scan.slice`, every process authenticates through the job's metadata server, and nothing gets a Docker socket: Nextflow's Docker integration run from a container would need the host's socket, root on the box and, through its metadata server, every tenant's account; run on the host instead, it would need a JVM and Nextflow there and a per-task token mechanism of its own. Tasks run one at a time (`queue_size: 1`), so the head container's cgroup samples while a task runs are that task's (plus the head's constant share), beside the trace's own per-task peak RSS.
- **(b) the head on Batch, its tasks on the box: worse.** nf-google posts each task as a Batch job itself; routing them to the box needs an executor of our own, and the head stays a billed Batch VM watching the box.

### What `submit` does

`dt-cloud scan box submit -a ACCOUNT -i IMAGE PROFILE` (PROFILE: the deployment's profile's path in the image):
1. Pulls IMAGE as ACCOUNT (a minted token for the registry helper) and reads PROFILE from it (`docker run --network none --entrypoint cat`): the profile the deployment's scheduler runs, byte for byte.
2. Rewrites it for the box (`box_profile`): the local executor; `work` = `/mnt/disks/nf` (an existing disk, below); `queue_size` 1 (`-q`); machines reduced to their `time` (the local executor refuses a task asking for more memory than the host has: r2's `static` asks 30 GB); sources' machines dropped, `procs` / `threads` at most the box's CPUs; every `options.<step>.mem` and `$DUCKDB_MEM` at most the DuckDB cap, every `threads` and `$DUCKDB_THREADS` at most the CPUs; `$DT_MEM` the steps' share of the budget (what `{mem}` sizes from); `$DT_DATA_MOUNT=/mnt/disks`; `$GCP_PROJECT` the executor's project (the steps' `secrets exec`); `$DT_LIVENESS_PID` empty (each step logs its own liveness line, as a Batch task does). `-x ENV` drops a secret binding the account can't read; `-S STEP` leaves a step out. Refused: a data store that isn't `gs://`, and a step left on that submits Batch jobs (`options.static-names.profile` / `compact_cmd`, `options.interval-store.profile`, `options.vm-pack.batch`, `access-jobs`): the box's job accounts have no Batch.
3. The budget: `-B` (default `scan.slice`'s `memory.max`, 8 GiB) less 1.5 GiB for the head (Nextflow's JVM at `-Xmx768m`, the head's Python, the bucket's gcsfuse) is `$DT_MEM` (6.5 GiB); 60 % of that is the DuckDB cap (3 GB; `-m` overrides).
4. Writes the box profile and `box.json` (the budgets) to the head's disk (`/var/lib/disky/work/_disks/<tenant>-nf/profiles/<job>.{yml,box.json}`) and submits the head (`head_spec`) as local job `<tenant>-box-<YYYYMMDD-HHMMSS>`: entrypoint `dt-cloud scan head /mnt/disks/nf/profiles/<job>.yml`; the data bucket as a gcsfuse volume at `/mnt/disks/<bucket>` (nf-google's mount point and options); the existing disk `<tenant>-nf` at `/mnt/disks/nf` (Nextflow's launch and work dir: its `-resume` cache and the run's reports stay on the box); the head's own secrets (the D1 token, the Slack bot) when its profile records the run; `$DT_RUN_ID` = the job id, `$DT_TRIGGER=manual`, `$DT_TRIGGER_BY` (`-b`), `$DT_RUN_MACHINE` (`-l`, default `vm-pilot`: not a priced type, the box's cost is fixed), `$DT_RUN_REGION` (`-r`); 6 h limit. `-s SCAN -g GEN` resumes a box scan (its Nextflow session, from the disk's cache). `-n` prints the box profile, the spec and the DAG, and writes nothing. `-c` submits the same job (`<tenant>-box-check-<…>`: its mounts, identity and secrets) running a check instead of the head (`CHECK`): the data bucket's mount listed, a plain google-auth client (no `disky_cloud`) authenticated through the job's metadata server, one of the profile's secrets read by `secrets exec`, and `scan head -n` over the box profile in the image's own code (it renders `scan.nf` and the params into the launch dir, runs and records nothing); its log ends `BOX-CHECK {…}`.

Kept from Batch: the run record and every step's phases on /scans, the alerts and the run thread (`nominal`), every data-store output at its key (through the gcsfuse mount: `listing/<scan>/`, the index, the snapshots, `access/`), the interval store's and the static name index's one-machine appends (each appends every scan after its generation's newest: scan-id order), the R2 publish, `index-sync`, the digest, `vm-pack`. Not kept: Nextflow's reports go to the box's disk (`runs/<scan>/` there), not `<work>/runs/<scan>/` on GCS (the scan-runs profile's `nf-dag` output isn't measured); the run has no Batch jobs, so `finish` prices nothing; the base config's 30 s poll leaves up to 30 s between tasks.

What r2's VM account can't do (its grants in r2's `infra/gcp/__main__.py`): read `oa-r2-cf-pages-token`, the digest's Pages token (so `-x CF_PAGES_TOKEN`, else the digest's `secrets exec` fails; without it the plot's `wrangler pages deploy` runs on the D1 token and likely fails, and the digest step with it: a soft step, which the next Batch scan converges, unless r2 grants that secret), and anything of Batch (`gcp-cost`'s compute half, `run-cost`: `-S` both, or they fail softly).

### Measuring a run

`dt-cloud scan box report JOB`: per traced task, its wall time and peak RSS (Nextflow's trace) and the maxima of the head container's cgroup samples while it ran (`anon`, `current`, the slice's `current`); then the container run's `memory.peak`, max `anon`, OOM kills and CPU seconds. Written beside the run's trace (`runs/<scan>/usage.{json,tsv}` on the head's disk). `dt-cloud local-job status JOB` prints the run's summary.

Expected, from r2's Batch traces (2026-11-28T0716, T0838; Batch's own machines):

| task | wall | peak RSS | at the box's budget (8 GiB slice, DuckDB ≤ 3 GB) |
|---|---|---|---|
| `list_source (r2://marin-na)` | 7m17s–7m24s | 3.1 GB | fits (4 procs × 4 threads on 4 vCPUs) |
| the other three sources | 14–24 s | 0.35–1.4 GB | fits |
| `pre` (`access-r2`, DuckDB 2 GB) | 1m30s | 2.6 GB | fits |
| `index` (path-index, DuckDB 12 GB) | 51–54 s | 3.6 GB | fits at 3 GB, slower |
| `index_rows`, `publish_r2` | 13–18 s | ≤ 0.46 GB | fits |
| `interval_store` (DuckDB 12 GB) | 2m05s–2m10s | 2.8 GB (PSS 2.6 GiB, DuckDB 1.3 GiB) | fits |
| `static_names` (DuckDB 12 GB) | 9m–14m28s | 6.3–12.6 GB | **at risk**: the append's catalog refold reached 12.1 GiB RSS; at 3 GB DuckDB must spill, and any part not bounded by `-M` is an OOM kill in the slice. It also mirrors the 14.1 GiB generation to `/tmp` (the container's layer on the data disk) |
| `post` (digest, warm-up, probe, retire, age store, `vm-pack`, …) | 13m24s–13m57s | 2.5–2.7 GB | fits (22–25 % CPU: mostly waiting) |

One at a time that's ~45–75 min, plus the first image pull. Every task shares the slice with the head's ~1–1.5 GiB and gcsfuse; `memory.peak` will read near 8 GiB for any task moving more bytes than that through the page cache (the listings, the 14 GiB mirror), so `anon` and the trace's RSS are the numbers to read.

### Running it

On the box (root; `/etc/disky/job.env`), with the deployment's scheduled scans and canaries held for the run:

```bash
box() { sudo bash -c "set -a; . /etc/disky/job.env; set +a; $*"; }
ARGS="-a oa-r2-usage-vm@oa-internal-450019.iam.gserviceaccount.com -i <r2 scan image, by digest> -x CF_PAGES_TOKEN -S gcp-cost -S run-cost"
box dt-cloud scan box submit -c $ARGS /app/job/profiles/r2.yml      # first: the setup's check (no scan); its log ends BOX-CHECK {…}
box dt-cloud scan box submit $ARGS -b <who> -r us-east1 /app/job/profiles/r2.yml
box dt-cloud local-job status <job>; box dt-cloud local-job logs -n 60 <job>
box dt-cloud scan box report <job>                                    # after it ends
```

Abort: `dt-cloud local-job cancel <job>` (or `systemctl stop disky-job-<job>`): the head gets its TERM, has 60 s to finish its run record, and the job's mount, network and metadata server go with it.

### First run (2026-11-28, r2)

`oa-r2-box-20261128-173531`: scan 2026-11-28T1735 on r2's image `scan@sha256:8a681ca0…` (r2 b25aa7fb7), `-x CF_PAGES_TOKEN -S gcp-cost -S run-cost`, recorded on /scans as manual. **Succeeded** in 65.6 min, with no OOM kill: `memory.peak` 7.73 GiB (the page cache, as expected), max `anon` 5.57 GiB, 4,842 CPU s.

| task | wall | trace peak RSS | max anon | Batch (expected, above) |
|---|---|---|---|---|
| `list_source (r2://marin-na)` | 532 s | 3.2 GB | 2.89 GiB | 7m17s–7m24s |
| the other three sources | 7–21 s | 0.39–1.4 GB | ≤ 1.38 GiB | 14–24 s |
| `pre` | 69 s | 2.6 GB | 2.66 GiB | 1m30s |
| `index` | 103 s | 3.5 GB | 3.6 GiB | 51–54 s |
| `index_rows`, `publish_r2` | 10–13 s | ≤ 0.49 GB | ≤ 0.77 GiB | 13–18 s |
| `static_names` | 1,023 s | 5.8 GB | 5.57 GiB | 9m–14m28s |
| `interval_store` | 262 s | 1.4 GB | 1.59 GiB | 2m05s–2m10s |
| `post` | 1,795 s | 3.3 GB | 3.16 GiB | 13m24s–13m57s |

`static_names`, the one at risk, fit at the 3 GB DuckDB cap (its slice reached 8.00 GiB with the page cache; anon stayed at 5.57). `post` is the slow one: `age-store` 642 s and `warm-cache` 944 s; the rest of it ≤ 98 s each. The digest failed softly, as expected without the Pages token (its plot's `wrangler pages deploy`); the site-run digest (specs/slack-in-workers.md) stores the plot in D1 and needs no token. `vm-pack` published the pack `vmd` pulls.

What it took to get there, all `[cloud]` the same day:
- The job's metadata server answers the host's own addresses (`local_addresses`): the host's gcsfuse mounts reached it from the VM's primary address, refused at first.
- The bootstrap rebuilds the box's `dt-cloud` venv when its packages differ from the checkout (`--reinstall-package`: uv caches a non-editable path package's wheel by its `pyproject.toml`).
- The head gets its profile's `env:` (`head_spec`), as a Batch head does: without it the run record failed (no Cloudflare account), the steps' phase records created the run with no start, and every `nominal` report on r2 failed until that row was closed (r2's D1, by hand) and `record` gave a run's first write a start.

Serving after the day's fixes (dev.hf.oa.dev, cold `?be=vm` maps, 2026-11-28/29): `vm-status` 0 ms after an isolate's first request (the colo's shared status; 370–400 ms before), and `vmd`'s round trip less its own time 79–234 ms (median ~129; 175–495 ms before `vmd` gzipped its replies). r2's `vm-bench`: the full views' round trip ~261 ms (316–418 before gzip), tiny answers at the tunnel's ~85 ms floor; totals and every named node agree with the index reader. `vmd` draws at most 4,096 named nodes (`cell.max_nodes`): a fixed cutoff can land on a size cliff (r2's `datakit` at 2048×3200: 18,346 nodes against the index reader's 686).

The tunnel's transport (r2's A/B on dev.r2, 2026-11-29: 40 cold views each, the Worker → `vmd` overhead, i.e. the round trip less `vmd`'s own time). On QUIC, the default, a reply after an idle gap paid a congestion-window restart, extra ~70 ms round trips. On TCP with no slow start after idle, the median fell 273 → 177 ms; by reply size, under 2 KB 215 → 83 ms, 2–60 KB 260 → 102, 60–150 KB 296 → 167, over 150 KB 477 → 327. Large replies after 8 s idle are still bimodal (115–139 or 281–385 ms). The floor is the path: the tunnel's connections register at Cloudflare's Seattle colos (sea01, sea08, sea10), so an east-coast Worker's request crosses the continent before reaching the box in us-west1.

Still open:
- **A box run's reconcile.** `scan-run reconcile` looks a run's job up on Batch; a box run records none, so one whose head dies without its exit record stays `running` on /scans (`no Batch job recorded; left running`). It needs the local backend's job state (`local-job status`) as a lookup.
- **`post`'s `warm-cache`** (944 s against Batch's ~90) was the box's Cloud NAT running out of ports (145 `DROPPED` allocations to the site's Cloudflare addresses over the phase); fixed by dynamic port allocation (1,024–16,384 per VM, TIME_WAIT 30 s), to be confirmed by the next box scan. `age-store` (642 s) is within Batch's 404–722.
- **A compaction on the box.** A scan whose static-names (or interval-store) append is due a carry runs that compaction in its step: r2's 2026-11-29 canary compacted `2026-10-15r2b.c003` → `c004` in 3,250 s at 24.4 GiB RSS and 37 GiB of work disk, three times `scan.slice`'s 8 GiB. A box scan reaching one would be OOM-killed: it needs the compaction skipped (`compact none` for box runs, the next Batch scan doing it) or sent to Batch, before box scans run on a schedule.
- **Paths that are both an object and a folder** (`a/b` beside `a/b/c`): in the synthetic fixtures the store has no object row for the object, only the folder's rollup, so `vmd` (which sums object rows) draws each folder above it short. r2's and hf's real data agree with the index reader everywhere (no such paths, or the store keeps both); a store that has them would show it.
- Nextflow's reports stay on the box's disk (`/mnt/disks/nf/runs/<scan>/`), not GCS.

## Runbook (the box's infra)

Built 2026-11-27 (`[cloud]`), not applied. Everything is shared infra owned by the root session.

### Where it lives

| what | where |
|---|---|
| The box as a component: account + grants, its own VPC (no ingress but IAP SSH), Cloud NAT, data disk, instance | [`infra/gcp/vm_box.py`] (`VmBox`) |
| The `shared` GCP stack: project `disky-shared-gcp`, stack `shared`, config `vmPilot` | [`infra/gcp/shared/`] |
| The `shared` Cloudflare stack: project `disky-shared-cf`, stack `shared`, the tunnel, its route, `vmd-pilot.oa.dev` | [`infra/cf/shared/`] |
| The startup script, the units, `with-secrets`, `pack-sync`, `vmd-status`, the Ops Agent config | [`deploy/vm-pilot/`] |
| The pack sync's pull | `dt-cloud vm-pack pull` ([`cloud/src/disky_cloud/vm_pack.py`]) |
| Tests (Pulumi mocks, from the committed `Pulumi.shared.yaml`s; in CI's infra job) | `infra/tests/test_vm_pilot_stack.py` |

Why there: a `shared` stack per provider, each its own Pulumi project in its own directory. `infra/gcp/` and `infra/cf/` on a deployment branch hold that deployment's `Pulumi.yaml` and `__main__.py`; a shared stack there would collide with each of them on the next merge of `cloud`. State is in `gs://oa-pulumi` beside the deployments' stacks (keyed by project/stack, so no collision), with the same KMS secrets provider (`ops/pulumi`). `infra/cf/r2-access/` is the precedent for a project of its own under a provider directory.

### What it makes

- **GCP** (23 resources; applied 2026-11-28 04:31Z in us-west1-b, moved to us-east1-b 2026-12-01): the account `disky-vm-pilot@oa-internal-450019.iam.gserviceaccount.com` with `logging.logWriter` and `monitoring.metricWriter` (the Ops Agent's host metrics; without it the agent's self-metrics fail every few seconds), `secretAccessor` on its own three containers (below), and `iam.serviceAccountTokenCreator` on exactly each tenant's narrow VM account, owned by its own deployment's stack (Ryan, 2026-11-27: never the full job account): `oa-r2-usage-vm@oa-internal-450019.iam.gserviceaccount.com` (a scan's runtime secrets, no Pages edit or search token) and `hf-usage-vm@oa-internal-450019.iam.gserviceaccount.com` (a read-only R2 key for the pack pull only): nothing else. Everything the box does for a tenant (its jobs, its images, its pack sync's store credentials) it does as that tenant's job account, which already holds its deployment's secrets, data bucket and images; no grant is needed for the box as itself (the pack sync's R2 reads use the tenant's R2 keys, read as its job account). The VPC `disky-vm-pilot` (subnet 10.64.1.0/24 in us-east1, Private Google Access) with one firewall rule, IAP's 35.235.240.0/20 to TCP 22, so the default network's `0.0.0.0/0` rules never apply; a Cloud NAT for egress (no external address). The instance `disky-vm-pilot` (e2-standard-4, us-east1-b, Debian 12, 20 GB pd-balanced boot disk, shielded, OS Login) and its 50 GB pd-balanced data disk `disky-vm-pilot-data`. Labels: `app=disky`, `deployment=shared` (the provider's defaults) and `component=vm-pilot` on the instance, both disks and the secrets; networks, firewall rules, routers, NAT and IAM members take no labels in GCP.
- **Cloudflare** (3 resources): the remotely managed tunnel `disky-vm-pilot`; its config, one route `vmd-pilot.oa.dev` → `http://localhost:7340` and a 404 for anything else; a proxied CNAME `vmd-pilot.oa.dev` → `<tunnel id>.cfargotunnel.com`. No page links to the hostname; `vmd` answers `/healthz` unsigned and every `/v1/*` only under a tenant's HMAC.
- **Cost:** ~$98/month for the e2-standard-4 (on demand, us-east1), ~$7 for 70 GB of pd-balanced, ~$1 for the NAT plus $0.045/GB through it (packs, the Hub, R2; Google APIs bypass it). The tunnel is free.

### The box (`bootstrap.sh`, at every boot)

From the instance's non-secret metadata (`disky-repo`, `disky-ref`, `disky-tenants`, `disky-registries`, `disky-tunnel-secret`, the slices' budgets): formats and mounts the data disk at `/var/lib/disky`; installs Docker, git, jq, the Ops Agent (the journal to Cloud Logging, no metrics), cloudflared 2026.11.0, uv 0.13.8 and gcsfuse 3.13.1 (with `fuse`; each checksummed); checks out `disky-ref` from `disky-repo`; installs the slices plus a `budget.conf` drop-in each (`serveMemoryMin`, `scanMemoryMax`); moves Docker's data root to the data disk and configures the Artifact Registry hosts; builds `vmd` + `fsb` once per `bench/full-scan` tree in `job/Dockerfile`'s Rust image, in `scan.slice`; syncs `dt-cloud` into a venv per checkout (`uv sync --frozen --no-dev --no-editable --package disky-cloud`); writes `/etc/disky/job.env` (`DISKY_JOB_BACKEND=local`, `DISKY_LOCAL_JOBS`, …, also in login shells); then starts:

- `vmd.service` (`serve.slice`, a dynamic user, loopback only) under `with-secrets -f /etc/disky/vmd.secrets` (`VMD_KEY_OA_R2`, `VMD_KEY_HF` from their secrets into its environment), serving `/etc/disky/vmd.json`.
- `disky-tunnel.service` (`serve.slice`, a dynamic user): `cloudflared tunnel run` with `TUNNEL_TOKEN` from `vm-pilot-tunnel-token`, the same way. It runs over TCP (`http2`, not the default QUIC), with `net.ipv4.tcp_slow_start_after_idle = 0` (`/etc/sysctl.d/60-disky.conf`), so its connections keep their congestion window across idle gaps.
- `disky-pack-sync.timer` (every 10 minutes, `scan.slice`): `dt-cloud vm-pack pull` per tenant with its store's credentials, then `vmd.json` rewritten to list the tenants that have a pack (`vmd` re-reads it; a tenant without one isn't listed, so its status is `404 unknown-tenant`). A pass where nothing changed costs ~5 s of CPU per tenant (`with-secrets -i` impersonation, Secret Manager reads, `dt-cloud`'s start), ~14 s for 3 tenants (2026-11-30), so the timer isn't shortened; instead:
- `disky-pack-sync.path` (on demand): `vmd` (`-s /var/lib/disky-vmd/sync`, its `StateDirectory`) records a tenant's `POST /v1/sync` as a file named for the tenant, at most one a minute; a change there starts `disky-pack-sync.service`, which, started by the path unit (`$TRIGGER_UNIT`), pulls only the tenants whose file is newer than their last pull's stamp (`/var/lib/disky-pack-sync/pulled/<tenant>`). The oneshot never overlaps itself and systemd doesn't watch while it runs: a request recorded meanwhile waits for the next pass (the timer's, or the next request's, a minute on). The directory needn't exist at boot: until `vmd` makes it at its first start, systemd watches the nearest existing parent, and its appearing starts one pass that pulls nothing. It persists across `vmd` restarts (a state directory, not the runtime one, which a stop removes).

Secrets reach a process only through `with-secrets`: read from Secret Manager into that process's environment, never a file, argv, metadata or output, as the box's account for its own (`vmd`'s keys, the tunnel token) and as the tenant's job account (`-i`, impersonated) for a tenant's (the pack sync's store keys). `/etc/disky/*.secrets` and `tenants.json` hold names only. Docker: the tenants' registry hosts go through `docker-credential-disky` (the job's minted token, from the environment), and a drop-in rejects job containers' traffic to the metadata server.

### Apply

0. Land the commits on `cloud` and push `o/cloud`: the box checks out its code from `https://github.com/Open-Athena/disky.git`.
1. The GCP stack (as Ryan's gcloud account; read-only first):

   ```bash
   cd infra/gcp/shared
   pulumi stack init shared --secrets-provider gcpkms://projects/oa-internal-450019/locations/global/keyRings/ops/cryptoKeys/pulumi
   pulumi config set --path vmPilot.ref <landed cloud sha>   # commit the two changed lines of Pulumi.shared.yaml
   pulumi preview -s shared    # 22 creates, nothing else
   pulumi up -s shared
   ```

   The instance boots at once; `vmd` and the tunnel retry every 5 s until their secrets have values (step 2), then start on their own.
2. The `vmd` keys (one per tenant; the same value later becomes that site's `VM_KEY` Pages secret, when the serving half lands):

   ```bash
   openssl rand -hex 32 | tr -d '\n' | gcloud secrets versions add vm-pilot-vmd-key-oa-r2 --project oa-internal-450019 --data-file=-
   openssl rand -hex 32 | tr -d '\n' | gcloud secrets versions add vm-pilot-vmd-key-hf --project oa-internal-450019 --data-file=-
   ```
3. The Cloudflare stack, as an IaC token on OA's account with **Account › Cloudflare Tunnel: Edit** and **Zone › DNS: Edit** on `oa.dev` (in `$CF_IAC_TOKEN`; `$CLOUDFLARE_ACCOUNT_ID` and `$CF_ZONE_ID` set, as in hf's worktree), then the tunnel's token into Secret Manager without printing it:

   ```bash
   export CF_PULUMI_DIR=shared
   infra/cf/run stack init shared --secrets-provider gcpkms://projects/oa-internal-450019/locations/global/keyRings/ops/cryptoKeys/pulumi
   infra/cf/run preview -s shared   # 3 creates
   infra/cf/run up -s shared
   infra/cf/run stack output -s shared tunnel_token --show-secrets \
     | gcloud secrets versions add vm-pilot-tunnel-token --project oa-internal-450019 --data-file=-
   ```

To change the checkout or the budgets later: `pulumi config set --path vmPilot.ref <sha>` (or `scanMemoryMax` / `serveMemoryMin`), `pulumi up` (metadata changes in place), then `sudo google_metadata_script_runner startup` on the box (or reboot).

### Check

```bash
gcloud compute ssh disky-vm-pilot --project oa-internal-450019 --zone us-east1-b --tunnel-through-iap
sudo journalctl -b -u google-startup-scripts | grep disky-bootstrap   # ends "done: <sha>; vmd active, tunnel active"
systemctl show -p MemoryMin serve.slice; systemctl show -p MemoryMax scan.slice   # the budgets
systemctl is-active vmd disky-tunnel disky-pack-sync.timer disky-pack-sync.path docker
gcsfuse --version                                                  # 3.13.1: the local backend's gcsfuse volumes
systemd-cgls -u serve.slice                                        # vmd + cloudflared, nothing else
curl -s localhost:7340/healthz                                     # "ok"
sudo /usr/local/lib/disky/with-secrets VMD_KEY=vm-pilot-vmd-key-oa-r2 -- /usr/local/lib/disky/vmd-status oa-r2
sudo journalctl -u disky-pack-sync -n 20                           # per tenant: pulled | current | none; "asked through vmd: …"
sudo ls -l /var/lib/disky-vmd/sync                                 # each tenant's last POST /v1/sync (journalctl -u vmd: "pack sync requested")
```

From anywhere, through the tunnel: `curl -s https://vmd-pilot.oa.dev/healthz` (`ok`), and with the key from Secret Manager, `DISKY_SECRETS_PROJECT=oa-internal-450019 deploy/vm-pilot/with-secrets VMD_KEY=vm-pilot-vmd-key-oa-r2 -- deploy/vm-pilot/vmd-status oa-r2 https://vmd-pilot.oa.dev` (the request and the reply's signature both checked). The tunnel's connectors show as healthy on the Zero Trust dashboard (Networks › Tunnels › `disky-vm-pilot`). Logs: Cloud Logging, `resource.labels.instance_id` of `disky-vm-pilot`.

`vmd-status` answers `200` for a tenant only once it has a pack: none is published for r2 or hf yet. Either their scans turn on the `vm-pack` step (`FSB=build` in the image, `options.vm-pack`, specs/vm-mode.md §6; the deployment's call), or a first pack is built on the box, which has `fsb`, reading the tenant's store credentials as its job account (it writes `vm-pack/` into the tenant's index bucket):

```bash
sudo systemd-run --wait --pipe --slice=scan.slice /usr/local/lib/disky/with-secrets \
  -i oa-r2-usage-vm@oa-internal-450019.iam.gserviceaccount.com \
  AWS_ACCESS_KEY_ID=oa-r2-index-access-key-id AWS_SECRET_ACCESS_KEY=oa-r2-index-secret-access-key -- \
  env DISKY_R2_ENDPOINT_URL=<r2's endpoint> AWS_DEFAULT_REGION=auto \
  dt-cloud vm-pack build -o r2://oa-r2-usage-index -w /var/lib/disky/work/vm-pack
```

The box's checkout is `cloud`'s, so `vm-pack build` names the store's class columns from `cloud`'s `interval_store.CLASS_COLS` (`c2`..`c4`: r2's too). hf's store names its own: build hf's first pack with `-C 5=private_bytes,6=git_bytes` (specs/vm-mode.md §6.1; without it the pack is refused, `no column for class 2`).

### Teardown

1. GCP first (it stops the tunnel's connector): the account and the three secret containers are `protect`ed (the components' convention), so `pulumi state unprotect --all -s shared`, then `pulumi destroy -s shared` in `infra/gcp/shared`. The tenants' job accounts are untouched (only this stack's token-creator members on them go).
2. Cloudflare: `CF_PULUMI_DIR=shared infra/cf/run destroy -s shared`. The provider warns that a tunnel's config "cannot be destroyed"; deleting the tunnel removes it.
3. Any site's `VM_KEY` Pages secret, if set by then.

### Open choices

- **Identity: decided** (Ryan, 2026-11-27: per-deployment isolation). The box impersonates each tenant's job account; it holds no tenant's secrets, buckets or images itself. Still open: long steps against the token's hour (above, "For review").
- **The tunnel's front door.** HMAC alone authorizes (as specs/vm-mode.md §4.3 says); an Access application with a service token on `vmd-pilot.oa.dev` would also stop unauthenticated traffic at Cloudflare's edge, at the cost of two more site secrets. Later, if `vmd`'s exposure (its HTTP parser, `/healthz`) worries anyone.
- **Egress.** Cloud NAT (no external address at all) over an external IP with no ingress rules ($3.65/month, no NAT): equivalent exposure, NAT chosen so the box has no public address.
- **Region.** us-east1 (Ryan, 2026-12-01: the box moved from us-west1-b). It sits beside r2's index bucket (ENAM) and D1 and gcs's data, and VM mode stays one box fleet-wide, so the box goes where the serving latency is, not beside one tenant's scans. Every tenant's pack comes from R2 (no egress fee). r2's data bucket (us-west1) and hf's (us-central1) are read cross-region by box scans at $0.02/GB, cents a scan. It started in us-west1 (r2's Batch region and data bucket) for the first end-to-end scans. Measured on r2 prod after the move (r2, 12-01: 10 cold reps a view from the EWR colo, west just before the cutover): the Worker's `vmd` call less `vmd`'s own time fell from 114–135 ms to 59–90 ms (meta 86–209 → 44–62 ms); walls root 549 → 423 ms, `marin-na` 597 → 434 ms, `q=parquet` 1659 → 1335 ms; `vmd`'s compute unchanged. Answers match idx node for node (`differ 0`, VM's superset the cell rule).
- **Tenant names.** `oa-r2` (r2.oa.dev's `deployment` label, so the local backend's per-tenant queue and `vmd`'s tenant agree) and `hf`. The "r2 demo" (r2.rbw.sh) is a different deployment, on another Cloudflare account, and not a tenant.

## Scheduling

- Scans as today (the r2 demo's daily ingest; hf's cron), submitted to the `local` backend. A scan arriving while one runs queues (one at a time per tenant; the box's CPU is shared).
- Inverted cost model (Ryan's): the box's price is the compute budget; scans run as often as its idle CPU allows. The pilot measures that rate for r2 + hf.

## Order

1. `JobBackend` + `local`, the slices (code: built, see "JobBackend (step 1)"), one r2 scan end to end on the box (`vmd` not yet serving): its wall time and peak memory per step at the budget. The scan's code is built ("A scan on the box"); the run is pending, by the root session with r2's crons and canaries held.
2. `vmd` on the box with r2 + hf packs (full rewrite per scan, as today); the Worker wiring on r2's dev stack; parity on live requests.
3. Incremental pack updates.
4. r2 prod serves from the box for sessions pinned `vm` (`?be=vm`), beside `idx`; then hf. Bake; compare answers and latency per request kind on live traffic. Retiring indexing is a later call, not this pilot's.
5. Write up what cw (CoreWeave CPU nodes, Kubernetes backend) and gcs (memory: 32 GB pack) need beyond this.

## Open questions

- Does r2's public map tolerate the box's downtime (a VM restart, a pack swap)? The fallback is today's Worker path while it exists; after static-names is retired for r2, search has no fallback.
- hf's listing is rate-limited by the Hub API (429s at 8 in flight), not CPU: it fits the box's idle cycles, but a scan can take hours.
- Where the box runs: GCP (next to r2's and hf's Batch today) or CoreWeave (cw's free CPU nodes, next to the cw tenant later). GCP for the pilot; the backend interface keeps the choice open.
- Beyond the pilot, a shared box's size. cw's pack, measured 2026-11-26 (`cw-vm-pack-measure-1126-1618`, `vm-pack/2026-10-14cw.c003h.c003/2026-11-26T1203.fsb`): 13.74 GB for 348 scans, 391.6M rows (343.5M file versions, 48.1M dirs), 100.4M names, 16.8 GB resident (42.9 B/row); built in 6 m 50 s at a 41.2 GiB RSS peak on an n2-highmem-16. That's ~3× vm-mode.md's 11-14 estimate (`gov_reports`). With gcs's 32.4 GB (11-14, larger now), cw + gcs + the small tenants come to ~50 GB of packs: comfortable on an n2-highmem-16 (128 GB), tight on an 8.

[vm-mode.md]: vm-mode.md
[serverless-tiers.md]: serverless-tiers.md
[full-scan-serving-bench.md]: full-scan-serving-bench.md
[`deploy/vm-pilot/serve.slice`]: ../deploy/vm-pilot/serve.slice
[`deploy/vm-pilot/scan.slice`]: ../deploy/vm-pilot/scan.slice
[`cloud/src/disky_cloud/job_backend.py`]: ../cloud/src/disky_cloud/job_backend.py
[`infra/gcp/vm_box.py`]: ../infra/gcp/vm_box.py
[`infra/gcp/shared/`]: ../infra/gcp/shared
[`infra/cf/shared/`]: ../infra/cf/shared
[`deploy/vm-pilot/`]: ../deploy/vm-pilot
[`cloud/src/disky_cloud/vm_pack.py`]: ../cloud/src/disky_cloud/vm_pack.py
[`site/functions/_lib/vmServe.ts`]: ../site/functions/_lib/vmServe.ts
[`site/src/backend.ts`]: ../site/src/backend.ts
[`cloud/src/disky_cloud/job_metadata.py`]: ../cloud/src/disky_cloud/job_metadata.py
[`cloud/src/disky_cloud/job_usage.py`]: ../cloud/src/disky_cloud/job_usage.py
[`cloud/src/disky_cloud/scan_box.py`]: ../cloud/src/disky_cloud/scan_box.py
