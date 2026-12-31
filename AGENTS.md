# disk-tree

Disk/cloud space usage analyzer: a scanning/indexing CLI (`disk-tree`), a cloud overlay (`dt-cloud`), and a Cloudflare-hosted site (`site/`) over the indexes.

## This worktree: `m3` — the laptop disk-cleanup deployment

This worktree (`~/c/disky/wt/m3`, branch `m3`) is **this Mac as a deployment**: the disk-cleanup loop below runs *on this branch's own code*, so a missing CLI feature or UX tweak is made right here and committed on `m3`; upstream decides what to take and how (commits tagged `[cloud]` or `[local]`, cherry-picked up by the root session — `specs/one-clone-layout.md`; m3-only commits are prefixed `m3:`). **`m3` merges `local`, never `cloud`** (since 2026-10-01, `specs/branch-layout.md`): `local` = `cloud` + the laptop-only code (capture, APFS/extents, drainer/trash, `du`/`scans`, walker seam, app-link, laptop executor, `~` display, age strata, migrations `0007`/`0008`); `cloud` has none of it, so merging `cloud` here would delete it all. Tag laptop-only commits `[local]` and ones every site uses `[cloud]` (the old `[base]` tag is retired). It replaced the old `~/.disk` workspace (a source-less dir that had turned into a tight loop of asks against upstream). The cleanup loop's own state is `log.md` (tracked, this branch only) and `tmp/`.

The global `~/.claude/CLAUDE.md` conventions still apply (git usage, `tmp/` scratch, commit style, etc.).

### Bidirectional synchronization cadence

Audit incoming parent changes and outgoing shared fixes when resuming work, before each deployment, and before/after every parent merge. Run `scripts/branch-audit m3 local` and `scripts/branch-audit local cloud`; record the pinned checkpoints and classify the remaining differences by intent and cherry-pick trailers. `site/deploy-m3` runs the m3/local audit automatically. Do not mistake repeated merges, adapted picks or deployment-only records for a queue of missing fixes. Keep `[local]` features on `local`; hand `[cloud]` picks to the active root owner with their dependencies and tests. Synchronize by `cloud` → `local` → `m3`, preserving the laptop executor, captures, VM metadata, guest restrictions and deployment configuration. Never merge `cloud` directly here or rebase published deployment history. The current audit record is `specs/branch-sync-2026-10-13.md`.

## The tool

`disk-tree` is this worktree's own build: `direnv` activates `.venv` here (`uv sync --all-packages --all-extras --all-groups` after a merge from `local` — a bare `uv sync` drops the `r2` extra's `s3fs`, and the agents' R2 writes fail), so `disk-tree` is on `PATH` in this dir; from elsewhere it's `~/c/disky/wt/m3/.venv/bin/disk-tree`. Its index is **global and cwd-independent** — DB + parquet blobs + duckdb under `~/.config/disk-tree/`, plus any external-volume search-path entry. So a scan run here lands in the same always-ready index every disk-tree session reads. Full command reference: the rest of this file.

## The cleanup loop

