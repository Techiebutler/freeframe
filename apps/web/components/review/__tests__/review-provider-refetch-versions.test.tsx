import React from 'react'
import { act, renderHook, waitFor } from '@testing-library/react'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { useReviewStore } from '@/stores/review-store'
import type { AssetVersion } from '@/types'

// The page decides what to show from the store's version, and a refetch only
// refreshed the list. A video opened while it was transcoding stayed on
// "Processing asset" until a reload (#635).

type Status = AssetVersion['processing_status']
const version = (n: number, processing_status: Status) =>
  ({ id: `v-${n}`, version_number: n, processing_status, files: [] }) as unknown as AssetVersion

const { getVersions, getAsset } = vi.hoisted(() => ({ getVersions: vi.fn(), getAsset: vi.fn() }))

// The asset as the server sends it: with the version it shows, and its thumbnail.
const assetWith = (n: number, processing_status: Status, thumbnail_url: string | null = null) => ({
  id: 'a1',
  name: 'Demo',
  asset_type: 'video',
  thumbnail_url,
  latest_version: { id: `v-${n}`, version_number: n, processing_status },
})

vi.mock('@/lib/api', () => ({
  api: {
    get: vi.fn(async (url: string) => {
      if (url.endsWith('/versions')) return getVersions()
      if (/^\/assets\/\w+$/.test(url)) return getAsset(url)
      return []
    }),
    post: vi.fn(),
  },
}))

import { ReviewProvider, useReview } from '../review-provider'

const shown = () => useReviewStore.getState().currentVersion

let assetId = 'a1'
let openAsset: (id: string) => void
async function open(versions: AssetVersion[]) {
  getVersions.mockResolvedValue(versions)
  const wrapper = ({ children }: { children: React.ReactNode }) => (
    <ReviewProvider assetId={assetId}>{children}</ReviewProvider>
  )
  const { result, rerender } = renderHook(() => useReview(), { wrapper })
  openAsset = (id) => { assetId = id; rerender() }
  await waitFor(() => expect(result.current.isLoading).toBe(false))
  return result
}

beforeEach(() => {
  useReviewStore.getState().reset()
  assetId = 'a1'
  getVersions.mockReset()
  getAsset.mockReset()
  getAsset.mockResolvedValue(assetWith(1, 'processing'))
})

describe('ReviewProvider refetchVersions', () => {
  it.each(['ready', 'failed'] as const)('shows that the version on screen is now %s', async (status) => {
    const result = await open([version(1, 'processing')])
    expect(shown()?.processing_status).toBe('processing')

    getVersions.mockResolvedValue([version(1, status)])
    await act(() => result.current.refetchVersions())

    expect(shown()).toMatchObject({ id: 'v-1', processing_status: status })
  })

  it('stays on v1 while v2 is uploaded, processed and ready', async () => {
    const result = await open([version(1, 'ready')])

    for (const status of ['uploading', 'processing', 'ready'] as const) {
      getVersions.mockResolvedValue([version(2, status), version(1, 'ready')])
      await act(() => result.current.refetchVersions())
      expect(result.current.versions[0].processing_status).toBe(status)
      expect(shown()?.id).toBe('v-1')
    }
  })

  // The image and audio viewers load their media again for a new version object.
  it('leaves the version on screen alone while its status is the same', async () => {
    const result = await open([version(1, 'ready')])
    const before = shown()

    getVersions.mockResolvedValue([version(1, 'ready')])
    await act(() => result.current.refetchVersions())

    expect(shown()).toBe(before)
  })

  // A second transcode run sets "processing" on a version that is already ready.
  it.each(['processing', 'failed'] as const)('keeps a ready version on screen when a second run says %s', async (status) => {
    const result = await open([version(1, 'ready')])
    const before = shown()

    getVersions.mockResolvedValue([version(1, status)])
    await act(() => result.current.refetchVersions())

    expect(result.current.versions[0].processing_status).toBe(status)
    expect(shown()).toBe(before)
  })

  it('ignores an older answer that arrives after a newer one', async () => {
    const result = await open([version(1, 'processing')])
    let answerLate: (versions: AssetVersion[]) => void = () => {}
    getVersions.mockReturnValueOnce(new Promise((resolve) => { answerLate = resolve }))
    getVersions.mockResolvedValueOnce([version(1, 'ready')])

    await act(async () => {
      const late = result.current.refetchVersions()
      await result.current.refetchVersions()
      answerLate([version(1, 'processing')])
      await late
    })

    expect(shown()?.processing_status).toBe('ready')
    expect(result.current.versions[0].processing_status).toBe('ready')
  })
})

