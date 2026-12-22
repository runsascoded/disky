# Accepted issues: a known gap stated once, not once per run

**Status:** built on `cloud` (site, `nominal` + `dt-cloud issues`, fleet); the D1 recipe is **held** (`site/migrations/held/accepted-issues.sql`, not in `site/schema.sql`) until Ryan's go per database (#135). It landed first as a pending recipe (`site/migrations/accepted-issues.sql`, 4b7db03fd), and a pending recipe holds every deployment's site release until it's applied (`oa-release seal`): the four dev releases after the merge failed there (12-22 21:28Z on). Held, the code reads a database without the table as before (`accepted: []`; the routes and the CLI say "not set up"), and the tests apply the held recipe themselves. With the go: `git mv` it back to `site/migrations/`, regenerate `schema.sql`, drop the tests' `withAcceptedIssues` / `HELD`; each deployment merges, applies it to its database, `git rm`s it and releases; then cw records its first acceptances (below). "As built" at the end records where the build refines the design.

Ryan, 2026-12-21, about cw's `#cw-admin` runs thread and the fleet card: every cw run since about 12/09 reads ⚠️ "phase issues: bucket-check, lifecycle, soft-delete", and the fleet card adds "3 open" in orange and "no scheduled run since 12-07". Nobody is fixing those, and nobody needs to yet. That doesn't show how much of cw works, and it trains readers to skip ⚠️. A known, accepted gap that lasts weeks or months should be shown once, as a date range, not once per scan as if each were new.

## What is already shown once, and what isn't

Already once (specs/admin-channel-issues.md):
- `#<deploy>-admin` has one top-level message per open issue, edited as later runs repeat it.
- The month's opening post has one `⚠️ Open: <phase> … · since <run> (N runs)` line per open issue (`nominal.op_issues`).

Still once per run:
- **Weekly runs reply.** Every day's line is ⚠️ and repeats `phase issues: <phases>`, because `nominal.week_line`'s tail is `describe(first)`.
- **Fleet strip.** Every run is ⚠️ (`runOutcome`: `open_issues` non-empty → `issues`).
- **Fleet "newest run" words.** They read `finished · 3 open: …` in the issues colour.
- **Fleet freshness.** It reads `no scheduled run since 12-07` in the issues colour (`freshness.cronWords`).

## Design

### 1. An acceptance record

D1 table `accepted_issues`, created by recipe `site/migrations/accepted-issues.sql` and applied per database on Ryan's OK. Columns:
- `id`, `store`
- `phase`: a step name, or `schedule` for a paused cron
- `since_ts`, `why`
- `ref`: optional; a spec path or URL
- `accepted_by` (`by` is an SQL keyword), `created_ts`
- `ended_ts`, `ended_run`, `ended_by`

A row covers one phase from `since_ts` until it ends. It can be dated back, so the gap's real start (12/09) is what gets shown.

**Who records it:**
- `/scans`, for admins: an open issue gets an **Accept…** control asking for why and an optional ref. Each accepted row gets **End**.
- Routes: `POST /api/scan-runs/accepted` and `DELETE /api/scan-runs/accepted/<id>` (requireAdmin).
- CLI: `dt-cloud issues accept -p PHASE -w WHY [-s SINCE] [-r REF]`, `issues end ID`, `issues list`, for an agent acting on Ryan's say-so, straight to the deployment's D1 (see the contract below). Each accept and each end through the site is an activity event; the row itself records who and when either way.

**How it ends on its own:** the first finished run in which the phase has no issue ends the acceptance (`ended_run`). A later failure of that phase is then a fresh ⚠️. A forgotten acceptance can't hide a regression months later. Only the phase being gone long enough to work again closes it.

### 2. Grading: a fifth outcome, `known`

An issue whose phase is accepted at the run's start is `accepted`. It is a new `issueState`, and it is not open. A succeeded run whose issues are all accepted grades **`known`**, marked **☑️** (overridable through `Config.emoji` and the fleet's `MARK`):
- ✅ stays "everything worked". The newest ✅ means all systems good, as Ryan wanted on 11-30.
- ⚠️ stays "something new or unaccepted".
- ☑️ reads "fine, apart from what's already known".

