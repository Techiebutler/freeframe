import { describe, it, expect, vi, beforeEach } from 'vitest'
import * as React from 'react'
import { render, waitFor } from '@testing-library/react'

// The API answers a stream request without version_id with the asset's current
// version, so the player has to name the one on screen (#734).
const ws = vi.hoisted(() => ({
  playPause: vi.fn(), on: vi.fn(), load: vi.fn(), destroy: vi.fn(), getDuration: () => 10,
  setVolume: vi.fn(), setPlaybackRate: vi.fn(), seekTo: vi.fn(), play: vi.fn(),
}))
const get = vi.hoisted(() => vi.fn(async (path: string) => {
  const asked = new URL(path, 'http://api.test').searchParams.get('version_id')
  return { url: `${asked ?? 'current'}.mp3` }
}))
vi.mock('wavesurfer.js', () => ({ default: { create: vi.fn(() => ws) } }))
vi.mock('@/lib/api', () => ({ api: { get } }))
vi.mock('@/components/review/review-provider', () => ({
  useReview: () => ({ shareToken: undefined, shareSession: undefined }),
}))

import { AudioPlayer } from '../audio-player'

type Props = React.ComponentProps<typeof AudioPlayer>
const asset = { id: 'a1', name: 'Mix', asset_type: 'audio' } as unknown as Props['asset']
const v1 = { id: 'v1', version_number: 1, processing_status: 'ready' } as unknown as Props['version']
const v2 = { id: 'v2', version_number: 2, processing_status: 'ready' } as unknown as Props['version']

beforeEach(() => {
  get.mockClear()
  ws.load.mockClear()
})

describe('the version the audio player plays', () => {
  it('is the one selected, not the newest', async () => {
    render(<AudioPlayer asset={asset} version={v1} />)
    await waitFor(() => expect(ws.load).toHaveBeenLastCalledWith('v1.mp3'))
  })

  it('changes with the version menu', async () => {
    const { rerender } = render(<AudioPlayer asset={asset} version={v2} />)
    await waitFor(() => expect(ws.load).toHaveBeenLastCalledWith('v2.mp3'))

    rerender(<AudioPlayer asset={asset} version={v1} />)
    await waitFor(() => expect(ws.load).toHaveBeenLastCalledWith('v1.mp3'))
  })
})
