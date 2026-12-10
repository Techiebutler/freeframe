'use client'

import { useState, useEffect } from 'react'
import { useRouter } from 'next/navigation'
import { api, ApiError } from '@/lib/api'
import { setTokens } from '@/lib/auth'
import { useAuthStore } from '@/stores/auth-store'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { useT, type TFunction } from '@/lib/i18n/use-t'
import type { AuthTokens, OrgRole } from '@/types'

interface InviteDetails {
  email: string
  org_name: string
  inviter_name: string
  role: OrgRole
}

interface InviteAcceptProps {
  token: string
}

interface FormErrors {
  name?: string
  password?: string
  confirmPassword?: string
  general?: string
}

function validate(name: string, password: string, confirmPassword: string, t: TFunction): FormErrors {
  const errors: FormErrors = {}
  if (!name.trim()) errors.name = t('auth.nameRequired')
  if (!password) {
    errors.password = t('auth.passwordRequired')
  } else if (password.length < 8) {
    errors.password = t('auth.passwordTooShort')
  }
  if (password !== confirmPassword) errors.confirmPassword = t('auth.passwordsMismatch')
  return errors
}

export function InviteAccept({ token }: InviteAcceptProps) {
  const router = useRouter()
  const t = useT()
  const [invite, setInvite] = useState<InviteDetails | null>(null)
  const [inviteError, setInviteError] = useState<string | null>(null)
  const [inviteLoading, setInviteLoading] = useState(true)

  const [name, setName] = useState('')
  const [password, setPassword] = useState('')
  const [confirmPassword, setConfirmPassword] = useState('')
  const [errors, setErrors] = useState<FormErrors>({})
  const [submitting, setSubmitting] = useState(false)

  useEffect(() => {
    async function fetchInvite() {
      try {
        const data = await api.get<InviteDetails>(`/auth/invite/${token}`)
        setInvite(data)
      } catch (err) {
        if (err instanceof ApiError) {
          setInviteError(err.status === 404 ? t('auth.invite.invalidLink') : err.detail)
        } else {
          setInviteError(t('auth.invite.loadFailed'))
        }
      } finally {
        setInviteLoading(false)
      }
    }
    fetchInvite()
  }, [token, t])

  async function handleSubmit(e: React.FormEvent) {
    e.preventDefault()
    const validation = validate(name, password, confirmPassword, t)
    if (Object.keys(validation).length > 0) {
      setErrors(validation)
      return
    }

    setSubmitting(true)
    setErrors({})
    try {
      const res = await api.post<AuthTokens>('/auth/accept-invite', {
        token,
        name,
        password,
      })
      setTokens(res.access_token, res.refresh_token)
      await useAuthStore.getState().fetchUser()
      router.replace('/')
    } catch (err) {
      if (err instanceof ApiError) {
        setErrors({ general: err.detail })
      } else {
        setErrors({ general: t('common.somethingWentWrong') })
      }
    } finally {
      setSubmitting(false)
    }
  }

  if (inviteLoading) {
    return (
      <div className="flex items-center justify-center py-12">
        <div className="h-5 w-5 animate-spin rounded-full border-2 border-border border-t-accent" />
      </div>
    )
  }

  if (inviteError) {
    return (
      <div className="text-center py-8">
        <div className="mb-4 mx-auto flex h-12 w-12 items-center justify-center rounded-full bg-status-error/15">
          <svg className="h-6 w-6 text-status-error" fill="none" viewBox="0 0 24 24" stroke="currentColor" strokeWidth={2}>
            <path strokeLinecap="round" strokeLinejoin="round" d="M6 18L18 6M6 6l12 12" />
          </svg>
        </div>
        <h2 className="text-lg font-semibold text-text-primary mb-2">{t('auth.invite.invalidTitle')}</h2>
        <p className="text-sm text-text-secondary">{inviteError}</p>
      </div>
    )
  }

  return (
    <div className="animate-fade-in">
      {/* Invite card */}
      {invite && (
        <div className="mb-8 rounded-lg border border-border bg-bg-secondary p-4">
          <p className="text-xs text-text-tertiary uppercase tracking-wider mb-2">{t('auth.invite.invitedTo')}</p>
          <p className="text-base font-semibold text-text-primary mb-1">{invite.org_name}</p>
          <p className="text-sm text-text-secondary">
            {t.rich('auth.invite.invitedBy', {
              inviter: <span key="inviter" className="text-text-primary">{invite.inviter_name}</span>,
              role: <span key="role" className="capitalize text-text-primary">{t(`auth.invite.role.${invite.role}`)}</span>,
            })}
          </p>
          <p className="text-sm text-text-tertiary mt-1">{invite.email}</p>
        </div>
      )}

      <div className="mb-6">
        <h1 className="text-xl font-semibold text-text-primary mb-1">{t('auth.invite.title')}</h1>
        <p className="text-sm text-text-secondary">{t('auth.invite.subtitle')}</p>
      </div>

      <form onSubmit={handleSubmit} className="flex flex-col gap-4">
        {errors.general && (
          <div className="rounded-md border border-status-error/30 bg-status-error/10 px-3 py-2.5 text-sm text-status-error">
            {errors.general}
          </div>
        )}

        <Input
          label={t('auth.fullNameLabel')}
          type="text"
          placeholder="Alex Johnson"
          autoComplete="name"
          value={name}
          onChange={(e) => { setName(e.target.value); setErrors((p) => ({ ...p, name: undefined })) }}
          error={errors.name}
        />

        <Input
          label={t('auth.passwordLabel')}
          type="password"
          placeholder={t('auth.passwordMinPlaceholder')}
          autoComplete="new-password"
          value={password}
          onChange={(e) => { setPassword(e.target.value); setErrors((p) => ({ ...p, password: undefined })) }}
          error={errors.password}
        />

        <Input
          label={t('auth.confirmPasswordLabel')}
          type="password"
          placeholder={t('auth.confirmPasswordPlaceholder')}
          autoComplete="new-password"
          value={confirmPassword}
          onChange={(e) => { setConfirmPassword(e.target.value); setErrors((p) => ({ ...p, confirmPassword: undefined })) }}
          error={errors.confirmPassword}
        />

        <Button type="submit" size="lg" loading={submitting} className="mt-2 w-full">
          {t('auth.invite.submit')}
        </Button>
      </form>
    </div>
  )
}
