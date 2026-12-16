/** Paths a deployment never stages (`STAGE_REFUSE` in its `[vars]`): what its executor can't or mustn't delete (hf: a
 * whole repo, a repo's `@history/@unlisted`). A JSON array of `{"re": <regex>, "why": <reason>}`, each `re` matched
 * against an item's key relative to its bucket (a folder with its trailing `/`, an object exact). The staging API
 * refuses a match (`refused`, with the reason); the map and the children table offer no stage gesture on it. Read by
 * the Functions and, at build time, the page (`vite.config.ts` → `VITE_STAGE_REFUSE`). Unset: none. */
export interface StageRefusal {
  re: RegExp
  why: string
}

/** The rules in `raw` (`STAGE_REFUSE`); a malformed value throws (a misconfigured deployment, not a request's fault). */
export function parseStageRefuse(raw: string | undefined): StageRefusal[] {
  if (!raw) return []
  const v: unknown = JSON.parse(raw)
  if (!Array.isArray(v)) throw new Error('STAGE_REFUSE: a JSON array of {"re", "why"}')
  return v.map((r: unknown, i) => {
    const o = r as { re?: unknown; why?: unknown } | null
    if (!o || typeof o.re !== 'string' || typeof o.why !== 'string') throw new Error(`STAGE_REFUSE[${i}]: {"re", "why"}, both strings`)
    return { re: new RegExp(o.re), why: o.why }
  })
}

/** Why `rel` (a bucket-relative key: a folder ends in `/`) can't be staged, or null when it can. */
export function refusalOf(rules: readonly StageRefusal[], rel: string): string | null {
  for (const r of rules) if (r.re.test(rel)) return r.why
  return null
}
