import { describe, it, expect, beforeEach, vi } from 'vitest'

vi.mock('@/lib/api', async (orig) => ({
  ...(await orig<typeof import('@/lib/api')>()),
  api: { get: vi.fn() },
}))

import { api } from '@/lib/api'
import { downloadAsset, fetchAssetDownloadOptions } from '../asset-download'

describe('asset download requests', () => {
  beforeEach(() => {
    vi.mocked(api.get).mockReset()
    vi.mocked(api.get).mockResolvedValue({ url: 'https://s3.example/file' })
  })

  it('asks for the version the asset opens with when no version is named', async () => {
    await fetchAssetDownloadOptions('a1')
    await downloadAsset('a1', 'original')
    await downloadAsset('a1', undefined, true)

    expect(vi.mocked(api.get).mock.calls.map(([url]) => url)).toEqual([
      '/assets/a1/downloads',
      '/assets/a1/stream?download=true&rendition=original',
      '/assets/a1/stream?download=true&prefer_original=true',
    ])
  })

  it('lists and downloads the version named', async () => {
    await fetchAssetDownloadOptions('a1', 'ver-1')
    await downloadAsset('a1', 'mp4', false, 'ver-1')

    expect(vi.mocked(api.get).mock.calls.map(([url]) => url)).toEqual([
      '/assets/a1/downloads?version_id=ver-1',
      '/assets/a1/stream?download=true&rendition=mp4&version_id=ver-1',
    ])
  })
})
