# Cleanup log

Running record of disk-cleanup passes on this Mac. Newest first. Each entry: what was scanned (free space before/after), what was deleted, and the **measured** bytes freed (`reclaim`/`overcount`, not apparent size).

## Pass (2026-12-31): 53 → 9.4 GiB free in 2.5 days; sessions' worktree and scratch cleanup; `growth` and `tidy`

- **Free by capture** (`disk_space` in each snapshot's `meta.json`, GiB): 12/28 11:28Z 53.2, 23:03Z 44.0; 12/29 32.9, 31.5; 12/30 16.5, 9.4; 12/31 11:06Z 11.5: ≈ 17 GiB a day. Swap 15 of its 16 GiB. The macOS 27.3.1 restart (12/28) gave back the staged update.
- **What grew**, 12/28 11:28 → 12/31 11:06 (`disk-tree growth -b 2026-12-28T1128`, `tmp/growth-1228-1231.txt`), ~ +40.8 GiB apparent: `hccs/njt/.claude/worktrees` +8.09 (subagent worktrees), `hccs/ctbk/.claude/worktrees` +4.55, `hccs/electeds/tmp/history` +3.34, Docker's VM disk +3.3 (the hccs `path` session's Linux Playwright runs, 12/29–30), `~/.cache/uv` +5.3 (mostly clones), new `~/c/jc-taxes` ≈ 7, odo's hub state and `tmp/` +3.7, Pulumi aws plugins 7.44/7.58 +1.7, pnpm store +0.9, Chrome profiles +1.7.
- **Wrangler debug logs** (`~/Library/Preferences/.wrangler/logs`, one per invocation in any project, ≈ 1,400 files / 170 MiB a day): deleted the 22,047 older than 7 days, **`df` +1.62 GiB**.
- **Not pruned:** pnpm's store (`pnpm store prune` deletes every store file with `nlink == 1`; pnpm imports into `node_modules` as APFS clones, so that is the whole store: ≤ 4.37 GiB exclusive freed and every project's next install re-downloads). uv's cache: `uv cache prune` waits on the cache lock, which odo's long-running `uv run --script … tail.py watch` holds for its whole life; `--force` could delete files a running script imports. Exclusive sizes (`overcount`): uv 23.1 apparent → 5.28, pnpm 17.6 → 4.37.
- **Sessions' own cleanup** (each asked to audit with `disk-tree worktrees ROOT -x`, remove only `GC` worktrees, and report): electeds 3.8 GiB (`tmp/history`, `tmp/munis` → NAS by `nas-offload`); hccs-www 630 MiB; r2 346 MiB (`wt/r2-picks`, an old venv, scratch archived); cw 0.24 GiB (4 `GC` worktrees; `wt/cw/tmp` is 10.8 apparent but 3.64 exclusive); hf 162 MiB (3 `GC`); disky root ≈ 1.5 GiB (27 worktrees: 4 `GC`, 23 whose only unique content was scratch, moved to `~/c/disky/tmp/wt-archive/` first; four detached HEADs kept as `archive/wt-*` branches). Waiting on Ryan in their sessions: gcs ≈ 6.0 GiB (incl. `site/tmp/prod-auth.sql` 2.3), agentsview ≈ 3.6 GiB, njt's 5 subagent worktrees, eml 1.31 GiB, ctbk ≈ 3.5, cw ≈ 3.4 more, hf ≈ 1.6 more. No session: `oa/marin` (15 worktrees, 15.9 GiB apparent, all idle ≥ 14 d, 3 `GC`), 380nwk (`alibi/tmp` 1.8, `www/tmp` 1.5).
- **New:** `disk-tree growth` (what moved between two scans' path indexes, by the deepest paths, with each parent's unexplained residual) and `disk-tree tidy` (old wrangler logs, `uv cache prune` when the lock is free, `GC` worktrees under `~/c`; reports stale scratch and the growth since the previous scan; a notification below 60 GiB free), run at 07:00 and 19:00 by `aws/laptop-tidy` (LaunchAgent `com.runsascoded.disky.tidy`). `worktrees ROOT` now takes a ROOT inside a repo's tree (`wt/cw`: that worktree and the ones under it); before, it found no repos there, so five sessions each audited all of `~/c/disky` with `-x` at once (≈ 3 min of CPU each).

## Pass (2026-12-25): 29.0 GiB free; my month-old scratch +837 MiB

