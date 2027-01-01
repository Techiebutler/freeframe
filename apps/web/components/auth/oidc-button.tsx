'use client'

import { useState } from 'react'
import { ApiError } from '@/lib/api'
import { startOidc } from '@/lib/oidc'
import { OidcIcon } from '@/components/auth/oidc-icon'
import { Button, type ButtonProps } from '@/components/ui/button'

export function OidcButton({ label, variant }: { label: string; variant: ButtonProps['variant'] }) {
  const [loading, setLoading] = useState(false)
  const [error, setError] = useState('')

  async function handleClick() {
    setError('')
    setLoading(true)
    try {
      await startOidc('login', new URLSearchParams(window.location.search).get('from'))
    } catch (err) {
      setError(err instanceof ApiError ? err.detail : 'Something went wrong. Please try again.')
    } finally {
      setLoading(false)
    }
  }

  return (
    <div className="flex flex-col gap-4">
      {error && (
        <div className="rounded-md border border-status-error/30 bg-status-error/10 px-3 py-2.5 text-sm text-status-error">
          {error}
        </div>
      )}
      <Button type="button" variant={variant} size="lg" loading={loading} onClick={handleClick} className="w-full">
        {!loading && <OidcIcon />}
        {label}
      </Button>
    </div>
  )
}
