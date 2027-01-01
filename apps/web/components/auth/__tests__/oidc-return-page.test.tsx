// @vitest-environment jsdom
// @vitest-environment-options { "url": "https://localhost:3000/login/oidc" }
import { StrictMode } from 'react'
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'

const router = vi.hoisted(() => ({ replace: vi.fn() }))
vi.mock('next/navigation', () => ({ useRouter: () => router }))

type Answer = { status?: number; body?: unknown }
let answers: Record<string, Answer>
const fetchMock = vi.fn(async (url: string, _init: RequestInit) => {
  const { status = 200, body } = answers[url.replace('/api', '')]
  return status === 204 ? new Response(null, { status }) : Response.json(body, { status })
})
const requests = (path: string) => fetchMock.mock.calls.filter(([url]) => url === `/api${path}`)

function comeBack(query: string, pending: object | null) {
  window.history.replaceState(null, '', `/login/oidc${query}`)
  if (pending) sessionStorage.setItem('ff_oidc_pending', JSON.stringify(pending))
}

/** As in development, where React runs every effect twice. */
async function renderPage({ signedInWith }: { signedInWith?: string } = {}) {
  vi.resetModules()
  if (signedInWith) (await import('@/lib/auth')).setTokens(signedInWith)
  const { default: OidcReturnPage } = await import('@/app/(auth)/login/oidc/page')
  render(<StrictMode><OidcReturnPage /></StrictMode>)
}

beforeEach(() => {
  vi.stubEnv('NEXT_PUBLIC_API_URL', '/api')
  vi.stubGlobal('fetch', fetchMock)
  answers = {
    '/auth/oidc/login': { body: { access_token: 'new-access', token_type: 'bearer' } },
    '/auth/oidc/connect': { status: 204 },
    '/auth/refresh': { body: { access_token: 'restored-access' } },
    '/auth/me': { body: { id: 'me' } },
  }
})

afterEach(() => {
  cleanup()
  vi.unstubAllEnvs()
  vi.unstubAllGlobals()
  fetchMock.mockClear()
  router.replace.mockReset()
  sessionStorage.clear()
  localStorage.clear()
})

it('spends the code once, without the bearer of an earlier session, and opens the page asked for', async () => {
  comeBack('?code=c1&state=s1', { purpose: 'login', ticket: 't1', returnTo: '/projects/7' })
  await renderPage({ signedInWith: 'earlier-access' })
  await waitFor(() => expect(router.replace).toHaveBeenCalledExactlyOnceWith('/projects/7'))
  expect(requests('/auth/oidc/login')).toHaveLength(1)
  const init = requests('/auth/oidc/login')[0][1]
  expect(JSON.parse(init.body as string)).toEqual({ code: 'c1', state: 's1', ticket: 't1' })
  expect(init.headers).not.toHaveProperty('Authorization')
  expect(requests('/auth/me')[0][1].headers).toMatchObject({ Authorization: 'Bearer new-access' })
  expect(sessionStorage.getItem('ff_oidc_pending')).toBeNull()
  expect(screen.queryByRole('alert')).not.toBeInTheDocument()
})

it('does not leave the app after signing in', async () => {
  comeBack('?code=c1&state=s1', { purpose: 'login', ticket: 't1', returnTo: '//evil.example' })
  await renderPage()
  await waitFor(() => expect(router.replace).toHaveBeenCalledWith('/projects'))
})

it('restores the session before connecting, and returns to the profile', async () => {
  comeBack('?code=c1&state=s1', { purpose: 'connect', ticket: 't1', returnTo: null })
  await renderPage()
  await waitFor(() => expect(router.replace).toHaveBeenCalledExactlyOnceWith('/settings/profile'))
  expect(requests('/auth/oidc/connect')).toHaveLength(1)
  expect(requests('/auth/oidc/connect')[0][1].headers).toMatchObject({ Authorization: 'Bearer restored-access' })
  expect(requests('/auth/oidc/login')).toHaveLength(0)
})

