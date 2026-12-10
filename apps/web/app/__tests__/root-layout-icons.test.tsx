/**
 * The root layout renders the favicon and apple-touch-icon links on the server.
 *
 * `GET /instance/branding` answers with a path into the API
 * (`/instance/branding/logo/<slot>?v=<id>`), so the layout has to prefix it
 * with the public API base. Left as-is, the browser would resolve it against
 * the web app's own origin and load a 404 as the tab icon until BrandingHead
 * corrected it after hydration.
 */
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { renderToStaticMarkup } from 'react-dom/server'
import type { InstanceBranding } from '@/stores/branding-store'

const getServerBranding = vi.fn<() => Promise<InstanceBranding | null>>()
vi.mock('@/lib/branding-server', () => ({
  getServerBranding: () => getServerBranding(),
}))
vi.mock('next/font/google', () => ({
  DM_Sans: () => ({ variable: 'font-dm-sans', className: 'font-dm-sans' }),
}))
const requestCookies = new Map<string, string>()
const requestHeaders = new Map<string, string>()
vi.mock('next/headers', () => ({
  cookies: async () => ({
    get: (name: string) => (requestCookies.has(name) ? { name, value: requestCookies.get(name) } : undefined),
  }),
  headers: async () => ({ get: (name: string) => requestHeaders.get(name) ?? null }),
}))

import RootLayout, { dynamic } from '../layout'

const API_URL = process.env.NEXT_PUBLIC_API_URL || 'http://localhost:8000'

async function iconHrefs() {
  const html = renderToStaticMarkup(await RootLayout({ children: null }))
  const doc = new DOMParser().parseFromString(html, 'text/html')
  const href = (rel: string) => doc.querySelector(`link[rel="${rel}"]`)?.getAttribute('href')
  return {
    icon: href('icon'),
    shortcut: href('shortcut icon'),
    apple: href('apple-touch-icon'),
  }
}

beforeEach(() => {
  getServerBranding.mockReset()
  requestCookies.clear()
  requestHeaders.clear()
})

afterEach(() => {
  vi.unstubAllEnvs()
})

describe('root layout icon links', () => {
  it('points a configured favicon and apple icon at the API', async () => {
    getServerBranding.mockResolvedValue({
      favicon_url: '/instance/branding/logo/favicon?v=x',
      apple_icon_url: '/instance/branding/logo/apple-icon?v=y',
    } as InstanceBranding)

    const hrefs = await iconHrefs()

    expect(hrefs.icon).toBe(`${API_URL}/instance/branding/logo/favicon?v=x`)
    expect(hrefs.shortcut).toBe(`${API_URL}/instance/branding/logo/favicon?v=x`)
    expect(hrefs.apple).toBe(`${API_URL}/instance/branding/logo/apple-icon?v=y`)
  })

  it('falls back to the bundled icons when branding is unavailable', async () => {
    getServerBranding.mockResolvedValue(null)

    const hrefs = await iconHrefs()

    expect(hrefs.icon).toBe('/logo-icon.png')
    expect(hrefs.shortcut).toBe('/logo-icon.png')
    expect(hrefs.apple).toBe('/apple-icon.png')
  })
})

describe('root layout runtime config', () => {
  it('renders per request, so the container environment is read at start', () => {
    expect(dynamic).toBe('force-dynamic')
  })

  it('puts the upload concurrency on <html> for the browser to read', async () => {
    getServerBranding.mockResolvedValue(null)
    vi.stubEnv('UPLOAD_CONCURRENCY', '4')

    const html = renderToStaticMarkup(await RootLayout({ children: null }))
    const doc = new DOMParser().parseFromString(html, 'text/html')

    expect(doc.documentElement.getAttribute('data-ff-upload-concurrency')).toBe('4')
  })
})

describe('root layout language', () => {
  async function htmlLang() {
    getServerBranding.mockResolvedValue(null)
    const html = renderToStaticMarkup(await RootLayout({ children: null }))
    return new DOMParser().parseFromString(html, 'text/html').documentElement.getAttribute('lang')
  }

  it("renders in the browser's language before a choice is saved", async () => {
    requestHeaders.set('accept-language', 'fr-FR,fr;q=0.9,en;q=0.8')
    expect(await htmlLang()).toBe('fr')
  })

  it('renders in the language saved in the cookie, over the browser one', async () => {
    requestHeaders.set('accept-language', 'fr-FR')
    requestCookies.set('ff-locale', 'en')
    expect(await htmlLang()).toBe('en')
  })
})
