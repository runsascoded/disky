/** `?next=` through the sign-in routes, to the `Location` a browser follows: an emailed link's landing, and a declined
 *  OIDC attempt's return (the state signed by the start, read back by the callback). The link is opened in a browser
 *  other than the one that asked (and `pending_auth` here has no binder column), so it signs in from its page's `POST`. */
import { hashToken } from '@open-athena/auth'
import { d1PendingAuthStore } from '@open-athena/auth/d1'
import { describe, expect, it } from 'vitest'
import type { Env } from '../_lib/auth'
import { sqliteD1 } from '../_lib/testD1'
import { onRequest as email } from './email/[[path]]'
import { onRequest as oaStart } from './oa'
import { onRequest as oaCallback } from './oa/callback'

const SITE = 'https://site.example.test'
const envOf = async (): Promise<Env> => ({
  DB: (await sqliteD1()).db,
  SESSION_SECRET: 's'.repeat(32),
  RESEND_API_KEY: 'unused',
  MAIL_FROM: 'noreply@example.test',
  OA_LOGIN_ISSUER: 'https://login.example.test',
  OA_LOGIN_CLIENT_ID: 'disky-test',
  OA_LOGIN_CLIENT_SECRET: 'shh',
  STAFF_DOMAIN: 'example.test',
}) as unknown as Env
const ctx = (env: Env, path: string, cookie?: string) => ({ request: new Request(`${SITE}${path}`, cookie ? { headers: { cookie } } : {}), env }) as never

/** An env holding one live emailed link (token `tok`) for `a@example.test`, and that link's URL with `next`. */
async function linked(next: string): Promise<{ env: Env; url: string }> {
  const env = await envOf()
  const now = Math.floor(Date.now() / 1000)
  await d1PendingAuthStore(env.DB!).insert({
    id: 'p1', email: 'a@example.test', tokenHash: await hashToken('tok'), codeHash: 'unused',
    createdAt: now, expiresAt: now + 600, consumedAt: null, attempts: 0, ipHash: null,
  })
  return { env, url: `${SITE}/auth/email/verify?token=tok&next=${encodeURIComponent(next)}` }
}

const verify = async (next: string): Promise<string | null> => {
  const { env, url } = await linked(next)
  return (await email({ request: new Request(url, { method: 'POST' }), env } as never)).headers.get('location')
}

async function declined(next: string): Promise<string | null> {
  const env = await envOf()
  const start = await oaStart(ctx(env, `/auth/oa?prompt=none&next=${encodeURIComponent(next)}`))
  const state = new URL(start.headers.get('location')!).searchParams.get('state')!
  const nonce = start.headers.getSetCookie().find(c => c.startsWith('__Host-oa_login_nonce='))!.split(';')[0]
  return (await oaCallback(ctx(env, `/auth/oa/callback?error=login_required&state=${encodeURIComponent(state)}`, `__Host-oa_sso_skip=attempt; ${nonce}`))).headers.get('location')
}

const HOSTILE = [
  ['a backslash', '/\\example.test'],
  ['a tab', '/\t/example.test'],
  ['dot segments that resolve to `//`', '/x/..//example.test'],
  ['two slashes', '//example.test'],
  ['an absolute URL', 'https://example.test/x'],
]

describe('an emailed link opened in another browser', () => {
  it('signs nothing in on `GET` (a mail scanner spends nothing), then signs in by its page\'s `POST`', async () => {
    const { env, url } = await linked('/scans')
    const get = await email({ request: new Request(url), env } as never)
    const post = await email({ request: new Request(url, { method: 'POST' }), env } as never)
    expect([get.status, get.headers.getSetCookie().length, post.status, post.headers.get('location'), post.headers.getSetCookie().length > 0])
      .toEqual([200, 0, 302, '/scans', true])
  })
})

describe('`next` off this origin goes home', () => {
  it.each(HOSTILE)('an emailed link, %s', async (_, next) => {
    expect(await verify(next)).toBe('/')
  })
  it.each(HOSTILE)('a declined OIDC attempt, %s', async (_, next) => {
    expect(await declined(next)).toBe('/?sso=login_required')
  })
})

describe('a path on this origin survives with its query', () => {
  it('an emailed link', async () => {
    expect(await verify('/scans?d=2026-11-01&p=a%2Fb')).toBe('/scans?d=2026-11-01&p=a%2Fb')
  })
  it('a declined OIDC attempt', async () => {
    expect(await declined('/scans?d=2026-11-01&p=a%2Fb')).toBe('/scans?d=2026-11-01&p=a%2Fb&sso=login_required')
  })
})
