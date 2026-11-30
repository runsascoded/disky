/** App build identity over the shared, lazy session logger. */
import { bootSessionLog as boot } from '@open-athena/auth/session-log/client'
export { slog } from '@open-athena/auth/session-log/client'
export const BUILD = import.meta.env.VITE_BUILD_SHA ?? ''
/** An agent's tab (`agentTab.ts`) posts with `?via=agent`: its batches' URL carries the mark where a header can't (a
 *  beacon on page hide). */
export const AGENT_ENDPOINT = '/api/session-log?via=agent'
export const bootSessionLog = (agent = false): Promise<boolean> => boot({ build: BUILD, ...(agent ? { endpoint: AGENT_ENDPOINT } : {}) })
