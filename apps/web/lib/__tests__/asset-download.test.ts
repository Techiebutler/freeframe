import { afterEach, describe, expect, it, vi } from 'vitest'

const { get } = vi.hoisted(() => ({ get: vi.fn() }))
vi.mock('@/lib/api', () => ({ api: { get } }))

import { API_URL } from '@/lib/auth-transport'
import { absoluteApiUrl } from '@/lib/api-url'
import { downloadAsset } from '@/lib/asset-download'
import { fetchDownloadUrl } from '@/components/share/share-download'

// A linked video is served by the API from a path on its own host, so a
// download link has to be given the host before an iframe or anchor opens it.

afterEach(() => {
  vi.unstubAllGlobals()
  get.mockReset()
  document.querySelectorAll('iframe').forEach((el) => el.remove())
})

describe('absoluteApiUrl', () => {
  it('puts the API host in front of a path, and leaves a full URL alone', () => {
    expect(absoluteApiUrl('/stream/linked/m1?token=t')).toBe(`${API_URL}/stream/linked/m1?token=t`)
    expect(absoluteApiUrl('https://cdn.example/a.mp4?sig=1')).toBe('https://cdn.example/a.mp4?sig=1')
    expect(absoluteApiUrl('//cdn.example/a.mp4')).toBe('//cdn.example/a.mp4')
  })
})

describe('downloading an asset', () => {
  it('opens a linked original on the API host', async () => {
    get.mockResolvedValueOnce({ url: '/stream/linked/m1?token=t&dl=1' })
    await downloadAsset('a1')
    expect(document.querySelector('iframe')?.getAttribute('src')).toBe(`${API_URL}/stream/linked/m1?token=t&dl=1`)
  })

  it('opens a presigned URL as it is', async () => {
    get.mockResolvedValueOnce({ url: 'http://storage.example/bucket/key?sig=1' })
    await downloadAsset('a1')
    expect(document.querySelector('iframe')?.getAttribute('src')).toBe('http://storage.example/bucket/key?sig=1')
  })
})

describe('downloading from a share link', () => {
  it('gives a linked original the API host', async () => {
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue({ ok: true, json: async () => ({ url: '/stream/linked/m1?token=t' }) }))
    expect(await fetchDownloadUrl('tok', 'a1')).toBe(`${API_URL}/stream/linked/m1?token=t`)
  })

  it('returns nothing when the server gives no URL', async () => {
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue({ ok: true, json: async () => ({}) }))
    expect(await fetchDownloadUrl('tok', 'a1')).toBeNull()
  })
})
