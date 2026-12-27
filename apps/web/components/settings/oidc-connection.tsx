'use client'

import * as React from 'react'
import { useAuthStore } from '@/stores/auth-store'
import { api } from '@/lib/api'
import { startOidc } from '@/lib/oidc'
import { Button } from '@/components/ui/button'

/** Profile section that connects the account to its login at the identity provider. */
export function OidcConnection({ buttonLabel }: { buttonLabel: string }) {
  const { user, fetchUser } = useAuthStore()
  const [saving, setSaving] = React.useState(false)
  const [error, setError] = React.useState('')
  const connected = user?.oidc_connected ?? false

  async function handleClick() {
    setError('')
    setSaving(true)
    try {
      if (connected) {
        await api.post('/auth/oidc/disconnect')
        await fetchUser()
      } else {
        await startOidc('connect', null)
      }
    } catch (err: unknown) {
      setError(err instanceof Error ? err.message : 'Something went wrong. Please try again.')
    } finally {
      setSaving(false)
    }
  }

  return (
    <section className="space-y-4">
      <h3 className="text-sm font-semibold text-text-primary border-b border-border pb-2">
        Single sign-on
      </h3>
      <p className="text-sm text-text-secondary">
        {connected
          ? `Connected. You can use “${buttonLabel}” on the sign-in page.`
          : `Connect your account once to use “${buttonLabel}” on the sign-in page.`}
      </p>
      {error && <p className="text-xs text-status-error">{error}</p>}
      <Button variant="secondary" size="sm" loading={saving} disabled={!user} onClick={handleClick}>
        {connected ? 'Disconnect' : 'Connect'}
      </Button>
    </section>
  )
}
