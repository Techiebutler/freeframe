'use client'

import { useEffect, useRef, useState } from 'react'
import Link from 'next/link'
import { useRouter } from 'next/navigation'
import { api, ApiError } from '@/lib/api'
import { ensureAccessToken, setTokens } from '@/lib/auth'
import { takePendingOidc } from '@/lib/oidc'
import { safeInternalPath } from '@/lib/safe-redirect'
import { useAuthStore } from '@/stores/auth-store'
import { Button } from '@/components/ui/button'
import type { AuthTokens } from '@/types'

const PROFILE_PATH = '/settings/profile'
const SIGN_IN_TO_CONNECT_PATH = `/login?from=${encodeURIComponent(PROFILE_PATH)}`

/** Where the identity provider sends people back to, for signing in and for connecting. */
export default function OidcReturnPage() {
  const router = useRouter()
  const [error, setError] = useState('')
  const [connecting, setConnecting] = useState(false)
  const [notConnected, setNotConnected] = useState(false)
  const started = useRef(false)

  useEffect(() => {
    // Strict Mode runs effects twice, and the code works only once.
    if (started.current) return
    started.current = true

    async function finish() {
      const pending = takePendingOidc()
      const params = new URLSearchParams(window.location.search)
      const code = params.get('code')
      const state = params.get('state')
      const refusal = params.get('error')
      setConnecting(pending?.purpose === 'connect')
      if (!pending || !state || !(code || refusal)) {
        setError('This sign-in has expired or was cancelled. Please start again.')
        return
      }
      // The API logs an error from the provider, and words it for people.
      const body = { ...(code ? { code } : { error: refusal }), state, ticket: pending.ticket }
      try {
        if (pending.purpose === 'connect') {
          // This page loaded from scratch, so the access token may have to be restored.
          await ensureAccessToken()
          await api.post('/auth/oidc/connect', body)
          router.replace(PROFILE_PATH)
          return
        }
        const res = await api.post<AuthTokens>('/auth/oidc/login', body)
        setTokens(res.access_token, res.refresh_token)
        await useAuthStore.getState().fetchUser()
        router.replace(safeInternalPath(pending.returnTo))
      } catch (err) {
        setNotConnected(err instanceof ApiError && err.code === 'oidc_not_connected')
        setError(err instanceof ApiError ? err.detail : 'Something went wrong. Please start again.')
      }
    }
    void finish()
  }, [router])

  // Everyone's first sign-in this way ends here, so it is a next step, not an error.
  if (notConnected) {
    return (
      <div className="animate-slide-up">
        <div className="mb-8" role="status">
          <h1 className="text-xl font-semibold text-text-primary mb-1">Connect your account first</h1>
          <p className="text-sm text-text-secondary">{error}</p>
        </div>
        <Button asChild size="lg" className="w-full">
          <Link href={SIGN_IN_TO_CONNECT_PATH}>Sign in to connect</Link>
        </Button>
      </div>
    )
  }

  return (
    <div className="animate-slide-up">
      <div className="mb-8">
        <h1 className="text-xl font-semibold text-text-primary mb-1">
          {connecting ? 'Connect your account' : 'Sign in'}
        </h1>
        {!error && <p className="text-sm text-text-secondary" role="status">One moment…</p>}
      </div>
      {error && (
        <div className="flex flex-col gap-4">
          <div
            role="alert"
            className="rounded-md border border-status-error/30 bg-status-error/10 px-3 py-2.5 text-sm text-status-error"
          >
            {error}
          </div>
          <Button asChild variant="secondary" size="lg" className="w-full">
            <Link href={connecting ? PROFILE_PATH : '/login'}>
              {connecting ? 'Back to your profile' : 'Back to sign in'}
            </Link>
          </Button>
        </div>
      )}
    </div>
  )
}