1. **Scan** — the scheduled scan (06:00 / 18:00) already publishes one: `disk-tree capture` of `/` → the Batch ingest → the site's path index in R2. For a fresh one now, the menu bar's **Scan now** (or `disky scan now`); ~15 min end to end. (A local `disk-tree index /Users/ryan` blob still works, `-C` to force fresh, but nothing schedules it any more.)
2. **Find the weight** — `disk-tree du -p r2://disk-tree/listing/laptop /Users/ryan -d1` (the newest path index in R2, ~3–7 s; needs `AWS_PROFILE=m3` + `DISK_TREE_R2_ENDPOINT_URL`, and `-p` can be `$DISK_TREE_PATH_INDEX`; without `-p` it reads a scan blob) (heaviest children per level, no re-walk; `-d` depth, `-n` top-N, `-a` files too). Descend into the fat nodes.
3. **Find the *real* win** — `disk-tree overcount PATH` (apparent vs `exclusive` = bytes only this subtree holds, i.e. what a delete actually frees) and `disk-tree reclaim PATH…` (true freed bytes for a keep-set, via extent intersection). macOS-only.
4. **Audit repos** — `disk-tree repos ROOT` before deleting code dirs: `recoverable` = clean tree + all branches pushed to a remote; `DELETABLE` also needs zero untracked. `-r` filters to recoverable, `-m` a size floor. Worktrees: `disk-tree worktrees ROOT…` (`GC` = holds nothing unique; anything with unique content is reviewed case by case and its project's session told, never removed by rule).
5. **Delete, with confirmation** (see Safety) — then re-scan the touched paths to confirm the space actually came back.

## The reflink caveat — reported size ≠ freed bytes

`disk-tree`'s sizes are **per-path block counts**. APFS clones (reflinks) and hardlinks let several paths share one set of extents, and each linking path is charged the full amount — so a subtree's reported size is an **upper bound** on what deleting it frees. The big one: **uv's default macOS link mode is `clone`, so `.venv`s share extents with `~/.cache/uv`** — deleting a venv frees far less than its size (measured: 35 dormant `.venv`s reported 16.9 GiB → freed 9 GiB). **Always check `reclaim`/`overcount` before trusting a size as reclaimable**, and don't thrash active venvs to reclaim bytes that clone-dedup already shares. For a whole-volume overcount, `apparent_total − df_used` is exact (only for a scan covering the entire volume).

## Safety (destructive ops)

- **Confirm before every destructive op** — delete, `rm`, empty-trash, cache-clear. Show the target and the *measured* freed bytes (`reclaim`/`overcount`, not the apparent size) first.
- **Look before you delete** — inspect the target; never delete something you haven't examined. Prefer pruning/moving a cache over a hard delete.
- **Pair each cache-clean with its refill cost** — a cache you clear that repopulates on next use (browser, build, uv, pnpm) buys little; prefer genuinely dormant data. Chrome needs per-profile care (logins/Superhuman live in App Support, not Caches).
- No `sudo` deletes. Prefer `disk-tree delete` (updates the index) or Trash over unrecoverable `rm`.

## Crisis mode — near-full boot disk, external not always attached

The point of a cleanup session is the disk is often already tight, and **x6 (the external SSD) isn't always mounted** — so avoid writing scan bytes to the boot disk during a crunch:

- **A mounted external volume auto-opts-in** as the scan write target once it has a `<volume>/disk-tree/scans` dir; unplugging just drops it from the search path (reads still resolve any local blob first).
- **R2 recipe (working end-to-end as of 2026-09-09, commit `5c32460`):** for a scan, set `AWS_PROFILE=m3` (R2 token "disky m3 laptop": Object R&W on `disk-tree` only, in `~/.aws/credentials`) and `DISK_TREE_R2_ENDPOINT_URL=https://0dcad5654e9744de6616f74b8df4af63.r2.cloudflarestorage.com`, then `disk-tree index --to r2://disk-tree/scans /Users/ryan`. To *read* a remote blob back (`du`, `scans chunks`, …) both env vars must be set **and** `DISK_TREE_SCAN_DIRS=r2://disk-tree/scans:/Users/ryan/.config/disk-tree/scans` (the URL to reach it, plus the local dir so discovery isn't dropped). The three bugs the first real run hit (multipart `InvalidPart`, crash on an unmounted cached blob, the since-removed diff step failing a persisted scan) are all fixed; the `tmp/dt-r2.py` wrapper is obsolete.
- **No external? Stream to cloud.** `disk-tree index /path --to r2://disk-tree/…` (or `capture PATH -t r2://disk-tree/…` for the bounded-memory, zero-local-disk split pipeline) writes the blob straight to the **dedicated private R2 `disk-tree` bucket** and reads it back through the same search path. Listing metadata is small; a laptop capture never has to touch the near-full boot disk.
- The store itself is a cleanup target: `~/.config/disk-tree/` holds the blobs + a ~0.8 GB `scans.duckdb` — `disk-tree index -g` GCs old scans, `disk-tree scans move` relocates blobs off-boot.

## The deployment: disk.rbw.sh, two LaunchAgents, `infra/aws/` + `infra/cf/`

- **disk.rbw.sh** (also `disk-tree.pages.dev`): the Pages project `disk-tree`, serving **`site/`** since the 2026-10-01 cut-over (specs/m3-site.md Phase 4), deployed from this worktree by `site/deploy-m3` (no CI). Auth is `@open-athena/auth` in-app (Google sign-in, emailed codes, share links; the `allowed_emails` / `admin_emails` rows in D1 `disk-tree-m3-db`); no Cloudflare Access. `ui/`'s Pages Functions and its D1 `disk-tree-auth` no longer serve anything (the files stay in the tree until `cloud` drops them).
- **`com.runsascoded.disky.scan`** (a plain plist disky.app writes into `~/Library/LaunchAgents/`, running `disky job scan --scheduled` in-process; SMAppService registration was dropped 2026-10-01 after a launch-constraint crash on rebuild): wakes every 15 min and scans only once a slot in `~/.config/disk-tree/disky.json` `settings.schedule` has passed: (06:00 and 18:00 local), capturing in-process: the scan job's `to` writes `$DISKY_SCAN_ROOT` (default `/`, the whole boot volume, one filesystem) as listing shards to `r2://disk-tree/captures/m3/root/<stamp>/` + `_SUCCESS.json`, as `AWS_PROFILE=m3` (token "disky m3 laptop", `disk-tree` bucket only). That marker starts the Batch ingest with nothing more from the laptop (since 2026-10-02, `specs/done/capture-ingest-trigger.md`): an R2 event notification → queue `disk-tree-captures` → Worker `disk-tree-capture-trigger` (`infra/cf/capture-trigger/`) → Batch `SubmitJob`, recorded in the capture's `_INGEST.json` (the job id). `aws/submit -w <capture>` (`AWS_PROFILE=r`) is the manual re-ingest. No `disk-tree index` scan blob since 2026-10-01: `du -p` reads the path index. Run one now: the menu bar's **Scan now** (it sets the force flag; a bare `launchctl kickstart` of the label no longer forces a scan). The scope (`DISKY_SCAN_ROOT`) is disky's `settings.scope`. Logs go to `~/Library/Logs/disk-tree/index.*.log`.
- **`infra/aws/`** (Pulumi, RAC AWS, local encrypted state; `aws/` until 2026-10-02): the shared `BatchIngest` component (`batch_ingest.py`) under the shared program, with m3's names from `Pulumi.rac.yaml` — the Batch ingest (queue `disk-tree-m3`, job def `disk-tree-m3-ingest`, 2 vCPU / 16 GiB Fargate Spot, 120 GiB ephemeral) and the capture trigger's IAM user. `infra/aws/ingest.sh` turns a capture into the `site/` path index + snapshot (`listing/laptop/<date>/index/<gen>/`, `snapshots/laptop/<date>/`) and syncs its footers to D1 `disk-tree-m3-db`. The image is built on CodeBuild from this worktree's sources on `pulumi up` (`infra/aws/build-image`; no local Docker). Secrets live in Secrets Manager, filled from `.envrc` by `aws/put-secrets`. Run one by hand: `aws/submit -w r2://disk-tree/captures/<host>/<root>/<stamp>`; job logs: CloudWatch `/disk-tree-m3-ingest/batch`.
- **`infra/cf/`** (Pulumi, shared `CfnDashboard` + `CaptureTrigger`, local encrypted state; `cf/` until 2026-10-02): the `disk-tree` Pages project, disk.rbw.sh domain + rbw.sh CNAME (adopted), D1 `disk-tree-m3-db` (the `site/` store's; `site/wrangler.toml` binds it), and the separate dev project `disk-tree-dev` → **dev.disk.rbw.sh** (the `site/` preview / staging mirror; same store, index and D1). Run under `direnv` (`.envrc` sets `CLOUDFLARE_API_TOKEN`). Both stacks run the shared config-only programs (`main: stack/` → `infra/{aws,cf}/stack/__main__.py`, from `local`/`cloud`; every m3 name is in `Pulumi.rac.yaml`, the keys in `stack/Pulumi.stack.example.yaml`) run by Pulumi's `uv` toolchain from `infra/pyproject.toml`: `cd infra/<aws|cf> && env -u VIRTUAL_ENV UV_PROJECT_ENVIRONMENT=$PWD/../.venv pulumi preview -s rac` (the worktree's `.envrc` otherwise points uv at the engine's `.venv`).
- **Deploying `site/`**: `site/deploy-m3` (production, `wrangler.toml` → `disk-tree`) or `site/deploy-m3 --dev` (`wrangler.dev.toml` → `disk-tree-dev`). Secrets per project: `STORE_ENDPOINT`, `STORE_ACCESS_KEY_ID`, `STORE_SECRET_ACCESS_KEY` (the "disky m3 laptop"/batch keys), `SESSION_SECRET`, `GOOGLE_CLIENT_ID`, `GOOGLE_CLIENT_SECRET`.
- **Full Disk Access (TCC)**: both jobs run as children of `~/Applications/disky.app` (its `agent`/`job` launcher spawns, never execs), so TCC charges their reads to the app's single FDA grant — no re-grant after a uv python upgrade. Without FDA the walk silently skips `~/.Trash` and `~/Library/{Application Support,Containers,…}` (69 GiB on 2026-09-29); check a scan's `~/Library` total before trusting it. (Before 2026-09-30 the grant went to the resolved venv `python3.x`; those System Settings rows can go.)
- **`com.runsascoded.disky.drain`** (KeepAlive, disky.app's plist, `disky job drain`): `aws/laptop-drain` (the same FDA grant as the scan; `CLOUDFLARE_API_TOKEN` comes from `.envrc` via `direnv export json`, so no config holds secrets). It runs `disk-tree dispatch -s -t -x 7d` over the `site/` D1 (`disk-tree-m3-db`: runs the `laptop` executor records from `/staged`; `ui/`'s `disk-tree-auth` retired at the cut-over), writing its heartbeat each poll (the executor refuses a dispatch when that's >3 min stale). Dry runs size; real runs **trash** (rename into `~/.Trash/disky/<run>/…`, `disk-tree trash ls|restore|empty`; emptied after 7 days) and then request a fresh capture (`disky scan now`) so the map moves. Logs go to `~/Library/Logs/disk-tree/drain.*.log`.

## Cleanup log

Keep `log.md` as the running record — each pass: date, what was scanned (free space before/after), what was deleted, and the **measured** bytes freed. It makes cleanup auditable and repeatable, and feeds the next pass (what refilled, what stayed gone).

## Project Vision

Track disk space usage across:
- Local filesystems (laptop, external SSDs)
- Object stores: S3, R2 and GCS buckets

Key goals:
- **Always-ready index**: Run overnight scans so you don't wait when running out of space
- **External media snapshots**: Keep cached views of SSDs even when unplugged
- **Fast indexing**: Shell out to `gfind`/`aws s3 ls` instead of slow Python stat calls
- **Site**: Treemap visualizations, diffs and an age lens over each scan's path index

## Architecture

### Python Backend (`src/disk_tree/`)

**Listing** (`find/bulk*.py`): `bulk-list` shards a bucket's object listing (`gcs://`, `s3://`,
`r2://` via its S3 endpoint) across worker processes into layer-1 listing parquet shards
(`hf://<namespace>`: a Hugging Face org's buckets + repos over the Hub API, one rate-limited process). The
canonical columns include `bucket, name, size_bytes, created, storage_class_id, generation, version`. `generation` is the legacy nullable GCS integer; `version` is the shared nullable opaque string (exact decimal GCS generation or S3/R2 ETag). Listing adapters, every import engine and CW's index union preserve it on file rows. ETags are content validators rather than unique rewrite identities; deletion also checks reviewed size/mtime and sends the reviewed token as an atomic precondition. Historical missing tokens stay NULL.

**Indexing** (`find/index.py`):
- Local: `gfind -printf '%y %b %T@ %p\0'` → null-terminated, 512-byte block sizes (handles sparse files)
- S3: `aws s3 ls --recursive` → parses listing format
- Excludes CloudStorage paths (`~/Library/CloudStorage`) to avoid blocking on cloud I/O
- Builds DataFrame with columns: `path`, `size`, `mtime`, `kind`, `parent`, `uri`, `n_desc`, `n_children`, `depth`
- `depth` column enables predicate pushdown when loading parquet (major performance win)
- Aggregates sizes upward through directory tree
- Returns `IndexResult(df, error_count, error_paths)`

**Data Model** (`sqla/model.py`):
- `Scan` table: `id`, `path`, `time`, `blob`, `error_count`, `error_paths`, `size`, `n_children`, `n_desc`
  - Root stats (`size`, `n_children`, `n_desc`) denormalized to avoid parquet reads on scan list
- `ScanProgress` table: real-time tracking of active scans
- Results stored as Parquet in `~/.config/disk-tree/scans/<uuid>.parquet`
- SQLite metadata DB at `~/.config/disk-tree/disk-tree.db`
- Index on `(path, time)` for efficient latest-scan-per-path queries

**CLI** (`cli/`): `disky` (= `disky-engine` = `disk-tree`, kept until every deployment has moved) is the engine's root command, `disk_tree.cli.base.PluginGroup`, which adds the installed `disky.commands` entry points, each imported only when run: `dt-cloud` registers `cloud` (alias `c`), so `disky cloud <cmd>` = `dt-cloud <cmd>`.
```bash
disk-tree index [URL]     # Scan a directory, an s3:// bucket, or an r2:// bucket (S3-compatible: lists
                          # through the bucket's endpoint — `DISK_TREE_R2_ENDPOINT_URL` or its
                          # buckets.yml `endpoint_url` — with `r2://` uris). gcs:// has no live lister
                          # and refuses (`UnsupportedBackend`): use `bulk-list` + `import` for it
  -C, --no-cache-read     # Force fresh scan (`index` otherwise returns any cached scan unconditionally)
  -e, --require-external  # Skip (exit 0) if the write target is the boot disk (no opted-in external
                          # volume mounted). For scheduled scans that must land on external media
  -g, --gc                # Garbage collect old scans
  -m, --mean-mtime        # Emit `mtime_mean` (size-weighted mean mtime; feeds the UI age lens)
  -M, --measure-memory    # Track peak memory
  -o, --one-fs            # Don't descend into filesystems mounted below URL. `index -o /` on macOS = the
                          # System volume + the Data volume via its firmlinks, once (the whole machine:
                          # 8.74M entries / 457 GiB vs `~`'s 7.49M / 398 GiB, 2026-09-30). `capture -o` too
  -q, --no-progress       # Suppress the tqdm progress bar (scheduled/redirected runs — keeps logs small)
  -R, --auto-remote       # If the local write dir is low on space (< $DISK_TREE_LOW_SPACE_BYTES, 5 GiB)
                          # and $DISK_TREE_REMOTE_SCAN_TARGET is set, write the blob there instead
                          # (default: warn and suggest `--to`)
  -s, --sudo              # Run gfind with sudo (implies `-C`: a cached scan can't be known to be sudo)
  -t, --to TARGET         # Write this scan's blob to a dir or fsspec URL (r2://bucket/prefix, s3://…,
                          # gs://…) instead of the configured write dir; it joins the search path for
                          # this run, so the scan reads back through it (spec `remote-scan-targets.md`).
                          # A URL target also gets a `<blob>.scan.json` manifest (the Scan row, portable)
  -x, --extents           # Map physical extents → per-dir reclaimable bytes (APFS clones/hardlinks),
                          # written as a `<blob>.reclaim.parquet` sidecar. macOS + local scans only;
                          # exact when the scan root contains the sharing sources (home/full scan),
                          # else an upper bound. `du` shows a `frees` column when the sidecar exists

disk-tree capture PATH -t URL  # The split pipeline for a ~full disk (spec `cloud-reduce.md`): gfind →
                          # layer-1 listing shards streamed straight to a dir/URL (`r2://…`), bounded
                          # memory, zero local disk. Files only (dirs implied; APFS dirs hold 0 blocks).
                          # Prints the capture dir `<to>/<host>/<root>/<stamp>` (+ `_SUCCESS.json`);
                          # m3's AWS Batch ingest (`dt-cloud path-index`) aggregates it
disk-tree capture-meta MANIFEST META  # Copy the capture's physical APFS capacity/used/free + VM volume bytes into
                          # the snapshot's meta.json (`disk_space`); local paths or fsspec URLs.
                          # The site's capacity bar reports these at-scan measurements, separately
                          # from the treemap's per-path apparent sizes; Diff compares physical readings.
                          # VM allocation includes swap + filesystem overhead. Missing measurements omit it
disk-tree scans register SRC  # Import `*.scan.json` manifests (one file, or a dir/URL of them) into
                          # this DB. `index --to <url>` writes one beside each remote blob (the Scan
                          # row, portable). Idempotent; put the blobs' dir on `DISK_TREE_SCAN_DIRS`
                          # so they resolve

disk-tree scans           # List cached scans (JSON)

disk-tree bulk-list URI    # Shard URI's object listing (gcs:// | s3:// | r2:// with `-E <endpoint>`) into
                          # layer-1 parquet shards at `-o` (`-a` adaptive range-splitting, `-P` procs;
                          # gcs:// `-c`: each object's CRC32C as a `crc32c` column, what `dt-cloud dups -l` proves copies by).
                          # `hf://<ns>[/<kind>[/<name>]]` (`find/bulk_hf.py`, `HF_TOKEN`) lists a Hugging Face
                          # namespace as bucket `<ns>`: `buckets/<b>/…`, `{models,datasets,spaces}/<repo>/…`
                          # (current tree; LFS deduped by oid) + `<repo>/@history/@unlisted` (what
                          # `usedStorage` bills beyond it), so non-`git` bytes sum to the billing page;
                          # `storage_class_id` public 1 / private 5 / unbilled git 6 (`import -s hf -p
                          # storage_class_id`). `-L` old LFS versions via `lfs-files` under `<repo>/@history/<branch>/<filename>` (the ref each was pushed to; `/<oid>` when one ref pushed several), on a write-scoped token (`HF_LFS_TOKEN`, else `HF_TOKEN`), `-D`
                          # repo-level dates (50→1000 entries/page); `-w` = requests in flight (429s at 8)
disk-tree import -l GLOB…  # Aggregate listing(s) into a canonical layer-2 per bucket (`-b`; default every
                          # bucket in the listings): `-e pandas|duckdb|stream`, `-p` pivot sums, `-m`
                          # mtime_mean, `-i` also cut the path-store tiers, `-w/--to` write dir or URL

disk-tree recompress PATH…  # Rewrite v1 layer-2 listings as v2 in place, lossless (spec `listing-slim.md`
                          # phase 2): files, dirs (recursive `*.parquet`, sidecars skipped) or fsspec URLs
                          # (`gs://`, `r2://`, `s3://`). Streams by row group (never a whole file in memory):
                          # drops `uri` (scan root → metadata; refused unless `uri == <root>/<path>` on every
                          # row) and the `sum_*` pivots equal to `size`, re-encodes under
                          # `$DISK_TREE_PARQUET_CODEC` in ≤64K-row groups to a `.v2.tmp` sibling, verifies
                          # (row count + order-insensitive digest of `(path,size,mtime,kind)`), then swaps
                          # (atomic rename; copy + delete on a URL). v2 input is skipped; a failure leaves
                          # the original untouched, exit 1. `-n` dry-run, `-k` keeps `<stem>.v1.parquet`,
                          # `-j` JSON. Per-file old/new size + ratio, and totals
disk-tree listing-format PATH…  # The audit: each parquet's listing format (v1 | v2 | not-a-listing), codec,
                          # row groups, rows, size (+ root/implied for v2) from the footer only; `-j` JSON

disk-tree tiers L2        # Cut the path store's sorts (spec `path-store.md` §1.2/§4.1) from a layer-2 — a
                          # local path or an fsspec URL (copied once through `blobfs.open_read`): `path` =
                          # every row (objects + dirs) sorted `(depth, path, …labels)`; `bysize` = the same
                          # rows sorted `(⌊log2 size⌋ desc, path, …labels)`, size 0 last, the bucket computed
                          # in SQL (never stored); over label slices each row carries its path's total `tot` and
                          # the sort keys on `⌊log2 tot⌋` (spec `bysize-path-total.md`; the `-by-usr` copy stays
                          # per slice). 8K-row groups (`-r`), `tier`/`sort` (+ `bucket: log2`) in
                          # the parquet metadata, the source's listing format inherited. `-t path,bysize`
                          # (default both), `-s STEM` (may be a URL: cut locally, uploaded), `-g` writes the
                          # `.groups.json` footer sidecar beside each (`find/groups.py`; carries `b_min` now),
                          # `-v usr` extra sorted copies led by those columns, `-j` JSON; `-m` DuckDB memory limit (default 8GB — an
                          # external sort, spills to `-T`, default `.duckdb-tmp` beside the stem; unbounded it took
                          # 28 GB for 57M rows), `-p` threads. Prints rows, groups,
                          # bytes, KV per tier. `import -i` does the same at import time (bare `-i` = both;
                          # the `dirs`/`objects`/`coarse` tiers are retired). The cloud overlay's
                          # `dt-cloud index-write` (cw) and `dt-cloud path-index -P` (gcs, the r2 demo)
                          # cut the same two sorts from their bucket unions — objects as rows, L2 column
                          # names — under `path-index[-bysize][-by-user].parquet` (spec §4.2–4.4)
dt-cloud path-index -p BUCKET [-K LO:HI] -P DIR/path-index.parquet …  # One part of a sharded index
                          # (`index_parts.py`): one bucket's objects (`-K`: first key segment in [LO, HI)), its sorts
                          # (no sidecars) + `part.json` / `roots.parquet` / `age.parquet` / `pfx.parquet` beside -P
dt-cloud path-index-merge -o SNAP -P DIR/path-index.parquet [-S] PART_DIR…  # The parts k-way merged by each
                          # sort's key into exactly the one pass's bytes (same 8K groups, a split bucket's root rebuilt),
                          # + sidecars, `attr.tsv`, `age.json`/`meta.json`. Scan step: `options.index.parts`
                          # (`{bucket: [bounds]}`; `{}` = per bucket) → the scan DAG's `index_part` fan-out, then `index` merges
dt-cloud index-recut SRC OUT  # Re-cut a published generation's `bysize` from its `path` sort into a NEW
                          # generation dir (never over one): `-c` checks root + depth-1 views against per-path
                          # sums over `path` (`bysize_check`); then `index-sync -v bysize -g <gen>` points at it
dt-cloud dups -o OUT INDEX  # A scan's duplicate-candidate groups (specs/dups.md): `tree` (same relative path, size,
                          # `n_files` in ≥2 buckets) and `moved` (same basename, size, `n_files`, other paths) over paths ≥
                          # `-f` (1 GiB; slices summed first, the `bysize` sort's `tot` prunes); maximal groups, per-copy
                          # `nested` / `suspect` / `keep`, `-l` the scan's `bulk-list -c` listing proves copies by every object's
                          # crc32c (`exact`; a differing `moved` copy dropped), `-g N` crc32c spot checks on GCS (groups `-l` left
                          # unsettled) → `dups.parquet` + `dups.json`
                          # (the `dups` scan step writes them beside the index; `/api/dups` + `/dups` read them, `DUPS=1`)
dt-cloud emoji check [-k KEY]…  # The emoji vocabulary (`emoji_vocab.py`, specs/emoji-vocabulary.md): which `disky` pack
                          # emoji ($SLACK_BOT_TOKEN's workspace) lacks, `<key>\t:<name>:` a line; exit 1 when any (posts
                          # write those as their stock emoji: each Slack writer reads `emoji.list` once a run), 3 unreadable.
                          # `emoji build -o DIR [-K -]` draws them (Pillow, the `emoji` extra) for the upload
                          # (`.claude/skills/slack-emoji-install`); `emoji vocab` is the TS table (pages-kit `emoji/vocab.json`)
dt-cloud quota check -C CONFIG [-a AT] [-j]  # A digest config's quotas against where their providers state them (`quota_check.py`): each
                          # quota naming a live source (`live: coreweave:<zone>`: CoreWeave's `cwobject_quota_info`, `$COREWEAVE_API_TOKEN`)
                          # vs its value in force now (`changes`), `ok` / `drift` / `missing` / `unreadable`, and `no source` (Hugging
                          # Face serves no quota API) with its next scheduled change. Exit 1 on drift or missing, 3 unreadable. Scan
                          # step `quota-check` (opt-in): a failure is a warn alert, its source's token in `options.quota-check.secrets`
dt-cloud admins check -d DB -o ORG [-c CONFIG] [-j] [-x HANDLE]…  # A deployment's admin list (`admin_emails.github`: the handles recorded
                          # on `/admin`) against a GitHub org's owners (`gh api orgs/ORG/members?role=admin`; run as an org
                          # member): who is an owner but not an admin, and the reverse; rows without a handle are counted.
                          # Read-only (handles only, `wrangler d1 execute --remote`), never a sync; exit 1 on drift, 3 when the comparison
                          # isn't available (no `github` column or no table: the recipe unapplied). `-x`: a
                          # difference that is meant (an owner left off the list), reported on its own line, not drift
dt-cloud interval-store append [-c] [-n] SCAN_ID  # Append one scan to the interval store as a run beside its
                          # base generation (spec `interval-store.md` §2.7; profile `-P`/$INTERVAL_STORE_PROFILE):
                          # prepare → ranges (Batch) → publish (cut, binary-counter merges, manifest) → R2 → prune,
                          # strictly in scan-id order (exit 3: not published / not next; `-c` catches up)
dt-cloud static-names build -g GEN -L LAYOUT -s SCANS -o STORE -x off|MIN,TAIL  # The static name index's base generation
                          # on ONE machine (`static_local.py`): the staged (Batch) path's stages in-process — ranges,
                          # coalesced versions, suffix shards, catalog, drill (`build_drill`) + `roots-measure/`, and
                          # anchored search (`names/` + `anchors/`: `^q`, `^q$`, heavy `q$`, path terms; `-A` skips it) — over a
                          # work dir (`-w`), then copied to `<STORE>/static-names/GEN/` (a dir or `r2://`/`s3://` URL;
                          # never over a generation). SCANS + `-L` templates (`{id}`, `{gen}`) find the `path` sorts.
                          # The drill is chunked as the staged path (`-c` rows, default 4M: suffix rows per member-loop
                          # chunk, roots per short piece and per measured / rolled-up q range; roots spill as parquet),
                          # so its working set is `-c`-bound, not the corpus's; byte-identical at any `-c`. Logs a
                          # `build GEN: drill/<step>` line per sub-step (seconds, disk / RSS peaks, row counts)
dt-cloud static-names add -g GEN -L LAYOUT -s SCANS -o STORE  # Append every scan after GEN's newest as a run (append, shards,
                          # catalog delta, drill run, + `names/`/`anchors/` when GEN's base has them — an anchorless GEN
                          # gets them only by a rebuild into a new GEN — `manifests/<id>.json`), then the binary counter's carries; a URL
                          # store's generation is mirrored into `-w`, new files go up data → `meta.json`s → manifests after each scan (and its carries): a failure loses only that scan.
                          # Small deployments' path (the r2 demo's daily ingest); gcs/cw run the stages on Batch
python -m dt_cloud.static_merge race -i IMAGE [-a] [-t STEP]  # Race the running static-names compaction with IMAGE: its Batch
                          # spec cloned (machine, disks, env; the profile's image too, for the fan-out helpers), `compact-probe`
                          # seeded from its checkpoint through STEP (default `fold/spilled`), the new generation uploaded under
                          # `gs://<scratch>/races/<new gen>-<name>/`; no lease or publish. `compact --prebuilt <that>/upload`
                          # publishes it (cancel the rival first); `-a`: the race does that itself if it finishes first. A
                          # generation that moved on meanwhile refuses the loser's fold (`prebuilt_fold`). `-x` prints the spec
dt-cloud generation-gc -t KIND -o STORE -k PIN…  # Collect verified compaction predecessors: plans by default, `-x -s SCRATCH` executes
                          # (protocol, receipts, grace and pins: `specs/done/generation-gc-and-r2-copy.md`)
dt-cloud interval-store migrate-object-version -g OLD -O NEW -o STORE  # Adopt string object versions without raw listings:
                          # fold existing ranges/runs; native GCS generations become exact strings, unknowns stay NULL.
                          # `-R` names borrowed source ranges. Source and CURRENT stay unchanged pending verification/cutover.
                          # A first-observed future token opens its own interval; it never fills earlier unknown history.
dt-cloud interval-store build -g GEN -L LAYOUT -s SCANS -o STORE  # The interval store's base generation on ONE machine
                          # (`interval_local.py`, spec `interval-store.md` §2.8): ranges, path/read versions, fold,
                          # owner slices, every served sort — the staged stages in-process over `-w` — then copied to
                          # `<STORE>/interval-store/GEN/` (a dir or `gs://`/`r2://`/`s3://` URL; `scans.json` last;
                          # never over a generation). The staged per-range Batch stage is `interval-store build-ranges`
dt-cloud interval-store add [-g GEN] -L LAYOUT -s SCANS -o STORE  # Append every scan after GEN's newest as a run (per-range
                          # append over the open versions refolded from base + runs, each range in key sub-ranges of ≤ `-B`
                          # estimated bytes, default from DuckDB's limit, `0` whole: the same bytes at any `-B`; run cut,
                          # `manifests/<id>.json`), then the due carries; a URL store mirrors into `-w`, uploads data →
                          # `meta.json`s → manifests.
                          # Reports peak work-disk/RSS per stage and scan. Every interval-store key goes through
                          # `blobstore.Store` (a profile's bare bucket name = `gs://`); `r2`/`r2-copy` are no-ops when the
                          # store is the serving R2 bucket. Every 2^L scans (`-C L`, default 5; `none`: never) it compacts
                          # base + runs into a new generation (`interval_compact`: a fresh build's bytes), then moves
                          # `interval-store/CURRENT.json` to it (the site follows it when `INTERVAL_STORE_GEN` is unset);
                          # `-g` defaults to that pointer. `interval-store current -o STORE [-s GEN]` prints / sets it.
                          # `interval-store prune -o STORE [-n] [-j]`: `add`'s two prunes alone, by the store's own write times
                          # (folded runs, compacted predecessors past `-G`), the plan first checked against the pointer, each
                          # due generation's successor chain and every manifest the grace keeps (a failure deletes nothing, exit 1);
                          # `-n` lists it: a cleanup reviewed, then run on purpose. A real one deletes only what it planned and
                          # holds the compaction lease meanwhile (another holder: exit 6, nothing deleted)
                          # `-J PROFILE` (scan step: `options.interval-store.compact_job.profile`): that compaction is a Batch
                          # job of its own instead (`interval_compact_job`: the staged path's `compact` stage spec, one id per
                          # generation and newest manifest, not waited on, its failure a `batch-events` alert), whose task is
                          # `interval-store compact -o STORE` (`run_compaction` over the store, mirrored into `-w`); its
                          # compaction lease (`<store>/interval-store/compacting.lease.json`) makes a later `add -J` exit 6
                          # (`COMPACTING`) without appending, a deferral the next `add` catches up
                          # `interval-store mirror -o STORE [-g GEN] -w DIR`: `add`'s read alone (what it mirrors of the generation;
                          # off R2/S3, like GCS, every file in 64 MiB ranged slices over 32 workers, its slowest slice logged)
dt-cloud interval-store backfill-attribution -O NEW -o STORE [-s ROOT]  # The roster attribution table
                          # (specs/attr-interval-table.md): each scan's `attribution.parquet` (`path-index -a` writes it
                          # beside the sorts; key `(depth, path)`, change columns `user`, `source`, `evidence`) versioned
                          # in the store's ranges, runs (`append.attribution` / `build|add -A`; a scan without one is
                          # uncovered), carries and compaction; served sort `attribution` `(path, vf)` (`extras.ts`). This
                          # folds GEN into NEW with the table over every scan, checked against GEN's runs' table;
                          # `attribution-convert` first writes the parquet beside older scans' `attr.tsv`
dt-cloud interval-store backfill-churn -O NEW -o STORE [-g GEN]  # GEN (base + runs) folded into NEW with churn on the folded
                          # path versions (specs/diff-progressive.md §3): `churn_cum` (the path's cumulative churn at `vf`, each
                          # file's |Δsize| rolled up to its ancestors, counted after the last v1 → v2 scan) and `churn_end` (at
                          # `vt`, closed pieces), `"churn": true` in `scans.json`; a fresh `build`'s bytes. New builds (`churn`
                          # after `fold`), appends and compactions carry it; source and `CURRENT.json` untouched
dt-cloud interval-store backfill-level -g GEN -o STORE  # The level index (specs/diff-progressive.md §3b, what
                          # `/api/diff/level` reads): one row per child version transition keyed `(parent depth, parent
                          # path, ts, name)`, cut into GEN's `served/level.*` and each listed run's, nothing else written
                          # (not `scans.json`, not `CURRENT.json`); needs churn. Appends, carries and compactions then carry
                          # it. New builds opt in with `build -l` (`"level": true`); without either, no served byte changes
dt-cloud interval-store backfill-generation -O NEW -o STORE -s ROOT -l TEMPLATE  # A generation folded into NEW (a dir or
                          # URL store; never over one) whose object versions carry their GCS `generation`, read once from
                          # the raw listings (`{id}` templates under ROOT): each version the first listed within it, earlier
                          # ones NULL. Source and `CURRENT.json` untouched: verify, then `current -s NEW`. Opt-in per
                          # deployment (gcs: `path-index -G`); off, no file carries the column (specs/lean-scans.md §3.1).
                          # `-N` (a repair): GEN already carries it; only its NULL object versions are filled (with `-S`,
                          # from the scans whose listings have them all: gcs's depth-2/3 objects had none before 2026-10-22)
                          # `-j N` (also `add`'s compaction; `build`'s cut): N key ranges, then N served sorts, at a time on
                          # cursors of one DuckDB database (`-p`/`-M` shared; each ends in a serial pyarrow writer), same bytes
dt-cloud interval-store layout-sim GEN REQUESTS  # `/api/diff/level` reads of a generation's served sort (`-s`, default
                          # `path`; GEN a dir or `gs://`/`s3://`/`r2://` URL through `blobstore.Store`) simulated offline
                          # (specs/diff-progressive.md §3b): per `{path, from, to}` request, rows decoded and GET runs for
                          # today's kept groups, `-p` page sizes within them, `-b` band counts (`(band, depth, path, vf)`),
                          # and `-l` a dedicated level sort: one row per child version transition, keyed `(parent depth,
                          # parent path, b, child)`, one file per base / newest-manifest run (`-f N`: N even files), one
                          # run a file touched; `-C` its size over the whole generation (transitions, estimated bytes).
                          # Runs merge as the site's `planRuns` (`RUN_GAP`/`RUN_BYTES`/`RUN_READS`
                          # mirror `site/functions/_lib/index.ts`) at the sort's bytes/row; row groups cached under `-c`
                          # (`depth, path, vf, vt`), `-t` fetches over one footer, `-j` processes. JSONL out, p50/p90/p99/max
                          # summary (rows, runs, GET rounds at 2 and 3 waves) to stderr
dt-cloud interval-store level-sim GEN REQUESTS  # `readLevel`'s two waves priced over GEN's real `level` sort: per `{from, to, dirs}`
                          # read (one line per chain round) the groups, pages and page-index spans as the reader plans them, each wave's
                          # gets, rounds, bytes and predicted time (`-T` first byte, `-R` throughput, 6 slots) under `-g` gaps × `-C` caps,
                          # `-b` `fit:B` (closes gaps while a round is saved within B fetched bytes), and `whole` (no index wave). Fetches
                          # only sidecars and the kept groups' page indexes (cached under `-c`); gets and bytes match live `lv-*` spans exactly
                          # `-s 256,512,1024` (+ `-F` sidecar row-group sizes): a table per mode, today / held page indexes (cold,
                          # colo warm, warm) / the sort cut in small groups with no page index, from the real file's page indexes
dt-cloud history run -i JOB_ID -r SERVING_STORE -w WORK  # One `/api/admin/history` job (`history_jobs.py`, spec `scan-thinning.md`): a
                          # thinning preview (scores, protections, the removal sequence) or a candidate build (fresh interval + static
                          # generations over the retained scans, verified, an immutable `history/versions/<id>.json`). Never moves a CURRENT
dt-cloud vm-pack build -o STORE [-w WORK] [-f FSB] [-k N] [-C K=COL,…]  # VM mode's pack (specs/vm-mode.md §6): the store's
                          # current interval-store generation + newest manifest mirrored, `fsb pack-slim -C`ed (bench/full-scan;
                          # `-C`: the store's class columns by class id, default this checkout's `interval_store.CLASS_COLS`, at
                          # most 3, class 1 the rest of `size`; the pack records each slot's class, `vmd` maps requests through it), published
                          # as `vm-pack/<gen>/<manifest>.fsb`, then `vm-pack/CURRENT.json`; a no-op when the pointer names them;
                          # older packs past `-k` deleted; a newer manifest landing meanwhile leaves the pointer alone.
                          # `vm-pack submit -o STORE …`: that build as its own Batch job (default spot n2-highmem-16, local SSD;
                          # `-m -S -d -M -i -a -L -P -e -s -X`), one id per pack (`vm-pack-<deployment>-<gen>-<manifest>`, a
                          # resubmit is a no-op), `component=vm-pack`, not waited on. Scan step `vm-pack` (opt-in): with
                          # `options.vm-pack.batch` (its keys = submit's options) it submits; without, builds in the task. `fsb`
                          # in the image: `job/Dockerfile` build arg `FSB=build` (default `none`). The
                          # server is `bench/full-scan`'s `vmd -c CONF [-s DIR]` (tenants' packs mapped; `/v1/view`, `/v1/shard`, `/v1/merge`,
                          # `/v1/series`, `/v1/status`, `/v1/sync`: a tenant's pack sync asked for, recorded as `DIR/<tenant>` at most once
                          # a minute, which the VM pilot's `disky-pack-sync.path` acts on; HMAC per tenant); `fsb shard PACK -n N` cuts physical shard packs. CI's `full-scan`
                          # job runs the crate's `cargo test` and the release `fsb` / `vmd` build (the Dockerfile's Rust).
                          # Pack format 2 (`fsb pack-format`; the pointer's `format`): the ages, each object version's `mtime`
                          # (+ `last_read`) and each directory's read days, so a view asking `ages` dates its nodes as the index
                          # reader does (specs/vm-mode.md §6.1, §7.2); a pack and a reader of different formats refuse each other.
                          # `vm-pack pull -o STORE -d DIR [-f FSB | -p N]`: the serving side's (the VM pilot's pack sync): the
                          # pointer's pack to `DIR/current.fsb` (sha256-checked, renamed into place) + `DIR/current.json`, only
                          # when its format is the one `fsb pack-format` (or `-p`) says this host's vmd reads (else exit 1, the
                          # held pack kept); `state` pulled | current (no-op) | none (nothing published)
dt-cloud scan box submit -a ACCOUNT -i IMAGE PROFILE  # A deployment's scan on the VM pilot's box (`scan_box.py`, specs/vm-pilot.md
                          # "A scan on the box"): PROFILE (its path in the digest-pinned IMAGE) rewritten for Nextflow's local
                          # executor (`box_profile`: one task at a time `-q`, DuckDB memory / threads capped at the budget `-B`,
                          # default `scan.slice`'s memory.max), the head one local job as ACCOUNT (the data bucket a gcsfuse volume,
                          # the existing disk `<tenant>-nf` its Nextflow cache and reports), recorded on /scans as `manual` (`-b` who).
                          # `-x ENV` drops a secret binding the account can't read, `-S STEP` a step; `-s SCAN -g GEN` resumes; `-n`
                          # prints the profile, spec and DAG; `-c` runs the same job as a check of its setup (mount, metadata
                          # server, a secret, `scan head -n`), no scan. `scan box report JOB`: per task, wall time, trace RSS and
                          # the cgroup's samples
dt-cloud local-job status|logs|cancel [JOB]  # The local job backend's jobs on this host (`$DISKY_LOCAL_JOBS`): states, each run's
                          # wall time / `memory.peak` / OOM kills, output, a cancel (TERM, 60 s; then the job's gcsfuse mounts,
                          # network and metadata server go). A local job's containers authenticate through a metadata server of
                          # their own (`job_metadata.py`), its tokens minted for the spec's account and refreshed while it runs
dt-cloud image-sha [-e SHA [-a]] [-j]  # The running image's source revision (`image_sha.py`): `$DISKY_GIT_SHA` /
                          # `$DISKY_GIT_DIRTY`, which the image build stamps (`dt-cloud image build` → `job/Dockerfile`
                          # `ARG`/`ENV` + OCI labels `org.opencontainers.image.revision`, `disky.dirty`). Prints `<sha>`,
                          # `<sha> dirty` or `unstamped`; `-e` exits 1 unless the image is that sha (or a ≥7-char prefix),
                          # clean (`-a` accepts dirty) and stamped. Job entrypoints (`scan head`/`step`, the
                          # `interval-store` stage tasks) log it
dt-cloud image build -c job/build.json [-m candidate|live] [-t TAG] [-D] [-a K=V]  # The scan job image (`image_build.py`,
                          # specs/job-consolidation.md §5; `job/build.sh` runs it with the deployment's `job/build.json`):
                          # this checkout's commit, stamped, `git archive`d by the config's `context` pathspecs, built by
                          # Cloud Build from `job/Dockerfile` (`build_args`: `SITE`, `APT_PACKAGES`, `UV_SYNC_ARGS`,
                          # `ENTRYPOINT`) to an immutable candidate tag (the sha's first 12; dirty `-D`: `-dirty-<time>`) in
                          # `repository` + `mirrors`; prints `<repository>@<digest>` each. `live` mode then promotes.
                          # `image promote TAG [-x DIGEST] [-s]`: `live_tags` moved to TAG's digest in each repository, then the
                          # config's `repoint` Cloud Run jobs / services updated to the first live tag. Refused while any of the
                          # project's in-flight Batch jobs (every location) names a live tag by tag: a scan head on it starts its
                          # later steps on the new image (jobs a coordinator pinned to a digest don't count). `-s`/`--mid-scan`
                          # promotes anyway, for a change that can't alter what a run's steps hand each other (text, alerts)
dt-cloud batch submit -c COMPONENT [-L REGION] [-b BUCKET]… [-X] [-t] [-e] [-r SECONDS] JOB_ID SPEC  # The shell's Batch submit, through `batch.submit_job` (the
                          # one place a job is created): labelled from `$DISKY_LABELS` + `-c` on the job and its allocation policy
                          # (`cost_labels.py`), in `-L`, else `$BATCH_REGION`. There is no default region (`deploy.batch_region`): neither
                          # set is an error, here and in `job status|logs|watch|metrics`, `batch-cancel` (`-r`), `sweep sync-progress`,
                          # `scan-run task`, and `job submit-listing` for a bucket `$LISTING_REGIONS` doesn't name. A job whose VMs
                          # (`allocationPolicy.location.allowedLocations`, else the region) run outside the location of a bucket it
                          # mounts (gcsfuse volumes) or names (`-b`) is refused (`batch.check_region`: one `buckets.get` per bucket
                          # per process; a multi-region bucket takes its continent's regions, a dual-region its two) unless
                          # `-X/--cross-region` (`job submit-listing -X` too; `$BATCH_CROSS_REGION=1` for the submitters with no flag:
                          # the static-names / interval-store runners, `scan-run task`). A bucket whose location can't be read is
                          # noted on stderr and not checked; a bucket reached only by URL and not named isn't seen.
                          # Idempotent (a scheduled submit): `-t` JOB_ID is a strftime template over UTC now (`scan-%Y%m%d`: one
                          # job per period, `batch.job_id_at`, checked against Batch's id rule), `-e` a 409 for that id counts as
                          # submitted, `-r` retries 429/5xx/connection failures (5 s doubling to 300 s) for that long, then exit 1
                          # (`SubmitFailed`); `-r` needs `-e`, since only the id makes a retry after a lost answer safe
dt-cloud soft-delete -b BUCKET… [-E ENDPOINT] [-o ROOT…] [-j]  # Each bucket's soft-delete retention now (`soft_delete.py`): GCS's (`NAME`, read with
                          # `storage.buckets.get`, and GCS restores nothing from a bucket whose policy is off), or an S3-style store's (`s3://NAME`:
                          # versioning plus the narrowest noncurrent rule; null = kept until purged). What a sweep's undo has to work with. `-o`: the day's `<ROOT>/<date>.json`; the opt-in scan step `soft-delete` writes it under
                          # `snapshots/soft-delete/` for each `gs://` and `s3://` source, and the site (whose own account can't read bucket
                          # metadata) reads the newest: a recorded undo on a bucket it shows off is "undo unavailable" (its control
                          # disabled, the route refusing), one on a bucket it doesn't name is "unverified". `sweep undo` asks GCS itself
dt-cloud monitoring-relay serve [-c slack] [-p PORT]  # Cloud Monitoring incidents → `disk-tree notify` (specs/monitoring-relay.md):
                          # a Pub/Sub push endpoint (infra `MonitoringRelay`'s Cloud Run service), each incident posted with the
                          # deployment's own bot (policy, condition, opened/resolved, documentation, incident link); 204 once
                          # posted, 500 to be redelivered. `render FILE` prints the sender and text for a notification's JSON (`-s` posts it)
dt-cloud diff-bench -a BEFORE -b AFTER [-S STORE] [-v DATE:PATH]… CASES  # The table a store-layout change ships with (no CURRENT move
                          # without it): the browser's diff + map requests (diff-check's CASES, `-v` views) on two hosts, each
                          # cold (`-n` random w×h cache buckets no page asks for) then warm (`-s`: also each diff's `summary=1`, which no page asks); per request kind, median cold
                          # `Server-Timing` total, the paired Δ (B − A), B-slower count + sign-test p; answers must agree
                          # (totals, rows, nodes). Same reader flags on both (`DIFF_DESCENT` moves the tier). Exit 1 on an error
                          # or a disagreement, 2 if B is slower (p < `-p`); `-o` every sample as TSV
dt-cloud vm-bench -u HOST [-m max|delta] [-s] [-v DATE:PATH]… [-c TO[:FROM[:PATH]]] CASES  # VM mode against the index reader
                          # on one host (`be=vm` / `be=idx`, diffs at `-m`; `-s` each view path's `/api/series`, bodies
                          # compared), diff-bench's requests and cold buckets: per kind, the Worker's `mw`
                          # median per pin, vm/idx, `vmd`'s round trip and compute, warm walls, body KB, who answered; per
                          # request, the drawn sets compared (a view's named nodes, a diff's changed rows; `(other)` rests and
                          # unchanged rows set aside: `vm only` is the cell rule's, `idx only`/`differ` aren't expected).
                          # `-c`: the kinds `vmd` doesn't serve, once per pin. Exit 1 on an error or totals that disagree
disk-tree tiers plan SIDECAR P THR  # The reader's span selection run offline over a tier's `.groups.json`
                          # (phase 0's instrument): for `path` it mirrors `readRects` exactly (depth rect
                          # `dP+1..`, path range `[P/, P0)`, `b_max ≥ thr·atten^(d−dP−1)` per group); for
                          # `bysize` it is `b_max ≥ thr_min ∧ p_max ≥ P/ ∧ p_min < P0`. Reports groups
                          # selected, rows they hold, bytes (compressed chunks), and — from the parquet —
                          # rows that actually pass, i.e. the decode waste. `P` = `.` for the root; `-a`
                          # attenuation, `-d` max depth, `-t` tier (default: from the name), `-C` skips the
                          # count, `-j` JSON. Measured on a 20K-child flat dir at 2048-row groups: `path`
                          # decodes 10 groups / 20,015 rows for 1,250 answers, `bysize` 1 group / 2,048

disk-tree du URI          # Top-N heaviest children per level, from the freshest covering scan —
                          # `du -d1 | sort -rh` without a filesystem walk (-d depth, -n top-N,
                          # -a to include files, -j for JSON). Sizes are per-path block counts,
                          # so extents shared via APFS clones/hardlinks are charged to every
                          # linking path — see the caveat under Performance.
                          # Shows a `frees` column (true reclaim) when a `-x` reclaim sidecar exists

disk-tree reclaim PATH…   # What deleting PATHs would *actually* free: maps each file's physical
                          # extents (`fcntl(F_LOG2PHYS_EXT)`) and subtracts blocks the surviving
                          # partner roots still reference (`-p` adds one, `-P` drops the
                          # auto-detected uv/pnpm caches). macOS-only. Measured 2026-08-29:
                          # `oa/marin/.venv` reports 2.84 GiB, frees 249 MiB (91% cloned from
                          # `~/.cache/uv`); ~43 s, dominated by walking 756K partner files

disk-tree repos ROOT      # Delete-safety audit of git repos under ROOT (cleanup companion to `du`):
                          # size + dirty/untracked counts + whether every local branch is on a
                          # github/gitlab remote. `recoverable` = clean tree + all branches hosted;
                          # DELETABLE also requires zero untracked. `-r` filters to recoverable,
                          # `-m` sets a size floor (default 200M), `-j` for JSON

disk-tree worktrees ROOT… # The linked worktrees of the repos under ROOTs (`-d` levels deep), and what removing each
                          # loses: `GC` = clean, nothing untracked, no ignored file a tool doesn't rebuild (deps/build
                          # dirs like `node_modules`, `.venv`, `dist` are; `-r NAME` adds one) or that differs from the
                          # main worktree's copy, HEAD on a branch, not locked, no process working in it; else `REVIEW`
                          # with the reasons, which include a Claude session there within `-i` days (default 7). Its
                          # branch survives a removal, so unpushed commits on a branch aren't a reason. `-x` adds what
                          # removing each frees, and what its rebuilt dirs alone free; `-g` GC only, `-j` JSON
                          # A ROOT inside a repo's tree (`wt/cw`) audits that repo's worktrees at or under it

disk-tree growth [URI]    # What moved between two scans' path indexes (`-p`, the scan-id root, e.g.
                          # `r2://disk-tree/listing/laptop`): the deepest paths under URI (default `~`, `-d` levels)
                          # that moved by ≥ `-m` (256M), each parent's unexplained rest as `<dir>/(other)`, growth
                          # first, plus free space from each scan's snapshot `meta.json`. `-b` a scan id or a duration
                          # back (`3d`; default the previous scan), `-a` (default the newest), `-n` top-N, `-j` JSON

disk-tree tidy            # The laptop's scheduled cleanup (`aws/laptop-tidy`, LaunchAgent at 07:00 / 19:00): wrangler
                          # debug logs older than `-w` days (7), `uv cache prune` unless a running `uv` holds the cache
                          # lock (60 s; never forced), the `GC` worktrees under each `-g` root; reports scratch (`tmp/`
                          # entries untouched for `-s` days) and `growth` since the previous scan (with `-p`), to
                          # `-o` (`~/Library/Logs/disk-tree/tidy/<stamp>.txt`). Below `-f` free (60G): a notification
                          # naming the top growers. `-n` dry run, `-U` skips uv, `-N` no notification. No pnpm prune:
                          # it deletes every store file with one link, and pnpm's clones leave each at one

disk-tree overcount URI   # How much URI's apparent size overstates physical bytes (APFS clones +
                          # hardlinks). Per top-level child: apparent vs `exclusive`
                          # (ATTR_CMNEXT_PRIVATESIZE — bytes only this subtree holds, i.e. what a
                          # delete frees) vs `shared`. No open() per file; ~32K files/s. macOS-only.
                          # Measured 2026-08-29: `oa/marin` 18.7 GiB apparent → 3.92 GiB exclusive

disk-tree volumes [PATH]  # The APFS container PATH (default `/`) lives on: each volume's used bytes, mount
                          # point and snapshots, plus free space — what no walk shows (Preboot, VM/swap,
                          # Recovery, the sealed System volume, OS-update snapshots). `-j` JSON. macOS-only

disk-tree stage URI…      # Stage URIs for deletion into a shared open plan (spec staged-delete.md,
                          # CP1). The opt-in "delete" model: nothing dies by inaction
disk-tree staged          # List open plans (staged sets) + recent runs (-j for JSON)
disk-tree unstage URI…    # Remove URIs from every open plan
disk-tree undo RUN_ID     # Undo a deletion run: restore the objects it deleted where the store allows
                          # it (S3/R2 versioning — remove the delete-markers; local has no undo).
                          # Dry by default (report restorable scope); `-f`/`--for-real` restores. Records
                          # the run's `undo_state` (spec staged-delete.md CP5)

disk-tree dispatch [PLAN] # Execute a plan (id/name; default the open `Staged` plan): delete its
                          # staged URIs via the backend, or (default) dry-run + report bytes/objects.
                          # `-f`/`--for-real` deletes + closes the plan; records a run + per-URI bands.
                          # `-s`/`--serve` instead runs the CP4 drainer: poll the edge's D1 (the
                          # browser dispatched runs there; the edge can't reach user buckets) via the
                          # `CLOUDFLARE_API_TOKEN` and execute each enqueued run here, deleting through
                          # `backend_for` (`-i` base poll secs, `-o` once, Ctrl-C stops). Announces
                          # per-run results to Slack/Discord per the `delete:` block in buckets.yml
                          # (`chat`/`undo`/`database_id` + secret ENV VAR NAMES); needs `notify` for chat
```

**What `batch.check_region` can't see:** it reads a spec's gcsfuse mounts and the buckets `-b`/`buckets=` name, at `batch.submit_job`, so a job's region is checked only that far. A bucket the job reaches only by URL (a `gs://` path in its script or args, not mounted or named) isn't seen; name it. Nor is any job that doesn't go through `submit_job`: Nextflow's tasks (its `google-batch` executor posts them), the site's REST submits (`_lib/sweepDispatch.ts`, `_lib/cwBatch.ts`), `BatchCron` bodies (Cloud Scheduler posts them; `BatchCron` checks only their labels), and raw `gcloud batch jobs submit`. Those keep a job beside its buckets by configuration alone.

### Site (`site/`) and widget packages

`site/` is the hosted/serverless app: Vite + React + TypeScript, with Pages Functions over R2 / GCS +
D1 (disk.rbw.sh, r2.rbw.sh, the gcs/cw deployments). Its chart-lib-free DIY-SVG/canvas widgets come
from two workspace packages:
- **`@open-athena/treemap`** (`packages/treemap/`) — the SOTA treemap core + layout/color primitives:
  `<Treemap>` (SVG + canvas renderers, shared-edge tiling, dust texturing, per-cell `ring`
  emphasis, hover/pin events), `<VoronoiTreemap>` (`/voronoi` subpath), `useHoverPin`, `squarify`,
  `DEFAULT_PALETTE`/`ageFade`/`parseQuery`, `styles.css`. Disk-agnostic; the intended external
  consumer (e.g. file-tree) pins this.
- **`@disk-tree/react`** (`packages/react/`) — `<TimeSeries>`/`<BytesOverTime>` built on the core
  (which it re-exports for back-compat).

The scan's `digest` step is its own DAG task right after the interval-store append (`scan_dag`: `digest early`), not a post step at the run's end: it reads the snapshots' `meta.json` and the site's map of the scan, nothing `index-sync` or static-names writes, so the thread doesn't wait on the search index. It converges once the site has the scan for every reader: 120 s past the append (its interval-store state's caches) and its scan list naming it (`on_map`, asked for up to 240 s). A run whose append didn't land (deferred, busy, failed: the run's record says), or whose site doesn't list the scan by then, hands it to the post task's `digest late`, after `index-sync` lists the scan, the early phase's note saying why (`handed off: …`); `digest late` also converges after an early call that failed, its phase's note saying both (`` converged after `digest early` failed …``). A message Slack refuses over its image (`invalid_blocks`: it fetches the plot's URL during the call) is sent again after 5 s and 20 s, in the site's converge and the job's. Post waits on the digest's task. Without the interval store it stays a post step.

Digest quotas change over time: a quota's `changes: [{at, bytes, name, short, why}]` is its schedule (the top-level value is the one before the first change; a future one is a known end, such as a grant's), and every reply, the alert and the OP measure each scan against the quota then in force (`Quota.at`), the OP's plot drawing each change in its span as a labelled rule. A change due within `quota_notice_days` (30) is named in each clause (`0.1T private from 2/10`) and raises the alert when the pool would be over it. A quota's `icon` (an emoji shortcode) marks its pool before the bucket's name in the OP (hf: 🌎 public, 🔒 private). Under a brief `quota_marks` (`circles`, `runway`, `runway-hue`, `arrow-chip`), a pool under `quiet_pct` (25) of its quota reads as just its share (`8% of 500T private`), no headroom; `quiet_pct: 0` gives every pool its headroom (hf). A single-bucket reply's pool lines lead with the pool's size and its change since the previous reply's scan (`614 T (+1.5) · 67.5% of 910T public (296.0 T free)`), as the OP's do. Digest and publish knobs: `dt-cloud digest -W KEY` writes only a month's preview bundle (`/admin/slack`), posting nothing. `-A DATE` (with `-n` or `-W`) renders as if the latest scan were the last on or before that day (its month unless `-m`): a new month's first OP, previewed. `/api/digest-reapply` re-applies the digest to chosen messages from `/admin/slack`, as a Batch job named by the `DIGEST_REAPPLY` var (unset: 503), or, for a dry run where the site converges the digest (`DIGEST_CFN = "1"`), as the site's own `digest-plan` Slack job (but a switch's preview); a dry run of the OP or of days also writes a thrds rewrite plan (`digest -n -j`), which the page reviews and applies message by message (`/api/digest-reapply/<job>/{plan,check,apply}`, receipts in D1 `thrds_rewrite_receipts`; specs/done/digest-rewrite-review.md). Each OP links the previous and next months' threads (`← October · December →`): once a month's OP is posted, the scheduled run edits only that line of last month's stored OP text (`digest.relink`, never a re-render), recording `prev_url` / `next_url` in its state; `dt-cloud digest-relink [-m A..B] [-n [-j PLAN]]` backfills every thread the same way (idempotent; `-n` prints each OP's diff). The site can converge the thread itself (specs/slack-in-workers.md): `DIGEST_CFN = "1"` (or `"shadow"` on a dev stack: it records the writes it would make and audits the thread against what it renders, writing nothing), `DIGEST_CONFIG` = `dt-cloud digest-config -T … -C …`'s line, `SLACK_DIGEST_CHANNEL`, and the job's grant as `DIGEST_CFN_GRANT` (a Discord twin also `DIGEST_DISCORD_WEBHOOK` and `DISCORD_BOT_TOKEN`); the scan's `digest` step then only drives it (`options.digest.cfn`: `dt-cloud digest-cfn`, `POST /api/digest/converge` a step at a time over a D1 `slack_jobs` row, recipe `slack-jobs`), and `options.digest.shadow: <dev URL>` runs a shadow after the job's own converge. Backlinks (`backlinks: true` in the digest config, `digest_backlinks.py`): the quota alert (live or resolved) and each daily reply get a line per public message elsewhere that links to or forwards it, one anchor-text link led by a link-coloured hook (`↪︎ #channel · who · M/D`: U+21AA U+FE0E, not the boxed emoji; unfurls off), from one `search.messages` a run for the digest channel's id (it matches pasted permalinks and forwards alike) under a user token, `SLACK_SEARCH_TOKEN` (`search:read`; DMs, private channels, the digest channel and the bot's own posts dropped; bind it to the digest step alone, `options.digest.secrets`). Kept in the thread state (`backlinks`, `resolved_alerts`) and carried by every later edit; the scheduled run also adds a closed month's new ones (`close_previous`), and `digest -n` previews them. The Python converge only: the site's (`DIGEST_CFN`) doesn't yet, and refuses a config that turns them on (`unsupported`) rather than drop them. `options.interval-store.publish_on_failure`: a failed append copies the scan's whole served set to R2, for a site that reads only R2 under `publish-r2 -S`.

### D1 schema (`site/schema.sql`)

One current-state file per branch (spec `done/d1-migrations.md`): new databases are created from it
(`wrangler d1 execute <db> --remote --file site/schema.sql`) and the tests build from it (`sqliteD1()`,
`conftest.d1_db`). A change is a recipe `site/migrations/<slug>.sql` plus `schema.sql` regenerated in the
same commit (`dt-cloud d1-schema dump site/schema.sql site/migrations/<slug>.sql -o site/schema.sql`;
`dt-cloud d1-schema check -p` verifies, and CI runs it); the recipe is applied to each of the branch's
databases (`--file site/migrations/<slug>.sql`; `cloud`'s only one is the r2 demo's `disk-tree-demo-db`),
then `git rm`'d. `dt-cloud d1-schema check -d <db> [-c <wrangler config>]` compares a live D1, read-only.

**Deleting D1 rows:** anything that can match more than a few thousand rows goes through `index_footer.d1_delete(table, where, …)` (≤ `D1_DELETE_ROWS` = 5,000 a statement, until one deletes none), never one `DELETE … WHERE`: D1 fails a statement deleting millions of rows (`7500 internal error`; gcs's `scan retire`, 2026-10-18).

### Cloud site auth routes (`site/functions/`)

One gate (`_lib/auth.ts`, `@open-athena/auth` over D1): `identify` → `Identity` (`via: session | grant | public`), `requireViewer` / `requireStager` / `requireAdmin`.
- `/auth/google` (+ `/callback`, `/onetap`) — Google OIDC → email session; `/auth/email/*` — emailed code / magic link → email session
- `/auth/oa` (+ `/callback`, `/client`) — "Sign in with OA" through OA's broker (`OA_LOGIN_*`, `specs/oa-login-rp.md`; unset: 404, no button) → email session. Where configured, the middleware sends a person's unauthenticated page visit there once with `prompt=none` before the wall (`_lib/silentSignIn.ts`; never a crawler, `fetch`, `?key=`/`?og=` link or public deployment); `/api/auth/logout` suppresses that until they click it or complete any sign-in. A completed one leaves a signed `oa_login_who` cookie (`rememberAccount`, outliving sign-out like Google's hints): `/auth/oa/client` returns that account with its profile's name and face, and the wall's button becomes "Continue as <them>"; when it covers every Google account remembered here, Google's slot shrinks to "Use a different account" (Google's chooser)
- **Preview hosts** (`isPreviewHost`: exactly one label under `PAGES_SUBDOMAIN`, the project's `pages.dev` subdomain: a PR's `pr-N`, the `dev` alias, a deployment hash; never a custom domain): OA sign-in only through the broker's preview client (`OA_LOGIN_PREVIEW_CLIENT_ID` / `_SECRET`, Preview environment only) with `redirectFromOrigin`, else none (404, no button; never the deployment's own client), and no silent `prompt=none` attempt
- **`AUTH_HOST_COOKIES = "1"`** (default off; switching it signs everyone out once): on https, the session (+ its `_rs` handle), both nonces and the Google hint are `__Host-` named (`cookieNames`), so the gate reads only `__Host-oa_auth` there; `gateFor(env, request)` needs the request for it
- `/api/auth/*` — the package's routes: `whoami`, `exchange` (`?key=` share link → grant session), `logout`, request-access, admin grant/request/log console
- `/api/token` — a session's personal agent token (a non-expiring Bearer grant, the base scope only; grants can't mint one)
- `POST /api/app-link` → `GET /auth/app-link?token=` — the macOS app's sign-in hand-off ("Open in disky" in the user menu): a session mints a single-use, 60 s grant for its own email + scopes (same-origin POST only); the app's webview redeems it into an ordinary email session and the grant is revoked. Contract: `specs/app-link.md`

**Service links** (`grants.service`, recipe `grant-flags.sql`): a job's grant, never a person's (the package refuses one with an email). `dt-cloud job-token` mints with it set; `/admin` Share links mints one ("Service account") and toggles it on existing rows. Its activity (`_lib/activity.ts`) posts nothing routine to `#<deploy>-admin`: a notable burst posts red, why first (`🔴 3 errors`: ≥ 3 errors, any refused request, a client its earlier sessions didn't use), and the next clean one after a red posts green (`🟢 clean again`), as `<name> (service)` with a fixed service face; every burst is still kept for `/admin/activity`. Its refused requests (expired, revoked, disabled) reach its activity as `denied` events through the gate's audit sink (`auditWithActivity`). These are `@open-athena/auth/activity`'s service defaults, so moving onto that feed changes nothing visible.
- `/api/admins` — the admins (`/admin`'s "Admins" section): every path to the `admin` scope (the list's rows with who added whom and when, the break-glass addresses, live admin-scope links, the staff domain where it is one), add / remove on the list, each logged to `admin_edits`; the last listed admin can't be removed
- `/api/admin/history` (+ `/history-adopt`) — admin only: scan-history thinning (`specs/scan-thinning.md`, `/scans#history`). `history` lists the preview/build jobs under `history/jobs/` and POSTs a new one to Batch (`dt-cloud history run`); dispatch needs every `HISTORY_*` job var + `GCP_SA_KEY`, `JOB_SA`, `GCP_PROJECT` (else 503, and GET says `enabled: false`). `history-adopt` CAS-moves this environment's reader pointer (`HISTORY_CURRENT_KEY`; unset: GET `enabled: false`, POST 503) to a verified immutable `history/versions/<id>.json`. With `HISTORY_CURRENT_KEY` unset, readers never read history (`_lib/historyVersion.ts`)
- `/a/<sha256>.<ext>` — **public, no gate**: a post's sender face (`_lib/publicAvatar.ts`), only bytes a Slack / Discord post stored in `public_avatars`, named by their own SHA-256: an activity post's (a profile's or grant's face, else an identicon seeded by an HMAC of the actor under `SESSION_SECRET`), or a person's face badged: a white-ringed disc in its corner (opaque: Slack flattens transparency to white) in the color of what they did (`_lib/badgedAvatar.ts`: a staged-deletion post's staged, dry run, dispatched, finished, failed, rejected/unstaged; an activity post's `activity`, an agent's tab's `agent`; resvg; the plain face when it can't be made); anything else 404s

**A store's `series_scope`** (`STORES_JSON`, `_lib/stores.ts`): a grant holding it beside the viewer scope reads that store's root-level `/api/series` (only `store=`; no `path`, `lens`, `o`, `cl`, `q`, …) and nothing else of a store its `scope` closes; never a public, anonymous or path-restricted caller (`api/series.ts` `summaryGate`, its table in `functions/gates.test.ts`). A summary reader's token (a fleet dashboard's) is base read + that scope.

**A path-restricted link** (a grant carrying `<tag>:hide:<prefix>`, `_lib/restrict.ts`): every route it can reach says what it gets in `functions/gates.test.ts` `RESTRICTED`. Blocked (`RESTRICTED_BLOCKED`, or by the route): whatever can't be filtered, including a name filter (`q=` on `/api/subtree`, `/api/diff`, `/api/series`: its sums count hidden hits) and an owner, class or lens scope at or above a hidden dir (`o=`, `cl=`, `lens=` on the same three: its sums break down what's hidden; under one is a 404, as unscoped). Filtered: the plain views, `/api/annotations`, `/data/rules.json`.

**Who is an admin:** one function, `isAdmin(env, email)` (`_lib/auth.ts`); `scopesFor` puts the `admin` scope on a session by it, so `requireAdmin`, `Identity.admin`, whoami and the client's admin UI follow. Nothing acts from Slack, so no authority rests on a Slack profile's email: the staged-deletion thread links to `/staged`, where dry runs, deletes and unstaging are, and a click on a button still in an old message (`slack/actions.ts`) is only told that. With `ADMIN_LIST = "1"` an admin is an `admin_emails` row or a break-glass address (the secret `ADMIN_BOOTSTRAP`) and nothing else: staff keep every other scope, an empty or missing list means no admins (never a fallback to the domain; `/admin` says so), and a listed address is admitted by the list. A row may carry the person's GitHub handle (`github`), so the list can be checked against a GitHub org's owners (`dt-cloud admins check`). Unset, the staff domain is admin (plus `admin_emails` rows where `ADMIN_EMAILS`). The only other admin is a grant holding the scope (`admin` or `*`), which only an admin could mint, and which with `ADMIN_LIST` nobody can: the gate's store (`grantStore`) refuses to insert one, whichever path asks (`POST /api/auth/grants`, a request's approval: 403), or to re-key one (`/rotate`), or to give one back access (a later or cleared expiry, a higher cap, sessions that outlive the expiry, re-enabling: 403; shortening and disabling pass); the grant the package mints by itself for an address the policy admits (`POST /api/auth/request`) goes in without the scope. A live admin grant keeps working under the list, stays on `/admin`, and can be revoked. Agent tokens never carry it. `functions/gates.test.ts` enumerates every Functions route and asserts its gate per identity: a new route needs a row there.

**Rolling out `ADMIN_LIST`:** merging changes nothing while it's unset, and `/api/admins` edits the list from the merge on, recipe applied or not (without `site/migrations/admin-list.sql` it stores no GitHub handles). To turn it on:
1. Apply the recipe, seed the list on `/admin`, and check it (`dt-cloud admins check`).
2. List the live admin grants (`/admin`'s Admins section, "link" rows; `created_by = 'policy'` rows are ones the package minted for a request, whose token nobody was given) and have them revoked. Each is an admin whatever the list says.
3. Set `ADMIN_LIST` and `ADMIN_BOOTSTRAP` on **every environment sharing that D1, at the same time**, prod and dev stack alike: a dev stack on prod's D1 with the list off lets every staff sign-in edit the list from dev.

## Development

Shared work done on a deployment branch is its own commit, subject prefixed `[cloud]`, with no deployment defaults; send its sha to the root `disky` session when committed. Config and wiring are separate `[<deploy>]` commits. An unsent `[cloud]` commit is how a fix stays on one deployment.

Every cloud resource carries cost labels (`app=disky`, `deployment`, `component`). Submit Batch jobs through `dt-cloud batch submit -c COMPONENT` (or code that calls `batch.submit_job`), which labels them from `$DISKY_LABELS` and refuses a job without them; a raw `gcloud batch jobs submit` or `gcloud compute instances create` without `--labels` is denied by each session's project auto-approve rules. `dt-cloud cost-labels audit` lists billed Batch jobs that slipped through.

Deploy sites and build release images only from committed source. `scripts/require-clean` refuses staged, unstaged and nonignored untracked changes; there is no dirty-source override. `site/deploy` checks again after building and records the verified commit. A deployment's image build (gcs/cw `job/build.sh`) uploads a Git archive of that commit, so concurrent working-tree edits cannot enter the image. Read-only deployment status and dry runs remain available on a dirty tree.

During ongoing implementation, treat a concrete bug report about the code we own as an implied request to fix it: reproduce, implement, verify, and coordinate the deployment handoff without requiring a second prompt. Honor explicitly read-only requests. Code-fix authority does not imply unrelated infrastructure applies, permission changes, or another session's live cutover. Report separately what is fixed locally and what is actually deployed.

When another agent sends a useful, in-scope handoff, proactively review, implement or adopt, test, and coordinate it. A review queue tracks work; adding an item is not completion. Prefer coherent shared-code picks over merging deployment branches, preserve unrelated changes, and leave deployment-specific applies and live cutovers with their owners.

**Checking a site in someone's browser** (Claude in Chrome, in their own profile): open the tab's first page with `?via=agent`. The tab keeps the mark until it closes (`site/src/agentTab.ts`: `sessionStorage`, the param dropped from the address bar), so its session logs as `via = 'agent'` and its activity posts to `#<deploy>-admin` apart from the person's own (`agent` in the line, the face badged with a robot), from production only: on the dev stack or a preview it's kept on `/admin/activity`, unposted (`posts`). A headless run sets a user agent containing `disky-agent` instead. A tab opened without it posts as the person; `?via=` with any other value clears the mark.

```bash
# Python setup — one uv workspace: the engine (root) + the cloud overlay
# (`cloud/`, package `dt-cloud`) share ONE `uv.lock` and one `.venv`.
uv sync                                                 # engine only
uv sync --all-packages --all-extras --all-groups        # engine + dt-cloud, every extra, test groups
disk-tree index .

# Site
pnpm install
cd site && pnpm dev
```

## Packaging / Distribution

`uv build` builds the engine's wheel (`src/disk_tree`; CLI only); there is no release workflow.
`dt-cloud` (`cloud/`) is a workspace member installed from the lock, not published.

## Data Flow

1. `disk-tree index /path` runs `gfind` or `aws s3 ls` (`capture` / `bulk-list` → `import` for the
   split and bulk pipelines)
2. Output parsed into DataFrame, aggregated by directory
3. Saved as Parquet, metadata recorded in SQLite
4. `dt-cloud path-index` / `disk-tree tiers` cut the path store; `dt-cloud index-sync` publishes its
   footers to D1
5. `site/`'s Pages Functions read the path store (row-group range reads) and render treemaps / diffs

## Config

Default paths (override with `DISK_TREE_ROOT`):
- `~/.config/disk-tree/disk-tree.db` — SQLite metadata
- `~/.config/disk-tree/scans/` — Parquet blob storage

**Blob storage is a search path, not a single directory.** The DB stays on the boot disk (small, always mounted); blobs may live anywhere on `config.scan_read_dirs()`, since `Scan.blob` holds a basename. Creating `<volume>/disk-tree/scans` on an external volume opts it in — no config needed — and it becomes the *write* target while mounted; unplugging simply drops it out of the search path. `DISK_TREE_SCAN_DIRS` (colon-separated, priority order) overrides discovery, and an explicit `DISK_TREE_ROOT` disables it entirely so tests and alternate profiles stay self-contained. A candidate under an unmounted `/Volumes/<name>` is never written to — that would silently create the directory on the boot disk.

A search-path entry may also be an **fsspec URL** (`r2://bucket/prefix`, `s3://…`, `gs://…`) — the remote-target story for a boot disk too full to hold scan output (spec `remote-scan-targets.md`). `index --to <url>` (or `DISK_TREE_REMOTE_SCAN_TARGET` + `-R`) writes a scan's blob there, and reads resolve it through the same search path — local dirs are checked first, so a local blob never costs a round-trip. `r2://` rides s3fs with the bucket's endpoint from `DISK_TREE_R2_ENDPOINT_URL` or its `buckets.yml` entry. Every parquet blob read/write goes through `blobfs.py` (the local-vs-URL seam); the reclaim sidecar and `--extents` are local-only and skip remote blobs. The shallow sidecar (`<root-stem>.shallow.parquet`, each chunk's top level, written by every hybrid save) follows the blob anywhere, and scan blobs are written in 64K-row groups so a `depth`/`path` pushdown over R2 fetches kilobytes.

**Cross-account credentials** — a `buckets.yml` entry (or `defaults`) may carry a `profile:` naming an AWS credential profile (`blobfs.bucket_profile`), so a source and a target in *different* accounts each authenticate with their own key inside one `index --to` run. It threads to every S3/R2 seam: the `s3fs` blob IO (`_s3fs(endpoint, profile)`), the `aws`-CLI lister (`S3Backend(profile=…)`), and the `boto3` bulk lister (`S3BulkLister(profile=…)`, `bulk-list -f`). No profile → ambient credentials (env / default profile), the single-account default. Cross-account needs per-bucket endpoints too, so leave `DISK_TREE_R2_ENDPOINT_URL` unset (it globally overrides all per-bucket endpoints).

- `disk-tree scans dirs` — show the write target and every read dir, with blob counts (URL entries show reachability)
- `disk-tree scans move [DEST]` — relocate blobs between local dirs (no DB rewrite). Keeps each path's newest scan **and its chunk closure** on the boot disk by default (`-L` to move those too), so browsing the latest scan doesn't depend on the volume being plugged in

Stream-engine tuning knobs (env, all with measured defaults — see the constants block in `find/aggregate_stream.py`):
- `DISK_TREE_FLUSH_ROWS` — output row-group size (read-side: smaller = less fetched per directory browse, bigger footer)
- `DISK_TREE_PARALLEL_FINALIZE_MIN_ROWS` — below this the finalize stays serial even at `-j N`
- `DISK_TREE_SCAN_BATCH_ROWS` — pass-1 read-batch size (partition balance / seek granularity)

## Tests

```bash
pytest tests/                    # engine
cd cloud && pytest               # dt-cloud (same venv; sync with --all-packages first)
```

Test fixtures in `tests/data/` (mock gfind/s3 output → expected parquet). CI and the job images install `--frozen` from the workspace lock (`deploy/sheet-mirror/Dockerfile` is the reference recipe: `uv sync --frozen --no-dev --no-editable --package dt-cloud --extra …` into `UV_PROJECT_ENVIRONMENT=/usr/local`); a plain `pip install .` resolves fresh and ships pins the tests never ran.

## Performance

- Depth column enables parquet predicate pushdown (only load needed rows)
- `StorageBackend.load(path_prefix=)` pushes a subtree restriction down to parquet row-group pruning (rows sorted `(depth, path)`); wired into `du` / `scans` / staged-delete reads
- Denormalized stats avoid parquet reads for the scan list
- The site reads the path store by row-group range reads, planned from footers in D1 (`index-sync`)

**Sizes are per-path, not per-extent.** `gfind -printf '%b'` reports blocks allocated to a *path*; APFS clones (reflinks) and hardlinks let several paths share one set of extents, and each linking path is charged the full amount. So a subtree's reported size is an upper bound on what deleting it frees. Measured 2026-08-29: deleting 35 dormant `.venv` dirs totalling 16.9 GiB freed 9 GiB — uv's default macOS link mode is `clone`, so the remainder stayed live in `~/.cache/uv`. Clones are invisible to `stat` (distinct inodes, `nlink == 1`), so inode/link-count bookkeeping catches hardlinks only — and hardlinks are nearly irrelevant here: a census of `$HOME` found `nlink > 1` over-counting just **4.3 GiB of 385.9 GiB (1.1%)**, which is why `%i`/`%n` are *not* indexed. `disk-tree reclaim` (extent intersection, for a custom keep-set) and `disk-tree overcount` (`ATTR_CMNEXT_PRIVATESIZE`, no open per file, for apparent-vs-exclusive) answer the question properly, on demand. The whole-*volume* overcount is free without either — `df` counts shared blocks once, so `apparent_total − df_used` is the number, but only for a scan that covers the entire volume (a subtree's apparent can't be compared to the volume's `df`); for a subtree, `overcount`'s `Σexclusive` is the physical footprint.

## Deployments: parity by default

Every deployment (gcs, cw-s3, r2, hf, the r2 demo, …) ships the current full feature set. A new deployment, or a feature landing on `cloud`, reaches each of them without being asked; only a store that can't support a feature skips it, and its deployment spec says which and why. The baseline today:
- **Hosts:** prod and a dev stack: `dev.<host>` (a `branchAliases` CNAME onto the Pages branch `dev`), wrangler's `[env.preview]` with prod's bindings, preview-env secrets, every origin + callback (prod, dev, the `pages.dev` alias, localhost) on the Google OAuth client.
- **Auth:** app sign-in (Google OIDC + emailed codes), staff domain, admin console, personal agent tokens.
- **Serving:** the interval store as the Map's path store (`PATH_STORE = "intervals"`, following `interval-store/CURRENT.json`, once `interval-store verify` / a `ps=iv` parity check passes on the first scans); search from the prebuilt static name index only (`FILTER_STATIC`, `NAME_SUMMARY_STATIC`, `FILTER_STATIC_HEAVY`, `FILTER_INDEXED_ONLY = "1"`), no per-scan search sidecars. Per-scan `path`/`bysize` sorts are on their way out (`specs/lean-scans.md`).
- **Job:** `scan-run supervise` (phases, alerts, `/scans` records, cost labels), `DT_TRIGGER` (`schedule` in the cron body, `manual` from hand submits; with migration `scan-run-trigger`): the run's and the scan's trigger (`/scans`, the digest's reply scan), `index-gc`, cache warm-up (`warm-cache`) and the serving probe (`probe -c`) after each scan, the Slack digest thread, the per-scan run thread in `#<deploy>-admin` (`nominal` in the scan-run profile; `dt-cloud scan-run nominal` previews it), and on a staging deployment the `staged-card` step (`dt-cloud staged-card`; the site's prod env names the job's grant in `STAGED_CARD_GRANT`, its dev stack does not).
- **GCP dispatch:** a site gets its GCP dispatch access through `gcp_jobs.SiteDispatcher` (`infra/gcp/`), one flag per capability: digest re-apply (`reapply`), sweeps (`sweeps`, `sweep_reads`).
- **Meta:** the "data behind this site" store (`STORES_JSON` `meta`) with its own static index.

A deployment's spec lists the baseline items it doesn't have yet as gaps, and those gaps are open work, not follow-ups to propose.

## TODOs / Known Issues

- Scheduled captures run at 06:00 / 18:00 through disky.app; the R2 success marker triggers the cloud ingest.
- S3 pagination not explicitly handled (relies on aws cli)
