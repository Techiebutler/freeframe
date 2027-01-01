import { act, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { beforeEach, expect, it, vi } from 'vitest'

const h = vi.hoisted(() => ({
  user: null as { email: string; oidc_connected: boolean } | null,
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
  h.user = { email: 'me@example.com', oidc_connected: false }
  useBrandingStore.setState({ loaded: true, oidcButtonLabel: LABEL, oidcButtonIconUrl: null })
})

it('is not there while single sign-on is not set up', () => {
  useBrandingStore.setState({ oidcButtonLabel: null })
  render(<ProfilePage />)
  expect(screen.queryByText('Single sign-on')).not.toBeInTheDocument()
})

it.each([true, false])('shows the picture of the provider (connected: %s)', (connected) => {
  h.user = { email: 'me@example.com', oidc_connected: connected }
  const { container } = render(<ProfilePage />)
  const icon = () => container.querySelector('img')
  expect(icon()).toBeNull()
  act(() => useBrandingStore.setState({ oidcButtonIconUrl: 'https://id.example.com/icon.svg' }))
  expect(icon()).toHaveAttribute('src', 'https://id.example.com/icon.svg')
})

it.each([
  [LABEL, 'Connected to Example.'],
  ['Company login', 'Connected.'],
])('says what a connected account is connected to (%s)', (oidcButtonLabel, text) => {
  h.user = { email: 'me@example.com', oidc_connected: true }
  useBrandingStore.setState({ oidcButtonLabel })
  render(<ProfilePage />)
  expect(screen.getByText(text)).toBeInTheDocument()
})

const button = (name: string) => screen.getByRole('button', { name })
const codeField = () => screen.getByLabelText('6-digit code')

async function askForCode() {
  render(<ProfilePage />)
  fireEvent.click(button('Connect'))
  await waitFor(() => expect(codeField()).toHaveFocus())
}

function enterCode(code: string) {
  fireEvent.change(codeField(), { target: { value: code } })
  fireEvent.submit(codeField().closest('form')!)
}

it('sends an unconnected account to the provider with the code it was mailed', async () => {
  render(<ProfilePage />)
  expect(screen.getByText(new RegExp(LABEL))).toBeInTheDocument()
  const headings = screen.getAllByRole('heading', { level: 3 }).map((heading) => heading.textContent)
  expect(headings).toEqual(['Profile', 'Single sign-on', 'Change Password'])
  fireEvent.click(button('Connect'))
  await waitFor(() => expect(codeField()).toHaveFocus())
  expect(h.post).toHaveBeenCalledExactlyOnceWith('/auth/oidc/connect-code')
  expect(screen.getByRole('status')).toHaveTextContent('A 6-digit code is on its way to me@example.com.')
  expect(h.startOidc).not.toHaveBeenCalled()
  enterCode(' 123 456')
  await waitFor(() => expect(h.startOidc).toHaveBeenCalledExactlyOnceWith('connect', null, '123456'))
})

it('asks for all six digits before it sends them', async () => {
  await askForCode()
  enterCode('123')
  expect(screen.getByText('Enter the 6-digit code')).toBeInTheDocument()
  expect(h.startOidc).not.toHaveBeenCalled()
})

it('takes another try after a wrong code, or a new code', async () => {
  h.startOidc.mockRejectedValueOnce(new Error('Invalid or expired code.'))
  await askForCode()
  enterCode('111111')
  expect(await screen.findByText('Invalid or expired code.')).toBeInTheDocument()
  await waitFor(() => expect(codeField()).toHaveFocus())
  expect(codeField()).toHaveValue('')

  fireEvent.click(button('Send a new code'))
  await waitFor(() => expect(screen.getByRole('status')).toHaveTextContent('A new 6-digit code is on its way'))
  await waitFor(() => expect(codeField()).toHaveFocus())
  expect(h.post.mock.calls).toEqual([['/auth/oidc/connect-code'], ['/auth/oidc/connect-code']])
  expect(screen.queryByText('Invalid or expired code.')).not.toBeInTheDocument()
})

it('can be cancelled, and starts afresh', async () => {
  await askForCode()
  fireEvent.click(button('Cancel'))
  expect(screen.queryByLabelText('6-digit code')).not.toBeInTheDocument()
  expect(button('Connect')).toHaveFocus()
  fireEvent.click(button('Connect'))
  await waitFor(() => expect(codeField()).toHaveValue(''))
  expect(screen.getByRole('status')).toHaveTextContent('A 6-digit code')
})

it('disconnects a connected account and reads it again', async () => {
  h.user = { email: 'me@example.com', oidc_connected: true }
  render(<ProfilePage />)
  fireEvent.click(screen.getByRole('button', { name: 'Disconnect' }))
  await waitFor(() => expect(h.fetchUser).toHaveBeenCalled())
  expect(h.post).toHaveBeenCalledWith('/auth/oidc/disconnect')
  expect(h.startOidc).not.toHaveBeenCalled()
})

it('shows why no code could be sent', async () => {
  h.post.mockRejectedValue(new Error('Too many requests.'))
  render(<ProfilePage />)
  fireEvent.click(screen.getByRole('button', { name: 'Connect' }))
  expect(await screen.findByText('Too many requests.')).toBeInTheDocument()
  expect(screen.getByRole('button', { name: 'Connect' })).toBeEnabled()
})
