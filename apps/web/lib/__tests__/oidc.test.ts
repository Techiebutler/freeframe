import { afterEach, expect, it, vi } from 'vitest'

const post = vi.hoisted(() => vi.fn())
vi.mock('@/lib/api', () => ({ api: { post } }))

import { startOidc, takePendingOidc } from '../oidc'

afterEach(() => {
  vi.unstubAllGlobals()
  sessionStorage.clear()
})

it('keeps the ticket in this tab and hands it out once', async () => {
  const assign = vi.fn()
  vi.stubGlobal('location', { assign })
  post.mockResolvedValue({ authorization_url: 'https://id.example.com/authorize?state=s', ticket: 't1' })

  await startOidc('login', '/projects/7')

  expect(post).toHaveBeenCalledWith('/auth/oidc/start', { purpose: 'login' })
  expect(assign).toHaveBeenCalledWith('https://id.example.com/authorize?state=s')
  expect(localStorage.length).toBe(0)
  expect(takePendingOidc()).toEqual({ purpose: 'login', ticket: 't1', returnTo: '/projects/7' })
  expect(takePendingOidc()).toBeNull()
})

it('sends the mailed code along to connect', async () => {
  vi.stubGlobal('location', { assign: vi.fn() })
  post.mockResolvedValue({ authorization_url: 'https://id.example.com/authorize', ticket: 't1' })
  await startOidc('connect', null, '123456')
  expect(post).toHaveBeenCalledWith('/auth/oidc/start', { purpose: 'connect', email_code: '123456' })
})

it('stays on the page when the provider cannot be reached', async () => {
  const assign = vi.fn()
  vi.stubGlobal('location', { assign })
  post.mockRejectedValue(new Error('down'))
  await expect(startOidc('connect', null)).rejects.toThrow('down')
  expect(assign).not.toHaveBeenCalled()
  expect(takePendingOidc()).toBeNull()
})