it.each([
  ['answered without a state', '?error=invalid_request', { purpose: 'login', ticket: 't1', returnTo: null }],
  ['answered with a state only', '?state=s1', { purpose: 'login', ticket: 't1', returnTo: null }],
  ['opened in another tab, or reloaded', '?code=c1&state=s1', null],
])('says so when the sign-in was %s', async (_case, query, pending) => {
  comeBack(query, pending)
  await renderPage()
  expect(await screen.findByRole('alert')).toHaveTextContent('expired or was cancelled')
  expect(screen.getByRole('link', { name: 'Back to sign in' })).toHaveAttribute('href', '/login')
  expect(fetchMock).not.toHaveBeenCalled()
})

it.each([
  ['login', 'Back to sign in'],
  ['connect', 'Back to your profile'],
])('hands an error from the provider to the API, and shows what it says (%s)', async (purpose, back) => {
  answers[`/auth/oidc/${purpose}`] = { status: 400, body: { detail: 'Please tell an admin.' } }
  comeBack('?error=unauthorized_client&error_description=free+text&state=s1', { purpose, ticket: 't1', returnTo: null })
  await renderPage()
  expect(await screen.findByRole('alert')).toHaveTextContent('Please tell an admin.')
  expect(screen.getByRole('link', { name: back })).toBeInTheDocument()
  expect(requests(`/auth/oidc/${purpose}`)).toHaveLength(1)
  expect(JSON.parse(requests(`/auth/oidc/${purpose}`)[0][1].body as string))
    .toEqual({ error: 'unauthorized_client', state: 's1', ticket: 't1' })
  expect(screen.queryByText(/free text/)).not.toBeInTheDocument()
})

it('shows why the API refused, with the way back', async () => {
  answers['/auth/oidc/login'] = { status: 403, body: { detail: 'Account deactivated.' } }
  comeBack('?code=c1&state=s1', { purpose: 'login', ticket: 't1', returnTo: null })
  await renderPage()
  expect(await screen.findByRole('alert')).toHaveTextContent('Account deactivated.')
  expect(screen.getByRole('link', { name: 'Back to sign in' })).toBeInTheDocument()
  expect(router.replace).not.toHaveBeenCalled()
})

const CONFLICT = 'This login is already connected to another account.'
const EXPIRED = 'This sign-in has expired or was cancelled. Please start again.'

/** Come back from the provider with a login that has no account yet, and a name. */
async function firstSignIn(returnTo: string | null = '/projects/7') {
  const replace = vi.fn()
  vi.stubGlobal('location', { ...window.location, replace, search: '?code=c1&state=s1' })
  answers['/auth/oidc/login'] = {
    status: 403,
    body: { detail: { code: 'oidc_not_connected', message: 'Long way.', name: 'Alice Example', connect_ticket: 'ct1' } },
  }
  answers['/auth/send-magic-code'] = { body: {} }
  answers['/auth/verify-magic-code'] = { body: { access_token: 'new-access', needs_password: true } }
  sessionStorage.setItem('ff_oidc_pending', JSON.stringify({ purpose: 'login', ticket: 't1', returnTo }))
  await renderPage()
  await screen.findByRole('heading', { name: 'Connect your account' })
  return replace
}

async function enterCode() {
  fireEvent.change(screen.getByLabelText(/email/i), { target: { value: 'me@example.com' } })
  fireEvent.click(screen.getByRole('button', { name: 'Send code' }))
  await screen.findByRole('heading', { name: 'Check your email' })
  expect(screen.getByRole('status')).toHaveTextContent('Alice Example')
  fireEvent.paste(screen.getAllByRole('textbox')[0], { clipboardData: { getData: () => '246802' } })
}

