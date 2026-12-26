import { describe, expect, it } from 'vitest'
import { signInError } from './signInError'

describe('what `/signin` tells the person', () => {
  it('the silent sign-in\'s marker is no error: `?sso=` says nothing, whatever the broker answered', () => {
    expect(['?sso=login_required', '?sso=interaction_required', '?sso=access_denied', '?sso=error', '?next=%2Fscans&sso=login_required', ''].map(s => signInError(s)))
      .toEqual([undefined, undefined, undefined, undefined, undefined, undefined])
  })
  it('`?error=` still explains itself', () => {
    expect(['?error=oa:login_required', '?error=oa:access_denied', '?error=oa:bad%20state', '?error=link'].map(s => signInError(s))).toEqual([
      'Sign in with OA needs you to sign in at OA first. Click "Sign in with OA" to continue.',
      'OA sign-in was cancelled or refused. It admits openathena.ai accounts only; others can use an emailed code.',
      "OA sign-in didn't complete — the attempt expired or the page was reloaded mid-way. Try again.",
      'That sign-in link is no longer valid — it may have expired or already been used. Ask for a fresh code below.',
    ])
  })
  it('a broker that isn\'t OA\'s (`OA_LOGIN_NAME`) is called by its name, with no claim about whom it admits', () => {
    expect(['?error=oa:login_required', '?error=oa:access_denied', '?error=oa:bad%20state', '?error=oa:no%20verified%20email', '?error=link'].map(s => signInError(s, 'rbw.sh'))).toEqual([
      'Sign in with rbw.sh needs you to sign in at rbw.sh first. Click "Sign in with rbw.sh" to continue.',
      'rbw.sh sign-in was cancelled or refused. Try again, or use another way below.',
      "rbw.sh sign-in didn't complete — the attempt expired or the page was reloaded mid-way. Try again.",
      "rbw.sh sign-in didn't complete (no verified email). Try again, or use another way below.",
      'That sign-in link is no longer valid — it may have expired or already been used. Ask for a fresh code below.',
    ])
  })
})
