'use client'

import * as React from 'react'
import { api } from '@/lib/api'
import { LOCALE_COOKIE, isLocale, type Locale } from '@/lib/i18n/locales'
import { LocaleContext } from '@/lib/i18n/use-t'
import { useAuthStore } from '@/stores/auth-store'

const ONE_YEAR_SECONDS = 60 * 60 * 24 * 365

function applyToDocument(locale: Locale) {
  if (typeof document === 'undefined') return
  document.documentElement.lang = locale
  document.cookie = `${LOCALE_COOKIE}=${locale}; path=/; max-age=${ONE_YEAR_SECONDS}; samesite=lax`
}

function saveToAccount(language: Locale) {
  const { user, setUser } = useAuthStore.getState()
  if (!user) return
  // Cached user first, so the account sync below never reads the old value back.
  setUser({ ...user, preferences: { ...user.preferences, language } })
  api.patch('/auth/me/preferences', { language }).catch(() => {})
}

/**
 * Holds the interface language. The root layout passes the language it rendered
 * the page in (cookie, else the browser's `Accept-Language`), so the client
 * starts from the same text the server sent and hydration matches.
 */
export function LocaleProvider({
  initialLocale,
  children,
}: {
  initialLocale: Locale
  children: React.ReactNode
}) {
  const [locale, setLocaleState] = React.useState<Locale>(initialLocale)
  const accountLanguage = useAuthStore((s) => s.user?.preferences?.language)

  const setLocale = React.useCallback((next: Locale) => {
    applyToDocument(next)
    setLocaleState(next)
    saveToAccount(next)
  }, [])

  // The account's language follows the person to a new browser.
  React.useEffect(() => {
    if (isLocale(accountLanguage) && accountLanguage !== locale) {
      applyToDocument(accountLanguage)
      setLocaleState(accountLanguage)
    }
    // Only a change on the account should trigger this, not a local pick.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [accountLanguage])

  const value = React.useMemo(() => ({ locale, setLocale }), [locale, setLocale])
  return <LocaleContext.Provider value={value}>{children}</LocaleContext.Provider>
}
