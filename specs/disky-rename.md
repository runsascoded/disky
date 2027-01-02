# Finish the rename: disk-tree → disky

The project is **disky** (GitHub `runsascoded/disky`, the macOS app, the menu bar). "disk-tree" survives in the CLI, the Python package, env vars, config/log dirs, tab titles, docs, and every cloud resource name. Ryan (2026-10-17): purge it from all branches and deployments; pay the debt down incrementally, in each deployment, without thrashing anything before the big presentation (~2026-10-19).

## Principles

- **New names everywhere; old names keep working until every deployment has moved.** Each rename lands with a fallback (alias, env-var fallback, dir fallback), and a later step removes it.
- **New deployments are born "disky".** Stack examples and defaults name new resources `disky-*` now. Existing stacks keep their names (pinned in each `Pulumi.<stack>.yaml`) until their own migration step.
- **Driven from `cloud`**, merged down (`cloud` → `local` → m3/app; `cloud` → gcs/cw-s3). Each deployment's spec lists the steps it still lacks as gaps.

## Steps (roughly in order; each is independently shippable)

### 1. User-facing (low risk, do first)
- **Tab titles / page text:** `disk-tree — <label>` → `disky — <label>` (`site/src/stores/*.ts`, `stores.ts` `hostStore`, OG card site names, `index.html`, sign-in wall copy).
- **Trash folder:** `~/.Trash/disky/` — **done** (`local` 56a7fe38).
- **Docs:** README, AGENTS.md/CLAUDE.md per branch, specs going forward.

