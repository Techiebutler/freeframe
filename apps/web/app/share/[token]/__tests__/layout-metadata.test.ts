import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'

const h = vi.hoisted(() => ({ headers: vi.fn(), branding: vi.fn() }))

vi.mock('next/headers', () => ({ headers: h.headers }))
vi.mock('@/lib/branding-server', () => ({ getServerBranding: h.branding }))

import { generateMetadata } from '../layout'
import { INTERNAL_API_URL } from '@/lib/server-api'

const API = process.env.NEXT_PUBLIC_API_URL || 'http://localhost:8000'

function requestHeaders(values: Record<string, string>) {
  return { get: (name: string) => values[name.toLowerCase()] ?? null }
}

function apiReturns(body: object, ok = true) {
  const fetchMock = vi.fn().mockResolvedValue({ ok, json: async () => body })
  vi.stubGlobal('fetch', fetchMock)
  return fetchMock
}

const run = (token = 'tok123') => generateMetadata({ params: Promise.resolve({ token }) })

describe('share page link-preview metadata', () => {
  beforeEach(() => {
    h.headers.mockResolvedValue(
      requestHeaders({ host: 'frames.example', 'x-forwarded-proto': 'https' }),
    )
    h.branding.mockResolvedValue({ org_name: 'Acme Studio' })
  })

  afterEach(() => {
    vi.unstubAllGlobals()
    vi.clearAllMocks()
  })

  it('shows the link title and the project logo for a public link', async () => {
    const fetchMock = apiReturns({
      title: 'Cut 3',
      description: 'Please review',
      project_name: 'Spring Campaign',
      requires_password: false,
      requires_auth: false,
      branding: { logo_url: '/projects/p1/logo' },
      preview_image: 'logo',
    })

    const metadata = await run()

    const [url, options] = fetchMock.mock.calls[0]
    expect(url).toBe(`${INTERNAL_API_URL}/share/tok123`)
    expect(options.cache).toBe('no-store')
    expect(metadata.title).toBe('Cut 3 · Acme Studio')
    expect(metadata.openGraph).toMatchObject({
      title: 'Cut 3 · Acme Studio',
      description: 'Please review',
      images: [new URL(`${API}/share/tok123/preview-image`, 'https://frames.example').toString()],
    })
    expect(metadata.twitter).toMatchObject({ card: 'summary' })
  })

  it("shows an asset link's own thumbnail on the wide card", async () => {
    apiReturns({
      asset: { name: 'Cut 3.mov' },
      requires_password: false,
      requires_auth: false,
      branding: { logo_url: '/projects/p1/logo' },
      preview_image: 'thumbnail',
    })

    const metadata = await run()

    expect(metadata.title).toBe('Cut 3.mov · Acme Studio')
    expect(metadata.openGraph).toMatchObject({
      images: [new URL(`${API}/share/tok123/preview-image`, 'https://frames.example').toString()],
    })
    expect(metadata.twitter).toMatchObject({ card: 'summary_large_image' })
  })

  it('follows preview_image, not the branding, so an API that refuses an image gets none', async () => {
    apiReturns({
      project_name: 'Spring Campaign',
      requires_password: false,
      requires_auth: false,
      branding: { logo_url: '/projects/p1/logo' },
      preview_image: null,
    })

    const metadata = await run()

    expect(metadata.openGraph).not.toHaveProperty('images')
    expect(metadata.twitter).toMatchObject({ card: 'summary' })
  })

  it('names the project and sets no image for a public link without a logo', async () => {
    apiReturns({ project_name: 'Spring Campaign', requires_password: false, requires_auth: false })

    const metadata = await run()

    expect(metadata.title).toBe('Spring Campaign · Acme Studio')
    expect(metadata.openGraph).not.toHaveProperty('images')
  })

  it('reveals no project name and no image for a password link', async () => {
    apiReturns({
      title: 'Cut 3',
      project_name: 'Spring Campaign',
      requires_password: true,
      requires_auth: false,
      branding: { logo_url: '/projects/p1/logo' },
    })

    expect(await run()).toEqual({ title: 'Acme Studio' })
  })

  it('reveals nothing for a secure link that needs a sign-in', async () => {
    apiReturns({ project_name: 'Spring Campaign', requires_password: false, requires_auth: true })

    expect(await run()).toEqual({ title: 'Acme Studio' })
  })

  it('leaves the root metadata alone when the lookup fails', async () => {
    vi.stubGlobal('fetch', vi.fn().mockRejectedValue(new Error('api down')))
    expect(await run()).toEqual({})

    apiReturns({}, false)
    expect(await run()).toEqual({})
  })
})