- **Already gone when re-checked (12/25):** shmem's pre-upgrade copy of its 0.3.22 facts DB (`~/.shmem/tmp/upgrade-0.3.56`, 2.63 GiB): the shmem session made it by hand before the 12/20 upgrade (`shmem upgrade` keeps no backup), used it for an old-vs-new eval, and removed it ≈ 12/22 13:12; 16 KiB of logs remain. Homebrew's download cache (2.6 GiB → 43 MB): emptied 12/22 12:53 (its `.cleaned` marker), Homebrew's periodic cleanup or a session's `brew cleanup`; `brew cleanup --prune=all -n` now finds 141 B.
- **Deleted (Ryan's go):** 1,371 entries of this worktree's `tmp/` untouched for over 30 days, keeping the nine `log.md` cites: **`df` +837 MiB** (biggest: `scan133-local` 296 MiB, `laptop-capture` 145, `syslog-1114-all.txt` 93, `laptop-index{,2}` 139).
- **`pyrmts`, not moved (its session is working):** 1.12 GiB exclusive, of which ≈ 10 MiB is source. Stale scratch: `tmp/venv312` 267 MiB (65 d), `python/tmp/venv-pa21` ≈ 190 (78 d), `tmp/pip` 96 (94 d), old transcript reads (`read-*.jsonl`, `ctbk-tail-20m.jsonl`) ≈ 90 (90–143 d), `python/tmp/merge-bm` 44 (77 d); `wt/js-shard-validation-and-invalidation` 160 (idle 89 d, 158 of it `node_modules`). Live: `python/.venv` 161, `tmp/venv-pa22` 55 (2 d). No data files.

## Pass (2026-12-22): 18.6 → 20.0 GiB free; worktree, Playwright, Docker and scratch audits

- **Scans current:** the 12/21 18:02 and 12/22 06:09 captures both ingested. Their `disk_space`: free 27.3 GiB / swap 10.0 at 12/21 18:02, 20.9 / 11.0 at 12/22 06:09; live at 13:00, 18.6 / 13.2 (`sysctl vm.swapusage`), 20.0 / 15.6 at 14:20. Overnight growth, +4.5 GiB apparent (`tmp/du-diff-1221T2302-1222T1109.txt`): `hccs/crashes` +3.38, its three new worktrees (`pltly-bump` 1.38, `homicide-quality` 1.32, `region-stats` 0.61); uv +0.46; Homebrew upgrades (awscli, apache-arrow) net ≈ 0. Since 12/21 06:01 also Claude Code +1.27 (2.1.354 → 2.1.355).
- **Deleted, on Ryan's go:** `oa/disky-deep-dive` (`nas-offload drop` against its 12/12 snapshot) **+2.21 GiB**; Claude Code 2.1.349 (bundle + symlink, no process) **+314 MiB**. The three unreferenced `2.1.354@b8afcb8ba871.*` copies were already gone: Claude Code's updater removed them when it installed 2.1.355 at 12:48. Every other build (340–355) still runs sessions. The 1.44 GiB staged VS Code update installed itself 12/21 13:53 (1.151.1; ShipIt's cache is 96 KiB now).
- **Worktrees** (`disk-tree worktrees -x`, new; `tmp/wt-audit-1222.{txt,json}`, marin + agentsview + disky): 15 clean and dormant (`GC`, ≈ 1.1 GiB frees: marin's `grafana-alert` 0.36, the rest ≈ 60 MiB checkouts; `disky/tmp/hf-pick` and marin `wt/will-tomol` hold detached commits on no branch). Everything bigger holds something of its own, nearly always a `tmp/`, so stays by rule. Their rebuilt dirs alone (mostly `.venv`s, exclusive since the 12/20 `uv cache prune`): marin `storage-report` 2.45, `execution-pkg` 2.16, `iris-auth` 1.81 (uncommitted work too), disky `wt/app` 1.21, agentsview `merge-upstream` 1.07. The `.venv`s of `pnpm`/uv clones elsewhere free little (disky's side worktrees: ≈ 0.8 GiB apparent each, ≈ 0 exclusive).
- **Playwright** (`tmp/pw-links-1222.txt`): 8 chromium builds (1200 … 1248, ≈ 0.51–0.57 GiB each with its headless shell) + firefox 1532 / webkit 2311 (1.61.1's, 0.56). Locked versions: use-prms/site, awair 1.57 (1200); crashes, discord-agent 1.58.2 (1208); file-tree, pltly 1.59.1 (1217); ctbk 1.60.0 (1223; its link is a stale 1.57.0 dir); safe26 1.61.1 (1228); slidev 1.63.0 (1243; its `.pnpm` also keeps stale 1.60.0/1.61.1/1.62.1 dirs, the only link to 1234); qr, agentsview 1.64.1 (1248). All on 1.64.1 would leave one build: ≈ 4.2 GiB.
- **Docker Desktop:** `docker system prune -a` reclaims nothing because the only content is buildx's builder (`moby/buildkit` 347 MB image, an 18.6 MB volume), which it keeps running. `Docker.raw` allocates 3.59 GiB; the app 2.09 GiB.
- **odo** (its session's own report; it asked to keep every odo path to itself): `~/c/oa/odo/tmp/resync` 2.9 GB → 7.4 MB at ≈ 18:45Z (odo 1d8b31d: resync deletes its working copies after each upload; a disky resync still needs ≈ 3 GB while it runs). At ≈ 19:00Z it deleted its November upload snapshots `tmp/{disky-1116,disky,txs-1116}` (with Ryan's OK): `df` +1,517 MiB. `~/.local/state/odo` (3.0 GB) is its search indexes, kept. Transcripts and `~/.agentsview/sessions.db` stay until `specs/tx-archive.md`'s trim (≈ 12.9 GiB), which waits on each org's bucket copy.
- **Scratch by age** (exclusive, `tmp/scratch-ages-1222.txt`): 18.7 GiB untouched > 30 days across 17 `tmp/` dirs, 13.4 of it disky's (root `tmp/` 3.43, gcs `tmp/` 3.55 + `site/tmp/` 2.44, cw 1.98, m3 0.80, app 0.67). gcs's `site/tmp/prod-auth.sql` is a 2.25 GiB dump of a production auth database, 79 days old.

## Pass (2026-12-20): 20.8 → 42.4 GiB free (Chrome caches + model, dev caches, `doors` to the NAS)

Each step measured as the `df` free-space change around it:
- **Chrome, 8.0 GiB.** Policies (user-level `defaults`, `com.google.Chrome`): `DiskCacheSize` 314572800 (300 MiB per profile's HTTP cache) and `GenAILocalFoundationalModelSettings` 1 (no on-device model). Deleted the HTTP caches (`~/Library/Caches/Google/Chrome/<profile>/Cache`) of the ten profiles not loaded (4.0 GiB) and `OptGuideOnDeviceModel/2025.8.8.1141` (4.0 GiB, no process had it open). The four loaded profiles (Default, 1, 3, 4: 3.5 GiB) keep theirs until Chrome restarts and applies the cap. Unverified: whether Chrome reads these policies from the user's preferences (`chrome://policy` is out of the browser tool's reach); check that the model doesn't return and the caches stay ≤ 300 MiB. Default size limit, from `net/disk_cache/cache_util.cc`: on Mac, ≈ 4% of free space, capped at 1280 MiB, per profile (`tmp/chrome-http-cache-1220.txt`). Code Cache (3.3 GiB) and Service Worker CacheStorage (Superhuman ≈ 9) are untouched.
- **Dev caches, 6.4 GiB:** older Pulumi providers (aws 6.79.1, 6.83.4; cloudflare 6.20.0, 6.21.0, 6.24.0; gcp 7.38.0) 2.40; `npm cache clean --force` 2.19; `uv cache prune` 0.90 (it removed 8.3 GiB of files, mostly clones shared with live venvs); Claude Code 2.1.337 + 2.1.339 0.67 (no process had them open; 340–346 still run 31 sessions); `brew cleanup` 0.13 (`tmp/dev-cache-clean-1220.txt`).
- **`~/c/nvr-archive/tmp/doors`, 7.36 GiB:** `scripts/nas-offload out` → `nas:/mnt/user/backups/m3/offload/2026-12-20/nvr-archive-tmp-doors/` (952 files, sha256-verified; one `__pycache__` file pruned), `OFFLOADED.md` left in place.
- **Insta360 Studio** (2.0 GiB) is root-owned: moving it to the Trash needs an admin password (Finder). Its empty root-owned settings folder `~/Library/Application Support/Insta360` likewise.

## Pass (2026-12-19): ingest broken since 12/17; where the rest of the disk goes

- **Every scheduled ingest since 2026-12-17 18:12 failed** (five: 12/17 18:12, 12/18 06:04 and 18:11, 12/19 06:03 and 18:10), each within ~30 s in `list_source`: `r2_profile` refuses outside "a Batch task", which since [cloud] 907565a19 it recognizes only by GCP's `$BATCH_TASK_INDEX`; AWS Batch sets `$AWS_BATCH_JOB_ID`. Rev 47's image (the 12/17 merge) was the first to carry it; the static-names compaction that day doesn't go through `r2_profile`, so it passed. Fix: [cloud] 9b02cb365 + its test fix dfdd544f4 (root's pick on `cloud`: 2f5e65529).
- **Deployed and caught up (12/20):** `pulumi up` → job def rev 48 (image `sha256:378e7e3e…`, from 5c10768f5; state fdeec0063). The five captures re-ingested by `aws/submit -w`, one at a time, oldest first, 23:32 → 01:28 local (≈ 20 min each; `tmp/reingest-1220.txt`). Each succeeded: snapshot + index + `index-sync`, static-names, and its interval-store manifest (all five in `2026-10-18T1014.c003/manifests/`, in order, before the 06:00 scan). /scans keeps each capture's failed run beside its manual one.
- **Free fell 20 GiB in 2.5 days** after the 12/17 page-out (each capture's `disk_space`: 39.3 at 12/17 18:12 → 31.7 → 27.2 → 24.5 → 22.7 → 19.0 at 12/20 06:02): swap 10 → 19 GiB, files ≈ +11 GiB physical. Apparent growth 12/17 18:12 → 12/20 06:02 is +24.8 GiB (`tmp/du-diff-1217T2312-1220T1102.txt`); exclusive bytes of the biggest (`tmp/overcount-1220-growth.txt`): `oa/odo` 3.41 GiB (its `tmp/` resync output 3.34), `agentsview/tmp` 2.24 (`memspike/` 1.55), a staged VS Code update 1.44 (1.151.1 over the installed 1.150.0; installs when VS Code restarts), `cdf/www` 0.43; `~/.cache/uv` +6.1 apparent, mostly clones (`environments-v2` ≈ 3 MiB exclusive each); hccs +6.5 apparent (njt 1.8, crashes 1.7, ctbk 1.2, auth 0.9, electeds 0.7: other sessions' work, not measured); pnpm store +1.2.
- **Free:** 24.5 GiB at the 12/19 06:03 capture (its `meta.json` `disk_space`), 51 `claude` processes running. `~/c`: 222 GiB apparent, **114 GiB exclusive** (`tmp/overcount-1219-c.txt`): disky 26.6 (its `wt/` 21.3: gcs 9.3, cw 3.9), oa 26.3, hccs 22.9 (ctbk 5.75, crashes 5.67), agentsview 7.29, nvr-archive 7.45 (all `tmp/doors`), 380nwk 4.72.
- **Outside `~/c`** (`du -sk`, live):
  - Chrome ≈ 37 GiB: profiles 20.95 GiB (Service Worker CacheStorage ≈ 12, of it Superhuman's web app ≈ 9 across five profiles), HTTP caches 11.03 GiB (≈ 1.3 per active profile), `OptGuideOnDeviceModel` 3.98 GiB. Dormant profiles (joanne, cdonnelly, Chance Bean, GH OACamille admin): 0.86 GiB (`tmp/chrome-*-1219.txt`).
  - Signal 26.8 GiB.
  - Transcripts ≈ 28 GiB: `~/.claude/projects` 15.96 (10.14 changed in the last 30 days), `~/.codex` ≈ 5.3, `~/.agentsview/sessions.db` 4.21, `~/.shmem` 2.44 (`tmp/tx-age-1219.txt`). Asked the odo session for a design for keeping them off-laptop.
  - Dev caches: `~/.cache/uv` 14.7 apparent / 3.43 exclusive; `~/.pulumi/plugins` 3.91 (2.40 in versions older than each provider's newest); `~/.npm` 2.81; `ms-playwright` 4.81; Homebrew `brew cleanup` ≈ 1.7. Claude Code flat binaries 2.1.337 / 339 (0.67 GiB) run in no process; 340–346 (1.2 GiB) still run 31 sessions.
  - Docker Desktop, last used 11/08: `Docker.raw` 3.6 GiB allocated + the app 2.09 GiB. Insta360 Studio 1.99 GiB (no recorded use), ChatGPT 1.87 (last used 11/08), WhatsApp media 2.44.

## Pass (2026-12-17): 37 → 15 GiB free in four days; back to 39 GiB, candidates toward 100 GiB

- **Free space:** 14.9 GiB (`disk-tree volumes`: Data 411.0 GiB, VM/swap 11.0 GiB). The path index grew +17.8 GiB apparent from `2026-12-13T2301` to `2026-12-17T1104` (`tmp/du-growth-1213-1217.txt`, `tmp/du-growth-sub-1213-1217.txt`):
  - `~/c/hccs/crashes` +9.27 GiB (`njdot/data` +4.25, `.dvc/cache` +3.84, `api/tmp` +1.18). The cache and `njdot/data` are clones of each other: the whole repo is 18 GiB apparent, **5.41 GiB exclusive**.
  - `~/.local/share/claude/versions/bundles` +4.85 GiB: 16 Claude Code bundles, mostly copies of 2.1.347. **12, 3.63 GiB**, are named by no version symlink and held open by no process.
  - Chrome +2.44 GiB, `oa/marin2` (new clone) +1.19, `380nwk` +1.35 net (`budget` → `www`).
  - Root's `~/c/disky/.claude/worktrees`: back to 103 worktrees, 48.3 GiB apparent, **9.61 GiB exclusive**. `scripts/worktree-audit` crashes on the one `prunable` entry. Sent to root.
- **Exclusive bytes** (`disk-tree overcount`, `tmp/overcount-1217-*.txt`): `wt/gcs` 9.29 GiB, `oa/marin/wt` 8.28, `wt/cw` 3.85, `hccs/ctbk/wt` 2.74 GiB. The 11 NAS-copied projects of 12/12: ≈ 30.7 GiB (12/08 measure). Chrome: `Library/Caches/Google/Chrome` 11 GiB (refills), `OptGuideOnDeviceModel` ≈ 4 GiB. Signal 26.8 GiB, left alone.
- **Root's agent worktrees (root, on this pass's ask): 99 of 105 removed, `df` 11.5 → 21.0 GiB free** (by root's count; 21.01 GiB here after, swap 14.0 GiB). Their non-cache ignored files (23,300, 3.6 GiB, mostly agent `tmp/`) went first to `nas:/mnt/user/backups/m3/offload/2026-12-17/disky-agent-wt-cleanup`, sha256-verified. Held 5 (2.9 GiB): 4 with commits on no long-lived branch or remote, 1 with an untracked `gh/`. `scripts/worktree-audit` no longer crashes on a prunable entry ([cloud] 17a4f74bd).
- **Orphan Claude Code bundles: 12 removed, `df` +3.63 GiB** (23.16 → 26.97 GiB free, 3,720 MiB). Re-checked first: the 12 `2.1.347@868551ef31b5.*` copies other than `347a6a60` (the one `2.1.347` names) had no open file (`lsof +D`) and no symlink; `overcount`: 310 MiB each, all exclusive. Kept 347a6a60, 348, 349, 351; the flat 2.1.337 / 2.1.339 (unused, 0.67 GiB) wait on a go.
- **The 11 NAS-copied projects, re-checked** (`tmp/overcount-1217-nas11.txt`): exclusive now oa/samudra 1.43, pulumi 1.28, awair 1.92, oa/disky-deep-dive 1.99, oa/tomat 2.61, hccs/tf 0.70, hccs/household-vehicles 3.72, oa/electrai 4.66, agentsview 5.74, jc-taxes 5.89, slidev 0.71 GiB (30.65 total). Two are in use since the copy: household-vehicles (commits through 12/16, 93 files changed, a Claude session and `pnpm dev` in it) and awair (a Claude session since 12/14, a new `specs/privacy-auth.md`); their NAS copies are stale. The other nine (25.0 GiB) have no file changed since 12/12, only idle shells in them.
- **Five projects paged out to the NAS, `df` +16.75 GiB** (on Ryan's go; 22.76 → 39.45 GiB free; ~4 GiB had slipped since the bundles, cause not looked at yet). `scripts/nas-offload drop` against their 12/12 snapshots, each re-verified on the NAS (`sha256sum -c`, `DIRS`) and unchanged locally: hccs/tf +0.74, oa/samudra +1.44, oa/tomat +2.64, oa/electrai +5.02, jc-taxes +6.91 GiB (`tmp/drop-*-1217.txt`). Each dir keeps an `OFFLOADED.md` with its restore command. Six tmux shells idle in tomat, electrai and jc-taxes since 12/09 stay where they are: a cwd holds no data, so `drop` now reports such shells instead of refusing.
- **`scripts/nas-offload` pages both ways** (on Ryan's go): `out SRC [NAME]` (copy + drop), `in NAME [DATE]` (the newest snapshot restored to its recorded source path, verified in a `.restoring` sibling before it takes the path; refuses over local content or below 5 GiB left; prints the lockfile reinstalls), `ls` (every snapshot, and whether its source is `out`, `in` or `gone`). `copy` is incremental: over a name's earlier snapshot, `rsync --link-dest` hardlinks unchanged files on the NAS and sends the rest. Tested end to end on a scratch dir against a separate NAS root (removed after): page-out, page-in, an incremental page-out of a changed, an added and a deleted file (the unchanged 2 MB file one inode in both snapshots), page-in of the newest, and each refusal.
- **Static-names:** the 12/16 06:03 and 18:00 and 12/17 06:04 ingests each failed the due level-5 compaction (`2026-10-15.c002 → c003`) with DuckDB out of memory in `finish_drill`'s measure (8.3 GiB cap), on job def rev 45. Every scan's own append published, so search covers them. On Ryan's go: the ten D1 recipes `disk-tree-m3-db` lacked were applied (`dt-cloud d1-schema check`: live == `site/schema.sql`; Time Travel bookmark before them in `tmp/d1-m3-bookmark-1217.txt`); `pulumi up` built the merged image (`f220559fe`, chunked measure) as job def rev 46; the compaction was resubmitted alone (`static-catchup`, `THROUGH=newest`, `DT_MEASURE_VERIFY=2`, 2 vCPU / 16 GiB), job `505f74bc`. It failed in ~5 min, before any work: `static-catchup.sh`'s `${SN_LAYOUT:-listing/laptop/{id}/…}` ends at the template's first `}`, so the layout came out `listing/laptop/{id/index/{gen}/path-index.parquet}`. A resubmit with `SN_LAYOUT` set (`a6812792`) failed the same way: the stray remainder is appended after any value. Fixed in `0ad0b8056` (the default through a variable); on Ryan's go a second `pulumi up` built it as job def rev 47 (`sha256:84964c67…`), and the compaction went again as job `81103c2b`. **It succeeded** (1h35m: mirror 211 s, `drill/measure/incremental` 1,169 s, upload 244 s; RSS peak 12.95 GiB of 16, work disk 58.4 of 120 GiB): `static-names/CURRENT.json` → `2026-10-15.c003` (141 scans). `DT_MEASURE_VERIFY=2`: the long measure was cut into 2 q ranges, both `cut = uncut` row for row (17,304 / 13,257 rows); the short one fit uncut. Root told.

## Pass (2026-12-12): back to 8 GiB free; worktrees removed, NAS offload, Superhuman caches

- **Free space:** 32.88 GiB on 12/08 → **8.04 GiB** on 12/12. The path index grew +29.3 GiB apparent from `2026-12-09T2307` to `2026-12-12T2314` (`tmp/du-growth-1209-1212.txt`):
  - `~/c/nvr-archive/tmp/doors/scan`: 7.45 GiB, a new project's scratch.
  - Chrome's `$TMPDIR/X/com.google.Chrome.code_sign_clone`: 7 copies of Chrome, one per launch, 14.6 GiB apparent. The six from before Chrome's update would free only 689 MiB (`disk-tree reclaim`, the rest is shared with the current app). Chrome deletes its own on a clean quit.
  - `/private/tmp/claude-501`: 3.2 GiB, mostly one session's scratchpad `mirrors/` (2.69 GiB).
  - Refills: uv +1.27, pnpm +1.23 GiB.
  - Swap went 19 → 11 GiB.
- **Root agent worktrees: 85 removed, `df` +7.45 GiB** (→ 15.37 GiB free). The 90 idle candidates from 12/08 were re-checked after `git fetch r o`: still clean and idle; 77 had HEAD on a remote ref, and 8 more had every unpushed commit matching a remote commit by patch-id. Five hold 8 commits that match nothing upstream by patch-id (`tmp/wt-unpushed-commits-1212.tsv`). Root found adapted counterparts on `o/cloud` / `o/gcs` for all but two throwaway TEST ONLY commits, archived their `tmp/` (1,389 files) beside ours on the NAS, and removed them too. Their ignored `tmp/` dirs (84, 10,777 files, 2.4 GiB) went to `nas:/mnt/user/backups/m3/offload/2026-12-12/disky-agent-wt-tmp/` first, verified by `sha256sum -c`. Root was told. (`scripts/worktree-audit` / `scripts/worktree-cleanup` exist and should have been used instead of `tmp/wt-audit.py`.)
- **NAS copies of 11 dormant projects** (`scripts/nas-offload copy`, under `nas:/mnt/user/backups/m3/offload/2026-12-12/`): oa/samudra, pulumi, awair, oa/disky-deep-dive, oa/tomat, hccs/tf, hccs/household-vehicles, oa/electrai, agentsview, jc-taxes, slidev (469K files, 24.6 GiB on the NAS, minus node_modules/.venv/caches). Every file passes `sha256sum -c`, and every directory set matches its `DIRS` manifest. The first version dropped empty dirs (113 in jc-taxes, 549 in awair); the script now carries them, and the 11 copies were topped up. A test restore of hccs/tf matched HEAD and its 9 uncommitted changes, and passed `git fsck`. Nothing local removed; that waits on Ryan's pick (≈ 30.7 GiB exclusive by the 12/08 `overcount`).
- **ctbk / crashes data:** handed to their sessions (moving untracked data and worktrees). dvx can't drop live, pushed artifacts, so `~/c/dvx/specs/drop-verified-local-copies.md` specs `dvx drop`, with `dvx drop -n` on crashes `njdot/data` and ctbk `s3/` as its acceptance test.
  - **ctbk (its session, Ryan's go there): `df` +5.19 GiB**, each step measured just before and after itself. `gbfs/data/{parquet,stations,wal}` + `r2/ctbk` (both fully on R2): +3.56 GiB. 8 clean, pushed worktrees via plain `git worktree remove` (branches kept): +1.62 GiB (rides-tl 0.77, www-cutover 0.22, deckgl 0.20, repair 0.16, station-drawer 0.15, the three audit-* 0.04 each; mostly pnpm-store hardlinks, so less than they looked). Kept: `.dvc/cache` + `s3/` (waiting on `dvx drop`), main-checkout `tmp/`, and 11 worktrees (alerts-cas in use; 2 with UCs; 8 with commits not on `h`). 32.74 GiB free after (crashes' and other moves were also landing).
  - **crashes (its session, Ryan's go there): `df` +4.26 GiB** (avail 34,327,056 → 38,788,704 KiB): the 8 `wt/` worktrees (plain `git worktree remove`, branches kept, scratch archived in `crashes/tmp/wt-archive`), `www/public/njdot/roads/` (identical to R2) and `batch/infra/.venv` (reproducible). Untouched: `njdot/data` (waiting on `dvx drop`); the NJDOT portal CSVs (1.47 GB, formerly `tmp/aashto-2025/2026`; on 12/13 Ryan made them first-class snapshots, archived and never deleted: now dvx-tracked at `njdot/data/portal/raw/<year>/`, pinned to a new private R2 bucket `crashes-private`; pushed 12/13 and verified by an independent listing, md5 + size for all 12; the local copies go with `dvx drop`, which needs to honour each output's pinned `remote: private` first, sent to the dvx session); `.claude/worktrees/agent-a9a898ef981a9a996` (HEAD on no remote), `tmp/wt-archive`, `tmp/proj`, `www/node_modules`. **36.99 GiB free after.**
- **Superhuman caches:** with Ryan's go and Chrome quit, `tmp/sh-cache-rm.py -x` removed the `:attachment:` and `:renders:` caches from five profiles: 7.63 GiB by `du`, **`df` +8.68 GiB** (→ 28.42 GiB free; the rest is Chrome's own clean exit, which also removed its current code-sign clone). `source` and `attachmentUploads` were left alone. Then, with Ryan's go, the six stale code-sign clones were deleted: **`df` +1.47 GiB** (→ 29.83 GiB free; `reclaim` had estimated 689 MiB counting the running Chrome's clone as a partner, gone by then).

## Pass (2026-12-08): tool caches, worktree audit, offload and Chrome findings

- **Free space:** 5.5 G at the start (`tmp/df-1208.txt`); 12.83 GiB after Ryan closed apps and Chrome windows; **32.88 GiB** after this pass. Swap (the VM volume) was 19.0 GiB; only a restart frees it.
- **Cleared, with Ryan's go, each measured by `df`:**

  | Step | Freed | Refill |
  |---|---|---|
  | `go clean -modcache` (`~/c/go/pkg/mod`) | 6.41 GiB | modules re-download on the next Go build |
  | `uv cache prune` | 4.22 GiB | wheels re-download as venvs need them |
  | `pnpm store prune` | 3.88 GiB | packages re-download on install |
  | Pulumi plugins: aws 7.44.0/7.54.0, cloudflare 6.14.0/6.20.0/6.23.3, gcp 9.23.0, random 4.21.2, tls 5.3.0 (none used since 11/09) | 2.73 GiB | a stack pinning one re-installs it |
  | `brew cleanup --prune=all` | 2.38 GiB | none |
  | `node-gyp` headers except 26.13.1 | 0.70 GiB | a native build on another Node version |

  Total **20.3 GiB**. Go's build cache (`~/Library/Caches/go-build`), cleared on 11/07, is back to 1.2 GiB.
- **Root agent worktrees** (`~/c/disky/.claude/worktrees`, 192 dirs): 82.6 GiB apparent, 16.6 GiB exclusive. 90 are clean, every commit is on another ref, and none was touched since 12/01: **7.48 GiB exclusive**. 37 of them hold ignored `tmp/` outputs (2.25 GiB) to archive before removal. Not removed yet. Lists: `tmp/wt-audit-1208.tsv`, `tmp/wt-candidates-excl-1208.tsv` (`tmp/wt-audit.py`).
- **Offload candidates** (exclusive): dormant projects `jc-taxes` 5.89, `agentsview` 5.74, `oa/electrai` 4.66, `hccs/household-vehicles` 3.7, `oa/tomat` 2.61, `oa/disky-deep-dive` 1.99, `awair` 1.92, `oa/samudra` 1.43, `pulumi` 1.28 GiB; `oa/auth` 2.17 GiB is DELETABLE (clean, fully pushed). The NAS was unreachable: Tailscale is stopped on the Mac.
- **ctbk / crashes data** (`tmp/overcount-ctbk-crashes-1208.txt`): crashes `njdot/data` holds 1,290 DVX-tracked zips, 1.27 GiB exclusive, the only local copies (its DVX cache is 22 MiB); its default remote is anonymous (`crashes-data.hccs.dev`). ctbk's `.dvc/cache` + `s3/` are ≤ 3.2 GiB together (they share 765 MiB of clones; remote `r2` on HCCS's account). Untracked: ctbk `gbfs/data` 2.54 GiB (4 days of April GBFS, untouched since 04-11) and `r2/ctbk` 1.01 GiB (08-07). Worktrees: ctbk `wt/` 4.1 GiB and crashes `wt/` 2.22 GiB exclusive.
- **Chrome** (31.4 GiB of App Support): **Superhuman ≈ 16.6 GiB**, most of it under its extension's origin (`chrome-extension://dcgcnpooblobhncpnddnhoendgbnglpn/`, `Service Worker/CacheStorage/a519c951…/`), not `mail.superhuman.com`'s, which is why clearing the site's data never touched it. Per profile, in five profiles: an `<account>:attachment:2` cache (5.2 GiB in all), `<account>:renders:11` (2.36 GiB), and a 0.9 GiB `source` cache (the app bundle), plus another 0.9 GiB bundle under `mail.superhuman.com`. Most attachment and render entries are over 30 days old, so nothing evicts them. Also `OptGuideOnDeviceModel/` (Chrome's on-device AI model), 3.98 GiB. Nothing in Chrome was changed. Evidence: `tmp/chrome-cachestorage-origins-1208.tsv`, `tmp/chrome-superhuman-ext-caches-1208.txt`.

## Ingest sizing + #42 (2026-11-13 → 11-15): `$DT_MEM`, search index current, grant flags

- **Free space:** 38 G free on 11/14. Nothing deleted this pass.
- **Static-names OOM:** re-ingest `99fe2aef` SUCCEEDED, but `static-names add` was killed with exit -9 on a carry after `2026-11-03T1626.m001`. Fargate's microVM shows the host's ~31 GiB in `SC_PHYS_PAGES`, so the merge sized DuckDB at 23GB on a 16 GiB task.
- **Fix:** `dt_cloud/task_size.py` makes `$DT_MEM` / `$DT_NPROC` size every stage (local ba3434241, cloud fc8755c22). The job def sets `DT_MEM=16GiB` and `aws/submit -m` passes its memory (1f35b57df). `pulumi up` on 11/15 built the image from ba1be94c6; the job def is at rev 45.
- **Search index caught up before the fix shipped:** the scheduled ingests drained the backlog, then compacted it into generation `2026-10-15.c001` (`CURRENT`, 11/14 00:02). The newest manifest is `2026-11-14T1112` (job `890a6ee4`), so the planned catch-up re-submit wasn't needed.
- **11/14 18:10 capture failed:** shard 3's PUT failed after 10 retries ("error sending request"). The whole walk had run ~15× slower than normal while the Mac crawled for unrelated reasons (memory, disk, thermal all fine; cause not found). It wrote no `_SUCCESS.json`, so no ingest ran.
- **Merges:** cloud fb6c53318 → local f5cfea3b7 → m3 69969edf7, with fix-ups in ba1be94c6. This brings in service-account links (#42) and `cloud`'s descriptive map-node names. m3 still carries no owner ledger, so `test_owner_carry.py` was dropped.
- **D1:** `grant-flags.sql` was applied to `disk-tree-m3-db` on 11/14 (the `grants.service` / `anon` columns). The site is not yet deployed on this merge; before deploying, run `pnpm install --frozen-lockfile` until root's f3950d4b3 lands.

## Ingest recovery (2026-11-11 → 11-12): failing Batch ingests, catch-up run

- **Free space:** 32 G free on 11/11 (13 G on 11/07). Nothing deleted this pass.
- **Why every ingest failed since ~10/18:**
  - the meta/host scan heads refused unlabelled runs, so the profiles now set `DISKY_LABELS`;
  - `static-names add` OOMed on the ~50-scan backlog, and the one end-of-run upload lost each attempt;
  - `age-store` OOMed reading one scan's 8 pyramids.
  - Fixed in 361c1ac45 (profiles, `static-names.mem: 9GB`, `age-store.mem: 6GB`, `aws/submit -t`) and rebuilt the image (32d10e93b).
- **Run records:** stopped old-image job `3ee2172c`. `dt-cloud scan-run reconcile -b aws` closed 10 stale `running` rows in D1. Causes included a Spot interruption and `CannotPullContainerError` on the old digest.
- **Catch-up job `889a6b5c`** (`aws/submit -t 28800`, capture `2026-11-11T23-12-22Z`): succeeded in 6.8 h.
  - The path index, interval store and meta run are current through `2026-11-11T2312`.
  - `history/m3-age` was built: 69 scans, all verified, 1.22 GB, `CURRENT`.
  - `static-names` failed again. It appended 33 scans in 3.8 h, then OOMed on `2026-11-02T2311` (`run_rollups`, 8.3 GiB cap, `-p 8`: Fargate's `cpu.max` is `max`, so `nproc` = the host's 8 CPUs). The end-only upload lost everything again, and the store is still at `2026-10-18T1014`.
- **Next:** `INGEST_PIPELINE=static-catchup` (db99486a2, needs an image rebuild) drains it in uploaded `add -t` chunks on a 4 vCPU / 30 GiB task. The shared fixes (upload per scan, threads on Fargate) are with root in `~/c/disky/specs/static-add-incremental-upload.md`.
- **`/api/age-pyramid` timings** on scan `2026-11-11T2312`, `bin_budget=64`, two requests each:

  | path | dev | prod |
  |---|---|---|
  | root | 6.4 / 3.9 s | 8.8 / 8.2 s |
  | `Users/ryan` | 4.5 / 3.3 s | 8.8 / 8.2 s |
  | `Users/ryan/c` | 2.0 / 1.6 s | 4.7 / 4.2 s |
  | `Users/ryan/Library` | 2.6 / 2.5 s | 5.8 / 6.8 s |

## Pass (2026-11-09 evening): verified NAS email move and safe JCT cache GC

- Ryan approved moving on the offload candidates, specifically the 380NWK email archive to NAS, and asked whether DVX can safely purge non-live JCT/CTBK blobs.
- **Email:** copied all **11 files / 7,595,688,473 logical bytes** from `~/c/380nwk/eml-gw` to `nas:/mnt/user/backups/m3/offload/2026-11-09/380nwk-eml-gw/data/`, below a private directory. Complete independent SHA-256 manifests match; `sha256sum -c` on the NAS passes for all 11 files. Both source/NAS message databases pass SQLite `quick_check`; `.eml/msgs.db` has **6,237 messages**, with the corpus through December 6, 2025. A small SQLite index was restored from NAS, byte-compared and opened in immutable read-only mode. Source rehash still matched and there were no open files before local removal. Preserved both SQLite stores and all account/UID/sync metadata on NAS; the old local directory now contains only `OFFLOADED.md` with the restore command. **Measured `df` gain: 7.075 GiB** (18.160 → 25.235 GiB available). NAS `SHA256SUMS` and `README.md` are alongside `data/`.
- **Ownership:** active Budget owner `codex-budget-01a10738` confirmed that `~/c/380nwk/budget` owns this data and its board-archive plan; `~/c/eml` owns the importer. Owner found no active writer or executable local-path dependency and received `budget/specs/email-archive-nas.md` plus Agent Mail 307/310. Keep the dated NAS snapshot unchanged; future pulls use a separate working copy. No fresh mail pull, send, publication or deployment was performed.
- **JCT:** ran the current DVX source's **local-only** safe retention GC (`-a -k 0 -s -f`): all six local branch-tip versions retained, every deletion candidate freshly confirmed in the configured remote, **32 local-only blobs / 18.8 MiB retained**. The final plan had **335 blobs**, **3.710 GiB apparent / 3.363 GiB APFS exclusive**; all 335 planned paths are gone and Git state is unchanged. **Measured `df` gain: 3.362 GiB** (25.219 → 28.581 GiB available). No remote GC. The earlier HEAD-only plan's 70,589 candidates were NOT applied; preserving other branches reduced the scope. Used the source checkout with the existing pipx S3-capable runtime through `PYTHONPATH`; no installation was upgraded.
- Post-GC membership audit confirms all **32 local-only blobs remain**, no unexpandable directory manifests, and **zero removed current-HEAD objects**. The 86 current-HEAD objects that are remote-only are disjoint from the entire deletion plan. Evidence: `tmp/offload-jct-membership-after.json` and `tmp/offload-jct-head-remote-only-keys.txt`.
- This pass's immediate gains total **10.437 GiB**. Final later check: **30.022 GiB available**, including concurrent filesystem changes. Saved manifests, full plans and measurements are `tmp/offload-*`; APFS candidate audit is `tmp/audit-jct-gc-plan.py` (read-only).
- **CTBK:** its current-HEAD safe GC upper bound is **2,314 blobs / 206 MiB logical**, before retaining other branches. Its earlier ~4.2 GiB offload estimate describes dataset outputs, not disposable cache. No CTBK deletion was performed. Read-only audit found no `.dvc`/pipeline metadata changes across its 20 worktrees. Broader metadata audits were stopped after the small upper bound was established.
- **DVX handoff:** `dvx/specs/live-cache-gc-audit.md` records workspace discovery including ignored nested test repositories, empty-manifest ambiguity, unnecessary history traversal for `--keep 0`, branch-tip/full-history scope confusion, and a suggested full-hash machine-readable plan. Source owner received Mail 312. No DVX source edits were made. Root/GCS retention requests 314/315 cover the next completed-development-data batch; no broad worktree or fixture deletion is authorized by those assessment requests.
- Branch audits refreshed: m3/local has **0 incoming / 357 outgoing** commits, base `e67979b92`; local/cloud has **270 incoming / 157 outgoing**, base `f25cf686c`. Shared source acceptance notice 275 was read; no parent merge, deployment or schema apply was mixed into the cleanup.

## Follow-up (2026-11-09): retained profiling evidence and tailnet access

- GCS retention reply 262 confirmed the three November 7 heap snapshots are disposable with replay inputs and instrumentation retained. Removed only `snap1.p2.heapsnapshot`, `snap3.p2.heapsnapshot` and `snap2.tree.heapsnapshot` from agent `aec3b36fe8980e781/tmp/runs`, under Ryan's existing conditional cleanup approval. All JSON timing/request records, response bodies, `tmp/rec`, scripts and result summaries remain. Response-body deletion is not approved by the retention assessment without verifying replay coverage; the whole `runs` directory must not be removed.
- Measured physical free space: **20.137 → 21.209 GiB**, an immediate **1.072 GiB** gain. No open files; all three heap snapshots are gone. Evidence: `tmp/cleanup-profile-*-1109.*`.
- Verified NAS access uses Tailscale: SSH alias `nas` targets `100.113.255.12`, its peer is online, and SSH + storage reads succeeded. `tailscale ping` reached it directly via the current LAN in 6 ms. Away-from-home connectivity has not been physically tested; it requires internet, Tailscale access and the NAS online. This confirms tailnet-based access now, not offline availability. No NAS data was written or offloaded.

## Pass (2026-11-07 evening): approved cleanup and durable headroom audit

- Ryan approved the four measured candidates conditional on the two agent scratch outputs being obsolete. Completed three: Go's build cache, the native app's Rust build artifacts, and the November 3 synthetic benchmark outputs. The November 7 profiling captures remain pending their GCS owner's retention check; they are not claimed obsolete.
- Before: **11.075 GiB available (98% full)**. Per-operation `df` deltas: `go clean -cache` **7.926 GiB**; `cargo clean --manifest-path wt/app/apps/tauri/Cargo.toml --target-dir wt/app/apps/tauri/target` **6.157 GiB**; generated `runs`, `pieces`, `meta` and `newp` below `.claude/worktrees/agent-a64ee0c4a6e8e92cc/tmp/pb` **1.564 GiB**. Sum of immediate deltas: **15.647 GiB**. Free after those operations: **26.384 GiB**; concurrent activity accounts for the difference from the sum.
- All targets were inspected and had no open files. The benchmark's optimization is committed as `babf3447`, with its recorded CI success preserved. All ten generator/benchmark scripts remain in `tmp/pb`; no source worktree or branch was removed. Go's cache is now 8 KiB; the Rust `target` directory is gone. Refill costs: slower subsequent Go builds and a full next native-app build.
- Retained: `.claude/worktrees/agent-aec3b36fe8980e781/tmp/runs` (**1.128 GiB exclusive**). Its November 7 memory investigation notes describe a candidate still awaiting stronger Worker measurements. Root has no dependency, but requested checking GCS before deleting sole evidence. Agent Mail 255 asks GCS; generator/instrumentation scripts, recordings, reports and summaries are all preserved. No NAS copies or further cleanup have been performed.
- NAS read-only check: `nas:/mnt/user` has **27 TiB free**; `/mnt/cache` has **886 GiB free**. Its RAM is **7.5 GiB**, so it is a strong storage destination, while large memory-intensive scans/benchmarks should continue using cloud workers/CI.
- Durable offload candidates, measured by APFS exclusive bytes: `~/c/380nwk/eml-gw` **7.074 GiB** (December 2025 email DB plus original messages); `~/c/jc-taxes/.dvc` **5.515 GiB** (versioned data cache); Citi Bike's `gbfs/data` **2.539 GiB**, `s3` **0.612 GiB** and `r2` **1.006 GiB** (archive only dataset outputs, preserving tracked code and DVC metadata). These are candidates awaiting offline-use preferences and verified recovery, not approved removals.
- Additional development-data review queue: root agent worktrees were **15.555 GiB exclusive** before this pass's 1.564 GiB removal; GCS `tmp` **6.255 GiB**, GCS site `.wrangler` + `tmp` **5.047 GiB**, CW `tmp` **2.314 GiB**, root `tmp` **2.917 GiB**. Archive completed inputs/reports or discard reproducible artifacts only after owner review; preserve source changes, untracked scripts and active local stores. Shared apparent sizes are not promised reclaim: Citi Bike worktrees report 14.843 GiB but only 2.647 GiB exclusive; pnpm's store reports 18.357 GiB but only 4.250 GiB exclusive.
- Proposed steady headroom: **60–80 GiB**. Keep active source/dependencies/current working data local; archive cold datasets and completed benchmark artifacts into dated NAS directories with manifests, checksum verification and a restore check before approving local removals. No automatic blanket pruning. User's offline-use preferences for Citi Bike/crashes, jc-taxes and the email archive are pending. Evidence: `tmp/space-*-1108.*` and `tmp/cleanup-*-1108.*`.

## Ingest recovery and disk audit (2026-11-07)

- Resumed the latest Claude m3 handoff after Ryan approved its four pending steps. Verified that live Batch revision 41 still used image `sha256:1352e64e…` and the two-hour timeout, while the required `DISKY_LABELS` profile fix was already committed in `dced3909`.
- Reviewed and applied the bounded Pulumi update: only the source archive/image rebuild and existing job definition changed. Revision **42** now pins image `sha256:03316a24e357ab963ea3659d1b5001a72a350afec80555407b888694cffa85c1` and permits **14,400 seconds**. The build-source diff was only `job/profiles/m3.yml`; CPU, memory, disk, permissions and secrets stayed at their existing settings.
- Submitted the specifically approved `2026-11-03T16-26-13Z` capture for re-ingest as job `7942cbc3-fa92-4278-ae75-d0ceffa81819`; its live log is `tmp/read-ingest-recovery-1107.txt`. Age-history verification and production site promotion remain dependent on that run's result.
- Read-only disk audit: Data volume free space was **16 GiB** at the new check (Claude's earlier check recorded 13 GiB); its saved APFS report had **3 GiB VM**, so the older 20 GiB swap diagnosis does not describe this pass. `~/c/disky` reports 137.2 GiB apparent, of which `.claude/worktrees` is **73.9 GiB apparent / 15.6 GiB exclusive / 58.4 GiB shared**. No new cleanup target was deleted; measured bytes freed by this work: **0**. Evidence is under `tmp/read-*-1107.*` and `tmp/read-audit-*-2026-11-07.txt`.

## Pass (2026-11-03): ENOSPC, 12 → 23 G free

- Start: **12 G free (98%)**; another session hit `ENOSPC`. Swap 19.3 of 20 GiB used. Since 10/21 (site diff 10/21 18:04 → 11/3 06:06): free −55 G; growth in `Library/Caches/go-build` (+11 G), `.claude/worktrees` (+7.2 G), `c/disky/tmp` (+6.6 G), `.cache/uv` (+5.4 G), `c/disky/wt` (+4.8 G).
- Deleted (each `df` delta measured):
  - `~/c/disky/tmp/cells*.duckdb` (10/25 bench databases, none open; the `cells_*.py` scripts and `*.out` timings kept): **5.60 GiB**.
  - `go clean -cache`: **5.85 GiB**. Refill: next Go builds.
- End: **23 G free (96%)**. Still open: restart (swap ~20 GiB), stale agent worktrees (2.84 GiB exclusive, root's call), `~/.cache/{codex-runtimes,puppeteer}` (1.55 / 1.04 GiB).

## Pass (2026-10-21): stale scratch and tool caches, ≈17 GiB

- Start: `df` swung 17 → 45 G free within minutes (swap: the `VM` volume held 19.8 GiB, 13.9 GiB used). Since 10/18's 52 G: `~` is 408 GiB (scan `2026-10-21T1023`), `wt/app/apps/tauri/target` rebuilt to 5.85 GiB exclusive.
- Deleted (each `df` delta measured):
  - `wt/gcs/.tmp` (DuckDB spill files from 9/14, no open handles): **1.02 GiB**.
  - `~/c/disky/tmp/{iv-drill-bench,worktree-cleanup-20261012,worktree-cleanup-20261018}` after review: the bench's results are in `specs/interval-store.md` §6; the kept agent tmp drafts are in git (except a retired serving-box bench table whose conclusion is in `specs/done/ch-postmortem.md`); the rest was parquet fixtures, a 2.48 GB local copy of the gcs D1, local miniflare state and a local-only `.dev.vars`: **3.52 GiB**.
  - Old Codex releases (every one not `current` and not running; standalone 0.162.1 kept, still running): **2.64 GiB**. Refill: none.
  - Cypress 15.18.1 / 15.20.1 / 15.21.1 (slidev pins 16.1.0): **1.89 GiB**. Refill: only a repo on 15.x.
  - `brew cleanup --prune=all` (reported 2.3 GB): **3.67 GiB** `df` delta, some of it swap noise.
  - `npm cache clean --force` + `~/.npm/_npx`: **4.54 GiB**. Refill: partial, as `npm`/`npx` run.
- End: **62 G free (87%)**, swap-dependent; ≈17 GiB by `df` deltas this pass.
- Owned elsewhere, not touched: `wt/gcs/site/.wrangler/state` (2.6 GiB), `wt/app` target (5.85 GiB), stale agent / side worktrees (~4–4.5 GiB), `hccs/ctbk/wt` (2.4 GiB). Superhuman's extension cache in Chrome's NBDx profile is 12.6 GiB.

## R2 pass (2026-10-18): the `disk-tree` bucket's per-scan copies, 47.9 → ~27.6 GiB

- Not the laptop disk: the bucket the site and pipeline write (`tmp/m3-r2-footprint.txt` before). Prod has served the interval store since 10/18 (`PATH_STORE = "intervals"`), so the per-scan `path`/`bysize` sorts had become mostly redundant with it (10.8 GiB vs its 0.78 GiB).
- Deleted:
  - `static-names/2026-10-14` (superseded by `2026-10-15`, referenced nowhere): 98 objects, **10.41 GiB**.
  - `retire` (manual "Scan now" run `45f7c098`, `keep: 7`, `execute: true`): the 22 scans 9/29 → 10/15T2210 passed their interval-store parity check, then lost their `path`/`bysize` sorts, footers and 9/29–30 coarse/by-user tiers, plus D1 rows (`bysize` 29 → 7, coarse 6 → 0; `path` pointers kept for the scan list). Dry run's plan 10.56 GB; per-scan index files now 3.69 GiB over 28 scans (age pyramids 1.84 GiB kept: the age bars read them). **≈9.8 GiB.** Retire took 51 min (the verify); from now on each scheduled scan retires the one falling out of the newest 7.
- Kept: `scans/` (3.2 GiB, the pre-capture `disk-tree index` blobs; the only copy of 9/06 and 9/27–28); captures (7.3 GiB, the 30-day raw window of specs/lean-scans.md §3, not yet expired by anything).

## Pass (2026-10-18): 19 G → 52 G free, no user data touched

- Start: `/` 19 G free (96%), from the 10/18 06:14 scan's map + diff (`c/disky/.claude/worktrees` +27 G, `wt/app` +13 G, `.cache/uv` 44 G since 10/03).
- `overcount` first: the 41 agent worktrees were 30.3 GiB apparent but **2.57 GiB exclusive** (92% shared: pnpm hardlinks / clones); `wt/app/apps/tauri/target` 12.1 of 13.3 GiB exclusive; `~/Library/Caches` 25.5 GiB (Google 10.1, ms-playwright 4.75); Docker 8.24 GiB; `~/.codex` 6.39 GiB; `~/c/disky/tmp` 5.27 GiB.
- Deleted (each `df` delta measured):
  - `cargo clean --profile dev` in `wt/app/apps/tauri` (debug only; release kept, disky-app ok'd): **7.94 GiB**. Refill: next debug build.
  - `uv cache prune` (unreferenced entries only; reported 35.6 GiB of files): **20.99 GiB**. Refill: only for packages no venv holds.
  - 37 agent worktrees (clean, every commit reachable elsewhere; plain `git worktree remove`; `tmp/`s kept in `~/c/disky/tmp/worktree-cleanup-20261018/`, 711 M; root ok'd): **1.85 GiB**. 4 left (2 uncommitted, 2 locked by root).
  - Playwright chromium + headless shell 1200/1208/1217 (awair, ctbk, crashes, discord-agent, file-tree; re-download on `pw-install`). Kept 1223–1248 because slidev uses 1223/1228/1234/1243: **1.51 GiB**.
  - Emptied `~/.Trash` (no `disky/` runs in it): **0.83 GiB**.
  - Docker: `docker system prune -a` (Ryan) freed 0 B, because the space was a `docker-container` buildx builder's state volume (`buildx_buildkit_friendly_visvesvaraya0_state`, 5.2 GB), which prune doesn't see. `docker buildx prune -a --builder friendly_visvesvaraya`: **4.88 GiB**; `Docker.raw` went from 8.1 G to 3.2 G allocated. Refill: the next local buildx build.
- End: **52 G free (89%)**, about 33 G recovered. Not touched: Signal (23 G, hands off), `~/.codex`, Chrome caches (refill fast), the 14 staged Downloads items (0.65 GiB, dispatch from the UI).

## Parent synchronization and palette routes (2026-10-13)

- Integrated committed cloud checkpoint `c56a1525` into local, retaining laptop support; advanced local to `7c2da9ba`, including the SSH capture, occupied-slot/timestamp and VM metadata picks. Merged that local checkpoint into m3 in `86a5d59b`, preserving guest path filtering, disk/VM diffs, capture labels and private deployment configuration.
- Published shared palette fix `51ff1c25` and viewer-local scan-run/health timestamps `642a7eec`. Searching `scans` now puts the page above individual snapshots, and page results expose their URL paths. Production `03d593cd` and dev `0812ea74` verified in RACx Chrome; `/scans` loads without console errors, with a local-time column. It has no AWS run records yet: recording/backfill remains a separate adapter task.
- Applied additive D1 migrations `0014`–`0018`. Broad parent engine/cloud/site/widget suites, m3 site regression tests, focused guest/palette/timestamp checks and workspace builds passed; logs and browser proof are under `tmp/`. GitHub CI for the pushed branch is being watched with `ghws`.
- Audits now understand cloud→local→deployment ancestry and report both incoming and outgoing candidates. Deployments run the parent audit automatically; instructions require it on resume and before/after merges. The root owner received the reviewed shared-pick queue and exact checkpoints in Agent Mail; cloud picks remain pending that owner's review.
- No new capture, cleanup, backfill or deletion was performed. The preserved 06:39 Oct 12 snapshot still reports **62 G free of 494 G**, **87.4% used**, and **25 K VM allocation** in SI display; those are at-scan measurements, not a current free-space check. Measured bytes freed by this maintenance: **0**.

## Scan timestamp display (2026-10-12)

- The picker already converts sub-daily UTC scan IDs to the viewer's local timezone: `2026-10-12T1039` displays as **10/12 6:39a** in Eastern time. URL IDs remain UTC so links identify the same scan for every viewer.
- Changed capture/publication hover details from explicit UTC to the browser's timezone, with an abbreviation (EDT/EST/etc.). The disk-capacity tooltip uses the same formatter, and NAS captures without APFS metadata now also show their capture instant in the scan tooltip.
- Production deployment `70f6f5fb` verified in RACx Chrome: **captured Oct 12, 2026, 6:39 AM EDT** and **published Oct 12, 2026, 11:17 AM EDT**. Preview deployment `41da71f9`; 31 scan-formatting/selection/grouping tests and the SPA/Functions build passed. Browser IDs had changed (RACx is currently 1, extension `1664fc9b-8a66-4fb6-a3a9-129ed600653c`); match the profile/extension identity again instead of trusting an old numeric browser ID. No disk cleanup performed.

## Reboot verification and VM display (2026-10-12)

- Ryan rebooted at 06:26:59 EDT. The scheduled 06:08 capture and requested 06:39 capture bracket it: VM allocation **32.0 GiB → 24 KiB**, physical free space **19.59 → 57.84 GiB** (increase **38.25 GiB**). Indexed file allocations fell by 7.4 GiB; those path-based counts exclude the separate VM volume and are not an additive physical-space accounting. The post-reboot `sysctl` swap counter was zero.
- Scheduled captures already record APFS volume allocations. Preserved VM allocation in `capture-meta`; annotated the two existing snapshots from their retained raw manifests. The capacity bar now labels “VM (swap volume)”, and Diff has a separate whole-disk physical comparison table. Older snapshots without a VM reading omit that row. The file-size history chart remains path-based.
- Rebuilt the ingest: Batch revision **15**, source archive `4f0be3df3c1503fd`, image `sha256:d49ab908c7546301450d85c3c7378c16f8140314090cd34ad43cce2a95b88a9c`. Re-ingest job `84108d80-8b72-4c5a-8cc2-a6c815f0a8b8` succeeded for the retained 06:39 capture; future scheduled captures publish VM allocation automatically. No scheduler or filesystem-walk change was needed.
- Dev Pages deployment `315d9b96` and production `584e8ba8` verified in RACx Chrome at `?d=261012-1039#diff`: physical free space +38 GiB, VM −32 GiB, separate from the file diff. Proof image: `tmp/vm-production-summary.jpg`. Checks passed: 22 capture/metadata/ingest tests, 736 site tests (one skipped), typechecks/build and whitespace checks.
- No cleanup targets were deleted by the agent; the before/after measurements reflect Ryan's reboot and other filesystem changes during that interval.

## Deployment maintenance (2026-10-11): preserve both daily captures

- Rebuilt the ingest image and activated Batch revision 14; production Pages deployment `14e9e8a3` includes the guest-key/path URL fixes. Captures now publish to UTC minute slots rather than replacing that day's snapshot. A different capture in an occupied slot is refused.
- Re-ingested the existing 06:11 and 18:01 local captures into `2026-10-11T1011` and `2026-10-11T2201`; both jobs succeeded. R2 metadata, D1 index rows and Chrome's production picker verified independent snapshots; the old daily snapshot remains readable. Physical free space at those captures was **29.54 GiB** and **24.41 GiB**, respectively; re-ingesting does not change these measurements.
- Fresh NAS array metadata capture (`/mnt/user`, 77,360 files) automatically triggered the new image and published separate NAS scan `2026-10-12T0232`. Recurring NAS scheduling remains the native app's independent-source implementation, with a concrete handoff in `wt/app/specs/m3-nas-deployment.md`.
- The hide-path guest check passed; both temporary test credentials were revoked and rejected subsequent authentication. No cleanup targets were deleted; measured bytes freed: **0**.

## Deployment maintenance (2026-10-05): restore scheduled scans and the drainer

- Both agents were still loaded through stale SMAppService registrations, with launchd exit 78 / launch-constraint failures. Re-registered them using disky's plain LaunchAgent plists; the drainer's D1 heartbeat resumed. Persistence across reboot remains unverified; the app worktree has a spec for detecting and migrating legacy registrations.
- Fresh whole-machine capture `captures/m3/root/2026-10-05T15-41-33Z`: 7,213,352 files, 37 shards, 286 inaccessible paths, 4m55s. `_SUCCESS.json` triggered Batch job `729919f9-161e-497e-95fb-f8970628ec64` six seconds later. The job succeeded, publishing R2 and D1 generation `202610051541` (8,140,733 index rows). `du -p` reads it back; `~/Library` is 121 GiB, including 72.9 GiB of Application Support and 9.83 GiB of Containers, so FDA coverage is present.
- Boot-container free space at capture completion: **58.0 GiB**. No cleanup targets were deleted; measured bytes freed: **0**.
- Retired `aws/laptop-scan`; the drainer's post-delete refresh now uses `disky scan now`, so scheduled and requested scans share the in-process capture and R2 trigger instead of submitting Batch twice.
- Published the 34 existing commits through `ab8e3098` to `r/m3`; GitHub CI run `37336199262` passed. All 597 site tests passed (one skipped). Dev deployment `2b17a9e5` and production deployment `288e3c65` are live. RACx browser checks verified the signed-in map, today's scan, hidden root staging controls, admin `/staged`, and the dev phone layout. Live scratch dry-run verification remains pending explicit path-navigation approval; no staged items were added or deletion runs dispatched during these checks.
- Added a physical disk-space bar above the map: **62.25 GB / 58.0 GiB free of 494.38 GB / 460.4 GiB, 87.4% used**, measured during this capture. The ingest now copies the capture's container metrics into `meta.json.disk_space` through `disk-tree capture-meta`. Updated the Batch image to digest `597342ff…`; re-ingest job `9457fa20-b1a2-498d-bf07-4d64e6e27e13` succeeded and published those measurements, with tree totals unchanged. The UI follows SI/IEC preference, labels the reading "at scan", and explains physical vs apparent size in a pinnable tooltip. Scan freshness follows the capture timestamp, so re-ingesting does not make an old measurement look fresh. Desktop/mobile CIC passed; 599 site tests and 10 capture/metadata tests passed.

## Pass 5 (2026-10-03): candidates from the scheduled capture's path index

- Source: the 06:15 capture's path index (`listing/laptop/2026-10-03/index/202610031015`) via `disk-tree du -p`, then `overcount` on each candidate. The first pass driven by the scheduled scan rather than a hand-run one.
- Free before: 12 G (98%) at the morning's check; 24 G by the start of the deletions (the `crashes` session's own cleanup, plus Ryan's `dkpra`: `Docker.raw` 20.8 G allocated in the 09-30 scan → 7.7 G after it compacted). Swap: 22.5 G used (`VM` volume 24.7 G); a reboot is the next big win.
- Deletions (measured `df` deltas):

| target | freed |
|---|---|
| Pulumi plugins nothing pins (aws 6.83.4 + 7.20.0, cloudflare 6.14.0, 2 stale schemas; kept aws 7.44/7.48, cloudflare 6.20/6.21, which project venvs pin) | 1.73 GiB |
| JetBrains (app already uninstalled): `Application Support/JetBrains` (2.7 G of it plugins), `Logs/JetBrains`, `Preferences/*jetbrains*.plist`. Settings minus plugins backed up first: `nas:/mnt/user/backups/m3/jetbrains/intellij-settings-2026-10-03.tar` (98 MiB, 4,862 entries = local count) | 3.06 GiB |
| `~/.pyenv` (unused since 2025-09; `~/.rc` dropped pyenv). Moved to `nas:/mnt/user/backups/m3/pyenv/pyenv-2026-10-03.tar` (4.08 GiB, 203,532 entries = local count) | 4.26 GiB |

- Total **9.05 GiB**; free after: **34 G (93%)**.
- `~/c/disky/tmp` (root, on Ryan's go): 1,008 dormant entries (2.4 G apparent, ~1.85 GiB exclusive) → `/usr/bin/trash`, not yet emptied, so `df` is unchanged until the Trash is emptied; the `local` worktree moved out first (`tmp/wt-local` → `wt/local`). Free then: 43 G (91%), counting other sessions' cleanup (`crashes`).
- `go clean -cache` (`~/Library/Caches/go-build`, unused since 09-29; the cost is one slower first Go build later): **3.02 GiB** measured. Free: 46 G (91%).
- Left: `wt/app` Rust `target/` (9.4 GiB exclusive; disky-app's), dormant `oa/marin/wt/*` (2.2 GiB exclusive), Chrome/Superhuman CacheStorage. Signal untouched.
- `oa/{cubed,mamba,ops,gha-runner,plant-caduceus}` have `.python-version` files naming the archived pyenv virtualenvs; uv won't resolve those names.

## Pass 4 (2026-09-25): staged plan dispatched from the web UI

- Disk hit ~0 free (swap growth); reboot cleared swap, back to 36 G free.
- Staged plan 1 (21 items): 18 `~/Downloads` installers / zips duplicated by their extracted dirs, Claude desktop `vm_bundles/claudevm.bundle` (Cowork VM image), `~/Library/Caches/Homebrew`, `~/.cache/puppeteer`.
- Dispatched from the Staged page in three real runs, 19:29–19:30: 9.8 MB / 6 objects, 1.46 GB / 12, 16.52 GB / 10,268 — **18.0 GB (16.76 GiB) by the tool's count**.
- Free space afterwards: 43 G (2026-09-26 morning, 91%).

## Pass 3 (2026-09-24): tool-native GCs

Browsed scan 133 via a side disk-tree UI (`:7791` Vite → `:5791` API, `DISK_TREE_DELETE_APPROVAL=staged`; added the missing `deletion_run.batch_job` column by hand, backup `tmp/disk-tree.db.bak-20260923`). Measured freed bytes (`df` delta):

| GC | freed |
|---|---|
| Pulumi plugins: **all** versions removed (a sidecar-file bug in my keep-newest filter took the newest too; Pulumi re-downloads on demand) | 5.54 GiB |
| `go clean -modcache` (`~/c/go/pkg/mod`) | 3.10 GiB |
| `uv cache prune` (reported 4.3 GiB; the rest is reflink-shared with venvs) | 0.33 GiB |
| `brew cleanup -s` (the dry-run estimated 1.9 GB) | 0.19 GiB |

Free: ~8 G → 41 G (92%); the GCs account for ~9.2 G, the rest came from outside these GCs (probably swap shrinking; not verified).

Findings: the Superhuman Mail extension's CacheStorage holds **17.3 GB** across 5 Chrome profiles (NBDx 9.25 G: `renders` 4.7 G, an unnamed 3.8 G cache, `attachmentUploads` 0.9 G). Claude desktop `vm_bundles/claudevm.bundle` 11 G. Downloads: installers 1.7 G, zips whose extracted dir sits beside them ~0.56 G. Signal (21.8 G) left alone at Ryan's request.

## Pass 2 (2026-09-23): fresh `~` scan to R2; swap is the hidden consumer

- Since pass 1b: cleared stale caches (JetBrains 2.3 G, Copilot `project-context` 1.9 G, Cypress 1.2 G, `pre-commit clean` 0.76 G) = **6.18 GiB measured**; Ryan ran `dkpra` (Docker prune) = ~34 G, which refills over time. `crashes` DVC cache: `dvx gc -w -s` would free **8.81 GiB** (all verified in `s3://nj-crashes`); not yet run. `ctbk` gc frees ~0. Neither repo is deletable: `crashes` has 142 commits on no remote + 4 stashes, `ctbk` 9 + 5 stashes + UCs.
- Free before this pass: **12 G (98%)**. Scan: `disk-tree index -C -q -D --to r2://disk-tree/scans /Users/ryan` (disk-tree on `cloud` @ `47eee40`) → **scan 133**, blob `d3b58cf9…`, 6.64M files, 384 GiB, 4m33s, 0 bytes to the store. Peak RSS **7.1 G** (4.3 G on Sep 9), peak footprint 10.6 G.
- Free after: **7–8 G (99%)**: the scan's memory peak grew swap. The `VM` APFS volume holds **31.2 G** of swapfiles (28 G used). No local TM snapshots.
- `~` since Sep 9: 392 → 384 GiB (`Library/` 140 → 122, `c/` 173 → 177, `Downloads/` 6.1 → 8.1, `.npm/` new at 2.6). Home shrank, yet free space fell, so the growth is swap, outside `~`.
- The `com.runsascoded.disk-tree.index` LaunchAgent (6 h, `--require-external`) is a no-op without x6 (its log paths are on x6, so launchd reports exit 78). No boot-disk writes.

## Pass 1b (2026-09-09): dev session fixed all 3 R2 bugs; verified end-to-end

The `disk-tree` dev session implemented `specs/r2-scan-target.md` (commit `5c32460`): `fixed_upload_size=True` on the R2 s3fs, a `config.blob_reachable` helper with reachable-blob fallback in `freshest_scan_covering`/`load_or_create`, and `previous_scan`/`build_previous` skipping unreachable blobs so a diff can't fail a persisted scan. 233-test sweep green there.

Verified here on a real `~` scan via the **plain** CLI (no wrapper): `disk-tree index -C -q --to r2://disk-tree/scans /Users/ryan`. Blob `463f8626…` (**scan 124**, 6.49M rows) wrote to R2 clean — no `InvalidPart` — and the diff picked `123→124` (a reachable previous blob, not the unmounted scan 74). `du -d1` reads back off R2 fine. The run was later **OOM-killed by the OS during the diff-index build** (boot disk 98%, machine under load); the scan + DB row were already committed, so scan 124 is intact. On a tight machine, add `-D` to skip the diff. `CLAUDE.md` R2 recipe updated; `tmp/dt-r2.py` wrapper now obsolete.

## Pass 1 (2026-09-09): fresh `~` scan streamed to R2, no deletions

- Exercised `index --to r2://disk-tree/scans` for real (`AWS_PROFILE=cf` + `DISK_TREE_R2_ENDPOINT_URL`). First full run failed at the multipart commit (R2 needs `fixed_upload_size=True` in s3fs); re-ran via `tmp/dt-r2.py` (monkeypatches `blobfs._s3fs`) — **scan 123**, blob `4b9ce0c5…`, 6.49M rows, 284 MB / 5 objects in R2, **0 bytes written to boot**. Walk 5m09s, peak RSS 4.3 G. Findings handed to the dev session in `~/c/disk-tree/specs/r2-scan-target.md`.
- Boot disk: 12–15 G free during the pass (fluctuating with other processes), still 98%.
- `du -d1` (via `DISK_TREE_SCAN_DIRS=r2://disk-tree/scans`), 392 GiB total: `c/` 173 G, `Library/` 141 G, `.cache/` 38.8 G, `Downloads/` 6.1 G, `.pulumi/` 5.3 G, `.claude/` 5.2 G, `.pyenv/` 4.2 G. Since Aug 29: `c/` −11 G, `Library/` +6 G, `.cache/` +4 G.
- Next: descend `c/`, `Library/`, `.cache/` (`du -d2`), then `overcount`/`reclaim` before touching anything.

## Baseline (2026-09-09, workspace init)

- **Boot disk `/`: 461 G total, 447 G used, 14 G free — 98% full.** Tight; treat as crisis mode (prefer cloud/external scan targets over writing blobs to boot).
- **x6 external SSD: not attached** (only `Macintosh HD` mounted).
- `disk-tree` store (`~/.config/disk-tree/`): 1.2 G — blobs + a ~0.85 G `scans.duckdb`. Itself a cleanup candidate (`disk-tree scans -g` / `scans move`).
- Newest `/Users/ryan` scan in the index is ~9 days old (~413 G). **First pass: fresh scan + `du -d1`** to find current weight, then `overcount`/`reclaim` on the fat nodes before deleting anything.

_No deletions yet._
