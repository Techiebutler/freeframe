'use client'

import { setTokens } from '@/lib/auth'
import { usesRefreshCookie } from '@/lib/auth-transport'
import type { AuthTokens } from '@/types'
import { useState } from 'react'
import { useRouter } from 'next/navigation'
import { api, ApiError } from '@/lib/api'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { useBranding } from '@/components/shared/branding-provider'
import { useT, type TFunction } from '@/lib/i18n/use-t'

interface FormState {
  email: string
  name: string
  password: string
  confirmPassword: string
}

interface FormErrors {
  email?: string
  name?: string
  password?: string
  confirmPassword?: string
  general?: string
}

function validate(form: FormState, t: TFunction): FormErrors {
  const errors: FormErrors = {}
  if (!form.email) {
    errors.email = t('auth.emailRequired')
  } else if (!/^[^\s@]+@[^\s@]+\.[^\s@]+$/.test(form.email)) {
    errors.email = t('auth.emailInvalid')
  }
  if (!form.name.trim()) {
    errors.name = t('auth.nameRequired')
  }
  if (!form.password) {
    errors.password = t('auth.passwordRequired')
  } else if (form.password.length < 8) {
    errors.password = t('auth.passwordTooShort')
  }
  if (!form.confirmPassword) {
    errors.confirmPassword = t('auth.confirmPasswordRequired')
  } else if (form.password !== form.confirmPassword) {
    errors.confirmPassword = t('auth.passwordsMismatch')
  }
  return errors
}

export function SetupWizard() {
  const router = useRouter()
  const { orgName } = useBranding()
  const t = useT()
  const [form, setForm] = useState<FormState>({
    email: '',
    name: '',
    password: '',
    confirmPassword: '',
  })
  const [errors, setErrors] = useState<FormErrors>({})
  const [loading, setLoading] = useState(false)
  const [success, setSuccess] = useState(false)

  function handleChange(field: keyof FormState) {
    return (e: React.ChangeEvent<HTMLInputElement>) => {
      setForm((prev) => ({ ...prev, [field]: e.target.value }))
      // Clear field error on change
      if (errors[field]) {
        setErrors((prev) => ({ ...prev, [field]: undefined }))
      }
    }
  }

  async function handleSubmit(e: React.FormEvent) {
    e.preventDefault()
    const validation = validate(form, t)
    if (Object.keys(validation).length > 0) {
      setErrors(validation)
      return
    }

    setLoading(true)
    setErrors({})
    try {
      const tokens = await api.post<AuthTokens>('/setup/create-superadmin', {
        email: form.email,
        name: form.name,
        password: form.password,
      })
      if (usesRefreshCookie()) setTokens(tokens.access_token)
      setSuccess(true)
      setTimeout(() => {
        router.push('/login')
      }, 1800)
    } catch (err) {
      if (err instanceof ApiError) {
        setErrors({ general: err.detail })
      } else {
        setErrors({ general: t('common.somethingWentWrong') })
      }
    } finally {
      setLoading(false)
    }
  }

  if (success) {
    return (
      <div className="text-center py-8 animate-fade-in">
        <div className="mb-4 mx-auto flex h-12 w-12 items-center justify-center rounded-full bg-status-success/15">
          <svg className="h-6 w-6 text-status-success" fill="none" viewBox="0 0 24 24" stroke="currentColor" strokeWidth={2}>
            <path strokeLinecap="round" strokeLinejoin="round" d="M5 13l4 4L19 7" />
          </svg>
        </div>
        <h2 className="text-lg font-semibold text-text-primary mb-1">{t('auth.setup.created')}</h2>
        <p className="text-sm text-text-secondary">{t('auth.setup.redirecting')}</p>
      </div>
    )
  }

  return (
    <div>
      <div className="mb-8">
        <h1 className="text-xl font-semibold text-text-primary mb-1">{t('auth.setup.welcome', { orgName })}</h1>
        <p className="text-sm text-text-secondary">
          {t('auth.setup.subtitle')}
        </p>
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
          value={form.name}
          onChange={handleChange('name')}
          error={errors.name}
        />

        <Input
          label={t('auth.emailLabel')}
          type="email"
          placeholder={t('auth.emailPlaceholder')}
          autoComplete="email"
          value={form.email}
          onChange={handleChange('email')}
          error={errors.email}
        />

        <Input
          label={t('auth.passwordLabel')}
          type="password"
          placeholder={t('auth.passwordMinPlaceholder')}
          autoComplete="new-password"
          value={form.password}
          onChange={handleChange('password')}
          error={errors.password}
        />

        <Input
          label={t('auth.confirmPasswordLabel')}
          type="password"
          placeholder={t('auth.confirmPasswordPlaceholder')}
          autoComplete="new-password"
          value={form.confirmPassword}
          onChange={handleChange('confirmPassword')}
          error={errors.confirmPassword}
        />

        <Button
          type="submit"
          size="lg"
          loading={loading}
          className="mt-2 w-full"
        >
          {t('auth.setup.submit')}
        </Button>
      </form>
    </div>
  )
}
