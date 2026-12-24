import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import * as React from 'react'
import { render } from '@testing-library/react'
import { useReviewStore } from '@/stores/review-store'

// #721: the timecode under the player and in the comment box always counted at
// 24 fps, because both called formatTimecode/formatFrames without the version's
// frame rate.

vi.mock('@/lib/api', () => ({ api: { get: vi.fn(async () => ({ data: {} })) } }))
vi.mock('../review-provider', () => ({
  useReview: () => ({ registerPauseHandler: () => {}, registerTogglePlayHandler: () => () => {}, pauseVideo: vi.fn() }),
}))
const clock = vi.hoisted(() => ({ currentTime: 0 }))
vi.mock('@/hooks/use-video-player', () => ({
  useVideoPlayer: () => ({
    videoRef: { current: null }, hlsRef: { current: null },
    isPlaying: false, get currentTime() { return clock.currentTime }, duration: 100, buffered: 0,
    volume: 1, isMuted: false, playbackRate: 1,
    qualityLevels: [], currentQuality: -1, selectedQuality: -1, isLoading: false, isFullscreen: false, error: null,
    pause: () => {}, togglePlay: () => {}, seek: () => {}, setPlaybackRate: () => {},
    setQuality: () => {}, setVolume: () => {}, toggleMute: () => {}, toggleFullscreen: () => {},
  }),
}))

import { VideoPlayer } from '../video-player'

vi.stubGlobal('matchMedia', () => ({ matches: true, media: '', onchange: null, addEventListener() {}, removeEventListener() {}, addListener() {}, removeListener() {}, dispatchEvent: () => false }))

beforeEach(() => {
  vi.stubGlobal('ResizeObserver', class { observe() {} unobserve() {} disconnect() {} })
  Element.prototype.scrollIntoView = vi.fn()
  useReviewStore.getState().reset()
  clock.currentTime = 0.8
})
afterEach(() => vi.clearAllMocks())

type Files = { fps: number | null }[] | undefined
const version = (files: Files) => ({
  id: 'v1', asset_id: 'a1', version_number: 1, processing_status: 'ready', created_by: 'u', created_at: '', deleted_at: null,
  files: files?.map((f, i) => ({ id: 'f' + i, ...f })),
}) as never

const playerProps = { assetId: 'a1', versionId: 'v1', comments: [], initialStreamUrl: 'x.m3u8' } as unknown as React.ComponentProps<typeof VideoPlayer>

function playerText(files: Files, timeFormat: 'timecode' | 'frames', seconds = 0.8): string {
  clock.currentTime = seconds
  useReviewStore.setState({ currentVersion: version(files), timeFormat } as never)
  const { container } = render(<VideoPlayer {...playerProps} />)
  return Array.from(container.querySelectorAll('span.font-mono')).map((e) => e.textContent ?? '').join(' ')
}

async function commentText(files: Files, timeFormat: 'timecode' | 'frames', seconds = 0.8): Promise<string> {
  const { CommentInput } = await import('../comment-input')
  useReviewStore.setState({ currentVersion: version(files), timeFormat } as never)
  const { container } = render(
    <CommentInput assetId="a1" projectId="p1" assetType="video" playheadTimeOverride={seconds} onSubmit={vi.fn()} />,
  )
  const badge = container.querySelector('span.font-mono')
  expect(badge).not.toBeNull()
  return badge?.textContent ?? ''
}

describe('VideoPlayer timecode uses the version frame rate (#721)', () => {
  it('counts at 25 fps', () => {
    expect(playerText([{ fps: 25 }], 'timecode')).toContain('00:00:00:20')
  })

  it('counts at 29.97 fps', () => {
    expect(playerText([{ fps: 29.97 }], 'timecode')).toContain('00:00:00:23')
  })

  it('skips a file without a usable fps and uses the next one', () => {
    expect(playerText([{ fps: null }, { fps: 25 }], 'timecode')).toContain('00:00:00:20')
  })

  it('falls back to 24 fps when the file has no fps', () => {
    expect(playerText([{ fps: null }], 'timecode')).toContain('00:00:00:19')
  })

  it('falls back to 24 fps when there is no current version', () => {
    useReviewStore.setState({ currentVersion: null, timeFormat: 'timecode' } as never)
    const { container } = render(<VideoPlayer {...playerProps} />)
    const shown = Array.from(container.querySelectorAll('span.font-mono')).map((e) => e.textContent ?? '').join(' ')
    expect(shown).toContain('00:00:00:19')
  })

  it('counts frames at 25 fps in the frames format', () => {
    const text = playerText([{ fps: 25 }], 'frames')
    expect(text).toContain('20')
    expect(text).toContain('2500')
    expect(text).not.toContain('2400')
  })

  it('keeps 24 fps frames when the file has no fps', () => {
    const text = playerText([{ fps: null }], 'frames')
    expect(text).toContain('19')
    expect(text).toContain('2400')
  })
})

describe('CommentInput timecode uses the version frame rate (#721)', () => {
  it('counts at 25 fps', async () => {
    expect(await commentText([{ fps: 25 }], 'timecode')).toBe('00:00:00:20')
  })

  it('counts at 29.97 fps', async () => {
    expect(await commentText([{ fps: 29.97 }], 'timecode')).toBe('00:00:00:23')
  })

  it('skips a file without a usable fps and uses the next one', async () => {
    expect(await commentText([{ fps: 0 }, { fps: 25 }], 'timecode')).toBe('00:00:00:20')
  })

  it('falls back to 24 fps when the file has no fps', async () => {
    expect(await commentText([{ fps: null }], 'timecode')).toBe('00:00:00:19')
  })

  it('counts frames at 25 fps in the frames format', async () => {
    expect(await commentText([{ fps: 25 }], 'frames')).toBe('20')
  })

  it('keeps 24 fps frames when the file has no fps', async () => {
    expect(await commentText([{ fps: null }], 'frames')).toBe('19')
  })
})

// Fractional rates past 1 s: before the integer timebase fix, the frame field
// came out fractional (for example 00:00:01:14.030000000000001 at 29.97 fps).
describe('fractional frame rates past 1 s render whole frame numbers (#721)', () => {
  const cases = [
    [1.5, '00:00:01:14'],
    [600, '00:09:59:12'],
  ] as const

  for (const [seconds, expected] of cases) {
    it('VideoPlayer at ' + seconds + ' s on a 29.97 fps version shows ' + expected, () => {
      expect(playerText([{ fps: 29.97 }], 'timecode', seconds).trim()).toBe(expected)
    })

    it('CommentInput at ' + seconds + ' s on a 29.97 fps version shows ' + expected, async () => {
      expect(await commentText([{ fps: 29.97 }], 'timecode', seconds)).toBe(expected)
    })
  }
})
