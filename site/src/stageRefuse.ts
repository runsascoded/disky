import { parseStageRefuse, refusalOf } from '../functions/_lib/stageRefuse'

/** The deployment's `STAGE_REFUSE` rules (`functions/_lib/stageRefuse.ts`), as the build read them. */
const RULES = parseStageRefuse(import.meta.env.VITE_STAGE_REFUSE || undefined)

/** Why the primary store's path `segs` (bucket first) can't be staged here, or null: the same rule the staging API
 *  applies, so the page offers no gesture the API would refuse. */
export function stageRefusal(segs: readonly string[], dir: boolean): string | null {
  if (!RULES.length || segs.length < 2) return null
  return refusalOf(RULES, segs.slice(1).join('/') + (dir ? '/' : ''))
}
