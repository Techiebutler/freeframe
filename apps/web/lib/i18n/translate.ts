import { Fragment, createElement, type ReactNode } from 'react'
import { DEFAULT_LOCALE, INTL_LOCALES, type Locale } from './locales'
import type { Message } from './types'
import { en } from './messages/en'
import { fr } from './messages/fr'

export type MessageKey = keyof typeof en

export type TranslateParams = Record<string, string | number>

const CATALOGS: Record<Locale, Record<MessageKey, Message>> = { en, fr }

const pluralRules = new Map<Locale, Intl.PluralRules>()

function pluralCategory(locale: Locale, count: number): Intl.LDMLPluralRule {
  let rules = pluralRules.get(locale)
  if (!rules) {
    rules = new Intl.PluralRules(INTL_LOCALES[locale])
    pluralRules.set(locale, rules)
  }
  return rules.select(count)
}

function resolve(locale: Locale, key: MessageKey, params?: TranslateParams): string {
  const message: Message | undefined = CATALOGS[locale]?.[key] ?? CATALOGS[DEFAULT_LOCALE][key]
  if (message === undefined) return key
  if (typeof message === 'string') return message
  const count = Number(params?.count ?? 0)
  return pluralCategory(locale, count) === 'one' ? message.one : message.other
}

const PLACEHOLDER = /\{(\w+)\}/g

/** The text for `key` in `locale`, with `{name}` placeholders filled from `params`. */
export function translate(locale: Locale, key: MessageKey, params?: TranslateParams): string {
  const text = resolve(locale, key, params)
  if (!params) return text
  return text.replace(PLACEHOLDER, (match, name: string) =>
    Object.hasOwn(params, name) ? String(params[name]) : match,
  )
}

/**
 * Like `translate`, but a placeholder may be filled with a React node (a bold
 * name, a link), so a sentence keeps its word order in every language.
 */
export function translateRich(
  locale: Locale,
  key: MessageKey,
  params: Record<string, ReactNode>,
): ReactNode[] {
  const counted = typeof params.count === 'number' ? { count: params.count } : undefined
  const text = resolve(locale, key, counted)
  return text.split(PLACEHOLDER).map((part, index) => {
    if (index % 2 === 0) return part
    // Keyed, so the array can be rendered as children without a React key warning.
    return Object.hasOwn(params, part) ? createElement(Fragment, { key: index }, params[part]) : `{${part}}`
  })
}
