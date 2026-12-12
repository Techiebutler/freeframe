import { beforeEach, describe, expect, it, vi } from 'vitest'
import { fireEvent, render, screen, waitFor } from '@testing-library/react'

// Settings → Instance → Share link defaults (#704). Every change saves the
// whole set at once; Reset sends null, which puts the built-in defaults back.

const h = vi.hoisted(() => ({
  data: { storage_limit_bytes: 0, storage_used_bytes: 0 } as Record<string, unknown> | undefined,
}))
vi.mock('swr', () => ({
  default: () => ({ data: h.data, isLoading: false }),
  mutate: vi.fn(),
}))
const put = vi.fn()
vi.mock('@/lib/api', () => ({ api: { put: (...a: unknown[]) => put(...a) } }))

import { ShareLinkDefaultsSection } from '../share-link-defaults-section'
import { BUILT_IN_SHARE_LINK_DEFAULTS } from '@/lib/share-link-defaults'

const sent = () => put.mock.calls.at(-1)?.[1]?.share_link_defaults

describe('Share link defaults section', () => {
  beforeEach(() => {
    h.data = { storage_limit_bytes: 0, storage_used_bytes: 0 }
    put.mockReset().mockResolvedValue({})
  })

  it('shows the built-in defaults until an admin saves some', () => {
    render(<ShareLinkDefaultsSection />)
    expect(screen.getByRole('switch', { name: 'Comments' }).getAttribute('aria-checked')).toBe('true')
    expect(screen.getByRole('switch', { name: 'Approvals' }).getAttribute('aria-checked')).toBe('false')
    expect(screen.getByRole('switch', { name: 'Downloads' }).getAttribute('aria-checked')).toBe('false')
    expect((screen.getByLabelText(/expires after/i) as HTMLInputElement).value).toBe('')
  })

  it('has no accent colour, which the branding colour covers', () => {
    render(<ShareLinkDefaultsSection />)
    expect(screen.queryByText('Accent Color')).toBeNull()
    expect(screen.getByText('Theme')).toBeTruthy()
  })

  it('saves the whole set when one setting changes', async () => {
    render(<ShareLinkDefaultsSection />)
    fireEvent.click(screen.getByRole('switch', { name: 'Downloads' }))
    await waitFor(() => expect(put).toHaveBeenCalledTimes(1))
    expect(put.mock.calls[0][0]).toBe('/instance/settings')
    expect(sent()).toEqual({ ...BUILT_IN_SHARE_LINK_DEFAULTS, allow_download: true })
  })

  it('saves approvals as one permission with comments', async () => {
    render(<ShareLinkDefaultsSection />)
    fireEvent.click(screen.getByRole('switch', { name: 'Approvals' }))
    await waitFor(() => expect(put).toHaveBeenCalled())
    expect(sent().permission).toBe('approve')
  })

  it('saves an appearance change without an accent', async () => {
    render(<ShareLinkDefaultsSection />)
    fireEvent.click(screen.getByRole('button', { name: 'Light' }))
    await waitFor(() => expect(put).toHaveBeenCalled())
    expect(sent().appearance.theme).toBe('light')
    expect(sent().appearance).not.toHaveProperty('accent_color')
  })

  it('saves an expiry in days on blur, and empty as none', async () => {
    h.data = {
      storage_limit_bytes: 0, storage_used_bytes: 0,
      share_link_defaults: { ...BUILT_IN_SHARE_LINK_DEFAULTS, expires_in_days: 14 },
    }
    render(<ShareLinkDefaultsSection />)
    const days = screen.getByLabelText(/expires after/i) as HTMLInputElement
    expect(days.value).toBe('14')
    fireEvent.change(days, { target: { value: '30' } })
    fireEvent.blur(days)
    await waitFor(() => expect(put).toHaveBeenCalledTimes(1))
    expect(sent().expires_in_days).toBe(30)
    fireEvent.change(days, { target: { value: '' } })
    fireEvent.blur(days)
    await waitFor(() => expect(put).toHaveBeenCalledTimes(2))
    expect(sent().expires_in_days).toBeNull()
  })

  it('refuses an expiry outside 1 to 3650 days without saving', () => {
    render(<ShareLinkDefaultsSection />)
    const days = screen.getByLabelText(/expires after/i)
    fireEvent.change(days, { target: { value: '0' } })
    fireEvent.blur(days)
    expect(put).not.toHaveBeenCalled()
    expect(screen.getByText(/whole number of days/i)).toBeTruthy()
  })

  it('resets to the built-in defaults with null', async () => {
    render(<ShareLinkDefaultsSection />)
    fireEvent.click(screen.getByRole('button', { name: /reset to built-in defaults/i }))
    await waitFor(() => expect(put).toHaveBeenCalled())
    expect(put.mock.calls[0][1]).toEqual({ share_link_defaults: null })
  })

  it('keeps the newest change when an earlier save answers last', async () => {
    let first!: (v: unknown) => void
    put.mockImplementationOnce(() => new Promise((res) => { first = res }))
    put.mockImplementationOnce(() => Promise.resolve({}))
    render(<ShareLinkDefaultsSection />)
    fireEvent.click(screen.getByRole('switch', { name: 'Downloads' }))
    fireEvent.click(screen.getByRole('button', { name: 'Light' }))
    await waitFor(() => expect(put).toHaveBeenCalledTimes(2))
    // The second save carries the first change too: changes build on each other.
    expect(sent().allow_download).toBe(true)
    expect(sent().appearance.theme).toBe('light')
    first({})
  })
})