### 2. One `disky` command
Today there are two: the Python engine CLI `disk-tree` (on PATH via the venv) and the app binary `disky.app/Contents/MacOS/disky` (`scan now`, `job scan|drain`, not on PATH). Merge them into one command a person types:
- The **app binary is the front door** (it is what an install ships, e.g. the M1 has no engine venv): `disky <cmd>` handles its own subcommands (`scan`, `job`, `connect`, …) and passes engine subcommands (`du`, `trash`, `reclaim`, `overcount`, `repos`, `dispatch`, …) to the engine. A bonus is that engine commands run as the app's children, so they inherit its Full Disk Access (`disky trash restore` can read `~/.Trash`).
- The app installs a `disky` symlink on PATH (`~/.local/bin/disky` or similar).
- The engine's console script becomes `disky-engine` (or similar; the app finds it via `disky.json`), with `disk-tree` kept as an alias until the LaunchAgents' and drainer's command lines move.
- Open question for the app session: how the app locates the engine (the `disky.json` `jobs` already name the venv's python).

### 3. Env vars and config/log dirs (with fallbacks)
- `DISK_TREE_*` → `DISKY_*`: one helper reads `DISKY_X` and falls back to `DISK_TREE_X` (warn once). Grep-driven, mechanical. Deployments' `.envrc` / job defs / secrets move at leisure.
- `~/.config/disk-tree/` → `~/.config/disky/`: no fallback and no merge (Ryan 2026-10-17: no back-compat with pre-disky installs). The code reads only `~/.config/disky/`; when it is missing and `~/.config/disk-tree/` exists, the engine and the app refuse with the one command that moves it (`mv ~/.config/disk-tree ~/.config/disky`, with the scan/drain agents stopped). The old dir is not legacy: it is the live one today (`disky.json`, `disky-state.json`, the scan lock, `disk-tree.db`, `scans/`, written daily by the agents), so the move happens once per Mac, with the release that ships the new path. There is one install (this laptop), and cloud mode (stream the listing to the cloud, ~0 local disk/CPU) is the default going forward, with the local store (`disk-tree.db`, `scans/`) only for an opt-in offline mode; so the directory's contract is redesigned with that split rather than preserved, and the port can be rough. Before moving, rewrite any absolute `~/.config/disk-tree` paths in `disky.json` `jobs` and the agents' plists.
- `~/Library/Logs/disk-tree/` → `~/Library/Logs/disky/` (the app writes these; app session).

### 4. Code identifiers (mechanical)
- Python package `disk_tree` → `disky` (dist name `disk-tree` → `disky`). The `dt-cloud` command is `disky cloud` (Ryan, 2026-12-31; `cli-consolidation.md` P1: the `disky.commands` plugin, `dt-cloud` kept as an alias); its package `dt_cloud` → `disky_cloud` and dist `dt-cloud` → `disky-cloud` in the same commit (Ryan, 2027-01-01, #143).
- npm `@disk-tree/react` → `@disky/react` (dist branch `dist/react` frozen legacy already; `@open-athena/treemap` is unaffected), site package name.
- Do this in one commit on `cloud` (pure rename + import rewrite), right after a round of merges so deployment branches carry few deltas; git rename detection carries the rest.

### 5. Cloud resources (last; mostly invisible)
- **New deploys:** example configs (`infra/*/stack/Pulumi.stack.example.yaml`, `site/wrangler.example.toml`) default to `disky-*`.
- **Pages → Workers + Assets:** any deployment that has to make a new site project anyway makes a Worker with static assets (the project's default architecture, dOGI-friendly), not a new Pages project. m3: `disk-tree` / `disk-tree-dev` Pages → a `disky` Worker (+ dev), moving disk.rbw.sh / dev.disk.rbw.sh. Downtime is acceptable (~0 DAUs).
- **Renamable via Pulumi** (recreate, cheap): Batch queue / job def, CloudWatch log group, the capture queue + trigger Worker.
- **Not renamable in place:** R2 bucket `disk-tree` (new bucket + copy + new scoped token), D1 `disk-tree-m3-db` / `disk-tree-demo-db` (export → import). Do these only alongside another migration of the same store, or leave.
- OA deployments (gcs, cw-s3) already use `gcs-usage`-style infra ids; their user-facing strings follow steps 1–4 via `cloud`.

## Sequence

The presentation (~10/19) sets a freeze: until then, only changes no deployment can notice break, i.e. strings. Everything that renames something a process, job, cron or another session looks up waits until after it.

| when | step | where | who |
|---|---|---|---|
| now | 1: titles / page text | `cloud` (demo title, desc, objects note), `local` (laptop + capture titles), deployment stores on their next merge | root, m3; each deployment's own store strings (hf: `stores/hf.tsx`) |
| now | 3a: the env helper | `cloud`: `env("X")` reads `DISKY_X`, falls back to `DISK_TREE_X` (warns once); every engine read goes through it. No deployment sets anything new yet | root |
| after 10/19 | Rust crates/binaries: `dt-walker`/`dt-capture`/`dt-index`/`dt-serve` → `disky-*` crates in one `disky-core` binary; `DISK_TREE_WALKER` → `DISKY_WALKER` (`cli-consolidation.md` §4b) | app session |
| after 10/19 | 2: one `disky` command | app (`wt/app`) + engine console script `disky-engine`, `disk-tree` kept as an alias | app session |
| after 10/19 | 3b: deployments set `DISKY_*` | each deployment's `.envrc` / job defs / Batch env, at its own pace; the config dir moves to `~/.config/disky` (one `mv` per Mac) | each session |
| after a merge round | 4: `disk_tree` → `disky` package rename | one pure-rename commit on `cloud` right after every deployment has merged it, so their deltas are small | root, announced to all sessions first |
| last | 5: resource names | new deploys born `disky-*` now (examples); existing stacks only alongside another migration of the same resource | each session |
| after 2–4 everywhere | remove fallbacks | aliases, `DISK_TREE_*`; once every deployment's live image has step 4: the image-run commands to `disky_cloud` (`IMAGE_PKG`, `static-names.sh`, the site's sweep dispatchers), then the `disk_tree` / `dt_cloud` stubs | root |

Docs (README, AGENTS.md) follow each step: prose says "disky" now; command lines say `disk-tree` until step 2 makes `disky` the command.

## Status
- 2026-10-17: spec written (from disky-m3). Step 1: trash folder done on `local` (56a7fe38), laptop/capture tab titles on `local` (f9053265), demo title/description on `cloud`. Step 3a on `cloud`: `disk_tree.env` (`get` reads `DISKY_X`, else `DISK_TREE_X`; children are handed `DISKY_X`); every engine read goes through it (`ROOT`, `SCAN_DIRS`, `R2_ENDPOINT_URL`, `PARQUET_CODEC`, `NOTIFY`, `BACKEND`, `SCAN_BATCH_ROWS`, `PARALLEL_FINALIZE_MIN_ROWS`). No deprecation warning yet: it would only add noise until 3b gives deployments a reason to switch. The config dir waits for 3b (the rule is in step 3: a one-time move, no fallback).
- 2027-01-01: step 4 on `cloud` (#143, after every deployment merged b59d3f7c7): packages `disk_tree` → `disky`, `dt_cloud` → `disky_cloud`, dists `disk-tree` → `disky`, `dt-cloud` → `disky-cloud` (`uv sync --package disky-cloud`), every reference rewritten. The commands (`disk-tree`, `dt-cloud`, `disky`) are unchanged. The old import names stay as stub packages aliasing the new (`disky.renamed`: the modules themselves, and `python -m`), so job specs, scripts and commands that name them keep working, and commands an image runs keep naming `dt_cloud` (AGENTS.md "The old import names"): a site release and an image release are apart, and gcs's image moves per sha. Deployments: after merging, `git grep -nw -e dt_cloud -e disk_tree` over their own files; move any module still under `cloud/src/dt_cloud/` (hf's `hf_sweep*.py`) to `cloud/src/disky_cloud/`.
- 2027-01-02: commands an image runs name `disky_cloud` (`cloud` 67f11b9ba: `IMAGE_PKG`, `static-names.sh SRC=image`, the site's sweep and plan dispatchers), pushed once every deployment's live image had the rename. Every deployment then released it (site and image: r2, gcs, cw, hf), and none of their own files names the old packages; the Cloud Run bodies I read didn't run them (gcs's and hf's submitters keep a stale comment until their next `pulumi up`). But cw's I inferred rather than read: `cw-usage-snapshot-submit` isn't in cw's `repoint` list, yet it runs `scan:latest`, and its body, rendered by `BatchSubmitCron` at a `pulumi up` before cw's 943ba6f82, still had `from dt_cloud.scan_runs import TRIGGER_BY_RE` in its manual branch. cw's step-2 image broke every manual scan (18:42Z, `ModuleNotFoundError`); cw rolled `:latest` back to step 1 until a `pulumi up` re-renders the job. Before removing a shim, read every deployment's live Cloud Run job, service and Scheduler bodies (`describe`, then grep); a body keeps its last `pulumi up`'s text whatever the repo says. Then the stubs went: `src/disk_tree/`, `cloud/src/dt_cloud/`, `disky.renamed` and their tests. A tree staged before the rename (`dt_cloud`) is refused (`append_runner.task_pkg`), and a race clones only a `disky_cloud` compaction (`static_merge.RACE_COMPACT`).
