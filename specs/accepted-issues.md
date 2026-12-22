# Accepted issues: a known gap stated once, not once per run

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
- `by`, `created_ts`
- `ended_ts`, `ended_run`, `ended_by`

A row covers one phase from `since_ts` until it ends. It can be dated back, so the gap's real start (12/09) is what gets shown.

**Who records it:**
- `/scans`, for admins: an open issue gets an **Accept…** control asking for why and an optional ref. Each accepted row gets **End**.
- Routes: `POST /api/scan-runs/accepted` and `DELETE /api/scan-runs/accepted/<id>` (requireAdmin).
- CLI: `dt-cloud issues accept -p PHASE -w WHY [-s SINCE] [-r REF]`, `issues end ID`, `issues list`, all over the site, for an agent acting on Ryan's say-so. Each accept and each end is an activity event.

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

Once it ships, accept four phases since cw moved to the OpenBao stopgap key:
- `bucket-check`, since 12/09
- `lifecycle`, since 12/09
- `soft-delete`, since 12/09
- `schedule`, since 12/07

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

## Decisions (Ryan, 2026-12-22)

- **Mark:** stock ☑️. The `emoji` overrides can swap in a custom mark later.
- **No "review by" date.** An acceptance ends when its phase works again, or when someone ends it by hand.
