import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { cleanup, fireEvent, render, screen } from '@testing-library/react'
import type { User } from '@/types'
import { api } from '@/lib/api'
import { useAuthStore } from '@/stores/auth-store'
import { LOCALE_COOKIE } from '@/lib/i18n/locales'
import { useLocale, useT } from '@/lib/i18n/use-t'
import { LocaleProvider } from '../locale-provider'

vi.mock('@/lib/api', () => ({
  api: {
    patch: vi.fn().mockResolvedValue(undefined),
  },
}))

const user = (language: string): User => ({
  id: 'user-1',
  email: 'test@example.com',
  name: 'Test User',
  avatar_url: null,
  avatar_color: null,
  status: 'active',
  is_superadmin: false,
  email_verified: true,
  preferences: { language },
  created_at: '2026-01-01T00:00:00Z',
  deleted_at: null,
})

function LocaleProbe() {
  const { setLocale } = useLocale()
  const t = useT()

  return (
    <>
      <span data-testid="locale">{t.locale}</span>
      <span data-testid="logout">{t('shell.logout')}</span>
      <button type="button" onClick={() => setLocale('fr')}>Choose French</button>
    </>
  )
}

beforeEach(() => {
  vi.clearAllMocks()
  useAuthStore.setState({
    user: null,
    isAuthenticated: false,
    isSuperAdmin: false,
    isLoading: false,
    userFetched: false,
  })
  document.cookie = `${LOCALE_COOKIE}=; path=/; max-age=0`
  document.documentElement.lang = 'en'
})

afterEach(() => cleanup())

describe('LocaleProvider', () => {
  it('switches the UI, writes the cookie, and saves the choice to the account', () => {
    useAuthStore.setState({ user: user('en'), isAuthenticated: true })

    render(
      <LocaleProvider initialLocale="en">
        <LocaleProbe />
      </LocaleProvider>,
    )

    expect(screen.getByTestId('logout')).toHaveTextContent('Log out')
    fireEvent.click(screen.getByRole('button', { name: 'Choose French' }))

    expect(screen.getByTestId('locale')).toHaveTextContent('fr')
    expect(screen.getByTestId('logout')).toHaveTextContent('Se déconnecter')
    expect(document.documentElement.lang).toBe('fr')
    expect(document.cookie).toContain(`${LOCALE_COOKIE}=fr`)
    expect(api.patch).toHaveBeenCalledOnce()
    expect(api.patch).toHaveBeenCalledWith('/auth/me/preferences', { language: 'fr' })
    expect(useAuthStore.getState().user?.preferences.language).toBe('fr')
  })

  it('adopts the saved account language without sending another preference update', () => {
    useAuthStore.setState({ user: user('fr'), isAuthenticated: true })

    render(
      <LocaleProvider initialLocale="en">
        <LocaleProbe />
      </LocaleProvider>,
    )

    expect(screen.getByTestId('locale')).toHaveTextContent('fr')
    expect(screen.getByTestId('logout')).toHaveTextContent('Se déconnecter')
    expect(document.documentElement.lang).toBe('fr')
    expect(document.cookie).toContain(`${LOCALE_COOKIE}=fr`)
    expect(api.patch).not.toHaveBeenCalled()
  })
})
