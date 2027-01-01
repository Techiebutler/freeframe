'use client'

import { useState, useRef, useEffect, KeyboardEvent, ClipboardEvent } from 'react'
import { api, ApiError } from '@/lib/api'
import { setTokens } from '@/lib/auth'
import { useAuthStore } from '@/stores/auth-store'
import { useBranding } from '@/components/shared/branding-provider'
import { OidcButton } from '@/components/auth/oidc-button'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { withBasePath } from '@/lib/base-path'
import { safeInternalPath } from '@/lib/safe-redirect'
import { cn } from '@/lib/utils'
import type { VerifyCodeResponse, AuthTokens } from '@/types'

type Step = 'email' | 'code' | 'password' | 'classic' | 'oidc'

/** A login at the identity provider, to connect to the account that signs in. */
export interface LoginToConnect {
  ticket: string
  /** App path to open afterwards, without the basePath. */
  returnTo: string | null
  /** The ticket is used up or refused; asking for another code would not help. */
  onRefused: (message: string) => void
}

/**
 * Opens the page someone was on their way to when they had to sign in, or the
 * projects. A full load: the router may still hold the redirect to /login that
 * it got for that page while signed out, and would stay on the form.
 */
function openRequestedPage(path = new URLSearchParams(window.location.search).get('from')): void {
  window.location.replace(withBasePath(safeInternalPath(path)))
}

