import { afterEach, describe, expect, it, vi, beforeEach } from 'vitest'
import { act, fireEvent, render, screen, waitFor } from '@testing-library/react'

const sendMagicCode = vi.fn()
vi.mock('@/lib/api', () => ({
  api: { post: (...args: unknown[]) => sendMagicCode(...args) },
  ApiError: class ApiError extends Error {
    status: number
    constructor(status: number, message: string) {
      super(message)
      this.status = status
    }
  },
}))
vi.mock('@/lib/auth', () => ({ setTokens: vi.fn() }))
const startOidc = vi.fn()
vi.mock('@/lib/oidc', () => ({ startOidc: (...args: unknown[]) => startOidc(...args) }))

import { LoginForm } from '../login-form'
import { useAuthStore } from '@/stores/auth-store'
import { useBrandingStore, type LoginMode } from '@/stores/branding-store'
import { makeInstanceBranding } from '@/test/branding-fixtures'

// The form reads branding through the real useBranding, with no provider
// mounted, so the store is what decides the sign-in method.
function setBranding(state: { loaded: boolean; defaultLoginMode?: LoginMode; oidcButtonLabel?: string; oidcButtonIconUrl?: string }) {
  act(() => useBrandingStore.setState({ defaultLoginMode: 'magic_code', oidcButtonLabel: null, oidcButtonIconUrl: null, ...state }))
}

/** Walk the email step and land on the code screen for `email`. */
async function requestCodeFor(email: string) {
  const view = render(<LoginForm />)
  fireEvent.change(screen.getByLabelText(/email/i), { target: { value: email } })
  fireEvent.click(screen.getByRole('button', { name: /send magic code/i }))
  await waitFor(() => expect(screen.getByText(/check your email/i)).toBeInTheDocument())
  return view
}

describe('LoginForm magic-code step (#248)', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    setBranding({ loaded: true })
    // The endpoint answers identically for known and unknown addresses, on
    // purpose — that is what stops it being used to enumerate accounts.
    sendMagicCode.mockResolvedValue({})
  })

  it('does not claim a code was sent, because the API never said one was', async () => {
    await requestCodeFor('nobody@example.invalid')

    // The old copy asserted a fact the server never promised, stranding anyone
    // who mistyped their address on a screen waiting for mail that cannot come.
    expect(screen.queryByText(/we sent a 6-digit code/i)).not.toBeInTheDocument()
    expect(screen.getByText(/has an account/i)).toBeInTheDocument()
    expect(screen.getByText('nobody@example.invalid')).toBeInTheDocument()
  })

  it('offers the one check a person can act on without being told the account exists', async () => {
    await requestCodeFor('typo@example.invalid')
    expect(screen.getByText(/check the address for typos/i)).toBeInTheDocument()
  })

  it('keeps the wording identical for a registered and an unregistered address', async () => {
    // The whole anti-enumeration property lives here: if these two screens ever
    // differ, the login form leaks which addresses have accounts.
    const first = await requestCodeFor('registered@example.test')
    const registered = screen.getByText(/has an account/i).textContent
    first.unmount()

    await requestCodeFor('unknown@example.invalid')
    const unknown = screen.getByText(/has an account/i).textContent

    expect(registered?.replace('registered@example.test', 'X'))
      .toBe(unknown?.replace('unknown@example.invalid', 'X'))
  })

  it('lets the user back out to correct the address', async () => {
    await requestCodeFor('wrong@example.invalid')
    fireEvent.click(screen.getByRole('button', { name: /use a different email/i }))
    await waitFor(() =>
      expect(screen.getByRole('button', { name: /send magic code/i })).toBeInTheDocument(),
    )
  })
})

describe('LoginForm default sign-in method', () => {
  beforeEach(() => {
    vi.clearAllMocks()
  })

  it('opens on magic code by default', () => {
    setBranding({ loaded: true, defaultLoginMode: 'magic_code' })
    render(<LoginForm />)
    expect(screen.getByRole('button', { name: /send magic code/i })).toBeInTheDocument()
    expect(screen.getByRole('button', { name: /sign in with password instead/i })).toBeInTheDocument()
  })

  it('opens on email & password when the admin made that the default', () => {
    setBranding({ loaded: true, defaultLoginMode: 'password' })
    render(<LoginForm />)
    expect(screen.getByLabelText(/password/i)).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: /send magic code/i })).not.toBeInTheDocument()

    fireEvent.click(screen.getByRole('button', { name: /sign in with magic code instead/i }))
    expect(screen.getByRole('button', { name: /send magic code/i })).toBeInTheDocument()
  })
})

