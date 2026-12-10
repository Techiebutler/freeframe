'use client'

import * as React from 'react'
import { DEFAULT_LOCALE, INTL_LOCALES, type Locale } from '@/lib/i18n/locales'
import { translate, translateRich, type MessageKey, type TranslateParams } from '@/lib/i18n/translate'

export interface LocaleContextValue {
  locale: Locale
  /** Switch the interface language and remember it on this browser and on the account. */
  setLocale: (locale: Locale) => void
}

// Outside a provider (unit tests rendering one component) everything reads in English.
export const LocaleContext = React.createContext<LocaleContextValue>({
  locale: DEFAULT_LOCALE,
  setLocale: () => {},
})

export function useLocale(): LocaleContextValue {
  return React.useContext(LocaleContext)
}

/** The `Intl` tag for the current language, for `toLocaleDateString` and friends. */
export function useIntlLocale(): string {
  return INTL_LOCALES[useLocale().locale]
}

export type TFunction = ((key: MessageKey, params?: TranslateParams) => string) & {
  rich: (key: MessageKey, params: Record<string, React.ReactNode>) => React.ReactNode[]
  locale: Locale
}

/** `t('key', { name })` in the current language; `t.rich` when a placeholder is a React node. */
export function useT(): TFunction {
  const { locale } = useLocale()
  return React.useMemo(() => {
    const t = ((key: MessageKey, params?: TranslateParams) => translate(locale, key, params)) as TFunction
    t.rich = (key, params) => translateRich(locale, key, params)
    t.locale = locale
    return t
  }, [locale])
}
