import { fireEvent, render, screen, waitFor } from '@testing-library/react'
import { beforeEach, expect, it, vi } from 'vitest'

const h = vi.hoisted(() => ({
  user: null as { oidc_connected: boolean } | null,
  fetchUser: vi.fn(),
  post: vi.fn(),
  startOidc: vi.fn(),
}))
vi.mock('@/stores/auth-store', () => ({ useAuthStore: () => ({ user: h.user, fetchUser: h.fetchUser }) }))
vi.mock('@/components/settings/profile-avatar-editor', () => ({ ProfileAvatarEditor: () => null }))
vi.mock('@/lib/api', () => ({ api: { post: h.post } }))
vi.mock('@/lib/oidc', () => ({ startOidc: h.startOidc }))

import ProfilePage from '@/app/(dashboard)/settings/profile/page'
import { useBrandingStore } from '@/stores/branding-store'

const LABEL = 'Sign in with Example'

beforeEach(() => {
  vi.resetAllMocks()
  h.user = { oidc_connected: false }
  useBrandingStore.setState({ loaded: true, oidcButtonLabel: LABEL })
})

it('is not there while single sign-on is not set up', () => {
  useBrandingStore.setState({ oidcButtonLabel: null })
  render(<ProfilePage />)
  expect(screen.queryByText('Single sign-on')).not.toBeInTheDocument()
})

it('sends an unconnected account to the provider', async () => {
  render(<ProfilePage />)
  expect(screen.getByText(new RegExp(LABEL))).toBeInTheDocument()
  const headings = screen.getAllByRole('heading', { level: 3 }).map((heading) => heading.textContent)
  expect(headings).toEqual(['Profile', 'Single sign-on', 'Change Password'])
  fireEvent.click(screen.getByRole('button', { name: 'Connect' }))
  await waitFor(() => expect(h.startOidc).toHaveBeenCalledWith('connect', null))
  expect(h.post).not.toHaveBeenCalled()
})

it('disconnects a connected account and reads it again', async () => {
  h.user = { oidc_connected: true }
  render(<ProfilePage />)
  fireEvent.click(screen.getByRole('button', { name: 'Disconnect' }))
  await waitFor(() => expect(h.fetchUser).toHaveBeenCalled())
  expect(h.post).toHaveBeenCalledWith('/auth/oidc/disconnect')
  expect(h.startOidc).not.toHaveBeenCalled()
})

it('shows why it did not work', async () => {
  h.startOidc.mockRejectedValue(new Error('The sign-in provider is not answering right now.'))
  render(<ProfilePage />)
  fireEvent.click(screen.getByRole('button', { name: 'Connect' }))
  expect(await screen.findByText(/not answering/)).toBeInTheDocument()
  expect(screen.getByRole('button', { name: 'Connect' })).toBeEnabled()
})