describe('LoginForm with single sign-on', () => {
  const oidcButtonLabel = 'Sign in with Example'
  const oidcButton = () => screen.queryByRole('button', { name: oidcButtonLabel })

  beforeEach(() => {
    vi.resetAllMocks()
  })

  it('shows no button while it is not set up', () => {
    setBranding({ loaded: true })
    render(<LoginForm />)
    expect(screen.getAllByRole('button')).toHaveLength(2)
  })

  it('opens on the button when it is the default, and leaves on a click only', async () => {
    setBranding({ loaded: true, defaultLoginMode: 'oidc', oidcButtonLabel })
    render(<LoginForm />)
    expect(screen.queryByLabelText(/email/i)).not.toBeInTheDocument()
    expect(startOidc).not.toHaveBeenCalled()

    fireEvent.click(oidcButton()!)
    await waitFor(() => expect(startOidc).toHaveBeenCalledExactlyOnceWith('login', null))
  })

  it('remembers the page the visitor came for', async () => {
    window.history.replaceState(null, '', '/login?from=/projects/7')
    setBranding({ loaded: true, oidcButtonLabel })
    render(<LoginForm />)
    fireEvent.click(oidcButton()!)
    await waitFor(() => expect(startOidc).toHaveBeenCalledExactlyOnceWith('login', '/projects/7'))
    window.history.replaceState(null, '', '/')
  })

  it('keeps the other methods within reach, with the button on each', () => {
    setBranding({ loaded: true, defaultLoginMode: 'oidc', oidcButtonLabel })
    render(<LoginForm />)
    fireEvent.click(screen.getByRole('button', { name: /sign in with magic code instead/i }))
    expect(screen.getByRole('button', { name: /send magic code/i })).toBeInTheDocument()
    expect(oidcButton()).toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: /sign in with password instead/i }))
    expect(screen.getByLabelText(/password/i)).toBeInTheDocument()
    expect(oidcButton()).toBeInTheDocument()
  })

  it.each(['magic_code', 'password', 'oidc'] as const)('offers the mailed code only, to connect a login (%s)', (defaultLoginMode) => {
    setBranding({ loaded: true, defaultLoginMode, oidcButtonLabel })
    render(<LoginForm connect={{ ticket: 't1', returnTo: null, onRefused: vi.fn() }} />)
    expect(screen.getByRole('heading', { name: 'Connect your account' })).toBeInTheDocument()
    expect(screen.getAllByRole('button')).toEqual([screen.getByRole('button', { name: 'Send code' })])
  })

  it('signs in by code without a ticket, which the API would refuse', async () => {
    setBranding({ loaded: true, oidcButtonLabel })
    sendMagicCode.mockResolvedValueOnce({}).mockRejectedValueOnce(new Error('enough'))
    await requestCodeFor('me@example.com')
    fireEvent.paste(screen.getAllByRole('textbox')[0], { clipboardData: { getData: () => '246802' } })
    await screen.findByText(/please try again/i)
    // As it leaves the browser: JSON drops what is undefined, but not an empty string.
    expect(JSON.parse(JSON.stringify(sendMagicCode.mock.calls))).toEqual([
      ['/auth/send-magic-code', { email: 'me@example.com' }],
      ['/auth/verify-magic-code', { email: 'me@example.com', code: '246802' }],
    ])
  })

  it('goes straight to password from the button', () => {
    setBranding({ loaded: true, defaultLoginMode: 'oidc', oidcButtonLabel })
    render(<LoginForm />)
    fireEvent.click(screen.getByRole('button', { name: /sign in with password instead/i }))
    expect(screen.getByLabelText(/password/i)).toBeInTheDocument()
  })

  it('switches to the button when branding arrives late, and back to magic code without it', () => {
    setBranding({ loaded: false })
    render(<LoginForm />)
    setBranding({ loaded: true, defaultLoginMode: 'oidc', oidcButtonLabel })
    expect(screen.queryByLabelText(/email/i)).not.toBeInTheDocument()
    setBranding({ loaded: true, defaultLoginMode: 'oidc' })
    expect(screen.getByRole('button', { name: /send magic code/i })).toBeInTheDocument()
  })

  it('says why the provider could not be opened', async () => {
    startOidc.mockRejectedValue(new Error('down'))
    setBranding({ loaded: true, oidcButtonLabel })
    render(<LoginForm />)
    fireEvent.click(oidcButton()!)
    expect(await screen.findByText(/something went wrong/i)).toBeInTheDocument()
    expect(oidcButton()).toBeEnabled()
  })
})

describe('LoginForm when branding loads after mount', () => {
  // With no server-side branding (the SSR fetch failed), the form first renders
  // on the built-in default and only learns the admin's choice once the
  // client-side fetch lands in the store.
  beforeEach(() => {
    vi.clearAllMocks()
    setBranding({ loaded: false })
  })

  it('switches to email & password when that turns out to be the default', () => {
    render(<LoginForm />)
    expect(screen.getByRole('button', { name: /send magic code/i })).toBeInTheDocument()

    setBranding({ loaded: true, defaultLoginMode: 'password' })

    expect(screen.getByLabelText(/password/i)).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: /send magic code/i })).not.toBeInTheDocument()
  })

  it('leaves the form alone once the user has started typing', () => {
    render(<LoginForm />)
    fireEvent.change(screen.getByLabelText(/email/i), { target: { value: 'me@example.com' } })

    setBranding({ loaded: true, defaultLoginMode: 'password' })

    expect(screen.getByRole('button', { name: /send magic code/i })).toBeInTheDocument()
    expect(screen.getByLabelText(/email/i)).toHaveValue('me@example.com')
  })

  it('keeps the method the user picked before branding arrived', () => {
    render(<LoginForm />)
    // Over to password and back: the fields are empty again, so only the
    // explicit choice stops the late default from overriding it.
    fireEvent.click(screen.getByRole('button', { name: /sign in with password instead/i }))
    fireEvent.click(screen.getByRole('button', { name: /sign in with magic code instead/i }))

    setBranding({ loaded: true, defaultLoginMode: 'password' })

    expect(screen.getByRole('button', { name: /send magic code/i })).toBeInTheDocument()
  })
})

