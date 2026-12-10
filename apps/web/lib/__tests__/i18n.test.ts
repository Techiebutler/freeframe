import { describe, expect, it } from 'vitest'
import { negotiateLocale, resolveRequestLocale } from '@/lib/i18n/locales'
import { translate, translateRich, type MessageKey } from '@/lib/i18n/translate'
import { en } from '@/lib/i18n/messages/en'
import { fr } from '@/lib/i18n/messages/fr'
import type { Message } from '@/lib/i18n/types'
import { formatRelativeTime, formatTimeLeft } from '@/lib/utils'

describe('negotiateLocale', () => {
  it('picks the best supported language by q-value', () => {
    expect(negotiateLocale('fr-CA,fr;q=0.9,en;q=0.8')).toBe('fr')
    expect(negotiateLocale('de,en;q=0.5,fr;q=0.4')).toBe('en')
    expect(negotiateLocale('en;q=0.3,fr;q=0.7')).toBe('fr')
  })

  it('falls back to English for unsupported or missing headers', () => {
    expect(negotiateLocale('de-DE,ja;q=0.8')).toBe('en')
    expect(negotiateLocale(undefined)).toBe('en')
    expect(negotiateLocale('fr;q=0')).toBe('en')
  })
})

describe('resolveRequestLocale', () => {
  it('prefers the saved choice over the browser languages', () => {
    expect(resolveRequestLocale('en', 'fr-FR,fr')).toBe('en')
    expect(resolveRequestLocale('fr', 'en-US')).toBe('fr')
  })

  it('ignores a cookie that names no supported language', () => {
    expect(resolveRequestLocale('xx', 'fr-FR')).toBe('fr')
  })
})

describe('translate', () => {
  it('fills placeholders and picks plural forms per language', () => {
    expect(translate('en', 'shell.logoutUploadsStop', { count: 1 })).toBe('1 upload will stop. Log out anyway?')
    expect(translate('en', 'shell.logoutUploadsStop', { count: 3 })).toBe('3 uploads will stop. Log out anyway?')
    expect(translate('fr', 'time.minutesAgo', { count: 1 })).toBe('il y a 1 minute')
    expect(translate('fr', 'time.minutesAgo', { count: 5 })).toBe('il y a 5 minutes')
    expect(translate('fr', 'appearance.subtitle', { orgName: 'Acme' })).toContain('Acme')
  })

  it('leaves a placeholder with no value in place', () => {
    expect(translate('en', 'appearance.subtitle')).toBe('Customize how {orgName} looks on your device.')
  })

  it('fills rich placeholders with nodes, keeping the word order', () => {
    const node = 'Acme'
    const parts = translateRich('en', 'appearance.subtitle', { orgName: node })
    expect(parts).toHaveLength(3)
    expect(parts[0]).toBe('Customize how ')
    expect(parts[1]).toMatchObject({ key: '1', props: { children: node } })
    expect(parts[2]).toBe(' looks on your device.')
  })
})

describe('catalogs', () => {
  const placeholders = (message: Message) =>
    (typeof message === 'string' ? [message] : [message.one, message.other])
      .flatMap((text) => [...text.matchAll(/\{(\w+)\}/g)].map((m) => m[1]))
      .filter((name, index, all) => all.indexOf(name) === index)
      .sort()

  it('translates every key into French with the same placeholders', () => {
    for (const key of Object.keys(en) as MessageKey[]) {
      const french = (fr as Record<string, Message>)[key]
      expect(french, key).toBeDefined()
      if (typeof french === 'string') expect(french.trim(), key).not.toBe('')
      // One language may need plural forms where the other doesn't, but only for a
      // message the caller passes a count to.
      if (typeof french !== typeof en[key]) expect(placeholders(en[key]), key).toContain('count')
      // A plural form may drop {count} ("une minute"), but no other placeholder may change.
      const expected = placeholders(en[key]).filter((name) => name !== 'count')
      const actual = placeholders(french).filter((name) => name !== 'count')
      expect(actual, key).toEqual(expected)
    }
  })

  it('has no French key that English lacks', () => {
    expect(Object.keys(fr).filter((key) => !(key in en))).toEqual([])
  })
})

describe('time helpers in French', () => {
  it('formats relative times', () => {
    const ago = (ms: number) => new Date(Date.now() - ms).toISOString()
    expect(formatRelativeTime(ago(5_000), 'fr')).toBe("à l'instant")
    expect(formatRelativeTime(ago(2 * 3_600_000), 'fr')).toBe('il y a 2 heures')
    expect(formatRelativeTime(ago(2 * 3_600_000))).toBe('2 hours ago')
  })

  it('formats time left', () => {
    expect(formatTimeLeft(3_900, 'fr')).toBe('1 h 5 min restantes')
  })
})