export function LoginForm({ connect }: { connect?: LoginToConnect }) {
  const { defaultLoginMode, oidcButtonLabel } = useBranding()
  let initialStep: Step = 'email'
  // Connecting a login takes the mailed code, whatever the default is.
  if (!connect && defaultLoginMode === 'password') initialStep = 'classic'
  if (!connect && defaultLoginMode === 'oidc' && oidcButtonLabel) initialStep = 'oidc'
  const [step, setStep] = useState<Step>(initialStep)
  const choseStep = useRef(false)
  const [email, setEmail] = useState('')
  const [emailError, setEmailError] = useState('')
  const [code, setCode] = useState(['', '', '', '', '', ''])
  const [codeError, setCodeError] = useState('')
  const [password, setPassword] = useState('')
  const [confirmPassword, setConfirmPassword] = useState('')
  const [passwordError, setPasswordError] = useState('')
  const [generalError, setGeneralError] = useState('')
  const [loading, setLoading] = useState(false)

  // Classic login fields
  const [classicEmail, setClassicEmail] = useState('')
  const [classicPassword, setClassicPassword] = useState('')
  const [classicError, setClassicError] = useState('')

  const codeRefs = useRef<(HTMLInputElement | null)[]>([])

  useEffect(() => {
    if (choseStep.current || email || classicEmail || classicPassword) return
    if (step === 'email' || step === 'classic' || step === 'oidc') setStep(initialStep)
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [initialStep])

  useEffect(() => {
    if (step === 'code') {
      codeRefs.current[0]?.focus()
    }
  }, [step])

  /** Hands back the login to connect when the API will not take it, now or later. */
  function refused(err: unknown): boolean {
    if (!connect || !(err instanceof ApiError) || ![400, 403, 409].includes(err.status)) return false
    connect.onRefused(err.detail)
    return true
  }

  // ─── Step 1: Send magic code ──────────────────────────────────────────────

  async function handleSendCode(e: React.FormEvent) {
    e.preventDefault()
    setEmailError('')
    setGeneralError('')

    if (!email) {
      setEmailError('Email is required')
      return
    }
    if (!/^[^\s@]+@[^\s@]+\.[^\s@]+$/.test(email)) {
      setEmailError('Enter a valid email address')
      return
    }

    setLoading(true)
    try {
      await api.post('/auth/send-magic-code', { email, oidc_ticket: connect?.ticket })
      setStep('code')
    } catch (err) {
      if (refused(err)) return
      if (err instanceof ApiError) {
        setGeneralError(err.detail)
      } else {
        setGeneralError('Failed to send code. Please try again.')
      }
    } finally {
      setLoading(false)
    }
  }

  // ─── Step 2: Verify code ─────────────────────────────────────────────────

  function handleCodeChange(index: number, value: string) {
    const digit = value.replace(/\D/g, '').slice(-1)
    const newCode = [...code]
    newCode[index] = digit
    setCode(newCode)
    setCodeError('')

    if (digit && index < 5) {
      codeRefs.current[index + 1]?.focus()
    }

    // Auto-submit when all digits filled
    if (digit && index === 5) {
      const fullCode = [...newCode].join('')
      if (fullCode.length === 6) {
        submitCode(fullCode)
      }
    }
  }

  function handleCodeKeyDown(index: number, e: KeyboardEvent<HTMLInputElement>) {
    if (e.key === 'Backspace' && !code[index] && index > 0) {
      codeRefs.current[index - 1]?.focus()
    }
  }

  function handleCodePaste(e: ClipboardEvent<HTMLInputElement>) {
    e.preventDefault()
    const pasted = e.clipboardData.getData('text').replace(/\D/g, '').slice(0, 6)
    if (pasted.length > 0) {
      const newCode = Array.from({ length: 6 }, (_, i) => pasted[i] || '')
      setCode(newCode)
      codeRefs.current[Math.min(pasted.length, 5)]?.focus()
      if (pasted.length === 6) {
        submitCode(pasted)
      }
    }
  }

  async function submitCode(codeStr: string) {
    setCodeError('')
    setGeneralError('')
    setLoading(true)
    try {
      const res = await api.post<VerifyCodeResponse>('/auth/verify-magic-code', {
        email,
        code: codeStr,
        oidc_ticket: connect?.ticket,
      })

      // Whoever connects a login signs in with that, and needs no password.
      if (res.needs_password && !connect) {
        // Persist the tokens issued by verify-magic-code before moving on:
        // /auth/set-password requires an authenticated user (get_current_user),
        // so without these the set-password call 401s and bounces the user out.
        setTokens(res.access_token, res.refresh_token)
        setStep('password')
      } else {
        setTokens(res.access_token, res.refresh_token)
        await useAuthStore.getState().fetchUser()
        const user = useAuthStore.getState().user
        openRequestedPage(connect?.returnTo)
      }
    } catch (err) {
      if (refused(err)) return
      if (err instanceof ApiError) {
        setCodeError(err.detail)
      } else {
        setCodeError('Invalid or expired code. Please try again.')
      }
      setCode(['', '', '', '', '', ''])
      codeRefs.current[0]?.focus()
    } finally {
      setLoading(false)
    }
  }

  async function handleVerifyCode(e: React.FormEvent) {
    e.preventDefault()
    const codeStr = code.join('')
    if (codeStr.length < 6) {
      setCodeError('Enter the 6-digit code')
      return
    }
    await submitCode(codeStr)
  }

  // ─── Step 3: Set password ────────────────────────────────────────────────

  async function handleSetPassword(e: React.FormEvent) {
    e.preventDefault()
    setPasswordError('')
    setGeneralError('')

    if (!password) {
      setPasswordError('Password is required')
      return
    }
    if (password.length < 8) {
      setPasswordError('Password must be at least 8 characters')
      return
    }
    if (password !== confirmPassword) {
      setPasswordError('Passwords do not match')
      return
    }

    setLoading(true)
    try {
      const res = await api.post<AuthTokens>('/auth/set-password', {
        email,
        code: code.join(''),
        password,
      })
      setTokens(res.access_token, res.refresh_token)
      await useAuthStore.getState().fetchUser()
      const u = useAuthStore.getState().user
      openRequestedPage()
    } catch (err) {
      if (err instanceof ApiError) {
        setGeneralError(err.detail)
      } else {
        setGeneralError('Something went wrong. Please try again.')
      }
    } finally {
      setLoading(false)
    }
  }

  // ─── Classic login ───────────────────────────────────────────────────────

  async function handleClassicLogin(e: React.FormEvent) {
    e.preventDefault()
    setClassicError('')

    if (!classicEmail || !classicPassword) {
      setClassicError('Email and password are required')
      return
    }
    if (!/^[^\s@]+@[^\s@]+\.[^\s@]+$/.test(classicEmail)) {
      setClassicError('Enter a valid email address')
      return
    }

    setLoading(true)
    try {
      const res = await api.post<AuthTokens>('/auth/login', {
        email: classicEmail,
        password: classicPassword,
      })
      setTokens(res.access_token, res.refresh_token)
      await useAuthStore.getState().fetchUser()
      const u = useAuthStore.getState().user
      openRequestedPage()
    } catch (err) {
      if (err instanceof ApiError) {
        setClassicError(err.detail)
      } else {
        setClassicError('Invalid email or password')
      }
    } finally {
      setLoading(false)
    }
  }

  // ─── Render ──────────────────────────────────────────────────────────────

  if (step === 'oidc' && oidcButtonLabel) {
    return (
      <div className="animate-slide-up">
        <div className="mb-8">
          <h1 className="text-xl font-semibold text-text-primary mb-1">Sign in</h1>
          <p className="text-sm text-text-secondary">Use your organization&apos;s login to continue.</p>
        </div>

        <OidcButton label={oidcButtonLabel} variant="primary" />

        <div className="mt-6 text-center space-y-2">
          <button
            type="button"
            onClick={() => { choseStep.current = true; setStep('email') }}
            className="block w-full text-base text-text-tertiary hover:text-text-secondary transition-colors"
          >
            Sign in with magic code instead
          </button>
          <button
            type="button"
            onClick={() => { choseStep.current = true; setStep('classic') }}
            className="block w-full text-base text-text-tertiary hover:text-text-secondary transition-colors"
          >
            Sign in with password instead
          </button>
        </div>
      </div>
    )
  }

  if (step === 'classic') {
    return (
      <div className="animate-slide-up">
        <div className="mb-8">
          <h1 className="text-xl font-semibold text-text-primary mb-1">Sign in</h1>
          <p className="text-sm text-text-secondary">Enter your email and password to continue.</p>
        </div>

        <form onSubmit={handleClassicLogin} className="flex flex-col gap-4">
          {classicError && (
            <div className="rounded-md border border-status-error/30 bg-status-error/10 px-3 py-2.5 text-sm text-status-error">
              {classicError}
            </div>
          )}

          <Input
            label="Email address"
            type="email"
            placeholder="you@example.com"
            autoComplete="email"
            value={classicEmail}
            onChange={(e) => setClassicEmail(e.target.value)}
          />

          <Input
            label="Password"
            type="password"
            placeholder="Your password"
            autoComplete="current-password"
            value={classicPassword}
            onChange={(e) => setClassicPassword(e.target.value)}
          />

          <Button type="submit" size="lg" loading={loading} className="mt-2 w-full">
            Sign in
          </Button>
        </form>

        {oidcButtonLabel && (
          <div className="mt-3">
            <OidcButton label={oidcButtonLabel} variant="secondary" />
          </div>
        )}

        <div className="mt-6 text-center">
          <button
            type="button"
            onClick={() => { choseStep.current = true; setStep('email'); setClassicError('') }}
            className="text-base text-text-tertiary hover:text-text-secondary transition-colors"
          >
            Sign in with magic code instead
          </button>
        </div>
      </div>
    )
  }

  if (step === 'password') {
    return (
      <div className="animate-slide-up">
        <div className="mb-8">
          <h1 className="text-xl font-semibold text-text-primary mb-1">Create your password</h1>
          <p className="text-sm text-text-secondary">
            Set a password to secure your account going forward.
          </p>
        </div>

        <form onSubmit={handleSetPassword} className="flex flex-col gap-4">
          {generalError && (
            <div className="rounded-md border border-status-error/30 bg-status-error/10 px-3 py-2.5 text-sm text-status-error">
              {generalError}
            </div>
          )}

          <Input
            label="Password"
            type="password"
            placeholder="Min. 8 characters"
            autoComplete="new-password"
            value={password}
            onChange={(e) => { setPassword(e.target.value); setPasswordError('') }}
            error={passwordError}
          />

          <Input
            label="Confirm password"
            type="password"
            placeholder="Repeat password"
            autoComplete="new-password"
            value={confirmPassword}
            onChange={(e) => setConfirmPassword(e.target.value)}
          />

          <Button type="submit" size="lg" loading={loading} className="mt-2 w-full">
            Set password &amp; continue
          </Button>
        </form>
      </div>
    )
  }

  if (step === 'code') {
    return (
      <div className="animate-slide-up">
        <div className="mb-8">
          <h1 className="text-xl font-semibold text-text-primary mb-1">Check your email</h1>
          {/* The API answers identically whether or not the address has an
              account, deliberately, so that this endpoint cannot be used to
              enumerate registered emails. Claiming "we sent a code" asserts
              something it never told us, and for an unknown address it is
              simply untrue: the person then waits for mail that cannot
              arrive. Say only what the server guarantees. (#248) */}
          <p className="text-sm text-text-secondary">
            If{' '}
            <span className="text-text-primary font-medium">{email}</span>
            {' '}has an account, a 6-digit code is on its way.
          </p>
        </div>

        <form onSubmit={handleVerifyCode} className="flex flex-col gap-6">
          {/* 6-digit code inputs */}
          <div className="flex gap-2 justify-between">
            {code.map((digit, i) => (
              <input
                key={i}
                ref={(el) => { codeRefs.current[i] = el }}
                type="text"
                inputMode="numeric"
                maxLength={1}
                value={digit}
                onChange={(e) => handleCodeChange(i, e.target.value)}
                onKeyDown={(e) => handleCodeKeyDown(i, e)}
                onPaste={handleCodePaste}
                className={cn(
                  'h-12 w-full max-w-[48px] rounded-md border bg-bg-secondary text-center text-lg font-semibold text-text-primary',
                  'transition-colors focus:outline-none focus:border-border-focus focus:ring-1 focus:ring-border-focus',
                  codeError ? 'border-status-error' : 'border-border',
                )}
              />
            ))}
          </div>

          {codeError ? (
            <p className="text-sm text-status-error -mt-3">{codeError}</p>
          ) : (
            // A mistyped address is the common case behind "no code arrived",
            // and it is the one thing the person can check without us telling
            // them whether the account exists.
            <p className="text-sm text-text-tertiary -mt-3">
              Didn&apos;t get a code? Check the address for typos.
            </p>
          )}

          <Button type="submit" size="lg" loading={loading} className="w-full">
            Verify code
          </Button>
        </form>

        <div className="mt-6 text-center space-y-2">
          <button
            type="button"
            onClick={() => { setStep('email'); setCode(['', '', '', '', '', '']); setCodeError('') }}
            className="block w-full rounded-md border border-border bg-bg-secondary px-4 py-2.5 text-sm font-medium text-text-secondary transition-colors hover:border-border-focus hover:text-text-primary"
          >
            Use a different email
          </button>
        </div>
      </div>
    )
  }

  // Step: Email (magic code entry)
  return (
    <div className="animate-slide-up">
      <div className="mb-8">
        <h1 className="text-xl font-semibold text-text-primary mb-1">
          {connect ? 'Connect your account' : 'Magic code sign-in'}
        </h1>
        <p className="text-sm text-text-secondary">
          {connect
            ? 'Enter the email of your FreeFrame account and we\'ll send you a code. After that, this login opens your account.'
            : 'Enter your email and we\'ll send you a sign-in code.'}
        </p>
      </div>

      <form onSubmit={handleSendCode} className="flex flex-col gap-4">
        {generalError && (
          <div className="rounded-md border border-status-error/30 bg-status-error/10 px-3 py-2.5 text-sm text-status-error">
            {generalError}
          </div>
        )}

        <Input
          label="Email address"
          type="email"
          placeholder="you@example.com"
          autoComplete="email"
          value={email}
          onChange={(e) => { setEmail(e.target.value); setEmailError('') }}
          error={emailError}
        />

        <Button type="submit" size="lg" loading={loading} className="mt-2 w-full">
          {connect ? 'Send code' : 'Send magic code'}
        </Button>
      </form>

      {!connect && oidcButtonLabel && (
        <div className="mt-3">
          <OidcButton label={oidcButtonLabel} variant="secondary" />
        </div>
      )}

      {!connect && (
        <div className="mt-6 text-center">
          <button
            type="button"
            onClick={() => { choseStep.current = true; setStep('classic'); setGeneralError('') }}
            className="text-base text-text-tertiary hover:text-text-secondary transition-colors"
          >
            Sign in with password instead
          </button>
        </div>
      )}
    </div>
  )
}
