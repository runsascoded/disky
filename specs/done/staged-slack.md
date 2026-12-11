# Staged-deletion review in Slack

Staged deletions (the table's trash gesture, `/staged`) announce themselves in an admin Slack channel, where admins can follow them. Ryan, 2026-09-29: cw → `#cw-s3-admin`, gcs → `#gcs-admin`; "try both [notify + act from Slack], I'm curious whether acting from Slack can be made good enough / preferable". Answered 2026-12-11: no, "www should be the UI for real actions". The thread reports and links; nothing in it acts.

Built on cw-s3 (`c3d592a`), brought onto the base (`cloud`) generic over both executors: cw's plan-first Batch bridge (`plan-sweep`) and gcs's (`sweep`).

**Status (2026-09-28): done on the base** (branch `staged-slack`): cw's generic pieces verbatim, the executor seam, the digest gate on both executors and both dispatch surfaces, both lineages' migrations. Verified by `pnpm -C site build` and the site's vitest suite (the gate over the real cw schema, gcs reflection over the gcs schema, both lineages applied with FKs on). Nothing has called Slack, GCP or production; each deployment turns it on per [Per-deployment setup](#per-deployment-setup).

## Shape

- **One thread per staged plan**, in `SLACK_ADMIN_CHANNEL` (the only source of a channel: a plan whose thread lives in another channel gets a new thread here, the old one untouched — so a local stack can point at a private test channel). The parent message is re-rendered on every event: item and batch counts, who staged, the queue's size at the latest scan (every prefix, chunked `MAX_PREFIXES` per lookup as `/staged` chunks `POST /api/prefixes`), the latest dry-run's result and whether it still matches the plan (or that it ended without a result), the last real run. Every other event is a reply: an unstage, a batch rejected, a run dispatched, a run finished (totals; for a real run, the undo deadline) or ended without a result.
- **Stage replies coalesce** (2026-10-08, after one stager's 13 requests made 13 replies and 13 pings). A stager's stages within 15 minutes of their reply's last update (`COALESCE_S`) edit that one reply in place (`chat.update`, which notifies no one); later, or in a new thread, a new reply. It names what was staged (2026-12-11): one path in the sentence ("<name> staged <path> · size · objects"); up to 5 a line each with its size, under "<name> staged N paths"; more, the 3 largest folders (by count when unsized). The verb before a path, or the count, links to its batch on `/staged` (`#batch-N`, the reply's newest): Slack draws a linked path in code style as plain code. Paths are whole up to 160 characters, then bucket/…/last two folders. Once a real run deletes some of it the reply keeps naming every path, the deleted ones marked and sized by what was deleted, and says what went and what is left. Then the latest batch note. `stage_replies` (cw `0015`, gcs `0039`) holds each reply (`slack_ts`, `thread_ts`, `updated_ts`) and `stage_batches.reply_id` the batches it covers; the claim is a partial unique index (one `open = 1` row per plan and stager), so concurrent stages post one reply and every batch attached ends up shown (the claimer re-renders after recording its ts; a joiner that finds the ts edits it).
- **No mentions in automatic posts.** People are named by their Slack name (`users.lookupByEmail`), else their email's local part; owners by the site's display name. Nothing the site posts on its own is a `<@U…>`. (No action exists to notify someone explicitly; one would be the only place a mention belongs.)
- **Rotation.** Before an event posts, the parent is read (`conversations.replies?ts=<parent>&limit=1`, which the bot's `channels:history` / `groups:history` allows; it lacks `reactions:read`). A ✅ (`white_check_mark`) on it, or a stage into an emptied queue (everything older deleted by a real run, or empty at the latest scan), moves the plan to a new thread: `plans.slack_ts` is cut race-safely (`… WHERE slack_ts = <old>`), a new parent is posted and claimed, the old thread gets "Continued in a new thread" (its permalink) and the old parent is re-rendered as done (its title linking to `/staged`).
- **Links, no buttons** (2026-12-11). The parent's title links to `/staged`, each stage reply to its batch. Dry-run, *Delete for real…* and *Reject* are gone: dry runs, deletes and unstaging are `/staged`'s, behind a site session (a real delete already was, since 2026-11-06). Messages from before keep their buttons until they're next re-rendered: a click on one that used to act gets an ephemeral link to `/staged` and does nothing (`/slack/actions`), its URL buttons still open the page. An unstage on `/staged` posts a reply naming its paths and re-renders the stage replies it took them from. No Slack table for the paths: with one wide path column, the sizes scroll off a phone's screen.
- **Authority is the site's alone.** `/slack/actions` verifies Slack's signature (the app's signing secret, ±300 s replay window) and asks nothing else: no Slack profile, no D1.
- **Best-effort.** Notifications run after the response (`waitUntil`); a Slack failure never fails a gesture.
- **Inert until configured.** No `SLACK_BOT_TOKEN` + `SLACK_ADMIN_CHANNEL` = no posts; no `SLACK_SIGNING_SECRET` = `/slack/actions` answers 503.

## The executor seam

`functions/_lib/executor.ts` `dispatchPlan(env, { planId, mode, date?, actor, siteUrl, buckets? }, kind?)` is the one dispatch path. Both `/staged` routes are thin wrappers that name their own executor (`api/plan-sweep/dispatch` → `plan-sweep`, `api/sweep/dispatch` → `sweep`); with none named, the deployment's `[vars]` `EXECUTOR` (`plan-sweep` | `sweep`, default `plan-sweep`; any other value throws). It must equal the deployment's `Store.executor` (`site/src/stores.ts`).

The contract (`_lib/dispatch.ts`) is per executor:

- `prepare(env, db, req)` → the canonical prefixes the run acts on (the digest's input) plus a `launch(date, digest)`, or a refusal (no plan, empty plan, cw's one-bucket rule, gcs's bucket cut).
- `refresh(env, db)` → reflect finished runs into D1; returns the runs this call closed (`{ run_id, ok }`), which the caller announces.

| | `plan-sweep` (cw, r2) | `sweep` (gcs) |
|---|---|---|
| implementation | `_lib/planDispatch.ts` `planSweep` | `_lib/sweepDispatch.ts` `sweep` |
| scan ids | `YYYY-MM-DD[THHMM]` | `YYYY-MM-DD` |
| digest's item set | every plan item (one bucket per run) | the items in the run's `-b` cut (all, by default) |
| run row | inserted at dispatch, with `plan_digest` | inserted by the executor inside Batch; the dispatch puts the digest in the job env (`PLAN_DIGEST`) |
| reflection | `_lib/runReflect.ts`: the run's `<mode>-summary.json` → totals + bands | `_lib/sweepReflect.ts`: once the executor recorded the end, `PLAN_DIGEST` → `plan_digest` (matched on `log_dir` = the job's run dir) |
| exit-trap ping | `/api/plan-sweep/jobs`, grant `cw-s3-job-grant` | `/api/sweep/jobs`, grant `gcs-sheet-sync-token` (the job's existing `GCS_USAGE_TOKEN`) |
| result post | `api/plan-sweep/jobs.ts` announces what `reflectRuns` closed | `api/sweep/jobs.ts` announces what `reflectSweepRuns` closed |

Results arrive on their own: each Batch job's exit trap calls its jobs route with the job's read grant, and the reflector runs there (cw: as soon as the summary exists; gcs: as soon as the executor recorded the end), so the result posts to the thread as the run ends. A Batch job that reaches a terminal state without a result (no summary; no recorded end) is closed with the **empty digest** on both executors: it reviewed nothing, so it never opens the gate, and the thread says it ended without a result instead of "would delete 0 B". Only gcs jobs carrying `PLAN_DIGEST` (dispatched through the seam) are reflected; older runs keep `plan_digest` NULL.

## The real-deletion gate

`deletion_runs.plan_digest` = `plans.planDigest(prefixes)`: sha-256 of the run's canonical prefixes, sorted, joined by `\n`, first 16 hex (order-independent). Every run either executor starts records it.

A real dispatch goes through `dispatchPlan`, which first refreshes runs, then applies `plans.realGate`: it is refused (409) unless a *finished* dry-run of the plan has the same digest as the item set the real run would act on, and no run of the plan is in flight. The real run uses that dry-run's scan (a `date` naming another scan is refused). So a batch staged after the dry-run forces a fresh one, and a failed dry-run never counts. On top of that, a Slack *Delete for real…* button carries the digest it was drawn for, and a click on a button drawn for an older item set is refused; the button only appears once the gate is open, and its confirm dialog carries the item count and the dry-run's bytes/objects.

## Pieces

- `functions/_lib/slack.ts` — Web API, signature verification.
- `functions/_lib/stagedSlack.ts` — rendering (`renderParent`, `stageReply`, `runEvent`, `closedParent`), sizing (`stagedStats`, `sizeOf`), the notifier (`notifyPlan`, `announceFinished`, `updateReplies`, `refreshThread`), `planGate`. End-to-end tests over a faked Slack: `stagedThread.test.ts`.
- `functions/_lib/plans.ts` — `planDigest`, `realGate`, `planRuns`.
- `functions/_lib/executor.ts` + `_lib/dispatch.ts` — the seam; `_lib/planDispatch.ts` + `_lib/runReflect.ts` (plan-sweep), `_lib/sweepDispatch.ts` + `_lib/sweepReflect.ts` (sweep).
- `functions/slack/actions.ts` — answers clicks on old messages' buttons.
- The notify calls in `functions/api/plans/[[path]].ts` (stage, unstage/add), both dispatch routes, both jobs routes.
- `functions/_lib/testD1.ts` — test-only in-memory D1 (`node:sqlite`, a lineage applied, FKs on).
- Migrations, both lineages, plain `ALTER TABLE … ADD COLUMN` (FK-safe on D1): `migrations/cw/0005_staged_slack.sql`, `migrations/gcs/0029_staged_slack.sql` — `plans.slack_channel`, `plans.slack_ts`, `deletion_runs.plan_digest`. Then `migrations/cw/0015_stage_replies.sql` / `migrations/gcs/0039_stage_replies.sql`: the `stage_replies` table (+ its open-reply index) and `stage_batches.reply_id` (additive; apply before deploying the coalescing build).

## Per-deployment setup

1. Apply the lineage's migration (`wrangler d1 migrations apply <db> --remote`): cw `0005_staged_slack`, gcs `0029_staged_slack`.
2. `[vars]` in the deployment's `wrangler.toml` (the base's documents them commented out):
   - `SLACK_ADMIN_CHANNEL = "<channel id>"` (cw: `#cw-s3-admin`; gcs: `#gcs-admin`).
   - `EXECUTOR`: cw may leave the default (`plan-sweep`) or set it; **gcs must set `EXECUTOR = "sweep"`**.
3. Pages secrets (`wrangler pages secret put <NAME> --project-name <project>`): `SLACK_BOT_TOKEN`, the deployment's own Slack app's; `SLACK_SIGNING_SECRET` only where messages from before 2026-12-11 still carry buttons.
4. The Slack app's manifest (kept per deployment, not in the base):
   - `oauth_config.scopes.bot`: `chat:write`, `users:read`, `users:read.email`, `channels:history` (or `groups:history` for a private channel: the ✅ read) (plus whatever the app already has).
   - `settings.interactivity`: off for a new app. One whose older messages carry buttons keeps it on (`request_url: https://<deployment host>/slack/actions`), so a click on one is answered.
   - Invite the bot to the admin channel.
5. Executor-side: the plan-sweep job reads `cw-s3-job-grant` from Secret Manager (a site read grant for the exit-trap ping; must exist wherever `plan-sweep` dispatches). The gcs job reuses its `GCS_USAGE_TOKEN`; the ping needs `curl` in the `gcs-usage-snapshot` image (a missing `curl` is harmless: `|| true`, and `/staged` polling reflects instead).

## Open

- A Batch job that dies without its exit trap firing is reflected (and announced) only when something next reads its jobs route — `/staged`, or a real dispatch (which refreshes before gating).
- Reflection reads the recent Batch job listings (cw: the newest 20 sweep jobs; gcs: 100 per region); a run whose job has aged out of them before anything read the route is never reflected by the site.
- gcs's executor could record `plan_digest` itself (from a `plan_digest` field in plan.json) instead of the site copying it from the job env; not needed while the job env carries it.
- gcs's in-flight check sees a run only once the executor has inserted its row (after the manifest step, up to an hour of listing), so a real dispatch while a gcs dry-run is still listing is not refused as "in flight" — it is refused only if no *finished* matching dry-run exists.