it.each([['/projects/7', '/projects/7'], [null, '/projects'], ['//evil.example', '/projects']])(
  'connects the login with one mailed code and opens the page asked for (%s)', async (returnTo, opened) => {
    const replace = await firstSignIn(returnTo)
    expect(screen.getByRole('status')).toHaveTextContent(
      "You're signed in at your organization's login as Alice Example. Not you? Sign out there, then start again.",
    )
    expect(screen.getByRole('link', { name: 'start again' })).toHaveAttribute('href', '/login')
    // Only this one way on: no provider button, no password.
    expect(screen.getAllByRole('button')).toHaveLength(1)
    await enterCode()
    await waitFor(() => expect(replace).toHaveBeenCalledExactlyOnceWith(opened))
    expect(JSON.parse(requests('/auth/verify-magic-code')[0][1].body as string))
      .toEqual({ email: 'me@example.com', code: '246802', oidc_ticket: 'ct1' })
    expect(JSON.parse(requests('/auth/send-magic-code')[0][1].body as string))
      .toEqual({ email: 'me@example.com', oidc_ticket: 'ct1' })
    expect(requests('/auth/me')[0][1].headers).toMatchObject({ Authorization: 'Bearer new-access' })
    expect(screen.queryByText('Create your password')).not.toBeInTheDocument()
    expect(JSON.stringify({ ...sessionStorage, ...localStorage })).not.toContain('ct1')
  },
)

it.each([[400, EXPIRED], [403, 'Open your invite first.'], [409, CONFLICT]])(
  'leads back to the start when the login cannot be connected (%i)', async (status, detail) => {
    const replace = await firstSignIn()
    answers['/auth/verify-magic-code'] = { status, body: { detail } }
    await enterCode()
    expect(await screen.findByRole('alert')).toHaveTextContent(detail)
    expect(screen.getByRole('link', { name: 'Back to sign in' })).toHaveAttribute('href', '/login')
    expect(screen.queryByRole('textbox')).not.toBeInTheDocument()
    expect(replace).not.toHaveBeenCalled()
  },
)

it('leads back to the start when the login has expired before the code was sent', async () => {
  await firstSignIn()
  answers['/auth/send-magic-code'] = { status: 400, body: { detail: EXPIRED } }
  fireEvent.change(screen.getByLabelText(/email/i), { target: { value: 'me@example.com' } })
  fireEvent.click(screen.getByRole('button', { name: 'Send code' }))
  expect(await screen.findByRole('alert')).toHaveTextContent(EXPIRED)
  expect(screen.getByRole('link', { name: 'Back to sign in' })).toHaveAttribute('href', '/login')
  expect(screen.queryByRole('textbox')).not.toBeInTheDocument()
})

it('lets a wrong code be corrected', async () => {
  const replace = await firstSignIn()
  answers['/auth/verify-magic-code'] = { status: 401, body: { detail: 'Invalid or expired code.' } }
  answers['/auth/refresh'] = { status: 401, body: {} }
  await enterCode()
  expect(await screen.findByText('Invalid or expired code.')).toBeInTheDocument()
  expect(screen.getAllByRole('textbox')).toHaveLength(6)
  expect(replace).not.toHaveBeenCalled()
})

it('leads a login that is not connected yet and has no name to the profile, by way of signing in', async () => {
  answers['/auth/oidc/login'] = {
    status: 403,
    body: { detail: { code: 'oidc_not_connected', message: 'Sign in once, then click Connect.', connect_ticket: 'ct1' } },
  }
  comeBack('?code=c1&state=s1', { purpose: 'login', ticket: 't1', returnTo: '/projects/7' })
  await renderPage()
  expect(await screen.findByRole('heading')).toHaveTextContent('Connect your account first')
  expect(screen.getByText('Sign in once, then click Connect.')).toBeInTheDocument()
  expect(screen.getByRole('link', { name: 'Sign in to connect' })).toHaveAttribute('href', '/login?from=%2Fsettings%2Fprofile')
  expect(screen.queryByRole('alert')).not.toBeInTheDocument()
})

it('leads back to the profile when connecting failed', async () => {
  answers['/auth/oidc/connect'] = { status: 409, body: { detail: 'Already taken.' } }
  comeBack('?code=c1&state=s1', { purpose: 'connect', ticket: 't1', returnTo: null })
  await renderPage()
  expect(await screen.findByRole('alert')).toHaveTextContent('Already taken.')
  expect(screen.getByRole('link', { name: 'Back to your profile' })).toHaveAttribute('href', '/settings/profile')
})