// The poster is the asset's `thumbnail_url`, which was null when the asset was
// loaded with its version still processing.
describe('ReviewProvider asset of a version that became ready', () => {
  it('loads the asset again for its thumbnail, and leaves the playhead alone', async () => {
    const result = await open([version(1, 'processing')])
    expect(getAsset).toHaveBeenCalledTimes(1)
    act(() => useReviewStore.getState().setPlayheadTime(12))

    getAsset.mockResolvedValue(assetWith(1, 'ready', 'v1.jpg'))
    getVersions.mockResolvedValue([version(1, 'ready')])
    await act(() => result.current.refetchVersions())

    await waitFor(() => expect(result.current.asset?.thumbnail_url).toBe('v1.jpg'))
    expect(useReviewStore.getState().playheadTime).toBe(12)
    expect(getAsset).toHaveBeenCalledTimes(2)
  })

  // v2 finishes while v1 is on screen: v2 becomes current, and the asset still
  // carries v1's thumbnail. It must load again, or v2 keeps v1's poster.
  it('loads the asset again when another version becomes current while v1 is on screen', async () => {
    const withCurrent = (list: AssetVersion[], currentId: string) =>
      list.map((v) => ({ ...v, is_current: v.id === currentId })) as AssetVersion[]
    getAsset.mockResolvedValue(assetWith(1, 'ready', 'v1.jpg'))
    const result = await open(withCurrent([version(1, 'ready')], 'v-1'))
    await waitFor(() => expect(result.current.asset?.thumbnail_url).toBe('v1.jpg'))

    getAsset.mockResolvedValue(assetWith(2, 'ready', 'v2.jpg'))
    getVersions.mockResolvedValue(withCurrent([version(2, 'ready'), version(1, 'ready')], 'v-2'))
    await act(() => result.current.refetchVersions())

    await waitFor(() => expect(result.current.asset?.thumbnail_url).toBe('v2.jpg'))
    expect(shown()?.id).toBe('v-1')
  })

  it('shows the version without a poster when the asset cannot be loaded again', async () => {
    const result = await open([version(1, 'processing')])

    getAsset.mockRejectedValue(new Error('offline'))
    getVersions.mockResolvedValue([version(1, 'ready')])
    await act(() => result.current.refetchVersions())

    await waitFor(() => expect(getAsset).toHaveBeenCalledTimes(2))
    expect(shown()?.processing_status).toBe('ready')
    expect(result.current.asset?.name).toBe('Demo')
    expect(result.current.error).toBeNull()
  })

  it('drops an answer that arrives once another asset is open', async () => {
    const result = await open([version(1, 'processing')])
    let answer: (asset: unknown) => void = () => {}
    getAsset.mockReturnValueOnce(new Promise((resolve) => { answer = resolve }))
    getVersions.mockResolvedValue([version(1, 'ready')])
    act(() => void result.current.refetchVersions())
    await waitFor(() => expect(getAsset).toHaveBeenCalledTimes(2))

    getAsset.mockResolvedValue({ ...assetWith(9, 'ready'), id: 'a2' })
    getVersions.mockResolvedValue([version(9, 'ready')])
    openAsset('a2')
    await waitFor(() => expect(result.current.asset?.id).toBe('a2'))
    await act(async () => answer(assetWith(1, 'ready', 'v1.jpg')))

    expect(result.current.asset?.id).toBe('a2')
  })
})