One rule everywhere:
- Python: `nominal.grade`, `issues` / `TOLERATED`. Accepted issues count like `deferred` does today.
- Site: `scanRunsModel` (`issueState`, `runOutcome`, `STATUS_FILTERS` gains `known`).
- pages-kit `og/runOutcome`.
- Fleet: `fleet.ts` puts accepted phases in a new `known_issues: string[]` beside `open_issues`, which now excludes them.
- The `/api/scan-runs` summaries carry each issue's `accepted: {since, why, ref, by}` so the job's nominal grades from the site, its outcome oracle, as now.

Accepted runs still count in the run's record and on `/scans` (filter `known`). Nothing is dropped; it is only re-graded.

**Limit, v1:** matching is by phase. A *different* failure inside an accepted phase still reads as accepted until the phase works again. v2 could pin an error class (`match`: a regex over the issue's detail).

### 3. Shown once, as a range

| Surface | Today | With acceptance |
|---|---|---|
| Month OP | `⚠️ Open: bucket-check … since 12/09 (52 runs)` per issue | One line: `☑️ Known since 12/09: bucket-check, lifecycle, soft-delete · <why> ([ref]) · accepted by Ryan 12/21` |
| Per-issue channel message | ⚠️, edited each run | Edited once to the ☑️ form, a silent edit. When it ends: `working again since <run>`, then retired by the existing resolve rule |
| Weekly reply day line | `⚠️ … · phase issues: bucket-check, lifecycle, soft-delete` | `☑️ 12/14 05:29Z 2h 49m · 11:40Z …`, with no reason tail. A day with an unaccepted issue names only that one. The week where a gap opens or ends gets one line saying so (`☑️ accepted: …` / `✅ soft-delete working again`) |
| Fleet strip | ⚠️ ×10 | ☑️ ×10 |
| Fleet newest-run words | `finished · 3 open: …` (orange) | `finished · 3 known since 12/09`, muted. The tooltip lists each phase with why, ref and who accepted it |
| Fleet freshness | `no scheduled run since 12-07` (orange) | With `schedule` accepted: `schedule paused since 12-07 (known)`, muted |
| Fleet Slack card / deploy card | ⚠️ | ☑️, same rule (`runOutcome`) |

**Retroactive:** acceptance applies to runs that started at or after `since_ts`. The next report re-renders the month's weekly replies with silent edits, so 12/09–12/21 turn ☑️ in place.

## cw, the first use

Once it ships, accept four phases since cw moved to the OpenBao stopgap key, each from its first run with the issue (cw's run history; a date alone would auto-end `lifecycle` at once, since runs 12-09 to 12-11 had none):
- `bucket-check`, since 2026-12-08T16:58:42Z
- `soft-delete`, since 2026-12-09T13:21:19Z
- `lifecycle`, since 2026-12-12T03:19:34Z
- `schedule`, since 2026-12-07T18:03:45Z (the newest scheduled run's start, the default)

Why: scans run on the 12 h OpenBao stopgap key (`specs/cw-key-per-run.md`). That key fails ListBuckets with AccessDenied, which is what bucket-check reports. Lifecycle and soft-delete fail every run too, most likely from that key's lifecycle and versioning reads. The cron stays paused until a key per run lands.

Real failures stay ❌. Examples are 12/08's and 12/18's `list_source` failures.

## Not in scope

- Muting a step's alerts before its first failure. Acceptance is of an issue that exists.
- Hiding ❌ (a failed run). Only `issues`-grade runs can become `known`.
- Per-error matching (v2, above).

## Tests

- `nominal`: `grade` and `week_line` over fixtures. Cover a gap opening mid-week, a run with one accepted and one new issue (⚠️, names only the new one), the acceptance ending on a clean phase, and a re-render of past weeks.
- Site: `scanRunsModel` `issueState` / `runOutcome` for `accepted` / `known`, and the gates row for the two routes in `gates.test.ts`.
- Fleet: `runOutcome` / `runWords` / `cronWords` for `known_issues` and accepted `schedule`.
- pages-kit: `runOutcome` parity.

## Implementation contract

What the three parts (site, `nominal` + CLI, fleet) share. Where this refines §1–3, this wins.

**Table** (recipe `site/migrations/accepted-issues.sql`, `site/schema.sql` regenerated with it):
```sql
CREATE TABLE IF NOT EXISTS accepted_issues (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  store TEXT NOT NULL,
  phase TEXT NOT NULL,          -- a step's phase name (or family, e.g. `list`), or `schedule`
  since_ts INTEGER NOT NULL,    -- the gap's start, epoch s (may be dated back)
  why TEXT NOT NULL,
  ref TEXT,                     -- a spec path or URL
  accepted_by TEXT NOT NULL,    -- who (an address, or a grant's name); `by` is an SQL keyword
  created_ts INTEGER NOT NULL,
  ended_ts INTEGER,             -- auto: the ending run's started_ts; by hand: when it was ended
  ended_run TEXT,               -- auto: the run whose phase worked again
  ended_by TEXT                 -- by hand: who ended it
);
CREATE INDEX IF NOT EXISTS accepted_issues_store ON accepted_issues (store, phase);
```
At most one open acceptance per `(store, phase)`: a second accept is refused (409 / exit 1). A database without the table (recipe not applied) reads as no acceptances anywhere, and the writes refuse with "not set up".

**Coverage.** Acceptance `a` covers run `r` when `r.store = a.store`, `a.since_ts <= r.started_ts`, and `a.ended_ts` is null or `r.started_ts < a.ended_ts`. It covers an issue of `r` whose phase matches `a.phase` (`phaseOf(a.phase, issue.phase)`: equal, or the issue's phase family).

**Ending on its own** (site, computed when `/api/scan-runs` loads, then persisted: `UPDATE … SET ended_ts, ended_run WHERE id = ? AND ended_ts IS NULL`, so an end survives the ending run's retirement):
- a step: the earliest finished run of the store with `started_ts >= since_ts` that has a phase matching `a.phase` which did its work (`phaseDid`; for a check step, `checkPassed`) and no issue for it. `ended_ts` = that run's `started_ts`, `ended_run` its id.
- `schedule`: the earliest run of kind `scan` with `trigger = 'schedule'` and `started_ts > since_ts`.

Defaults for `since` when none is given (UI and CLI): a step, the start of the oldest run in its current unbroken streak of that issue, where only a run whose matching phase did its work breaks the streak and a run that never reached the phase (failed earlier) neither breaks nor extends it; `schedule`, the newest scheduled scan run's start (strict `>` above keeps it from ending the acceptance).

**Wire** (`/api/scan-runs`, list and detail):
- each `phase_issues[]` entry an acceptance covers gets `accepted: { id, since, why, ref, by }` (`since` = `since_ts`);
- the list answer gets top-level `accepted: Acceptance[]`, every row of the store, newest first: `{ id, phase, since, why, ref, by, created, ended, ended_run, ended_by }` (null where none), `[]` without the table;
- `by` / `ended_by` are dropped (null) for a public viewer, as `trigger_by` is.

**Names shown:** an address shows as its local part (`ryan`), a grant as its name.

**Grading.**
- Site `issueState`: `recovered`, then `passing`, then **`accepted`**, then the rest as now. `runOutcome` of a succeeded run with issues: `incomplete` > `search behind` > `deferred` > `passing since` > `partial` > **`known`** > `recovered`. `STATUS_FILTERS` gains `{ key: 'known', … }`.
- Python `nominal`: an issue with `accepted` counts like `TOLERATED` (`issues()` drops it); `grade` is **`known`** for a run that would be `clean` but carries accepted issues; `V.OUTCOMES` gains `known` (stock ☑️ `:ballot_box_with_check:`). A `known` run keeps the clean streak and thread, under its own mark.
- pages-kit `og/runOutcome`: `Outcome` gains `'known'`; input `{ status, open_issues, known_issues? }`; `open_issues` non-empty → `issues`, else `known_issues` non-empty → `known`, else `ok`. Fleet `known_issues` = phases of issues with `accepted` and no `recovery` / `passing`; `open_issues` excludes them.

**Writes.**
- Routes (`requireAdmin`): `POST /api/scan-runs/accepted` `{ phase, why, since?, ref? }` → 201 the row; `DELETE /api/scan-runs/accepted/<id>` → ends it by hand (`ended_ts` now, `ended_by`), 200 the row; each an activity event. Rows in `gates.test.ts`, `usage.ts`, and blocked for path-restricted links.
- CLI `dt-cloud issues accept -p PHASE -w WHY [-s SINCE] [-r REF] [-b BY]`, `issues end ID [-b BY]`, `issues list [-a]`: straight to the deployment's D1 over the HTTP API (`index_footer._d1_query`, `$D1_DB_ID`), the authority a deployment's session already holds; agent tokens can't carry the routes' admin scope. `-b` defaults to `$DT_TRIGGER_BY`.

## As built

- **CLI `since`:** `-s` is required for a step; only `schedule` defaults (the newest top-level scheduled scan run's start). A step's streak start would mean re-implementing the site's `phaseDid` / `phaseIssues` in Python. `-s` takes an ISO date (UTC midnight) or time, or a scan id (its earliest top-level run's start; a timed scan id naming no run is an error). The site's Accept… does default a step's `since` (the streak rule above).
- **Site:**
  - Auto-end and the default `since` look only at a store's top-level runs (the rows `/scans` lists); a recovery is already an issue's `recovered`.
  - `GET /api/scan-runs` persists an end it derives; a failed write is logged and retried on the next load, the derived end served meanwhile.
  - Accept… sits beside a run's open step issue (not a failed run's own failed phase), for admins; `schedule` is accepted through the CLI or the route.
  - The route checks: `phase` a phase some run of the store recorded (by name or family) or `schedule`, ≤ 128 chars; `why` required, ≤ 1000; `ref` a spec path or an http(s) URL, ≤ 500; `since` a past epoch second. `by` / `ended_by` are the caller's address, else the grant's name. Activity kind `admin`.
  - `usage.ts` and `restrict.ts` already cover `/api/scan-runs/*` by prefix.
- **`nominal`:**
  - The OP's Known line is in `nominal`'s issue lines above the OP (`op_issues`, where the channel messages' links are); the site's month-op mirror (`admin/monthOp.ts`) carries the `known` grade, the counts line (`· N known`) and the status line.
  - Week lines: `☑️ accepted: <phases> · <why> (<ref>) · by ryan 12/21` before the run an acceptance starts at, `✅ <phase> working again` before the run that ended one, `ℹ️ <phase> no longer accepted · ended by …` for a hand end. An acceptance dated before the report's earliest run gets no start line. Closed months stay frozen; an open month's replies re-render as silent edits.
  - An accepted issue's channel message is edited once to its ☑️ form; an accepted issue without a message gets none; warnings about it don't post at the top level (`defers_warning`). On its end: struck, `✅ working again since <run>`, or deleted when it has no replies.
  - Emoji vocab: `run.known` (+ `run.known.schedule`, `run.known.manual`). Deployments using `badges` would need `run-known-*` images; none does.
- **Fleet:** dates in the fleet's own style (`3 known since 12-09`, `schedule paused since 12-07 (known)`, the cron's last scheduled start); a known run's colour is a muted green; the deploy card's `known_issues` is present only when non-empty; an accepted pause doesn't soften the scan-age line.

## Decisions (Ryan, 2026-12-22)

- **Mark:** stock ☑️. The `emoji` overrides can swap in a custom mark later.
- **No "review by" date.** An acceptance ends when its phase works again, or when someone ends it by hand.
