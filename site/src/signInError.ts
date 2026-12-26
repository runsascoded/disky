/** `?error=` on `/signin` → what to tell the person. The Functions send the adapter's reason (`google:<why>`, `oa:<why>`,
 *  `app-link:<why>` from the macOS app's hand-off) or `link` for a dead emailed link. `?sso=` is the silent sign-in's marker (specs/oa-login-rp.md phase 2), never an
 *  error: nobody asked for that attempt, and the wall's buttons are the answer. `broker`: what the wall calls a broker
 *  that isn't OA's (`/auth/oa/client`'s `brand`); unset, OA's own copy. */
export function signInError(search: string, broker?: string): string | undefined {
  const code = new URLSearchParams(search).get('error')
  if (!code) return undefined
  if (code === 'link') return 'That sign-in link is no longer valid — it may have expired or already been used. Ask for a fresh code below.'
  if (code.startsWith('app-link:')) {
    return code === 'app-link:not-allowed'
      ? "This address isn't on the list for this site."
      : 'That disky sign-in link is no longer valid — it expires after a minute and works once. Click "Open in disky" again in your browser.'
  }
  if (code.startsWith('google:')) {
    const why = code.slice('google:'.length)
    const replay = /state|nonce/.test(why)
    return replay
      ? "Google sign-in didn't complete — the attempt expired or the page was reloaded mid-way. Try again."
      : `Google sign-in didn't complete (${why}). Try again, or use an emailed code.`
  }
  if (code.startsWith('oa:')) {
    const why = code.slice('oa:'.length)
    const name = broker ?? 'OA'
    if (why === 'login_required') return `Sign in with ${name} needs you to sign in at ${name} first. Click "Sign in with ${name}" to continue.`
    if (why === 'access_denied') {
      // OA's broker admits its own Workspace only; another (RAC's is open) refuses nobody by domain.
      return broker
        ? `${name} sign-in was cancelled or refused. Try again, or use another way below.`
        : 'OA sign-in was cancelled or refused. It admits openathena.ai accounts only; others can use an emailed code.'
    }
    return /state|nonce/.test(why)
      ? `${name} sign-in didn't complete — the attempt expired or the page was reloaded mid-way. Try again.`
      : `${name} sign-in didn't complete (${why}). Try again, or use another way below.`
  }
  return 'Sign-in didn\'t complete. Try again.'
}
