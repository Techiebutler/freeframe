import { describe, expect, it } from 'vitest'

import {
  BUILT_IN_SHARE_LINK_DEFAULTS,
  appearanceFromDefaults,
  expiryDateFromDays,
  resolveShareLinkDefaults,
} from '../share-link-defaults'
import { DEFAULT_SHARE_APPEARANCE } from '@/components/projects/share-appearance-fields'
import type { InstanceSettings } from '@/types'

// Share link defaults (#704): what the create dialog starts a new link on.

const settings = (share_link_defaults?: unknown) =>
  ({ storage_limit_bytes: 0, storage_used_bytes: 0, share_link_defaults }) as InstanceSettings

describe('share link defaults', () => {
  it('built in, they are what a link started on before defaults existed', () => {
    const { accent_color, ...look } = DEFAULT_SHARE_APPEARANCE
    expect(accent_color).toBeNull()
    expect(BUILT_IN_SHARE_LINK_DEFAULTS.appearance).toEqual(look)
    expect(BUILT_IN_SHARE_LINK_DEFAULTS.permission).toBe('comment')
    expect(BUILT_IN_SHARE_LINK_DEFAULTS.allow_download).toBe(false)
    expect(BUILT_IN_SHARE_LINK_DEFAULTS.expires_in_days).toBeNull()
  })

  it('fall back to the built-in ones without settings, or from an older server', () => {
    expect(resolveShareLinkDefaults(undefined)).toEqual(BUILT_IN_SHARE_LINK_DEFAULTS)
    expect(resolveShareLinkDefaults(settings())).toEqual(BUILT_IN_SHARE_LINK_DEFAULTS)
  })

  it('fill what the server leaves out, such as a null expiry', () => {
    const got = resolveShareLinkDefaults(
      settings({ permission: 'approve', allow_download: true, appearance: { theme: 'light' } }),
    )
    expect(got.permission).toBe('approve')
    expect(got.allow_download).toBe(true)
    expect(got.expires_in_days).toBeNull()
    expect(got.appearance.theme).toBe('light')
    expect(got.appearance.layout).toBe('grid')
  })

  it('give a link no accent, so it falls back to the branding colour', () => {
    expect(appearanceFromDefaults(BUILT_IN_SHARE_LINK_DEFAULTS).accent_color).toBeNull()
  })

  it('turn an expiry in days into the local day that many days on', () => {
    const now = new Date(2026, 11, 10, 23, 30) // 10 Dec 2026, late evening
    expect(expiryDateFromDays(7, now)).toBe('2026-12-17')
    expect(expiryDateFromDays(30, now)).toBe('2027-01-09')
    expect(expiryDateFromDays(null, now)).toBe('')
    expect(expiryDateFromDays(0, now)).toBe('')
  })
})
