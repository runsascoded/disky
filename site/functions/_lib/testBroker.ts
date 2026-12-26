/**
 * A stubbed OIDC broker for the sign-in tests, never a live one: `fetch` replaced (`vi.stubGlobal`; a test's
 * `vi.unstubAllGlobals` puts it back) by the broker's JWKS and a token endpoint that records what it was sent and answers
 * with an RS256 id_token carrying `claims` (plus an `exp` five minutes out). Only `*.test.ts` imports this file, as with
 * `testD1.ts`.
 */
import { vi } from 'vitest'

/** One code-for-token trade, as the broker received it. */
export interface TokenRequest {
  url: string
  client_id: string
  client_secret: string
  redirect_uri: string
}

const b64u = (b: ArrayBuffer | Uint8Array) => Buffer.from(b as Uint8Array).toString('base64url')
const utf8 = (o: unknown) => new TextEncoder().encode(JSON.stringify(o))

/** Stub the broker for one sign-in; the returned list fills with the token requests it answers. */
export async function stubBroker(claims: Record<string, unknown>): Promise<TokenRequest[]> {
  const { privateKey, publicKey } = await crypto.subtle.generateKey({ name: 'RSASSA-PKCS1-v1_5', modulusLength: 2048, publicExponent: new Uint8Array([1, 0, 1]), hash: 'SHA-256' }, true, ['sign', 'verify']) as CryptoKeyPair
  const jwk = { ...await crypto.subtle.exportKey('jwk', publicKey), kid: 'k1' }
  const sent: TokenRequest[] = []
  vi.stubGlobal('fetch', async (u: string, init?: RequestInit) => {
    if (String(u).endsWith('/oidc/jwks')) return Response.json({ keys: [jwk] })
    const body = Object.fromEntries(new URLSearchParams(String(init?.body)))
    sent.push({ url: String(u), client_id: body.client_id, client_secret: body.client_secret, redirect_uri: body.redirect_uri })
    const head = `${b64u(utf8({ alg: 'RS256', kid: 'k1' }))}.${b64u(utf8({ exp: Math.floor(Date.now() / 1000) + 300, ...claims }))}`
    const sig = await crypto.subtle.sign('RSASSA-PKCS1-v1_5', privateKey, new TextEncoder().encode(head))
    return Response.json({ id_token: `${head}.${b64u(sig)}` })
  })
  return sent
}
