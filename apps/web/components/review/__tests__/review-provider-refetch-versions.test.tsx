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

const { getVersions } = vi.hoisted(() => ({ getVersions: vi.fn() }))

vi.mock('@/lib/api', () => ({
  api: {
    get: vi.fn(async (url: string) => {
      if (url === '/assets/a1/versions') return getVersions()
      if (url === '/assets/a1') {
        return {
          id: 'a1',
          name: 'Demo',
          asset_type: 'video',
          latest_version: { id: 'v-1', version_number: 1, processing_status: 'processing' },
        }
      }
      return []
    }),
    post: vi.fn(),
  },
}))

import { ReviewProvider, useReview } from '../review-provider'

const shown = () => useReviewStore.getState().currentVersion

async function open(versions: AssetVersion[]) {
  getVersions.mockResolvedValue(versions)
  const wrapper = ({ children }: { children: React.ReactNode }) => (
    <ReviewProvider assetId="a1">{children}</ReviewProvider>
  )
  const { result } = renderHook(() => useReview(), { wrapper })
  await waitFor(() => expect(result.current.isLoading).toBe(false))
  return result
}

beforeEach(() => {
  useReviewStore.getState().reset()
  getVersions.mockReset()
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
