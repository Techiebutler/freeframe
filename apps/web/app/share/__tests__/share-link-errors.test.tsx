/**
 * What a share link shows when `GET /share/{token}` or the password check does
 * not succeed. "Link not found" is only for an answer about the link itself; a
 * busy or failing server gets the retry screen instead (#744).
 */
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { fireEvent, render, screen } from '@testing-library/react'

vi.mock('@/components/shared/branding-provider', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/components/shared/branding-provider')>()),
  useEnsureBranding: () => {},
}))
// No signed-in user, so every fetch below is the share request itself.
vi.mock('@/lib/auth', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/lib/auth')>()),
  ensureAccessToken: async () => null,
}))

import SharePage from '../[token]/page'

const answer = (status: number, body: unknown = {}) => ({
  ok: status < 400,
  status,
  json: async () => body,
})

function renderPage() {
  const routeParams = { token: 't' }
  render(
    <SharePage
      params={Object.assign(Promise.resolve(routeParams), {
        status: 'fulfilled' as const,
        value: routeParams,
      })}
    />,
  )
}

const fetchMock = vi.fn()

beforeEach(() => {
  fetchMock.mockReset()
  vi.stubGlobal('fetch', fetchMock)
})
afterEach(() => { vi.unstubAllGlobals() })

describe('opening a share link', () => {
  it.each([429, 500, 502, 503])('asks to try again on %i', async (status) => {
    fetchMock.mockResolvedValue(answer(status))
    renderPage()
    expect(await screen.findByText('Please try again')).toBeInTheDocument()
    expect(screen.queryByText('Link not found')).toBeNull()
  })

  it('asks to try again when the request fails', async () => {
    fetchMock.mockRejectedValue(new TypeError('Failed to fetch'))
    renderPage()
    expect(await screen.findByText('Please try again')).toBeInTheDocument()
  })

  it.each([403, 404])('says the link was not found on %i', async (status) => {
    fetchMock.mockResolvedValue(answer(status))
    renderPage()
    expect(await screen.findByText('Link not found')).toBeInTheDocument()
  })

  it('says the link expired on 410', async () => {
    fetchMock.mockResolvedValue(answer(410))
    renderPage()
    expect(await screen.findByText('Link expired')).toBeInTheDocument()
  })
})

describe('sending the password', () => {
  async function submitPassword() {
    fetchMock.mockResolvedValueOnce(answer(200, { requires_password: true }))
    renderPage()
    const input = await screen.findByPlaceholderText('Enter password…')
    fireEvent.change(input, { target: { value: 'secret' } })
    fireEvent.submit(input.closest('form')!)
  }

  it.each([429, 503])('asks to try again on %i', async (status) => {
    fetchMock.mockResolvedValue(answer(status))
    await submitPassword()
    expect(await screen.findByText('Please try again')).toBeInTheDocument()
  })

  it('asks to try again when the request fails', async () => {
    fetchMock.mockRejectedValue(new TypeError('Failed to fetch'))
    await submitPassword()
    expect(await screen.findByText('Please try again')).toBeInTheDocument()
  })

  it('says the link was not found on 404', async () => {
    fetchMock.mockResolvedValue(answer(404))
    await submitPassword()
    expect(await screen.findByText('Link not found')).toBeInTheDocument()
  })

  it('still reports a wrong password', async () => {
    fetchMock.mockResolvedValue(answer(403, { detail: 'Invalid password' }))
    await submitPassword()
    expect(await screen.findByText('Incorrect password')).toBeInTheDocument()
  })
})