describe('LoginForm destination after signing in', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    vi.spyOn(useAuthStore.getState(), 'fetchUser').mockResolvedValue(undefined)
    sendMagicCode.mockResolvedValue({ access_token: 'a' })
  })
  afterEach(() => {
    vi.restoreAllMocks()
    vi.unstubAllGlobals()
    vi.unstubAllEnvs()
  })

  /** A full page load, so it is the address bar that changes, not the router. */
  function arriveAt(search: string) {
    const replace = vi.fn()
    vi.stubGlobal('location', { search, replace })
    return replace
  }

  async function signInWithPassword() {
    setBranding({ loaded: true, defaultLoginMode: 'password' })
    const { container } = render(<LoginForm />)
    fireEvent.change(container.querySelector('input[type="email"]')!, { target: { value: 'a@example.com' } })
    fireEvent.change(container.querySelector('input[type="password"]')!, { target: { value: 'secret-password' } })
    fireEvent.submit(container.querySelector('form')!)
  }

  async function signInWithCode() {
    setBranding({ loaded: true })
    await requestCodeFor('a@example.com')
    fireEvent.paste(screen.getAllByRole('textbox')[0], { clipboardData: { getData: () => '123456' } })
  }

  it.each([
    ['password', signInWithPassword],
    ['code', signInWithCode],
  ])('opens the page asked for after a %s sign-in', async (_method, signIn) => {
    const replace = arriveAt('?from=%2Fsettings%2Fprofile')
    await signIn()
    await waitFor(() => expect(replace).toHaveBeenCalledExactlyOnceWith('/settings/profile'))
  })

  it.each(['', '?from=%2F%2Fevil.example'])('opens the projects from /login%s', async (search) => {
    const replace = arriveAt(search)
    await signInWithPassword()
    await waitFor(() => expect(replace).toHaveBeenCalledExactlyOnceWith('/projects'))
  })

  it('opens it under the sub-path of the deployment', async () => {
    vi.stubEnv('NEXT_PUBLIC_BASE_PATH', '/frame')
    const replace = arriveAt('?from=%2Fprojects%2F7%3Ffolder%3D2')
    await signInWithPassword()
    await waitFor(() => expect(replace).toHaveBeenCalledExactlyOnceWith('/frame/projects/7?folder=2'))
  })

  it('opens it after setting the first password too', async () => {
    const replace = arriveAt('?from=%2Fsettings%2Fprofile')
    sendMagicCode.mockResolvedValue({ access_token: 'a', needs_password: true })
    await signInWithCode()
    for (const field of await screen.findAllByLabelText(/password/i)) {
      fireEvent.change(field, { target: { value: 'secret-password' } })
    }
    expect(replace).not.toHaveBeenCalled()
    fireEvent.click(screen.getByRole('button', { name: /set password/i }))
    await waitFor(() => expect(replace).toHaveBeenCalledExactlyOnceWith('/settings/profile'))
  })
})

describe('OidcButton icon', () => {
  const oidcButtonLabel = 'Sign in with Example'
  const icon = () => screen.getByRole('button', { name: oidcButtonLabel }).querySelector('img')

  it('shows the picture the instance names, and only then', () => {
    setBranding({ loaded: true, oidcButtonLabel })
    render(<LoginForm />)
    expect(icon()).toBeNull()
    setBranding({ loaded: true, oidcButtonLabel, oidcButtonIconUrl: 'https://id.example.com/icon.svg' })
    expect(icon()).toHaveAttribute('src', 'https://id.example.com/icon.svg')
  })

  it('takes the picture from the API', () => {
    render(<LoginForm />)
    act(() => useBrandingStore.getState().syncBranding(makeInstanceBranding({
      oidc_button_label: oidcButtonLabel, oidc_button_icon_url: 'https://id.example.com/icon.svg',
    })))
    expect(icon()).toHaveAttribute('src', 'https://id.example.com/icon.svg')
  })

  it('leaves a picture out that does not load', () => {
    setBranding({ loaded: true, oidcButtonLabel, oidcButtonIconUrl: 'https://id.example.com/gone.svg' })
    render(<LoginForm />)
    fireEvent.error(icon()!)
    expect(icon()).toBeNull()
  })
})
