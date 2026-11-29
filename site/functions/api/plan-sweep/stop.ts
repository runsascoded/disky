// POST /api/sweep/stop — cancel a running sweep job. Body: { job_id }. Admin only.
//
// This cancels the Batch job outright (`jobs:cancel`). A cleaner drain — drop a
// `STOP` file the executor polls so roots already listing finish and log — is a
// follow-up once the executor watches for it (specs/cw-sweep.md, Slice 2
// follow-ups). Deletes already made may be permanent, and cancellation before
// finalization can leave incomplete logs. A re-dispatch re-lists and skips
// already-deleted keys.
import type { D1Database } from "@cloudflare/workers-types"
import { type Ctx, type Env as AuthEnv, json, requireAdmin } from "../../_lib/auth.js"
import { batchConfig, type BatchEnv, notConfigured } from "../../_lib/batchConfig.js"
import { sweepRunRe } from "../../_lib/batchJobs.js"
import { sweepsOff, SWEEPS_OFF } from "../../_lib/dispatch.js"
import { batchJobsUrl, gcpToken } from "../../_lib/gcp.js"
import { auditRunControl } from "../../_lib/plans.js"

type Env = AuthEnv & BatchEnv & { DB?: D1Database }

export const onRequestPost = async (ctx: Ctx & { env: Env }): Promise<Response> => {
  const gated = await requireAdmin(ctx)
  if (gated instanceof Response) return gated
  if (sweepsOff(ctx.env)) return json({ error: SWEEPS_OFF }, 403)
  if (!ctx.env.GCP_SA_KEY) return json({ error: "stop not configured (no GCP_SA_KEY)" }, 503)
  const cfg = batchConfig(ctx.env, ["GCP_PROJECT", "BATCH_REGION", "STORE"])
  if ("missing" in cfg) return json({ error: notConfigured("stop", cfg.missing) }, 503)

  const body = (await ctx.request.json().catch(() => null)) as { job_id?: string } | null
  const jobId = body?.job_id ?? ""
  if (!sweepRunRe(cfg).test(jobId)) return json({ error: "bad job_id" }, 400)

  const token = await gcpToken(ctx.env.GCP_SA_KEY)
  const r = await fetch(`${batchJobsUrl(cfg, cfg.region)}/${jobId}:cancel`, {
    method: "POST",
    headers: { authorization: `Bearer ${token}`, "content-type": "application/json" },
    body: JSON.stringify({ reason: `cancelled by ${gated.email}` }),
  })
  if (!r.ok) return json({ error: "cancel failed", status: r.status, detail: (await r.text()).slice(0, 300) }, 500)
  if (ctx.env.DB) await auditRunControl(ctx.env.DB, "stop", jobId, gated.email ?? "admin", null)
  return json({ job_id: jobId, cancelled_by: gated.email })
}
