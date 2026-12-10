'use client'

import useSWR from 'swr'

import { api } from '@/lib/api'
import type { InstanceSettings, ShareLinkAppearance, ShareLinkDefaults } from '@/types'

/**
 * What a new share link started on before an instance could set defaults
 * (#704), and what it still starts on until an admin saves some: the values
 * ShareLinkCreate applies on the API. The server sends the defaults in force
 * either way; this copy covers an older server and a settings request that
 * fails, so the dialog never waits on it.
 */
export const BUILT_IN_SHARE_LINK_DEFAULTS: ShareLinkDefaults = {
  permission: 'comment',
  allow_download: false,
  expires_in_days: null,
  appearance: {
    layout: 'grid',
    theme: 'dark',
    open_in_viewer: true,
    sort_by: 'created_at',
    card_size: 'm',
    aspect_ratio: 'landscape',
    thumbnail_scale: 'fill',
    show_card_info: true,
  },
}

/**
 * The defaults in force, complete: whatever the server sent, with any field it
 * left out (an older server, or a null the endpoint drops) filled from the
 * built-in values.
 */
export function resolveShareLinkDefaults(settings: InstanceSettings | undefined): ShareLinkDefaults {
  const sent = settings?.share_link_defaults
  if (!sent) return BUILT_IN_SHARE_LINK_DEFAULTS
  return {
    ...BUILT_IN_SHARE_LINK_DEFAULTS,
    ...sent,
    expires_in_days: sent.expires_in_days ?? null,
    appearance: { ...BUILT_IN_SHARE_LINK_DEFAULTS.appearance, ...(sent.appearance ?? {}) },
  }
}

/**
 * A link's full appearance started from the defaults. The accent stays empty,
 * so the link falls back to the project's branding colour, then the
 * instance's, as one without an accent of its own always has.
 */
export function appearanceFromDefaults(defaults: ShareLinkDefaults): ShareLinkAppearance {
  return { ...defaults.appearance, accent_color: null }
}

/**
 * The value for the create dialog's expiry `<input type="date">`: the local
 * calendar day `days` after `now`, or '' for no expiry. The dialog turns the
 * day into its last moment (`endOfDayISO`), so "7 days" keeps the link open
 * through the whole seventh day.
 */
export function expiryDateFromDays(days: number | null | undefined, now: Date = new Date()): string {
  if (!days || days < 1) return ''
  const d = new Date(now.getFullYear(), now.getMonth(), now.getDate() + days)
  const pad = (n: number) => String(n).padStart(2, '0')
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}`
}

/**
 * The share link defaults in force, and whether they can be used yet.
 *
 * Reads the same `/instance/settings` key the sidebar and the settings page
 * do, so it is usually answered from the cache and a change an admin saves
 * reaches it without a request of its own. `ready` turns true once the
 * settings answer or fail; on a failure the defaults are the built-in ones.
 */
export function useShareLinkDefaults(): { defaults: ShareLinkDefaults; ready: boolean } {
  const { data, error } = useSWR<InstanceSettings>(
    '/instance/settings',
    () => api.get<InstanceSettings>('/instance/settings'),
  )
  return { defaults: resolveShareLinkDefaults(data), ready: data !== undefined || error !== undefined }
}
