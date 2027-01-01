import { api } from './api'

type Purpose = 'login' | 'connect'

interface PendingSignIn {
  purpose: Purpose
  ticket: string
  /** App path to open afterwards, without the basePath. Check it before use. */
  returnTo: string | null
}

// Per tab, and gone with it. The ticket only works together with the code the
// provider sends back to this same tab.
const PENDING_KEY = 'ff_oidc_pending'

/**
 * Sends this tab to the identity provider, which returns it to /login/oidc.
 * Connecting takes the code that /auth/oidc/connect-code mailed.
 */
export async function startOidc(purpose: Purpose, returnTo: string | null, emailCode?: string): Promise<void> {
  const { authorization_url, ticket } = await api.post<{ authorization_url: string; ticket: string }>(
    '/auth/oidc/start',
    { purpose, email_code: emailCode },
  )
  const pending: PendingSignIn = { purpose, ticket, returnTo }
  sessionStorage.setItem(PENDING_KEY, JSON.stringify(pending))
  window.location.assign(authorization_url)
}

/** What `startOidc` left in this tab, at most once: a code works only once too. */
export function takePendingOidc(): PendingSignIn | null {
  const stored = sessionStorage.getItem(PENDING_KEY)
  sessionStorage.removeItem(PENDING_KEY)
  return stored ? JSON.parse(stored) : null
}
