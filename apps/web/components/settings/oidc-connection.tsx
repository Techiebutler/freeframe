'use client'

import * as React from 'react'
import { useAuthStore } from '@/stores/auth-store'
import { api } from '@/lib/api'
import { startOidc } from '@/lib/oidc'
import { OidcIcon } from '@/components/auth/oidc-icon'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'

type Action = 'code' | 'start' | 'disconnect'

// The button's text is the only place an admin names the provider.
function connectedText(buttonLabel: string) {
  const provider = buttonLabel.match(/^sign in with (.+)$/i)?.[1]
  return provider ? `Connected to ${provider}.` : 'Connected.'
}

/** Profile section that connects the account to its login at the identity provider. */
export function OidcConnection({ buttonLabel }: { buttonLabel: string }) {
  const { user, fetchUser } = useAuthStore()
  const [running, setRunning] = React.useState<Action | null>(null)
  const [error, setError] = React.useState('')
  const [codesSent, setCodesSent] = React.useState(0)
  const [code, setCode] = React.useState('')
  const codeRef = React.useRef<HTMLInputElement>(null)
  const connectRef = React.useRef<HTMLButtonElement>(null)
  const connected = user?.oidc_connected ?? false
  const enteringCode = codesSent > 0 && !connected

  async function run(action: Action, work: () => Promise<unknown>) {
    setError('')
    setRunning(action)
    try {
      await work()
    } catch (err: unknown) {
      setError(err instanceof Error ? err.message : 'Something went wrong. Please try again.')
    } finally {
      setRunning(null)
      setCode('')
    }
  }

  const sendCode = () => run('code', async () => {
    await api.post('/auth/oidc/connect-code')
    setCodesSent((sent) => sent + 1)
  })

  const disconnect = () => run('disconnect', async () => {
    await api.post('/auth/oidc/disconnect')
    setCodesSent(0)
    await fetchUser()
  })

  function handleSubmit(e: React.FormEvent) {
    e.preventDefault()
    if (code.length < 6) {
      setError('Enter the 6-digit code')
      return
    }
    void run('start', () => startOidc('connect', null, code))
  }

  function cancel() {
    setCodesSent(0)
    setCode('')
    setError('')
  }

  // A button that was just pressed is disabled or gone, and the focus with it.
  const wasEntering = React.useRef(false)
  React.useEffect(() => {
    if (running) return
    if (enteringCode) codeRef.current?.focus()
    else if (wasEntering.current) connectRef.current?.focus()
    wasEntering.current = enteringCode
  }, [running, enteringCode])

  return (
    <section className="space-y-4">
      <h3 className="text-sm font-semibold text-text-primary border-b border-border pb-2">
        Single sign-on
      </h3>
      {enteringCode ? (
        <form onSubmit={handleSubmit} className="space-y-4">
          <p className="text-sm text-text-secondary" role="status">
            Check your email. A {codesSent > 1 ? 'new ' : ''}6-digit code is on its way to{' '}
            <span className="text-text-primary font-medium break-words">{user?.email}</span>.
          </p>
          <Input
            ref={codeRef}
            id="oidc-connect-code"
            label="6-digit code"
            inputMode="numeric"
            autoComplete="one-time-code"
            value={code}
            onChange={(e) => { setCode(e.target.value.replace(/\D/g, '').slice(0, 6)); setError('') }}
            error={error}
            aria-invalid={!!error}
          />
          <div className="flex flex-wrap gap-2">
            <Button type="submit" variant="secondary" size="sm" loading={running === 'start'} disabled={!!running}>
              Continue
            </Button>
            <Button type="button" variant="ghost" size="sm" loading={running === 'code'} disabled={!!running} onClick={sendCode}>
              Send a new code
            </Button>
            <Button type="button" variant="ghost" size="sm" disabled={!!running} onClick={cancel}>
              Cancel
            </Button>
          </div>
        </form>
      ) : (
        <>
          <div className="flex items-center gap-3">
            <OidcIcon />
            <p className="text-sm text-text-secondary">
              {connected
                ? connectedText(buttonLabel)
                : `Connect your account once to use “${buttonLabel}” on the sign-in page. We’ll email you a code first.`}
            </p>
          </div>
          {error && <p className="text-xs text-status-error">{error}</p>}
          <Button
            ref={connectRef}
            variant="secondary"
            size="sm"
            loading={!!running}
            disabled={!user}
            onClick={connected ? disconnect : sendCode}
          >
            {connected ? 'Disconnect' : 'Connect'}
          </Button>
        </>
      )}
    </section>
  )
}
